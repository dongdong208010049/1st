"""실 API 경로(collect_live) 파싱 검증.

키가 없어 실제 호출은 못 하지만, 각 기관이 돌려주는 모양의 응답을 넣어
파싱이 맞는지 확인한다. 이 경로는 키를 넣는 순간 처음 실행되므로,
필드 이름 하나만 틀려도 그때 가서 깨진다.
"""

import pytest

from partners import models
from partners.collectors import credit, dart, factory, health, insurance, ipr, nts, procurement
from partners.seed import ensure_defaults


@pytest.fixture
def partner(tmp_path):
    conn = models.connect(tmp_path / "live.db")
    ensure_defaults(conn)
    partner_id = models.upsert_partner(
        conn, name="테스트정밀", biz_no="1248100998", dart_corp_code="00126380",
        profile="healthy",
    )
    row = models.get_partner(conn, partner_id)
    yield conn, row
    conn.close()


PERIODS = ["2026-07", "2026-08", "2026-09"]


def test_nts_parses_closed_business(partner, monkeypatch):
    conn, row = partner
    monkeypatch.setenv("DATA_GO_KR_KEY", "dummy")
    monkeypatch.setattr(
        nts, "post_json",
        lambda url, payload, params=None: {
            "status_code": "OK",
            "data": [{
                "b_no": "1248100998", "b_stt": "폐업자", "b_stt_cd": "03",
                "tax_type": "부가가치세 일반과세자", "end_dt": "20260815",
            }],
        },
    )
    result = nts.NtsCollector().collect(row, PERIODS, conn)
    reading = result.readings[0]
    assert reading.code == "biz_status"
    assert reading.value == 2.0
    assert reading.text == "폐업"
    assert result.events[0].severity == "critical"
    assert "2026-08-15" in result.events[0].occurred_on


def test_insurance_parses_workplace(partner, monkeypatch):
    conn, row = partner
    monkeypatch.setenv("DATA_GO_KR_KEY", "dummy")
    monkeypatch.setattr(
        insurance, "get_json",
        lambda url, params=None: {
            "response": {"body": {"items": {"item": [{
                "seq": "12345", "wkplNm": "테스트정밀",
                "wkplRoadNmDtlAddr": "경기도 안산시 단원구 번영2로 100",
                "jnngpCnt": "42", "crrmmNtcAmt": "15120000",
                "wkplJnngStcd": "1", "lssJnngpCnt": "3",
            }]}}},
        },
    )
    result = insurance.InsuranceCollector().collect(row, PERIODS, conn)
    by_code = {r.code: r for r in result.readings}
    assert by_code["headcount"].value == 42.0
    # 1인당 보수월액 = 고지금액 ÷ 인원 ÷ 9%
    assert by_code["avg_pay"].value == pytest.approx(400.0, abs=1.0)
    assert by_code["pension_status"].value == 0.0
    assert by_code["turnover_3m"].value == pytest.approx(7.1, abs=0.1)
    assert result.profiles[0].code == "address"
    assert "안산" in result.profiles[0].value


