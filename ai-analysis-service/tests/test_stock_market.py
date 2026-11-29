"""验证五股真实日线适配合同、前后收盘匹配和交易所时钟；回归测试完全离线。"""

from datetime import UTC, date, datetime
from decimal import Decimal
from threading import Event

import httpx
import pytest
from etf_ai import stock_market as market

NOW = datetime(2026, 11, 29, 6, tzinfo=UTC)
DATES = [
    "2026-11-18",
    "2026-11-19",
    "2026-11-20",
    "2026-11-23",
    "2026-11-24",
    "2026-11-25",
    "2026-11-26",
    "2026-11-27",
]


def series(key, *, dates=DATES, shift=0, stamp=None):
    """与腾讯公开未复权日K和分市场行情身份格式一致的合成样本。"""
    bars = [
        [day, "10", str(100 + shift + i), "200", "1", "5000"]
        for i, day in enumerate(dates)
    ]
    stamp = stamp or f"{dates[-1]} {'13:05:00' if key.startswith('us') else '16:10:00'}"
    qt = [""] * 31
    qt[2], qt[3], qt[30] = key[2:], bars[-1][2], stamp
    return {"day": bars, "qt": {key: qt}}


@pytest.fixture
def public_api(monkeypatch):
    """真实调用入口注入模拟 HTTP 传输，记录实际请求以验明股票及基准复用。"""
    calls = []
    variants = {}

    def reply(request):
        key = request.url.params["param"].split(",")[0]
        calls.append(key)
        value = variants.get(
            key, series(key, shift=40 if key in {"hkHSI", "sh000300", "us.INX"} else 0)
        )
        if callable(value):
            value = value()
        if value is None:
            return httpx.Response(503)
        return httpx.Response(200, json={"code": 0, "data": {key: value}})

    original = httpx.Client
    monkeypatch.setattr(
        market.httpx,
        "Client",
        lambda **kw: original(transport=httpx.MockTransport(reply), **kw),
    )
    return calls, variants


def test_batch_aligns_six_common_prices_reuses_three_indexes_and_keeps_source(
    public_api,
):
    calls, _ = public_api
    stocks = [s for s, inst in market.INSTRUMENTS.items() if inst.benchmark]
    result = market.read_stock_markets(stocks, as_of=NOW)
    assert len(calls) == len(set(calls)) == 8
    assert "usADBE.OQ" in calls and "usADBE" not in calls
    for s, row in result.items():
        q, r = row["stock"], row["relative_5d"]
        assert (
            q["close_date"] == q["expected_close_date"] == r["end_date"] == "2026-11-27"
        )
        assert q["freshness"] == "CURRENT" and row["status"] == r["status"] == "OK"
        assert q["source_url"].startswith("https://web.ifzq.gtimg.cn/")
        assert q["currency"] == {"SH": "CNY", "HK": "HKD", "US": "USD"}[q["market"]]
        assert row["benchmark"]["unit"] == "指数点"
        assert r["start_date"] == ("2026-11-19" if s == "ADBE" else "2026-11-20")
        start = 101 if s == "ADBE" else 102
        assert r["common_sessions"] == 5
        assert r["excess_return"] == pytest.approx(107 / start - 147 / (start + 40))


def test_rank_fetches_only_stock_prices(public_api):
    calls, _ = public_api
    row = market.read_stock_markets(
        ["ADBE", "ADBE"], as_of=NOW, include_benchmarks=False
    )["ADBE"]
    assert calls == ["usADBE.OQ"]
    assert Decimal(row["stock"]["latest_close"]) == Decimal(107)
    assert row["relative_5d"] is None and row["benchmark"] is None


@pytest.mark.parametrize(
    ("instant", "expected"),
    [
        ("2026-11-26T17:00:00+00:00", "2026-11-25"),  # 美国感恩节。
        ("2026-11-27T17:59:00+00:00", "2026-11-25"),  # 周五半日市尚未收盘。
        ("2026-11-27T18:06:00+00:00", "2026-11-27"),  # 当地13时收盘。
    ],
)
def test_us_calendar_and_intraday_filter(instant, expected, public_api):
    q = market.read_stock_market("ADBE", as_of=datetime.fromisoformat(instant))["stock"]
    assert q["expected_close_date"] == q["close_date"] == expected


def test_missing_recent_bar_cannot_be_called_current_and_old_common_window_remains_dated(
    public_api,
):
    _, values = public_api
    values["hk00700"] = series("hk00700", dates=DATES[:-1])
    row = market.read_stock_market("00700.HK", as_of=NOW)
    assert row["stock"]["freshness"] == "STALE" and row["status"] == "LIMITED"
    assert row["stock"]["close_date"] == row["relative_5d"]["end_date"] == "2026-11-26"
    assert row["relative_5d"]["status"] == "LIMITED"


