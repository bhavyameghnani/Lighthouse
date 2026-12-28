"""DREAMING.md: nightly learning, narratives, memory consolidation, pruning and lessons."""

import logging
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Literal

from pydantic import BaseModel

from sentinel import store
from sentinel.config import Settings
from sentinel.governance import StopRequested, check_stop, connect
from sentinel.ingest import read_holdings
from sentinel.jobs.alert import Source, news_source, verify, write
from sentinel.jobs.weekly import metrics
from sentinel.memory import Event, add_events, write_memory
from sentinel.sectors import is_indirect

log = logging.getLogger(__name__)
MIN_SIGNALS = 3
MAX_LINES = 300


def learn_feedback(settings: Settings) -> str:
    """Rebuild alert_feedback.md from the last 30 days of taps. One tap is not a pattern."""
    since = (store.now_utc() - timedelta(days=30)).isoformat()
    with connect(settings) as db:
        taps = db.execute(
            "SELECT a.topic, a.ticker, a.score, f.signal, MAX(f.ts) FROM feedback f "
            "JOIN alerts a ON a.id = f.alert_id "
            "WHERE f.ts >= ? AND f.signal IN ('up', 'down', 'mute') GROUP BY f.alert_id",
            (since,),
        ).fetchall()
    votes: dict[str, list[bool]] = defaultdict(list)
    for topic, tickers, _, signal, _ in taps:
        for name in {topic, *tickers.split("|")}:
            votes[name].append(signal != "up")
    today = store.today(settings)
    rules = [
        f"- [learned {today}] {name}: score −1 ({sum(v)}/{len(v)} 👎)"
        for name, v in sorted(votes.items())
        if sum(v) >= MIN_SIGNALS and sum(v) / len(v) >= 0.75
    ]
    signals = [
        f"- {ts[:10]} {signal}: {topic}, {tickers.replace('|', ', ')}, score {score}"
        for topic, tickers, score, signal, ts in sorted(taps, key=lambda t: t[4], reverse=True)
    ][: MAX_LINES - 50]
    body = ["# Alert feedback (written by dreaming)", "", "## Rules", *(rules or ["None yet."])]
    body += ["", "## Signals, last 30 days", *(signals or ["None yet."]), ""]
    write_memory(settings, "user/alert_feedback.md", "\n".join(body))
    return f"{len(rules)} rules from {len(taps)} rated alerts"


async def update_narratives(settings: Settings) -> str:
    """Rewrite the short story of each holding or theme that had news today."""
    file = "agent/security_narratives.md"
    path = settings.root / "memories" / file
    text = path.read_text() if path.exists() else ""
    sections = dict(re.findall(r"^## (.+?)\n(.*?)(?=^## |\Z)", text, re.M | re.S))
    names = {w.ticker: w.name for w in store.watched_stocks(settings)}
    names |= {h.ticker: h.name for h in read_holdings(settings)}
    events: dict[str, list[dict[str, str]]] = defaultdict(list)
    for story in store.recent_stories(settings, hours=24):
        for target in story["targets"].split("|"):
            if not is_indirect(target):  # narratives are part of every prompt, so keep them few
                events[target].append(story)
    updated = 0
    for target, stories in events.items():
        name = names.get(target, target)
        sources = [news_source(f"news{i}", s) for i, s in enumerate(stories[:8], start=1)]
        if name in sections:
            sources.append(Source(id="previous", text=sections[name]))
        quarter = len(store.recent_stories(settings, target, hours=24 * 91))
        sources.append(Source(id="count", text=f"{quarter} notable stories in the last 91 days."))
        task = (
            f"Rewrite the running narrative for {name} in 3 to 5 lines: what the story is now, "
            "what changed this week, and what to watch next if a source says so. Start each line "
            "with its date. Drop previous lines older than 90 days that newer sources contradict."
        )
        draft = await write(settings, "dreaming", task, sources)
        checked = await verify(settings, draft, sources)
        if checked:
            lines = "\n".join(f"- {line.text}" for line in checked.lines)
            sections[name] = f"Updated {store.today(settings)}\n{lines}\n\n"
            updated += 1
            body = "".join(f"## {n}\n{s.strip()}\n\n" for n, s in sections.items())
            write_memory(settings, file, f"# Security narratives (written by dreaming)\n\n{body}")
    return f"{updated} of {len(events)} narratives updated"


async def remember_events(settings: Settings) -> str:
    """Move scored stories into Cognee, a few at a time so that a crash loses little."""
    with connect(settings) as db:
        rows = db.execute(
            "SELECT n.url, n.title, t.targets, t.event_type, COALESCE(n.published, t.ts), t.score "
            "FROM triage t JOIN news n USING (url) WHERE t.score >= 1 AND t.remembered = 0 "
            "ORDER BY t.score DESC"
        ).fetchall()
    # Each event takes about 10 seconds, so minor sector and company news is not stored.
    rows = [r for r in rows if r[5] > 1 or not all(map(is_indirect, r[2].split("|")))][:30]
    for start in range(0, len(rows), 5):
        check_stop(settings)
        batch = rows[start : start + 5]
        events = [
            Event(date=day[:10], ticker=targets.replace("|", ", "), source=url,
                  summary=f"{title} ({kind.replace('_', ' ')})")
            for url, title, targets, kind, day, _ in batch
        ]
        await add_events(settings, events)
        with connect(settings) as db:
            db.executemany(
                "UPDATE triage SET remembered = 1 WHERE url = ?", [(row[0],) for row in batch]
            )
    return f"{len(rows)} events added"