def test_dart_parses_financials_and_overview(partner, monkeypatch):
    conn, row = partner
    monkeypatch.setenv("DART_API_KEY", "dummy")
    accounts = [
        {"account_nm": "매출액", "thstrm_amount": "50,000,000,000"},
        {"account_nm": "영업이익", "thstrm_amount": "4,000,000,000"},
        {"account_nm": "부채총계", "thstrm_amount": "30,000,000,000"},
        {"account_nm": "자본총계", "thstrm_amount": "20,000,000,000"},
        {"account_nm": "자본금", "thstrm_amount": "10,000,000,000"},
        {"account_nm": "유동자산", "thstrm_amount": "18,000,000,000"},
        {"account_nm": "유동부채", "thstrm_amount": "12,000,000,000"},
    ]

    def fake_get_json(url, params=None):
        if "company" in url:
            return {
                "status": "000", "corp_name": "테스트정밀", "ceo_nm": "김대표",
                "adres": "경기도 화성시 향남읍 발안공단로 55", "est_dt": "19980312",
                "hm_url": "www.example.com", "phn_no": "031-000-0000",
            }
        # 조회 연도에 따라 매출을 달리해 증감률 계산을 확인한다.
        year = params["bsns_year"]
        scale = {"2024": 0.8, "2025": 0.9, "2026": 1.0}.get(year, 0.9)
        return {
            "status": "000",
            "list": [
                {**a, "thstrm_amount": str(int(int(a["thstrm_amount"].replace(",", "")) * scale))}
                for a in accounts
            ],
        }

    monkeypatch.setattr(dart, "get_json", fake_get_json)
    result = dart.DartCollector().collect(row, ["2025-12", "2026-12"], conn)
    by_code = {r.code: r for r in result.readings if r.period == "2026-12"}
    assert by_code["revenue"].value == pytest.approx(500.0)          # 500억
    assert by_code["debt_ratio"].value == pytest.approx(150.0)       # 300억/200억
    assert by_code["current_ratio"].value == pytest.approx(150.0)
    assert by_code["op_margin"].value == pytest.approx(8.0)
    assert by_code["equity_impairment"].value == 0.0                 # 자본 > 자본금
    assert by_code["revenue_yoy"].value == pytest.approx(11.1, abs=0.2)
    profiles = {p.code: p.value for p in result.profiles}
    assert profiles["ceo_name"] == "김대표"
    assert profiles["established_on"] == "1998-03-12"


def test_factory_parses_registration(partner, monkeypatch):
    conn, row = partner
    monkeypatch.setenv("DATA_GO_KR_KEY", "dummy")
    # 제공 여부가 확인되지 않은 경로라 엔드포인트를 직접 지정해야 켜진다.
    monkeypatch.setenv("FACTORY_API_URL", "https://example.test/factory")
    monkeypatch.setattr(
        factory, "get_json",
        lambda url, params=None: {
            "response": {"body": {"items": {"item": [{
                "cmpnyNm": "테스트정밀", "rprsntvNm": "김대표",
                "fctryAddr": "경기도 화성시 향남읍 발안공단로 55",
                "lndArea": "3,200", "wrkrCnt": "45",
                "prdctnItm": "프레스 금형", "regstrType": "등록",
            }]}}},
        },
    )
    result = factory.FactoryCollector().collect(row, PERIODS, conn)
    by_code = {r.code: r for r in result.readings}
    assert by_code["plant_area"].value == 3200.0
    assert by_code["plant_workers"].value == 45.0
    assert by_code["factory_status"].value == 0.0
    profiles = {p.code: p.value for p in result.profiles}
    assert profiles["main_product"] == "프레스 금형"
    assert profiles["ceo_name"] == "김대표"


def test_factory_cancellation_raises_event(partner, monkeypatch):
    conn, row = partner
    monkeypatch.setenv("DATA_GO_KR_KEY", "dummy")
    # 제공 여부가 확인되지 않은 경로라 엔드포인트를 직접 지정해야 켜진다.
    monkeypatch.setenv("FACTORY_API_URL", "https://example.test/factory")
    monkeypatch.setattr(
        factory, "get_json",
        lambda url, params=None: {
            "response": {"body": {"items": {"item": {
                "cmpnyNm": "테스트정밀", "regstrType": "취소", "lndArea": "3200",
            }}}},   # 단일 항목이 dict로 오는 경우
        },
    )
    result = factory.FactoryCollector().collect(row, PERIODS, conn)
    assert {r.code: r.value for r in result.readings}["factory_status"] == 2.0
    assert result.events[0].severity == "critical"


