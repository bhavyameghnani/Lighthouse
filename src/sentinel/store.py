"""Small helpers over the tables in sentinel.db, shared by the jobs and the bot."""

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, field_validator

from sentinel.config import Settings
from sentinel.governance import check_memory_write, connect, redact, shareable
from sentinel.news import NewsItem


def now_utc() -> datetime:
    return datetime.now(UTC)


def today(settings: Settings) -> str:
    return now_utc().astimezone(ZoneInfo(settings.schedules.timezone)).date().isoformat()


def make_id(key: str) -> str:
    """A stable ID, so the same event always maps to the same alert."""
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def log_run(settings: Settings, job: str, result: str) -> None:
    with connect(settings) as db:
        db.execute("INSERT INTO runs VALUES (?, ?, ?)", (now_utc().isoformat(), job, result))


# --- brief queue ------------------------------------------------------------


def enqueue(
    settings: Settings, key: str, kind: str, score: int, text: str, url: str = ""
) -> bool:
    """Add an item to the next brief. False if this key was queued before."""
    with connect(settings) as db:
        cursor = db.execute(
            "INSERT OR IGNORE INTO queue VALUES (?, ?, ?, ?, ?, ?, 0)",
            (key, now_utc().isoformat(), kind, score, text, url),
        )
    return cursor.rowcount == 1


def queued(settings: Settings) -> list[dict[str, str]]:
    with connect(settings) as db:
        rows = db.execute(
            "SELECT key, kind, text, url FROM queue WHERE used = 0 ORDER BY score DESC, ts DESC"
        ).fetchall()
    return [dict(zip(("key", "kind", "text", "url"), row, strict=True)) for row in rows]


def mark_used(settings: Settings, keys: list[str]) -> None:
    with connect(settings) as db:
        db.executemany("UPDATE queue SET used = 1 WHERE key = ?", [(k,) for k in keys])


# --- news triage ------------------------------------------------------------


def untriaged(settings: Settings) -> list[NewsItem]:
    """News not looked at yet, newest first."""
    with connect(settings) as db:
        rows = db.execute(
            "SELECT url, title, summary, source, published FROM news "
            "WHERE url NOT IN (SELECT url FROM triage) "
            "ORDER BY COALESCE(published, fetched_at) DESC"
        ).fetchall()
    fields = ("url", "title", "summary", "source", "published")
    return [NewsItem(**dict(zip(fields, row, strict=True))) for row in rows]


def save_triage(
    settings: Settings, url: str, targets: list[str], event_type: str, score: int, reason: str
) -> None:
    with connect(settings) as db:
        db.execute(
            "INSERT OR REPLACE INTO triage VALUES (?, ?, ?, ?, ?, ?, 0)",
            (url, now_utc().isoformat(), "|".join(targets), event_type, score, reason),
        )


def triaged_targets(settings: Settings, urls: list[str]) -> dict[str, list[str]]:
    with connect(settings) as db:
        rows = db.execute(
            f"SELECT url, targets FROM triage WHERE url IN ({','.join('?' * len(urls))})", urls
        ).fetchall()
    return {url: targets.split("|") for url, targets in rows}


def recent_stories(
    settings: Settings, target: str | None = None, hours: int = 48, min_score: int = 1
) -> list[dict[str, Any]]:
    """Triaged stories that scored at least min_score, newest first."""
    since = (now_utc() - timedelta(hours=hours)).isoformat()
    with connect(settings) as db:
        rows = db.execute(
            "SELECT n.url, n.title, n.summary, n.source, t.targets, t.event_type, t.ts, t.score "
            "FROM triage t JOIN news n USING (url) WHERE t.ts >= ? AND t.score >= ? "
            "ORDER BY t.ts DESC",
            (since, min_score),
        ).fetchall()
    fields = ("url", "title", "summary", "source", "targets", "event_type", "ts", "score")
    stories = [dict(zip(fields, row, strict=True)) for row in rows]
    return [s for s in stories if target is None or target in s["targets"].split("|")]


# --- mutes and watches ------------------------------------------------------


def mute(settings: Settings, target: str) -> None:
    until = (now_utc() + timedelta(days=settings.thresholds.mute_days)).isoformat()
    with connect(settings) as db:
        db.execute("INSERT OR REPLACE INTO mutes VALUES (?, ?)", (target, until))


def muted(settings: Settings) -> set[str]:
    with connect(settings) as db:
        rows = db.execute("SELECT target FROM mutes WHERE until > ?", (now_utc().isoformat(),))
        return {row[0] for row in rows}


def add_watch(settings: Settings, target: str, reason: str, days: int) -> str:
    """Create a watch and list it in watchlist.md. Returns its end date."""
    target, reason = (" ".join(redact(t).replace("|", "/").split()) for t in (target, reason))
    if len(target) < 3:
        raise ValueError("the watch target needs at least 3 characters")
    limit = settings.thresholds.watch_max_days
    if not 1 <= days <= limit:
        raise ValueError(f"a watch must last between 1 and {limit} days")
    created = today(settings)
    until = (datetime.fromisoformat(created) + timedelta(days=days)).date().isoformat()
    with connect(settings) as db:
        db.execute(
            "INSERT OR REPLACE INTO watches VALUES (?, ?, ?, ?)", (target, reason, created, until)
        )
    _write_watchlist(settings)
    return until