def test_stale_intraday_snapshot_and_suspended_stock_not_counted(public_api):
    _, values = public_api
    values["hk00700"] = series("hk00700", stamp="2026/11/27 11:45:08")
    q = market.read_stock_market("00700.HK", as_of=NOW)["stock"]
    assert (q["freshness"], q["close_date"]) == ("STALE", "2026-11-26")
    values["hk00700"] = series("hk00700")
    values["hk00700"]["day"][-1][5] = "0"
    assert (
        market.read_stock_market("00700.HK", as_of=NOW)["stock"]["close_date"]
        == "2026-11-26"
    )


@pytest.mark.parametrize(
    "failure", ["wrong_code", "adjusted_only", "http", "duplicate", "bad_price"]
)
def test_invalid_provider_data_is_not_a_quote(public_api, failure):
    _, values = public_api
    key = "sh600036"
    current = series(key)
    if failure == "wrong_code":
        current["qt"][key][2] = "600000"
    elif failure == "adjusted_only":
        current["qfqday"] = current.pop("day")
    elif failure == "http":
        current = None
    elif failure == "duplicate":
        current["day"].append([DATES[0], "1", "42", "43", "1", "500"])
    else:
        for bar in current["day"]:
            bar[2] = "NaN"
    values[key] = current
    result = market.read_stock_market("600036.SH", as_of=NOW)
    assert result["stock"]["freshness"] == "UNAVAILABLE"
    assert (
        result["stock"]["latest_close"] is None
        and result["relative_5d"]["stock_return"] is None
    )


def test_missing_benchmark_only_affects_relative_analysis(public_api):
    _, values = public_api
    values["us.INX"] = None
    row = market.read_stock_market("ADBE", as_of=NOW)
    assert row["status"] == "LIMITED" and row["stock"]["freshness"] == "CURRENT"
    assert (
        row["benchmark"]["status"] == "UNAVAILABLE"
        and row["relative_5d"]["excess_return"] is None
    )


def test_missing_trading_dates_use_intersection_not_equal_row_offsets(public_api):
    _, values = public_api
    values["hk00700"] = series("hk00700", dates=[d for d in DATES if d != "2026-11-23"])
    values["hkHSI"] = series("hkHSI", dates=[d for d in DATES if d != "2026-11-24"])
    r = market.read_stock_market("00700.HK", as_of=NOW)["relative_5d"]
    assert r["start_date"] == "2026-11-18" and r["end_date"] == "2026-11-27"
    assert r["status"] == "LIMITED" and "区间内" in r["reason"]
    values["hk00700"] = series("hk00700", dates=DATES[-5:])
    assert (
        market.read_stock_market("00700.HK", as_of=NOW)["relative_5d"]["status"]
        == "UNAVAILABLE"
    )


def test_unknown_calendar_keeps_dated_close_out_of_current_ranking(public_api):
    moment = datetime(2027, 1, 2, 4, tzinfo=UTC)
    q = market.read_stock_market("ADBE", as_of=moment)["stock"]
    assert (
        q["latest_close"]
        and not q["expected_close_date"]
        and q["freshness"] == "UNVERIFIED"
    )


def test_calendar_hk_half_day_and_china_national_holiday():
    assert market._expected_close(
        "SH", datetime.fromisoformat("2026-10-07T20:00:00")
    ) == date(2026, 9, 30)
    assert market._expected_close(
        "HK", datetime.fromisoformat("2026-12-24T12:09:59")
    ) == date(2026, 12, 23)
    assert market._expected_close(
        "HK", datetime.fromisoformat("2026-12-24T12:10:00")
    ) == date(2026, 12, 24)


def test_rejects_arbitrary_symbol_and_naive_time(public_api):
    with pytest.raises(ValueError):
        market.read_stock_market("PRIVATE_TARGET")
    with pytest.raises(ValueError):
        market.read_stock_market("ADBE", as_of=datetime(2026, 11, 29))
    assert not public_api[0]


@pytest.mark.parametrize("n", [4, 5])
def test_short_history_does_not_affect_other_stocks_or_shared_index(public_api, n):
    """一只股票共同日缺失时，另一只共用基准的股票独立生成完整结果。"""
    _, values = public_api
    values["hk00700"] = series("hk00700", dates=DATES[-n:])
    rows = market.read_stock_markets(["00700.HK", "00941.HK"], as_of=NOW)
    assert rows["00700.HK"]["stock"]["freshness"] == "CURRENT"
    assert rows["00700.HK"]["relative_5d"]["status"] == "UNAVAILABLE"
    assert rows["00941.HK"]["relative_5d"]["status"] == "OK"