def test_health_parses_and_cross_checks(partner, monkeypatch):
    conn, row = partner
    monkeypatch.setenv("DATA_GO_KR_KEY", "dummy")
    # 제공 여부가 확인되지 않은 경로라 엔드포인트를 직접 지정해야 켜진다.
    monkeypatch.setenv("HEALTH_API_URL", "https://example.test/health")
    monkeypatch.setattr(
        health, "get_json",
        lambda url, params=None: {
            "response": {"body": {"items": {"item": [{"jnngpCnt": "30", "arrearsYn": 0}]}}},
        },
    )
    result = health.HealthInsuranceCollector().collect(row, PERIODS, conn)
    by_code = {r.code: r for r in result.readings}
    assert by_code["health_insured"].value == 30.0
    assert by_code["health_arrears"].value == 0.0

    # 연금 인원이 있으면 괴리를 계산한다.
    models.put_metric_value(conn, row["id"], "headcount", PERIODS[-1], 40.0, "40명", "insurance")
    models.put_metric_value(conn, row["id"], "health_insured", PERIODS[-1], 30.0, "30명", "health")
    conn.commit()
    gaps = health.fill_insured_gap(conn, models, row["id"], PERIODS)
    assert gaps[-1].value == pytest.approx(-25.0)


def test_procurement_rolls_up_awards(partner, monkeypatch):
    conn, row = partner
    monkeypatch.setenv("DATA_GO_KR_KEY", "dummy")
    # 제공 여부가 확인되지 않은 경로라 엔드포인트를 직접 지정해야 켜진다.
    monkeypatch.setenv("PROCUREMENT_API_URL", "https://example.test/procurement")
    monkeypatch.setattr(
        procurement, "get_json",
        lambda url, params=None: {
            "response": {"body": {"items": [
                {"rlOpengDt": "2026-07-15 10:00:00", "sucsfbidAmt": "120000000"},
                {"rlOpengDt": "2026-08-02 10:00:00", "sucsfbidAmt": "80000000"},
                {"opengDt": "2026-09-11", "bidwinnrAmt": "50000000"},
            ]}},
        },
    )
    result = procurement.ProcurementCollector().collect(row, PERIODS, conn)
    by_period = {r.period: r for r in result.readings if r.code == "public_award"}
    assert by_period["2026-09"].value == pytest.approx(250.0)   # 백만원 단위 누계


def test_ipr_parses_total_count(partner, monkeypatch):
    conn, row = partner
    monkeypatch.setenv("KIPRIS_KEY", "dummy")
    monkeypatch.setattr(
        ipr, "get_json",
        lambda url, params=None: {"response": {"count": {"totalCount": "17"}}},
    )
    result = ipr.IprCollector().collect(row, PERIODS, conn)
    assert result.readings[0].value == 17.0


def test_credit_api_maps_configured_fields(partner, monkeypatch):
    conn, row = partner
    monkeypatch.setenv("CREDIT_API_URL", "https://example.test/credit")
    monkeypatch.setenv("CREDIT_API_KEY", "dummy")
    monkeypatch.setenv("CREDIT_FIELD_GRADE", "grdCd")
    monkeypatch.setenv("CREDIT_FIELD_DATE", "evalYmd")
    monkeypatch.setattr(
        credit, "get_json",
        lambda url, params=None: {"data": {"grdCd": "BBB", "evalYmd": "2026-08-01"}},
    )
    result = credit.CreditCollector().collect(row, PERIODS, conn)
    assert result.readings[0].text == "신용 BBB"
    assert result.readings[0].value == 78.0


def test_missing_data_raises_collector_error(partner, monkeypatch):
    """자료가 없을 때는 조용히 넘어가지 않고 이유를 남긴다."""
    conn, row = partner
    monkeypatch.setenv("DATA_GO_KR_KEY", "dummy")
    monkeypatch.setattr(
        insurance, "get_json",
        lambda url, params=None: {"response": {"body": {"items": ""}}},
    )
    with pytest.raises(insurance.CollectorError) as exc:
        insurance.InsuranceCollector().collect(row, PERIODS, conn)
    assert "테스트정밀" in str(exc.value)
