"""협력사 명단 일괄 등록.

실무에서 받는 명단은 엑셀이거나 담당자가 만든 CSV다. 형식을 강제하지 않고
들어오는 대로 읽어서 맞춘다.

  - 파일: .csv (UTF-8 / CP949 자동), .xlsx (openpyxl이 있으면)
  - 머리글: '협력사명'·'업체명'·'회사명'·'상호' 등 흔한 표기를 모두 인식
  - 사업자등록번호: 하이픈·공백 제거, 10자리 확인, **국세청 검증식으로 오타 검출**
  - 업종: 이름(금형/양산처/…)이나 코드(mold/…)로 지정, 없는 분류는 새로 만든다
  - 같은 사업자번호가 이미 있으면 덮어쓰지 않고 비어 있는 항목만 채운다

쓰는 법
  화면: /partners/import 에서 파일 업로드 → 미리보기 → 적용
  명령: python -m partners.importer 협력사명단.xlsx [--db instance/partners.db] [--apply]
        명단에 업종 열이 없으면 --category 금형 처럼 전체에 적용할 분류를 줄 수 있다.
"""

from __future__ import annotations

import csv
import io
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import models

# 머리글 → 내부 필드. 공백·괄호를 지우고 비교하므로 '사업자 등록번호(10자리)'도 걸린다.
HEADER_ALIASES = {
    "name": ("협력사명", "협력사", "업체명", "업체", "회사명", "회사", "상호", "상호명", "거래처명", "name", "company"),
    "biz_no": ("사업자등록번호", "사업자번호", "사업자등록", "사업자", "bizno", "biz_no", "businessnumber"),
    "category": ("업종", "업종구분", "분류", "구분업종", "품목구분", "category", "type"),
    "manager": ("담당자", "담당", "내부담당자", "구매담당", "manager", "owner"),
    "tier": ("차수", "구분", "등급구분", "협력단계", "tier", "grade"),
    "relation": ("관계", "계열", "계열여부", "거래구분", "relation"),
    "group_name": ("기업집단", "그룹", "계열사그룹", "모그룹", "group"),
    "industry": ("세부업종", "품목", "주요품목", "생산품", "주생산품", "industry", "product"),
    "address": ("주소", "소재지", "사업장주소", "address"),
    "corp_no": ("법인등록번호", "법인번호", "corpno"),
    "dart_corp_code": ("dart고유번호", "dart코드", "dartcorpcode"),
}

# 업종 표기 → (코드, 표시명). 명단에 한글로 적혀 와도 분류로 이어진다.
CATEGORY_ALIASES = {
    "금형": ("mold", "금형"), "mold": ("mold", "금형"), "금형제작": ("mold", "금형"),
    "양산처": ("production", "양산처"), "양산": ("production", "양산처"),
    "production": ("production", "양산처"), "가공": ("production", "양산처"),
    "지그": ("jig", "지그"), "jig": ("jig", "지그"), "치공구": ("jig", "지그"),
    "검사구": ("inspection", "검사구"), "inspection": ("inspection", "검사구"),
    "게이지": ("inspection", "검사구"), "검사": ("inspection", "검사구"),
    "기타": ("etc", "기타"), "etc": ("etc", "기타"),
}

AFFILIATE_WORDS = ("계열", "계열사", "affiliate", "내부", "관계사", "y", "o", "예")

# 사내 명단은 동명이인을 구분하려고 상호 뒤에 지역을 붙여 둔다
# (예: '대성산업(경북)'). 등기상 상호가 아니므로 떼어 내고 따로 보관한다.
REGION_TAGS = (
    "서울", "부산", "대구", "인천", "광주", "대전", "울산", "세종",
    "경기", "강원", "충북", "충남", "전북", "전남", "경북", "경남", "제주",
    "본사", "공장", "지점", "사업장",
)


def split_internal_tag(raw_name: str) -> tuple[str, str | None]:
    """'대성산업(경북)' → ('대성산업', '경북'). 사내 구분 표기만 떼어 낸다."""
    name = str(raw_name or "").strip()
    match = re.search(r"[(（]\s*([^()（）]{1,6})\s*[)）]\s*$", name)
    if not match:
        return name, None
    inside = match.group(1).strip()
    if any(inside.startswith(tag) for tag in REGION_TAGS):
        return name[: match.start()].strip(), inside
    return name, None


