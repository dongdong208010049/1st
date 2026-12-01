"""연동 점검 — 키를 넣은 뒤 각 수집기가 실제로 동작하는지 한 번에 확인한다.

키가 들어간 직후가 가장 막히기 쉬운 지점이다. 기관마다 인증키 승인에 시간이
걸리고, 응답 필드 이름도 문서와 다를 때가 있다. 이 도구는 협력사 한 곳으로
수집기를 한 번씩 돌려 **어디까지 갔는지**를 그대로 보여 준다.

  python -m partners.doctor                      # 설정 상태만 점검(호출 없음)
  python -m partners.doctor --live               # 협력사 1곳으로 실제 호출
  python -m partners.doctor --live --partner 3   # 특정 협력사로
  python -m partners.doctor --live --source nts  # 특정 수집기만

출력의 '값 없음'은 고장이 아니라 그 협력사가 그 자료에 없다는 뜻일 수 있다
(예: 비외감 법인은 DART에 없다). 오류 메시지는 그대로 복사해 전달하면 된다.
"""

from __future__ import annotations

import os
import sys

from . import models
from .collectors import COLLECTORS, MODE_LABELS
from .collectors.base import CollectorError, CollectorSkipped, mock_enabled

# 각 수집기가 쓰는 바깥 호스트(네트워크가 막혔는지 확인할 때 참고).
HOSTS = {
    "dart": "opendart.fss.or.kr",
    "insurance": "apis.data.go.kr",
    "nts": "api.odcloud.kr",
    "factory": "apis.data.go.kr",
    "health": "apis.data.go.kr",
    "procurement": "apis.data.go.kr",
    "ipr": "plus.kipris.or.kr",
}

KEY_HINTS = {
    "DART_API_KEY": "opendart.fss.or.kr 가입 → 인증키 신청(무료)",
    "DATA_GO_KR_KEY": "data.go.kr 가입 → 오픈API 활용신청(무료)",
    "KIPRIS_KEY": "plus.kipris.or.kr 가입(선택)",
}


def check_settings() -> list[dict]:
    """키·CSV·연동 설정만 본다(외부 호출 없음)."""
    rows = []
    for collector in COLLECTORS:
        missing = [key for key in collector.env_keys if not os.environ.get(key)]
        rows.append(
            {
                "source": collector.source,
                "label": collector.label,
                "mode": collector.mode(),
                "mode_label": MODE_LABELS.get(collector.mode(), collector.mode()),
                "missing_keys": missing,
                "host": HOSTS.get(collector.source),
                "metric_codes": collector.metric_codes,
                "provision": collector.provision,
                "note": collector.note,
            }
        )
    return rows


def probe(conn, partner, sources: list[str] | None = None) -> list[dict]:
    """협력사 한 곳으로 수집기를 실제 호출해 결과를 돌려준다(저장하지 않는다)."""
    periods = models.recent_periods(models.current_period(), 12)
    results = []
    for collector in COLLECTORS:
        if sources and collector.source not in sources:
            continue
        row = {
            "source": collector.source,
            "label": collector.label,
            "mode": collector.mode(),
            "status": "",
            "detail": "",
            "codes": [],
        }
        if collector.mode() == "off":
            row["status"] = "건너뜀"
            row["detail"] = "연동 없음 — " + (", ".join(collector.env_keys) or "CSV/ERP 적재") + " 필요"
        else:
            try:
                result = collector.collect(partner, periods, conn)
                codes = sorted({reading.code for reading in result.readings})
                row["codes"] = codes
                if codes:
                    row["status"] = "정상"
                    sample = result.readings[-1]
                    row["detail"] = (
                        f"{len(result.readings)}건 · 예: {sample.code}="
                        f"{sample.text or sample.value} ({sample.period})"
                    )
                else:
                    row["status"] = "값 없음"
                    row["detail"] = "호출은 됐지만 이 협력사 자료가 없습니다"
            except CollectorSkipped as exc:
                row["status"] = "건너뜀"
                row["detail"] = str(exc)
            except CollectorError as exc:
                row["status"] = "오류"
                row["detail"] = str(exc)
            except Exception as exc:  # 예상 못 한 응답 형식도 그대로 보여 준다
                row["status"] = "오류"
                row["detail"] = f"{type(exc).__name__}: {exc}"
        results.append(row)
    return results


def main(argv: list[str]) -> int:
    live = "--live" in argv
    db_path = argv[argv.index("--db") + 1] if "--db" in argv else "instance/partners.db"
    sources = [argv[argv.index("--source") + 1]] if "--source" in argv else None

    print("협력사 모니터링 연동 점검")
    print("=" * 62)
    print(f"목업: {'켜짐 — 연동 없는 항목은 가짜 값이 들어갑니다' if mock_enabled() else '꺼짐 — 실제 자료만'}")

    missing_keys: set[str] = set()
    print("\n[설정]")
    unverified = []
    for row in check_settings():
        mark = {"live": "O", "mock": "△", "off": "X"}.get(row["mode"], "?")
        note = ""
        if row["missing_keys"] and row["provision"] == "open_api":
            missing_keys.update(row["missing_keys"])
            note = " ← " + ", ".join(row["missing_keys"]) + " 없음"
        if row["provision"] == "unverified":
            note = " ← 공공 오픈API 제공 여부 미확인"
            unverified.append(row)
        print(f"  {mark} {row['label']:22s} {row['mode_label']}{note}")

    if unverified:
        print("\n[오픈API 제공 여부가 확인되지 않은 소스]")
        print("  키를 찾아 헤매지 마세요. 아래는 CSV 적재나 징구로 대신할 수 있습니다.")
        for row in unverified:
            print(f"  · {row['label']}: {row['note']}")

    if missing_keys:
        print("\n[필요한 키]")
        for key in sorted(missing_keys):
            print(f"  {key:16s} {KEY_HINTS.get(key, '')}")
        print("  예) export DATA_GO_KR_KEY='발급받은키'")

    if not live:
        print("\n실제 호출까지 확인하려면 --live 를 붙이세요.")
        return 0

    from .seed import ensure_defaults

    conn = models.connect(db_path)
    ensure_defaults(conn)
    partners = models.list_partners(conn)
    if not partners:
        print("\n등록된 협력사가 없습니다. 먼저 명단을 등록하세요"
              " (python -m partners.importer 명단.xlsx --apply).")
        return 1

    if "--partner" in argv:
        wanted = argv[argv.index("--partner") + 1]
        partner = next(
            (p for p in partners if str(p["id"]) == wanted or p["name"] == wanted), partners[0]
        )
    else:
        partner = partners[0]

    print(f"\n[실제 호출] 대상: {partner['name']} ({partner['biz_no']})")
    failures = 0
    for row in probe(conn, partner, sources):
        mark = {"정상": "O", "값 없음": "-", "건너뜀": ".", "오류": "X"}.get(row["status"], "?")
        if row["status"] == "오류":
            failures += 1
        print(f"  {mark} {row['label']:22s} {row['status']:6s} {row['detail']}")
        if row["codes"]:
            print(f"      채운 지표: {', '.join(row['codes'])}")

    conn.close()
    if failures:
        print(f"\n오류 {failures}건. 위 메시지를 그대로 전달해 주시면 맞춰 드립니다.")
        print("키를 막 발급받았다면 기관 승인까지 수십 분 걸릴 수 있습니다.")
    else:
        print("\n모든 수집기가 응답했습니다. 리스트에서 '지금 수집'을 실행하세요.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