def prune(settings: Settings) -> str:
    """Expire mutes, and drop watchlist entries with no news for 60 days."""
    with connect(settings) as db:
        mutes = db.execute(
            "DELETE FROM mutes WHERE until <= ?", (store.now_utc().isoformat(),)
        ).rowcount
        # Raw headlines are only needed while recent; scored ones live on in Cognee.
        old = (store.now_utc() - timedelta(days=120)).isoformat()
        db.execute("DELETE FROM triage WHERE ts < ?", (old,))
        db.execute("DELETE FROM news WHERE fetched_at < ?", (old,))
        db.execute("DELETE FROM scout_findings WHERE saved_at < ?", (old,))
    path = settings.root / "memories/agent/watchlist.md"
    limit = (store.now_utc() - timedelta(days=60)).date().isoformat()
    dropped, kept = [], []
    topics = set(store.watchlist_topics(settings))
    for line in path.read_text().splitlines() if path.exists() else []:
        cells = [c.strip() for c in line.strip("|").split("|")]
        stale = (
            len(cells) == 4
            and cells[0] in topics
            and re.fullmatch(r"\d{4}-\d{2}-\d{2}", cells[2])
            and cells[2] < limit
            and not store.recent_stories(settings, cells[0], hours=24 * 60)
        )
        (dropped if stale else kept).append(cells[0] if stale else line)
    if dropped:
        for topic in dropped:
            add_lesson(settings, f"Dropped {topic} from the watchlist: no news in 60 days.")
        write_memory(settings, "agent/watchlist.md", "\n".join(kept) + "\n")
    return f"{mutes} mutes expired, {len(dropped)} watchlist entries dropped"


def add_lesson(settings: Settings, text: str) -> None:
    """Newest first, keeping the file within its size limit."""
    path = settings.root / "memories/agent/lessons.md"
    old = [x for x in path.read_text().splitlines() if x.startswith("- ")] if path.exists() else []
    lines = [f"- [{store.today(settings)}] {' '.join(text.split())}", *old][: MAX_LINES - 10]
    write_memory(
        settings, "agent/lessons.md", "\n".join(["# Lessons (written by dreaming)", "", *lines, ""])
    )


class Proposal(BaseModel):
    name: Literal[
        "price_move_daily_pct", "price_move_weekly_pct", "max_unscheduled_alerts_per_day",
        "mute_days",
    ]
    value: float
    reason: str


class Reflection(BaseModel):
    lesson: str | None
    proposal: Proposal | None


async def reflect(settings: Settings) -> str:
    """Note what went wrong today. Threshold changes are only proposed to the owner."""
    since = (store.now_utc() - timedelta(hours=24)).isoformat()
    with connect(settings) as db:
        alerts = db.execute(
            "SELECT a.topic, a.ticker, a.score, a.verifier_ok, d.status, "
            "(SELECT group_concat(signal) FROM feedback WHERE alert_id = a.id) "
            "FROM alerts a JOIN deliveries d ON d.alert_id = a.id WHERE a.ts >= ?", (since,)
        ).fetchall()
        failures = db.execute(
            "SELECT job, result FROM runs WHERE ts >= ? AND result LIKE 'failed%'", (since,)
        ).fetchall()
    if not alerts and not failures:
        return "nothing to reflect on"
    rows = [
        f"alert topic={t} targets={k} score={s} verifier_ok={ok} status={st} feedback={f or 'none'}"
        for t, k, s, ok, st, f in alerts
    ] + [f"job {job}: {result}" for job, result in failures]
    result = await ask_reflection(settings, "\n".join(rows))
    if result.lesson:
        add_lesson(settings, result.lesson)
    if result.proposal and result.proposal.value > 0:
        p = result.proposal
        with connect(settings) as db:
            waiting = db.execute(
                "SELECT 1 FROM proposals WHERE name = ? AND status IN ('new', 'asked')", (p.name,)
            ).fetchone()
            if not waiting:
                db.execute(
                    "INSERT INTO proposals(ts, name, value, reason, status) VALUES (?,?,?,?,'new')",
                    (store.now_utc().isoformat(), p.name, p.value, p.reason),
                )
        add_lesson(settings, f"Proposed {p.name} = {p.value:g}: {p.reason}")
    return "lesson noted" if result.lesson else "no lesson"


async def ask_reflection(settings: Settings, log_text: str) -> Reflection:
    from sentinel.models import ask

    return await ask(
        settings,
        "dreaming",
        Reflection,
        "You review a personal-finance alert system. Its goal is no missed material events and "
        "no noise.",
        "From today's log, state one short lesson (what went wrong and one fix), or null if "
        "nothing did. Propose a threshold change only if the log clearly supports it; otherwise "
        f"null.\n\nCurrent thresholds: {settings.thresholds.model_dump()}\n\nLog:\n{log_text}",
    )


async def run(settings: Settings) -> str:
    """Run every step; one failing step must not stop the others."""
    check_stop(settings)

    async def feedback(s: Settings) -> str:
        return learn_feedback(s)

    async def pruning(s: Settings) -> str:
        return prune(s)

    async def measure(s: Settings) -> str:
        write_memory(s, "agent/metrics.md", f"# Metrics, {store.today(s)}\n\n{metrics(s)}\n")
        return "updated"

    steps: list[tuple[str, Callable[[Settings], Awaitable[str]]]] = [
        ("feedback", feedback), ("narratives", update_narratives), ("memory", remember_events),
        ("prune", pruning), ("lessons", reflect), ("metrics", measure),
    ]
    results, failed = [], False
    for name, step in steps:
        try:
            results.append(f"{name}: {await step(settings)}")
        except StopRequested:
            raise
        except Exception as error:
            log.exception("dreaming step %s failed", name)
            results.append(f"{name}: FAILED ({type(error).__name__})")
            failed = True
    return ("failed: " if failed else "") + "; ".join(results)