@dataclass
class Row:
    """명단 한 줄의 해석 결과."""

    line: int
    raw: dict
    name: str = ""
    alias: str | None = None
    internal_tag: str | None = None
    biz_no: str = ""
    category_code: str | None = None
    category_label: str | None = None
    relation: str = "external"
    group_name: str | None = None
    industry: str | None = None
    manager: str | None = None
    tier: str | None = None
    address: str | None = None
    corp_no: str | None = None
    dart_corp_code: str | None = None
    error: str | None = None
    warning: str | None = None
    existing_id: int | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass
class ImportReport:
    rows: list[Row] = field(default_factory=list)
    new_categories: dict[str, str] = field(default_factory=dict)
    applied: int = 0

    @property
    def valid(self) -> list[Row]:
        return [row for row in self.rows if row.ok]

    @property
    def errors(self) -> list[Row]:
        return [row for row in self.rows if not row.ok]

    @property
    def updates(self) -> list[Row]:
        return [row for row in self.valid if row.existing_id]

    @property
    def inserts(self) -> list[Row]:
        return [row for row in self.valid if not row.existing_id]


# --- 사업자등록번호 -----------------------------------------------------------


def normalize_biz_no(raw: str) -> str:
    return re.sub(r"\D", "", str(raw or ""))


def valid_biz_no(digits: str) -> bool:
    """국세청 사업자등록번호 검증식.

    앞 9자리에 가중치 (1,3,7,1,3,7,1,3,5)를 곱해 더하고, 9번째 자리의 곱은
    10으로 나눈 몫을 더한 뒤, 10에서 끝자리를 뺀 값이 마지막 자리와 같아야 한다.
    오타가 섞인 명단을 그대로 등록하면 모든 조회가 빗나가므로 여기서 걸러 낸다.
    """
    if len(digits) != 10 or not digits.isdigit():
        return False
    weights = (1, 3, 7, 1, 3, 7, 1, 3, 5)
    total = sum(int(digits[i]) * weights[i] for i in range(9))
    total += int(digits[8]) * 5 // 10
    return (10 - total % 10) % 10 == int(digits[9])


def format_biz_no(digits: str) -> str:
    return f"{digits[:3]}-{digits[3:5]}-{digits[5:]}" if len(digits) == 10 else digits


# --- 파일 읽기 ---------------------------------------------------------------


def _clean_header(value: str) -> str:
    return re.sub(r"[\s_()\[\]·.]", "", str(value or "")).lower()


# (정제된 별칭, 필드). 긴 별칭을 먼저 본다 — '법인등록번호'가 '사업자등록번호'보다
# 먼저 걸려야 서로 엉키지 않는다.
_ALIAS_INDEX = sorted(
    (
        (_clean_header(alias), field_name)
        for field_name, aliases in HEADER_ALIASES.items()
        for alias in aliases
    ),
    key=lambda pair: -len(pair[0]),
)


def _match_header(header: str) -> str | None:
    """머리글 한 칸이 어느 필드인지 고른다.

    실무 명단은 '사업자번호(정리)', '사업자등록번호 10자리'처럼 주석이 붙어 온다.
    완전일치를 먼저 보고, 없으면 별칭을 포함하는지로 판단한다.
    """
    cleaned = _clean_header(header)
    if not cleaned:
        return None
    for alias, field_name in _ALIAS_INDEX:
        if cleaned == alias:
            return field_name
    for alias, field_name in _ALIAS_INDEX:
        if len(alias) >= 3 and alias in cleaned:
            return field_name
    return None


def _map_headers(headers: list[str]) -> dict[int, str]:
    mapping: dict[int, str] = {}
    for index, header in enumerate(headers):
        field_name = _match_header(header)
        if field_name and field_name not in mapping.values():
            mapping[index] = field_name
    return mapping


def read_table(data: bytes, filename: str = "") -> list[list[str]]:
    """CSV/XLSX를 2차원 문자열 표로 읽는다."""
    if filename.lower().endswith((".xlsx", ".xlsm")):
        return _read_xlsx(data)
    return _read_csv(data)


