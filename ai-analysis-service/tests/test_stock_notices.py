"""五股公告源的成功、已核实零条、无法查询及跨北京时间窗口合同。"""

import json
from datetime import date, datetime

import httpx
import pytest
from etf_ai.stock_notices import SHANGHAI, get_notices

START = date(2026, 11, 23)
END = date(2026, 11, 29)


def fetch(symbol, payload, status=200):
    transport = httpx.MockTransport(lambda _req: httpx.Response(status, json=payload))
    return get_notices(symbol, START, END, transport=transport)


def sh_payload():
    return {
        "totalAnnouncement": 1,
        "hasMore": False,
        "announcements": [
            {
                "secCode": "600036",
                "orgId": "gssh0600036",
                "announcementTitle": "<em>招商银行</em>董事会决议公告",
                "announcementTime": int(
                    datetime(2026, 11, 28, tzinfo=SHANGHAI).timestamp() * 1000
                ),
                "adjunctUrl": "finalpage/2026-11-28/1225692176.PDF",
            }
        ],
    }


def test_cninfo_preserves_real_notice_and_rejects_different_issuer_or_file():
    payload = sh_payload()
    result = fetch("600036.SH", payload)
    assert result["status"] == "OK"
    assert result["items"][0]["date"] == "2026-11-28"
    assert (
        result["items"][0]["url"]
        == "https://static.cninfo.com.cn/finalpage/2026-11-28/1225692176.PDF"
    )
    assert "董事会决议公告" in result["items"][0]["title"]
    assert fetch("600741.SH", payload)["status"] == "UNAVAILABLE"
    payload["announcements"][0]["adjunctUrl"] = "https://example.org/report.pdf"
    assert fetch("600036.SH", payload)["status"] == "UNAVAILABLE"


def test_verified_zero_differs_from_broken_or_partial_response():
    empty = {"totalAnnouncement": 0, "hasMore": False, "announcements": None}
    assert fetch("600036.SH", empty)["status"] == "OK"
    assert fetch("600036.SH", empty, 403)["status"] == "UNAVAILABLE"
    assert fetch("600036.SH", {"error": "rate limit"})["status"] == "UNAVAILABLE"
    assert (
        fetch("600036.SH", {**empty, "totalAnnouncement": 2})["status"] == "UNAVAILABLE"
    )


def test_hkex_checks_dual_counter_issuer_and_missing_pages():
    row = {
        "STOCK_CODE": "00941<br/>80941",
        "DATE_TIME": "25/11/2026 17:34",
        "TITLE": "公告",
        "FILE_LINK": "/listedco/listconews/sehk/2026/1125/sample_c.pdf",
    }
    payload = {"recordCnt": 1, "hasNextRow": False, "result": json.dumps([row])}
    assert fetch("00941.HK", payload)["items"][0]["date"] == "2026-11-25"
    assert fetch("00700.HK", payload)["status"] == "UNAVAILABLE"
    assert (
        fetch("00941.HK", {**payload, "recordCnt": 2, "hasNextRow": True})["status"]
        == "UNAVAILABLE"
    )
    assert (
        fetch("00941.HK", {"recordCnt": 0, "hasNextRow": False, "result": "[]"})[
            "status"
        ]
        == "OK"
    )


def test_sec_excludes_insiders_and_facts_accepted_after_new_york_cutoff():
    forms = ["8-K", "8-K", "4", "10-Q"]
    recent = {
        "filingDate": ["2026-11-29", "2026-11-27", "2026-11-24", "2026-11-01"],
        "acceptanceDateTime": [
            "2026-11-30T05:00:00Z",
            "2026-11-27T16:00:00Z",
            "2026-11-24T17:00:00Z",
            "2026-11-01T19:00:00Z",
        ],
        "form": forms,
        "accessionNumber": [f"0000796343-26-00000{x}" for x in range(4)],
        "primaryDocDescription": forms,
    }
    payload = {"cik": "0000796343", "tickers": ["ADBE"], "filings": {"recent": recent}}
    answer = fetch("ADBE", payload)
    assert answer["status"] == "OK"
    assert [x["date"] for x in answer["items"]] == ["2026-11-27"]
    assert answer["items"][0]["url"].endswith("/0000796343-26-000001-index.htm")
    assert fetch("ADBE", {**payload, "tickers": ["OTHER"]})["status"] == "UNAVAILABLE"
    recent["acceptanceDateTime"].pop()
    assert fetch("ADBE", payload)["status"] == "UNAVAILABLE"