JANUARY_PRICES = [
    "2027-01-08",
    "2027-01-11",
    "2027-01-12",
    "2027-01-13",
    "2027-01-14",
    "2027-01-15",
]


@pytest.mark.parametrize(
    "as_of",
    [
        "2027-01-15T21:05:00+00:00",  # 周五正常收盘后。
        "2027-01-17T16:00:00+00:00",  # 周日，周五收盘是时间上的上界。
        "2027-01-18T13:15:00+00:00",  # 周一开盘前，仍可用已核实的周五收盘。
    ],
)
def test_new_year_verified_last_possible_close_and_unbroken_week(public_api, as_of):
    _, values = public_api
    for key in ("usADBE.OQ", "us.INX"):
        values[key] = series(key, dates=JANUARY_PRICES, stamp="2027-01-15 16:00:01")
    result = market.read_stock_market("ADBE", as_of=datetime.fromisoformat(as_of))
    assert (
        result["stock"]["freshness"] == "CURRENT"
        and result["stock"]["calendar_url"] is None
    )
    assert result["stock"]["expected_close_date"] == "2027-01-15"
    assert result["relative_5d"]["status"] == "OK"


@pytest.mark.parametrize(
    "as_of,stamp,close_date",
    [
        (
            "2027-01-18T22:00:00+00:00",
            "2027-01-15 16:00:01",
            "2027-01-15",
        ),  # 周一是否休市未知。
        (
            "2027-01-18T19:00:00+00:00",
            "2027-01-15 16:00:01",
            "2027-01-15",
        ),  # 未到常规收盘，可能半日市。
        (
            "2027-01-17T19:00:00+00:00",
            "2027-01-15 13:00:01",
            "2027-01-14",
        ),  # 疑似半日行情缺少确认。
        (
            "2027-01-15T21:05:00+00:00",
            "2027-01-15 17:00:01",
            "2027-01-14",
        ),  # 行情来源时间晚于查询。
    ],
)
def test_unknown_holiday_or_shortened_session_keeps_explicit_cutoff(
    public_api, as_of, stamp, close_date
):
    _, values = public_api
    values["usADBE.OQ"] = series("usADBE.OQ", dates=JANUARY_PRICES, stamp=stamp)
    result = market.read_stock_market(
        "ADBE", as_of=datetime.fromisoformat(as_of), include_benchmarks=False
    )
    assert result["stock"]["freshness"] == "UNVERIFIED"
    assert (
        result["stock"]["close_date"] == close_date
        and result["stock"]["expected_close_date"] is None
    )


def test_new_year_last_price_confirmed_but_week_with_holiday_is_not_assumed_complete(
    public_api,
):
    _, values = public_api
    dates = JANUARY_PRICES + ["2027-01-19"]  # 未登记的周一（18日）可能是假期或漏报。
    for key in ("usADBE.OQ", "us.INX"):
        values[key] = series(key, dates=dates, stamp="2027-01-19 16:00:01")
    result = market.read_stock_market(
        "ADBE", as_of=datetime.fromisoformat("2027-01-19T22:30:00+00:00")
    )
    assert result["stock"]["freshness"] == result["benchmark"]["freshness"] == "CURRENT"
    assert result["relative_5d"]["status"] == "LIMITED"
    assert result["relative_5d"]["end_date"] == "2027-01-19"


def test_single_dns_stall_is_bounded_without_closing_its_inflight_client(
    public_api, monkeypatch
):
    """模拟 DNS 尚未返回；批次先交付其余已核实收盘，迟到的结果不能修改返回值。"""
    calls, versions = public_api
    started, release, completed = Event(), Event(), Event()

    def stalled_read():
        started.set()
        release.wait(3)
        completed.set()
        return series("hk00700")

    versions["hk00700"] = stalled_read
    monkeypatch.setattr(market, "_SOURCE_TIMEOUT", 0.15)
    try:
        rows = market.read_stock_markets(
            ["00700.HK", "00941.HK", "00700.HK"], as_of=NOW
        )
        assert started.is_set() and not completed.is_set()
        assert (
            calls.count("hkHSI")
            == calls.count("hk00700")
            == calls.count("hk00941")
            == 1
        )
        assert rows["00700.HK"]["stock"]["freshness"] == "UNAVAILABLE"
        assert rows["00700.HK"]["stock"]["latest_close"] is None
        assert rows["00941.HK"]["stock"]["freshness"] == "CURRENT"
        assert rows["00941.HK"]["relative_5d"]["status"] == "OK"
    finally:
        release.set()
    assert completed.wait(timeout=1)
    assert rows["00700.HK"]["stock"]["latest_close"] is None