def watches(settings: Settings) -> list[tuple[str, str, str, str]]:
    with connect(settings) as db:
        return db.execute("SELECT * FROM watches ORDER BY until").fetchall()


def close_expired_watches(settings: Settings) -> list[tuple[str, str]]:
    """Remove watches past their end date. Returns their targets and end dates."""
    with connect(settings) as db:
        expired = db.execute(
            "DELETE FROM watches WHERE until < ? RETURNING target, until", (today(settings),)
        ).fetchall()
    if expired:
        _write_watchlist(settings)
    return expired


def _write_watchlist(settings: Settings) -> None:
    """Rewrite only the 'Active watches' section; the rest belongs to the owner and agent."""
    path = check_memory_write(settings, "agent/watchlist.md")
    text = path.read_text() if path.exists() else "# Watchlist\n\n"
    kept = re.split(r"^# Active watches.*$", text, maxsplit=1, flags=re.MULTILINE)[0]
    rows = "".join(f"| {' | '.join(w)} |\n" for w in watches(settings)) or "| | | | |\n"
    path.write_text(
        f"{kept}# Active watches (created by schedule_watch)\n\n"
        f"| Target | Reason | Created | Until |\n|---|---|---|---|\n{rows}"
    )


def watchlist_topics(settings: Settings) -> list[str]:
    """First-column entries in the hand-editable table of watchlist.md that have not expired."""
    path = settings.root / "memories/agent/watchlist.md"
    if not path.exists():
        return []
    text = path.read_text().split("# Active watches")[0]
    topics = []
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if line.startswith("|") and len(cells) == 4 and len(cells[0]) >= 3:
            is_header = cells[0].startswith(("Ticker", "---"))
            if not is_header and not (cells[3] and cells[3] < today(settings)):
                topics.append(cells[0])
    return topics


# --- stock watchlist --------------------------------------------------------


class WatchedStock(BaseModel):
    """A stock the owner follows but need not hold. Unlike a watch, it has no end date."""

    ticker: str = Field(min_length=1, max_length=30, pattern=r"^[A-Z0-9.^=&-]+$")
    name: str = Field(min_length=3, max_length=120)
    aliases: list[str] = []
    reason: str = Field(default="", max_length=200)
    created: str = ""

    @field_validator("name", "reason")
    @classmethod
    def safe_to_share(cls, text: str) -> str:
        return shareable(text)


def watched_stocks(settings: Settings) -> list[WatchedStock]:
    with connect(settings) as db:
        rows = db.execute(
            "SELECT ticker, name, aliases, reason, created FROM stock_watch ORDER BY name"
        ).fetchall()
    fields = ("ticker", "name", "aliases", "reason", "created")
    return [
        WatchedStock(**(dict(zip(fields, r, strict=True)) | {"aliases": json.loads(r[2])}))
        for r in rows
    ]


def save_watched_stock(settings: Settings, stock: WatchedStock) -> None:
    with connect(settings) as db:
        db.execute(
            "INSERT INTO stock_watch VALUES (?, ?, ?, ?, ?) ON CONFLICT(ticker) DO UPDATE SET "
            "name = excluded.name, aliases = excluded.aliases, reason = excluded.reason",
            (stock.ticker, stock.name, json.dumps(stock.aliases), stock.reason, today(settings)),
        )


def delete_watched_stock(settings: Settings, ticker: str) -> None:
    with connect(settings) as db:
        db.execute("DELETE FROM stock_watch WHERE ticker = ?", (ticker,))


# --- feedback ---------------------------------------------------------------


def record_feedback(settings: Settings, alert_id: str, signal: str) -> None:
    with connect(settings) as db:
        found = db.execute(
            "SELECT ticker, topic FROM alerts WHERE id = ?", (alert_id,)
        ).fetchone()
        if not found:
            raise ValueError(f"unknown alert {alert_id}")
        db.execute(
            "INSERT INTO feedback VALUES (?, ?, ?)", (alert_id, now_utc().isoformat(), signal)
        )
    if signal == "mute":
        for target in found[0].split("|"):
            mute(settings, target)


def feedback_rates(settings: Settings, days: int) -> dict[str, int]:
    """Alerts sent, and each alert's latest useful/noise/mute tap, over a rolling window."""
    since = (now_utc() - timedelta(days=days)).isoformat()
    with connect(settings) as db:
        sent = db.execute(
            "SELECT COUNT(*) FROM deliveries WHERE status = 'sent' AND ts >= ?", (since,)
        ).fetchone()[0]
        taps = db.execute(
            "SELECT signal, COUNT(*) FROM (SELECT alert_id, signal, MAX(ts) FROM feedback "
            "WHERE signal IN ('up', 'down', 'mute') AND ts >= ? GROUP BY alert_id) GROUP BY signal",
            (since,),
        ).fetchall()
    return {"sent": sent, "up": 0, "down": 0, "mute": 0} | dict(taps)