def test_sec_includes_after_hours_public_filing_on_new_york_research_date():
    # 11月24日纽约18:00时，上海已到11月25日07:00；同一受理时刻的两份文件按各自正式申报日判断。
    recent = {
        "filingDate": ["2026-11-25", "2026-11-24", "2026-11-01"],
        "acceptanceDateTime": [
            "2026-11-24T23:00:00Z",
            "2026-11-24T23:00:00Z",
            "2026-11-01T15:00:00Z",
        ],
        "form": ["8-K", "S-3MEF", "10-Q"],
        "accessionNumber": [
            "0000796343-26-000003",
            "0000796343-26-000002",
            "0000796343-26-000001",
        ],
        "primaryDocDescription": ["8-K", "S-3MEF", "10-Q"],
    }
    payload = {"cik": "0000796343", "tickers": ["ADBE"], "filings": {"recent": recent}}
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, json=payload))
    result = get_notices(
        "ADBE", date(2026, 11, 18), date(2026, 11, 24), transport=transport
    )
    assert result["status"] == "OK"
    assert [(row["date"], row["title"]) for row in result["items"]] == [
        ("2026-11-24", "S-3MEF")
    ]


def test_unsupported_security_rejected_before_network():
    with pytest.raises(ValueError, match="五只"):
        fetch("600941.SH", {})


def test_board_highlight_downloads_one_pdf_only_and_preserves_original_quote(
    monkeypatch,
):
    from types import SimpleNamespace

    from etf_ai import stock_notices

    payload = sh_payload()
    older = dict(payload["announcements"][0])
    older["announcementTime"] -= 86400000
    older["adjunctUrl"] = "finalpage/2026-11-27/11223344.PDF"
    payload["announcements"].insert(0, older)
    payload["totalAnnouncement"] = 2
    downloaded = []

    def handle(request):
        if request.method == "POST":
            return httpx.Response(200, json=payload)
        downloaded.append(str(request.url))
        return httpx.Response(200, content=b"%PDF-1.7 synthetic fixture")

    first = SimpleNamespace(
        get_contents=lambda: None,
        extract_text=lambda: (
            "600036 招商银行股份有限公司\n一、审议通过了《测试议案（2026-\n2029年）》。"
        ),
    )
    monkeypatch.setattr(
        stock_notices,
        "PdfReader",
        lambda _: SimpleNamespace(is_encrypted=False, pages=[first]),
    )
    result = get_notices("600036.SH", START, END, transport=httpx.MockTransport(handle))
    assert result["status"] == "OK"
    assert result["items"][0]["highlight"] == "《测试议案（2026-2029年）》"
    assert result["items"][0]["page"] == 1
    assert downloaded == [result["items"][0]["url"]]
    assert "highlight" not in result["items"][1]


def test_pdf_enrichment_failure_keeps_disclosure_status_and_link():
    payload = sh_payload()

    def handle(request):
        return (
            httpx.Response(200, json=payload)
            if request.method == "POST"
            else httpx.Response(403)
        )

    result = get_notices("600036.SH", START, END, transport=httpx.MockTransport(handle))
    assert result["status"] == "OK"
    assert result["items"][0]["url"].endswith("/1225692176.PDF")
    assert "highlight" not in result["items"][0]


@pytest.mark.parametrize("blocked_method", ["POST", "GET"])
def test_blocked_resolution_respects_each_deadline(monkeypatch, blocked_method):
    from threading import Event
    from time import monotonic

    from etf_ai import stock_notices

    # 模拟系统解析器阻塞，不抛 HTTPX 超时，直到调用者收到结果后才放行。
    release, started, finished = Event(), Event(), Event()
    monkeypatch.setattr(
        stock_notices, "LIST_SECONDS", 0.1 if blocked_method == "POST" else 2
    )
    monkeypatch.setattr(stock_notices, "PDF_SECONDS", 0.1)
    payload = sh_payload()

    def handle(request):
        if request.method == blocked_method:
            started.set()
            release.wait(2)
            finished.set()
        if request.method == "POST":
            return httpx.Response(200, json=payload)
        return httpx.Response(403)

    try:
        begin = monotonic()
        result = get_notices(
            "600036.SH", START, END, transport=httpx.MockTransport(handle)
        )
        assert monotonic() - begin < 1
        assert started.is_set()
        assert not finished.is_set()
        if blocked_method == "POST":
            assert result["status"] == "UNAVAILABLE"
            assert not result["items"]
        else:
            assert result["status"] == "OK"
            assert result["items"][0]["url"].endswith("/1225692176.PDF")
            assert "highlight" not in result["items"][0]
    finally:
        release.set()
    assert finished.wait(1)
