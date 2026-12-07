"""两类公开利率消息从采集、去重到独立预测选材的边界回归。"""

from datetime import UTC, date, datetime, timedelta

import httpx
import pytest

from etf_ai import forecast, fund, gold, sources
from etf_ai.providers import Settings
from etf_ai.schemas import NewsItem

AT = datetime(2026, 11, 19, 13, tzinfo=UTC)
FED = "https://www.federalreserve.gov"
PRESS = "/newsevents/pressreleases/monetary20261118a.htm"
MINUTES = "/monetarypolicy/fomcminutes20261028.htm"
MINUTES_TITLE = "Minutes of the Federal Open Market Committee, October 27-28, 2026"
RATE = "Members agreed to maintain the target range for the federal funds rate."


def collect(monkeypatch, source, pages):
    """只允许夹具声明的来源和请求，输出与正式入口相同的分类和证据记录。"""
    monkeypatch.setattr(
        sources, "SOURCES", tuple(s for s in sources.SOURCES if s["source"] == source)
    )

    def handle(request):
        """只返回当前用例列出的页面，意外请求会使测试失败。"""
        status, body, headers = pages[request.url.path]
        return httpx.Response(status, text=body, headers=headers)

    return sources.collect_official_news(httpx.MockTransport(handle), now=AT)


def feed(title, path=PRESS, published="Wed, 18 Nov 2026 19:00:00 GMT"):
    """构造美联储官网形状的 RSS，不使用生产历史作为测试数据。"""
    return f"<rss><channel><item><title>{title}</title><link>{FED}{path}</link><pubDate>{published}</pubDate></item></channel></rss>"


def quote(asset, item):
    """通过免费的真实报价函数检验目标是否收到指定证据，禁止发送推理请求。"""
    req = forecast.ForecastAnalysisRequest(
        asset=asset,
        target="FUND_NAV_CHANGE",
        horizon=20,
        cutoff=AT,
        anchor_date=date(2026, 11, 18),
        target_date=None,
        target_version="ISOLATED_TEST",
        prices=[
            {
                "date": "2026-11-18",
                "value": "1.0",
                "available_at": AT,
                "source": "ISOLATED_TEST",
            }
        ],
        news=[item],
    )
    return forecast.quote_forecast(req, Settings(enabled=False, api_key=""))


def test_fomc_uses_minutes_body_and_original_publication_time(monkeypatch):
    """用纪要实质段落给黄金提供利率背景，原发布时间与研究对象均不从链接标题推断。"""
    release = (
        f'<div id="article"><div class="heading"><p class="article__time">November 18, 2026</p>'
        f'<h3 class="title">{MINUTES_TITLE}</h3></div><a href="{MINUTES}">HTML</a></div>'
    )
    pages = {
        "/robots.txt": (404, "", {}),
        "/feeds/press_monetary.xml": (200, feed(MINUTES_TITLE), {}),
        PRESS: (200, release, {}),
        MINUTES: (200, f'<div id="article"><p>{RATE}</p></div>', {}),
    }
    result = collect(monkeypatch, "FED_FOMC", pages)
    item = NewsItem.model_validate(result["items"][0])
    assert result["sources"][0]["status"] == "OK"
    assert item.nature == "MOCK" and item.published_at == AT - timedelta(hours=18)
    assert (
        str(item.source_url) == FED + MINUTES
        and item.metadata["release_url"] == FED + PRESS
    )
    assert item.metadata["content"] == RATE
    assert quote("008701", item)["eligible_source_ids"] == [item.id]
    assert quote("007169", item)["eligible_source_ids"] == []
    assert (
        gold._select(gold.GoldAnalysisRequest(cutoff=AT, news=[item]))[0][0].id
        == item.id
    )
    late = item.model_copy(update={"fetched_at": AT + timedelta(seconds=1)})
    assert quote("008701", late)["eligible_source_ids"] == []


@pytest.mark.parametrize(
    ("title", "published", "reason"),
    [
        (
            "Federal Reserve announces a meeting schedule",
            "Wed, 18 Nov 2026 19:00:00 GMT",
            "OUTSIDE_SOURCE_SCOPE",
        ),
        (
            "Federal Reserve issues FOMC statement",
            "Thu, 19 Nov 2026 13:00:01 GMT",
            "NOT_YET_AVAILABLE",
        ),
        (
            "Federal Reserve issues FOMC statement",
            "Wed, 18 Nov 2026 12:59:59 GMT",
            "STALE_NEWS",
        ),
    ],
)
def test_fed_rejects_without_fetching_article(monkeypatch, title, published, reason):
    """远期、过期及日历类材料均不会请求详情或进入模型。"""
    pages = {
        "/robots.txt": (404, "", {}),
        "/feeds/press_monetary.xml": (200, feed(title, published=published), {}),
    }
    result = collect(monkeypatch, "FED_FOMC", pages)
    assert result["items"] == []
    assert result["sources"][0]["excluded"][0]["reason"] == reason


def test_issuer_tenor_and_numeric_evidence(monkeypatch):
    """三十年国债提到短期限也排除；182天发行公告中被排版标签拆开的利率正确复原。"""
    title = "国债业务公告"

    def page(body):
        """还原财政部公告的日期、标题和正文结构。"""
        return f'<meta name="PubDate" content="2026-11-19 14:00:00"><meta name="ArticleTitle" content="{title}"><div class="TRS_Editor"><p>{body}</p></div>'

    base = "/ywgg/"
    listing = "".join(
        f'<li><a href="./{f}.htm">{title}</a>2026-11-19</li>' for f in ["short", "long"]
    )
    pages = {
        "/robots.txt": (302, "", {"location": "http://www.mof.gov.cn/404.htm"}),
        base: (200, listing, {}),
        base + "short.htm": (
            200,
            page(
                "本期国债为期限182天的贴现国债。折合年收益率为<span>1.</span><span>15</span>%。"
            ),
            {},
        ),
        base + "long.htm": (
            200,
            page("本次续发行国债为30年期。参考1年期国债收益率。"),
            {},
        ),
    }
    result = collect(monkeypatch, "MOF_SHORT_TREASURY", pages)
    item = NewsItem.model_validate(result["items"][0])
    assert result["sources"][0]["status"] == "OK" and len(result["items"]) == 1
    assert result["sources"][0]["robots_status"] == "NOT_PROVIDED_OFFICIAL_404_REDIRECT"
    assert "1.15%" in item.metadata["content"] or "1.15％" in item.metadata["content"]
    assert result["sources"][0]["excluded"][0]["reason"] == "OUTSIDE_SOURCE_SCOPE"
    assert quote("007169", item)["eligible_source_ids"] == [item.id]
    assert quote("008701", item)["eligible_source_ids"] == []
    req = fund.FundAnalysisRequest(
        fund_code="007169", horizon=20, cutoff=AT, news=[item]
    )
    selected, _ = fund._select(req)
    assert selected[0].metadata["material_scope"] == "MACRO"
