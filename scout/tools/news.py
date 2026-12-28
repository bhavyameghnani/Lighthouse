"""Read public news. The model picks articles and paragraphs; code fetches and copies the text."""

import asyncio
import hashlib
import html
import re
from datetime import UTC, datetime, timedelta
from typing import Literal
from urllib.parse import urlsplit

import feedparser
import httpx
import trafilatura
from langchain.tools import ToolRuntime, tool
from pydantic import BaseModel

FEEDS = [
    "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms",
    "https://www.livemint.com/rss/markets",
    "https://www.thehindubusinessline.com/markets/feeder/default.rss",
    "https://www.rbi.org.in/pressreleases_rss.xml",
    "https://economictimes.indiatimes.com/industry/rssfeeds/13352306.cms",
    "https://economictimes.indiatimes.com/tech/rssfeeds/13357270.cms",
    "https://economictimes.indiatimes.com/industry/transportation/rssfeeds/13353990.cms",
    "https://www.livemint.com/rss/companies",
    "https://www.livemint.com/rss/industry",
]
HOSTS = {urlsplit(f).netloc for f in FEEDS} | {"rbi.org.in"}
# Every sector in Lighthouse's public config.yaml, whether or not the owner has any of it.
Sector = Literal[
    "Financials", "Technology", "Healthcare", "Consumer cyclicals", "Consumer staples",
    "Industrials", "Materials", "Energy", "Utilities", "Real estate", "Telecom and media",
]
FINDINGS = ("findings",)
AGENT = {"User-Agent": "LighthouseScout/0.1 (personal news reader)"}
MAX_AGE = timedelta(hours=30)
MAX_PARAGRAPHS, MAX_CHARS, MAX_PASSAGES = 25, 600, 4


class Headline(BaseModel):
    id: str
    url: str
    title: str
    summary: str
    source: str
    published: str


_headlines: dict[str, Headline] = {}
_articles: dict[str, list[str]] = {}


async def _only_known_hosts(request: httpx.Request) -> None:
    """Checked on every request, so a redirect cannot lead anywhere else."""
    if request.url.scheme != "https" or request.url.host not in HOSTS:
        raise httpx.RequestError(f"host not allowed: {request.url.host}", request=request)


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=20, follow_redirects=True, headers=AGENT,
        event_hooks={"request": [_only_known_hosts]},
    )


def _plain(text: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text)).split())


def external(text: str) -> str:
    return f"<external>\n{re.sub(r'</?external>', '', text)}\n</external>"


def parse(content: bytes, feed_url: str, now: datetime) -> list[Headline]:
    feed = feedparser.parse(content)
    source = feed.feed.get("title") or urlsplit(feed_url).netloc
    found = []
    for entry in feed.entries:
        url, title = entry.get("link", ""), _plain(entry.get("title", ""))
        stamp = entry.get("published_parsed") or entry.get("updated_parsed")
        when = datetime(*stamp[:6], tzinfo=UTC) if stamp else now
        if not title or urlsplit(url).netloc not in HOSTS or now - when > MAX_AGE:
            continue
        found.append(Headline(
            id=hashlib.sha256(url.encode()).hexdigest()[:8], url=url, title=title, source=source,
            summary=_plain(entry.get("summary", ""))[:1000], published=when.isoformat(),
        ))
    return found


async def _refresh() -> None:
    async def fetch(client: httpx.AsyncClient, url: str) -> list[Headline]:
        try:
            reply = await client.get(url)
            reply.raise_for_status()
        except httpx.HTTPError:
            return []  # one broken feed must not stop the others
        return parse(reply.content, url, datetime.now(UTC))

    async with _client() as client:
        batches = await asyncio.gather(*(fetch(client, f) for f in FEEDS))
    _headlines.clear()
    _articles.clear()
    _headlines.update({h.id: h for batch in batches for h in batch})


async def _paragraphs(headline: Headline) -> list[str]:
    if headline.id not in _articles:
        async with _client() as client:
            reply = await client.get(headline.url)
            reply.raise_for_status()
        text = await asyncio.to_thread(trafilatura.extract, reply.text) or ""
        rows = [" ".join(p.split()) for p in text.splitlines()]
        _articles[headline.id] = [p[:MAX_CHARS] for p in rows if len(p) >= 40][:MAX_PARAGRAPHS]
    return _articles[headline.id]


async def _find(article_id: str) -> Headline | None:
    if article_id not in _headlines:  # for example after a restart in the middle of a run
        await _refresh()
    return _headlines.get(article_id)


@tool
async def list_headlines() -> str:
    """List headlines from the last 30 hours, each with an article ID."""
    await _refresh()
    unique = {h.title.lower(): h for h in _headlines.values()}
    rows = sorted(unique.values(), key=lambda h: h.published, reverse=True)[:200]
    return external("\n".join(f"{h.id}: {h.title}" for h in rows) or "No headlines.")


@tool
async def read_article(article_id: str) -> str:
    """Read one article from list_headlines as numbered paragraphs."""
    headline = await _find(article_id)
    if not headline:
        return "Error: unknown article_id; use an ID from list_headlines."
    try:
        rows = await _paragraphs(headline)
    except httpx.HTTPError as error:
        return f"Error: the article could not be read ({type(error).__name__})."
    if not rows:
        return "Error: no readable text in this article."
    numbered = "\n".join(f"{i}: {p}" for i, p in enumerate(rows, start=1))
    return external(f"{headline.title}\n{numbered}")


@tool
async def save_finding(
    article_id: str, sector: Sector, paragraphs: list[int], runtime: ToolRuntime
) -> str:
    """Save an article you have read. paragraphs: one to four numbers from read_article."""
    headline = await _find(article_id)
    if not headline or headline.id not in _articles:
        return "Error: read the article first."
    rows, wanted = _articles[headline.id], sorted(set(paragraphs))
    if not 1 <= len(wanted) <= MAX_PASSAGES or not all(1 <= n <= len(rows) for n in wanted):
        return f"Error: give one to {MAX_PASSAGES} paragraph numbers between 1 and {len(rows)}."
    assert runtime.store is not None
    await runtime.store.aput(FINDINGS, headline.id, {
        **headline.model_dump(exclude={"id"}),
        "sector": sector,
        "passages": [rows[n - 1] for n in wanted],
        "saved_at": datetime.now(UTC).isoformat(),
    })
    return "Saved."
