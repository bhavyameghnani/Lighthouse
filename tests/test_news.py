import httpx
import pytest

from sentinel import news
from sentinel.ingest import Holding
from sentinel.prices import compute_move, yahoo_symbol


def item(title: str, url: str = "https://x.com/a", summary: str = "") -> news.NewsItem:
    return news.NewsItem(url=url, title=title, summary=summary, source="s", published=None)


def holding(ticker: str, name: str) -> Holding:
    return Holding(ticker=ticker, name=name, weight=1, asset_class="equity")


def test_parse_feed():
    feed = b"""<rss><channel><title>Wire</title>
    <item><title>A &amp;amp; B</title><link>https://X.com/1/?utm_source=q&amp;id=7#top</link>
    <description>&lt;p&gt;Hello&lt;/p&gt;</description>
    <pubDate>Sat, 26 Dec 2026 10:00:00 +0530</pubDate></item>
    <item><title>bad</title><link>javascript:alert(1)</link></item></channel></rss>"""
    [parsed] = news.parse_feed(feed, "https://x.com/rss")
    assert parsed.model_dump() == {
        "url": "https://x.com/1?id=7", "title": "A & B", "summary": "Hello",
        "source": "Wire", "published": "2026-12-26T04:30:00+00:00",
    }


def test_dedupe_by_url_and_title(settings):
    first = [item("Infosys wins deal"), item("Infosys wins deal!", "https://y.com/b")]
    assert len(news.save_new(settings, first)) == 1
    assert news.save_new(settings, [item("Updated headline")]) == []  # same URL
    assert len(news.save_new(settings, [item("Other", "https://x.com/c")])) == 1


def test_one_broken_feed_does_not_stop_others(settings, monkeypatch):
    def get(url, **_):
        if "rbi" in url:
            raise httpx.ConnectTimeout("slow")
        body = f"<rss><channel><item><title>{url}</title><link>{url}</link></item></channel></rss>"
        return httpx.Response(200, content=body.encode(), request=httpx.Request("GET", url))

    monkeypatch.setattr(news.httpx, "get", get)
    assert len(news.poll(settings)) == len(settings.news_sources) - 1


@pytest.mark.parametrize(
    ("title", "tickers"),
    [
        ("INFOSYS raises guidance", ["INFY"]),
        ("INFY falls 3%", ["INFY"]),
        ("RIL to split units", ["RELIANCE"]),
        ("An idea for investors", []),
        ("IDEA jumps after AGR relief", ["IDEA"]),
        ("M&M sales up", ["M&M"]),
        ("Kitchen sales up", []),
    ],
)
def test_matching(title, tickers):
    holdings = [
        holding("INFY", "Infosys Ltd."), holding("RELIANCE", "Reliance Industries Limited"),
        holding("IDEA", "Vodafone Idea Ltd"), holding("M&M", "Mahindra & Mahindra Ltd"),
        holding("ITC", "ITC Ltd"),
    ]
    matched = news.match(
        [item(title)], news.holding_patterns(holdings, {"RELIANCE": ["RIL"]})
    )
    assert [t for _, found in matched for t in found] == tickers


def test_price_moves(settings):
    closes = [(f"d{i}", float(p)) for i, p in enumerate([100, 90, 90, 90, 100, 110])]
    move = compute_move("X", closes)
    assert move and (move.as_of, move.daily_pct, move.weekly_pct) == ("d5", 10.0, 10.0)
    assert compute_move("X", closes[1:]) is None
    assert yahoo_symbol(settings, "INFY") == "INFY.NS"
    assert yahoo_symbol(settings, "INFY.BO") == "INFY.BO"
