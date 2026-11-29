"""三只场外基金的净值、冻结预测与同条到期实际，均使用固定本地证据。"""

import pytest
from etf_ai.fund_research import FundResearchRequest, ask_fund_research
from pydantic import ValidationError

GOLD = "008701"
FIRST = "7292c2c3-e10f-4713-9c41-f5a004800fce"
SECOND = "39d687d1-c500-43f2-89ae-abb08d6d41a0"


def ask(kind, *, assets=(GOLD,), horizon=20, **evidence):
    """从内部业务入口运行到实际图节点。"""
    return ask_fund_research(
        FundResearchRequest(
            kind=kind, assets=list(assets), horizon=horizon, evidence=evidence
        )
    )


def record(*, scheme="FUND_LIGHTGBM", id=FIRST, **fields):
    """构造带稳定交易品种、模型和来源的原记录。"""
    return {
        "asset": GOLD,
        "source": "fund",
        "id": id,
        "anchor_date": "2026-10-20",
        "scheme": scheme,
        **fields,
    }


def test_three_fund_nav_preserves_declared_date_decimal_and_missing():
    rows = [
        {
            "asset": "460300",
            "nav_date": "2026-11-27",
            "unit_nav": "1.5870",
            "nav_status": "VALID",
        },
        {
            "asset": GOLD,
            "nav_date": "2026-11-10",
            "unit_nav": "2.3591",
            "nav_status": "STALE",
        },
    ]
    result = ask("nav", assets=("460300", "007169", GOLD), rows=rows)
    assert result["context"] == {}
    assert result["status"] == "LIMITED"
    assert [r["nav_status"] for r in result["evidence"]["rows"]] == [
        "VALID",
        "MISSING",
        "STALE",
    ]
    assert all(
        s in result["answer"]
        for s in ("1.5870 元/份", "已过期", "尚无可核对", "2026-11-27")
    )


def test_nav_one_asset_exposes_details_and_uses_only_known_fund_name():
    result = ask(
        "nav",
        rows=[
            {
                "asset": GOLD,
                "name": "黄金基准",
                "nav_date": "2026-10-22",
                "unit_nav": "2.4510",
                "nav_status": "ERROR",
                "source_url": "https://example.com/",
            }
        ],
    )
    assert result["context"] == {"asset": GOLD}
    assert "采集失败" in result["answer"]
    assert "黄金基准" not in result["answer"]
    assert result["evidence"]["rows"][0]["source_url"] == "https://example.com/"


def test_nav_valid_no_limit():
    result = ask(
        "nav",
        rows=[
            {
                "asset": GOLD,
                "nav_date": "2026-10-22",
                "unit_nav": "2.4510",
                "nav_status": "VALID",
            }
        ],
    )
    assert result["status"] == "OK"


def test_two_quant_models_and_review_of_exact_refs():
    records = [
        record(
            point_return="0.023",
            actual_return="0",
            actual_target_date="2026-11-17",
            evaluation_eligible=True,
        ),
        record(
            scheme="FUND_XGBOOST",
            id=SECOND,
            point_return="-0.005",
            actual_return="0.015",
            actual_target_date="2026-11-18",
            evaluation_eligible=True,
        ),
    ]
    frozen = ask("forecast", records=records)
    assert frozen["status"] == "OK"
    assert all(x["horizon"] == 20 for x in frozen["evidence"]["records"])
    assert all(x in frozen["answer"] for x in ("20 个有效净值观察", "+2.30%", "-0.50%"))
    assert "实际净值收益" not in frozen["answer"]
    result = ask("review", records=records)
    assert result["status"] == "OK"
    assert result["context"]["refs"] == [
        {"source": "fund", "id": FIRST},
        {"source": "fund", "id": SECOND},
    ]
    assert all(
        x in result["answer"]
        for x in ("2026-11-17", "2026-11-18", "低 2.30 个百分点", "高 2.00 个百分点")
    )


def test_invalid_evaluation_does_not_publish_mismatched_return_as_verified():
    result = ask(
        "review",
        records=[
            record(
                point_return="0.03",
                actual_return="0.09",
                actual_target_date="2026-11-17",
                evaluation_eligible=False,
            )
        ],
    )
    assert result["status"] == "LIMITED"
    assert "可核实的到期收益" in result["answer"] and "9.00%" not in result["answer"]
    assert result["evidence"]["records"][0]["actual_return"] is None
    assert result["evidence"]["records"][0]["actual_target_date"] is None


def test_waiting_five_observation_probability_is_not_a_return():
    result = ask(
        "review",
        horizon=5,
        records=[
            record(
                probability_up="0",
                point_return="0.99",
                evaluation_status="WAITING_MATURITY",
            )
        ],
    )
    assert result["status"] == "LIMITED"
    assert all(
        x in result["answer"]
        for x in ("上涨概率为 0.00%", "等待到期评价", "XGBoost 未取得")
    )
    assert "99.00%" not in result["answer"]
    assert result["context"]["horizon"] == 5


def test_when_no_freeze_gives_no_fabricated_values():
    result = ask("forecast", horizon=60)
    assert result["context"] == {"asset": GOLD, "horizon": 60, "refs": []}
    assert result["status"] == "LIMITED"
    assert "LightGBM、XGBoost 未取得" in result["answer"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"kind": "forecast", "assets": ("460300",), "records": [record()]},
        {"kind": "forecast", "assets": ("460300", GOLD), "records": []},
        {"kind": "forecast", "horizon": 63, "records": []},
        {"kind": "review", "records": [record(), record(id=SECOND)]},
        {"kind": "nav", "assets": ("510300",)},
    ],
)
def test_rejects_foreign_fund_or_unusable_protocol(kwargs):
    with pytest.raises(ValidationError):
        ask(**kwargs)


def test_internal_http_endpoint_requires_identity_then_runs_real_graph(monkeypatch):
    """确保基金问答经过量化服务原有内部鉴权并保留基金净值的精度。"""
    from etf_quant.api import app
    from fastapi.testclient import TestClient

    path = "/research/funds/answer"
    body = {
        "assets": [GOLD],
        "kind": "nav",
        "evidence": {
            "rows": [
                {
                    "asset": GOLD,
                    "nav_date": "2026-11-27",
                    "unit_nav": "1.2340",
                    "nav_status": "VALID",
                }
            ]
        },
    }
    token = "test-internal-auth" * 2
    monkeypatch.setenv("ETF_INTERNAL_TOKEN", token)
    with TestClient(app) as client:
        assert client.post(path, json=body).status_code == 401
        answer = client.post(path, json=body, headers={"X-Internal-Token": token})
    assert answer.status_code == 200
    assert answer.json()["evidence"]["rows"][0]["unit_nav"] == "1.2340"