def _read_csv(data: bytes) -> list[list[str]]:
    text = None
    for encoding in ("utf-8-sig", "cp949", "euc-kr", "utf-8"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError("CSV 인코딩을 알 수 없습니다. UTF-8 또는 CP949로 저장해 주세요.")
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    return [list(row) for row in csv.reader(io.StringIO(text), dialect) if any(str(c).strip() for c in row)]


def _read_xlsx(data: bytes) -> list[list[str]]:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover - 설치 환경에 따라 다름
        raise ValueError(
            "엑셀(.xlsx)을 읽으려면 openpyxl이 필요합니다. "
            "`pip install openpyxl` 하시거나 CSV로 저장해 주세요."
        ) from exc
    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    sheet = workbook.active
    rows = []
    for raw in sheet.iter_rows(values_only=True):
        cells = ["" if cell is None else str(cell).strip() for cell in raw]
        if any(cells):
            rows.append(cells)
    workbook.close()
    return rows


def _find_header_row(table: list[list[str]]) -> int:
    """머리글이 첫 줄이 아닐 수 있다(제목·작성일 등이 위에 붙은 양식)."""
    best, best_score = 0, -1
    for index, row in enumerate(table[:10]):
        score = len(_map_headers(row))
        if score > best_score:
            best, best_score = index, score
    return best if best_score >= 2 else 0


# --- 해석 --------------------------------------------------------------------


def resolve_category(text_value: str) -> tuple[str, str]:
    """업종 표기를 (코드, 표시명)으로. 모르는 이름이면 새 분류로 만든다."""
    key = str(text_value or "").strip().lower().replace(" ", "")
    if key in CATEGORY_ALIASES:
        return CATEGORY_ALIASES[key]
    label = str(text_value).strip()
    return re.sub(r"[^0-9a-z가-힣]", "_", label.lower()), label


def parse(table: list[list[str]], conn=None, default_category: str | None = None) -> ImportReport:
    """표를 해석해 등록 가능한 행과 오류를 가려낸다(저장하지 않는다).

    default_category는 명단에 업종 열이 없을 때 전체에 적용할 분류다.
    열이 있으면 그 값이 우선한다.
    """
    report = ImportReport()
    if not table:
        return report

    header_index = _find_header_row(table)
    mapping = _map_headers(table[header_index])
    if "name" not in mapping.values() or "biz_no" not in mapping.values():
        raise ValueError(
            "협력사명과 사업자등록번호 열을 찾지 못했습니다. "
            "머리글에 '협력사명'과 '사업자등록번호'가 들어가게 해 주세요."
        )

    known = {row["code"] for row in models.list_categories(conn, active_only=False)} if conn else set()
    existing = (
        {row["biz_no"]: row["id"] for row in models.list_partners(conn)} if conn else {}
    )
    seen: dict[str, int] = {}

    for offset, raw_row in enumerate(table[header_index + 1:], start=header_index + 2):
        values = {
            field_name: str(raw_row[index]).strip() if index < len(raw_row) else ""
            for index, field_name in mapping.items()
        }
        if not any(values.values()):
            continue

        row = Row(line=offset, raw=values)
        raw_name = values.get("name", "").strip()
        # 기준 이름은 공인 상호로 간다. 명단 표기는 사내 거래처명으로 남긴다.
        row.name, row.internal_tag = split_internal_tag(raw_name)
        row.alias = raw_name if raw_name != row.name else None
        digits = normalize_biz_no(values.get("biz_no", ""))
        row.biz_no = digits

        for key in ("manager", "tier", "industry", "address", "corp_no", "dart_corp_code", "group_name"):
            value = values.get(key, "").strip()
            setattr(row, key, value or None)

        relation_text = (values.get("relation") or "").strip().lower()
        if relation_text and any(word in relation_text for word in AFFILIATE_WORDS):
            row.relation = "affiliate"
        if (row.tier or "").strip() in ("계열", "계열사"):
            row.relation = "affiliate"

        category_text = (values.get("category") or "").strip() or (default_category or "")
        if category_text:
            code, label = resolve_category(category_text)
            row.category_code, row.category_label = code, label
            if conn is not None and code not in known:
                report.new_categories[code] = label

        if not row.name:
            row.error = "협력사명이 비어 있습니다"
        elif not digits:
            row.error = "사업자등록번호가 비어 있습니다"
        elif len(digits) != 10:
            row.error = f"사업자등록번호 자릿수가 맞지 않습니다({len(digits)}자리)"
        elif not valid_biz_no(digits):
            row.error = f"사업자등록번호 검증 실패({format_biz_no(digits)}) — 오타를 확인해 주세요"
        elif digits in seen:
            row.error = f"{seen[digits]}행과 사업자번호가 중복됩니다"
        else:
            seen[digits] = offset
            row.existing_id = existing.get(digits)
            if row.existing_id:
                row.warning = "이미 등록된 협력사 — 비어 있는 항목만 채웁니다"

        report.rows.append(row)
    return report


# --- 적용 --------------------------------------------------------------------


def apply(conn, report: ImportReport) -> ImportReport:
    """검증을 통과한 행만 저장한다. 기존 값은 덮어쓰지 않는다."""
    for code, label in report.new_categories.items():
        models.upsert_category(conn, code, label, sort_order=80)

    for row in report.valid:
        existing = (
            models.get_partner(conn, row.existing_id) if row.existing_id else None
        )

        def keep(new_value, column):
            """새 값이 없으면 기존 값을 유지한다(명단이 덮어쓰지 않게)."""
            if new_value:
                return new_value
            return existing[column] if existing else None

        partner_id = models.upsert_partner(
            conn,
            # 이미 더 믿을 만한 출처(DART·공장등록)로 확정된 상호는 명단이 덮지 않는다.
            name=(
                existing["name"]
                if existing and (existing["name_source"] or "import") != "import"
                else (row.name or (existing["name"] if existing else row.name))
            ),
            alias=row.alias or (existing["alias"] if existing else None),
            name_source=(existing["name_source"] if existing else None) or "import",
            biz_no=row.biz_no,
            corp_no=keep(row.corp_no, "corp_no"),
            dart_corp_code=keep(row.dart_corp_code, "dart_corp_code"),
            category_code=keep(row.category_code, "category_code"),
            relation=row.relation if row.relation == "affiliate" or not existing
            else existing["relation"],
            group_name=keep(row.group_name, "group_name"),
            industry=keep(row.industry, "industry"),
            manager=keep(row.manager, "manager"),
            tier=keep(row.tier, "tier"),
            # profile은 목업 생성기에만 쓰이는 값이다(실 연동에서는 무시).
            # 명단으로 들어온 협력사는 중립값을 둔다.
            profile=existing["profile"] if existing else "healthy",
        )
        if row.address:
            models.put_profile_value(conn, partner_id, "address", row.address, source="import")
        if row.internal_tag:
            models.put_profile_value(
                conn, partner_id, "internal_tag", row.internal_tag, source="import"
            )
        if not existing:
            models.add_change(
                conn, partner_id, "신규", "협력사 등록",
                f"{format_biz_no(row.biz_no)} · 명단 일괄 등록",
                severity="info", anchor="overview", dedupe=True,
            )
        report.applied += 1
    conn.commit()
    return report


def import_file(
    conn,
    data: bytes,
    filename: str = "",
    commit: bool = False,
    default_category: str | None = None,
) -> ImportReport:
    report = parse(read_table(data, filename), conn, default_category=default_category)
    if commit:
        apply(conn, report)
    return report


# --- 명령줄 ------------------------------------------------------------------


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0

    source = Path(argv[0])
    db_path = "instance/partners.db"
    if "--db" in argv:
        db_path = argv[argv.index("--db") + 1]
    default_category = argv[argv.index("--category") + 1] if "--category" in argv else None
    commit = "--apply" in argv

    from .seed import ensure_defaults

    conn = models.connect(db_path)
    ensure_defaults(conn)
    report = import_file(
        conn, source.read_bytes(), source.name, commit=commit, default_category=default_category
    )

    print(f"읽은 행 {len(report.rows)}  ·  등록 가능 {len(report.valid)}  ·  오류 {len(report.errors)}")
    print(f"  신규 {len(report.inserts)}  ·  기존 갱신 {len(report.updates)}")
    if report.new_categories:
        print("  새 업종 분류: " + ", ".join(report.new_categories.values()))
    for row in report.errors[:20]:
        print(f"  [{row.line}행] {row.name or '(이름없음)'}: {row.error}")
    if commit:
        print(f"\n저장 완료: {report.applied}곳 → {db_path}")
    else:
        print("\n미리보기입니다. 실제로 등록하려면 --apply 를 붙여 주세요.")
    conn.close()
    return 1 if report.errors and not report.valid else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
