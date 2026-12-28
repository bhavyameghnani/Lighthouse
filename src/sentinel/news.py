"""Poll RSS feeds, normalise and de-duplicate items, and match them to holdings."""

import html
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import feedparser
import httpx
from pydantic import BaseModel

from sentinel.config import Settings
from sentinel.governance import check_stop, connect
from sentinel.ingest import Holding

log = logging.getLogger(__name__)

_TRACKING = re.compile(r"^(utm_.*|fbclid|gclid|ref|cmpid|from)$")
_LEGAL_SUFFIX = re.compile(
    r"[\s,.]+(ltd|limited|inc|incorporated|corp|corporation|plc|co|company)\.?$", re.IGNORECASE
)


class NewsItem(BaseModel):
    url: str
    title: str
    summary: str
    source: str
    published: str | None


def canonical_url(url: str) -> str:
    parts = urlsplit(url.strip())
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query) if not _TRACKING.match(k)])
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path.rstrip("/"), query, ""))


def title_key(title: str) -> str:
    return " ".join(re.findall(r"\w+", title.lower()))


def _plain(text: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text)).split())


def parse_feed(content: bytes, feed_url: str) -> list[NewsItem]:
    feed = feedparser.parse(content)
    source = feed.feed.get("title") or urlsplit(feed_url).netloc
    items = []
    for entry in feed.entries:
        url, title = entry.get("link", ""), _plain(entry.get("title", ""))
        if not title or urlsplit(url).scheme not in ("http", "https"):
            continue
        stamp = entry.get("published_parsed") or entry.get("updated_parsed")
        items.append(
            NewsItem(
                url=canonical_url(url),
                title=title,
                summary=_plain(entry.get("summary", ""))[:1000],
                source=source,
                published=datetime(*stamp[:6], tzinfo=UTC).isoformat() if stamp else None,
            )
        )
    return items


def _fetch(url: str) -> list[NewsItem]:
    """Fetch one feed. A broken feed is logged and must not stop the others."""
    try:
        reply = httpx.get(
            url, timeout=15, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"}
        )
        reply.raise_for_status()
    except httpx.HTTPError as error:
        log.warning("feed failed: %s (%s)", urlsplit(url).netloc, type(error).__name__)
        return []
    items = parse_feed(reply.content, url)
    if not items:
        log.warning("feed returned no items: %s", urlsplit(url).netloc)
    return items


def save_new(settings: Settings, items: list[NewsItem]) -> list[NewsItem]:
    """Store items and return those not seen before, by URL or by normalised title."""
    now = datetime.now(UTC).isoformat()
    fresh = []
    with connect(settings) as db:
        for item in items:
            row = (item.url, title_key(item.title), item.title, item.summary, item.source,
                   item.published, now)
            if db.execute("INSERT OR IGNORE INTO news VALUES (?,?,?,?,?,?,?)", row).rowcount:
                fresh.append(item)
    return fresh


def poll(settings: Settings) -> list[NewsItem]:
    check_stop(settings)
    urls = [s.url for s in settings.news_sources]
    if not urls:
        raise RuntimeError("no news_sources configured in config.yaml")
    with ThreadPoolExecutor(max_workers=8) as pool:
        batches = list(pool.map(_fetch, urls))
    return save_new(settings, [item for batch in batches for item in batch])


def short_name(name: str) -> str:
    """'Infosys Ltd.' becomes 'Infosys'."""
    while (shorter := _LEGAL_SUFFIX.sub("", name.strip())) != name.strip():
        name = shorter
    return name.strip()


def _pattern(ticker: str | None, names: list[str]) -> re.Pattern[str]:
    # Tickers match case-sensitively, so that a ticker such as IDEA does not match "idea".
    options = [re.escape(ticker)] if ticker else []
    options += [f"(?i:{re.escape(n)})" for n in names if len(n) >= 3 and n != ticker]
    return re.compile(rf"(?<![\w&])(?:{'|'.join(options)})(?![\w&])")


def holding_patterns(
    holdings: list[Holding], aliases: dict[str, list[str]]
) -> dict[str, re.Pattern[str]]:
    return {
        h.ticker: _pattern(
            re.sub(r"\.(NS|BO)$|-(EQ|BE)$", "", h.ticker),
            [short_name(h.name), *aliases.get(h.ticker, [])],
        )
        for h in holdings
        if h.is_market(h.kind)  # "PPF" or "Cash" would match unrelated headlines
    }


def topic_patterns(topics: dict[str, list[str]]) -> dict[str, re.Pattern[str]]:
    return {name: _pattern(None, words) for name, words in topics.items()}


def match(
    items: list[NewsItem], patterns: dict[str, re.Pattern[str]]
) -> list[tuple[NewsItem, list[str]]]:
    """Pair each item with the targets it mentions; items with no match are left out."""
    matched = []
    for item in items:
        text = f"{item.title} {item.summary}"
        targets = [name for name, pattern in patterns.items() if pattern.search(text)]
        if targets:
            matched.append((item, targets))
    return matched
