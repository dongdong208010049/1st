"""수집기 공통 인터페이스.

수집기는 '정부/공공 자료 1종'을 담당하며, 지표 코드 몇 개를 채운다.
API 키가 있으면 실 API(live), 없으면 목업(mock)으로 동작한다.
"""

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date

HTTP_TIMEOUT_SECONDS = 15

# 목업(가짜 데이터) 허용 여부.
#   PARTNERS_MOCK=off  →  키가 없는 수집기는 값을 만들지 않고 건너뛴다.
# 실제 협력사 명단을 올린 뒤에는 반드시 off로 둔다. 실명 협력사에 지어낸
# 부채비율·폐업 표시가 붙으면 그 자체가 사고다.
MOCK_OFF_VALUES = {"off", "0", "false", "no", "disabled"}


def mock_enabled() -> bool:
    return os.environ.get("PARTNERS_MOCK", "on").strip().lower() not in MOCK_OFF_VALUES


class CollectorError(RuntimeError):
    """외부 자료를 가져오지 못했을 때 발생한다."""


class CollectorSkipped(RuntimeError):
    """목업이 꺼져 있고 실 연동도 없어 수집을 건너뛴다(오류가 아니다)."""


@dataclass
class Reading:
    """지표 1개의 특정 기간 측정값."""

    period: str
    code: str
    value: float | None
    text: str | None = None


@dataclass
class Event:
    """리스크 이벤트(경영환경 사건)."""

    kind: str
    title: str
    occurred_on: str
    severity: str = "info"
    url: str | None = None


@dataclass
class ProfileFact:
    """기업개요 항목 하나(주소·대표자·설립일 등). 값이 바뀌면 이력으로 쌓인다."""

    code: str
    value: str | None
    valid_from: str | None = None


@dataclass
class CollectResult:
    readings: list[Reading] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)
    profiles: list[ProfileFact] = field(default_factory=list)


# 자료를 어떻게 구하는지. 화면과 점검 도구에 그대로 표시한다.
#   open_api  : 공공 오픈API가 확인된 경로
#   unverified: 오픈API가 있는지 확인되지 않은 경로(포털에서 못 찾았다는 보고가 있음)
#   file      : CSV·엑셀 적재
#   internal  : 사내 자료(ERP·징구)
PROVISION_LABELS = {
    "open_api": "공공 오픈API",
    "unverified": "제공 여부 미확인",
    "file": "CSV 적재",
    "internal": "사내 자료",
}


class Collector:
    source = ""
    label = ""
    env_keys: tuple[str, ...] = ()
    metric_codes: tuple[str, ...] = ()
    provision = "open_api"
    note = ""

    def available(self) -> bool:
        """실 API 호출에 필요한 키가 모두 있는지."""
        return all(os.environ.get(key) for key in self.env_keys)

    def collect(self, partner, periods: list[str], conn=None) -> CollectResult:
        if self.available():
            return self.collect_live(partner, periods, conn)
        if not mock_enabled():
            raise CollectorSkipped(
                f"{self.label}: 연동 설정이 없어 건너뜁니다"
                f"{' (' + ', '.join(self.env_keys) + ' 필요)' if self.env_keys else ''}"
            )
        return self.collect_mock(partner, periods, conn)

    def mode(self) -> str:
        if self.available():
            return "live"
        return "mock" if mock_enabled() else "off"

    def collect_live(self, partner, periods: list[str], conn=None) -> CollectResult:
        raise NotImplementedError

    def collect_mock(self, partner, periods: list[str], conn=None) -> CollectResult:
        raise NotImplementedError


def get_json(url: str, params: dict | None = None) -> dict:
    if params:
        url = f"{url}?{urllib.parse.urlencode(params, doseq=True)}"
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise CollectorError(f"{url} 호출 실패: {exc}") from exc


def post_json(url: str, payload: dict, params: dict | None = None) -> dict:
    if params:
        url = f"{url}?{urllib.parse.urlencode(params, doseq=True)}"
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise CollectorError(f"{url} 호출 실패: {exc}") from exc


def clamp_date(value: str) -> str:
    """오늘 이후 날짜는 오늘로 맞춘다(미래에 일어난 사건은 없다)."""
    today = date.today().isoformat()
    return min(value, today) if value else today


def to_float(raw) -> float | None:
    """'1,234,000' 같은 공공데이터 문자열 숫자를 float으로."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    cleaned = str(raw).replace(",", "").replace(" ", "").strip()
    if cleaned in ("", "-", "--"):
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None
