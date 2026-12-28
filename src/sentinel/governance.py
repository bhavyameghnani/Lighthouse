"""Rules enforced in code, outside the prompt: tools, STOP file, alert limits, spend, paths."""

import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from sentinel.config import Settings

CRITICAL = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts(
    id TEXT PRIMARY KEY, ts TEXT, ticker TEXT, topic TEXT, score INTEGER,
    text TEXT, sources TEXT, verifier_ok INTEGER);
CREATE TABLE IF NOT EXISTS feedback(alert_id TEXT, ts TEXT, signal TEXT);
CREATE TABLE IF NOT EXISTS spend(
    ts TEXT, model TEXT, input_tokens INTEGER, output_tokens INTEGER, usd REAL);
CREATE TABLE IF NOT EXISTS news(
    url TEXT PRIMARY KEY, title_key TEXT UNIQUE, title TEXT, summary TEXT,
    source TEXT, published TEXT, fetched_at TEXT);
CREATE TABLE IF NOT EXISTS triage(
    url TEXT PRIMARY KEY, ts TEXT, targets TEXT, event_type TEXT, score INTEGER,
    reason TEXT, remembered INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS queue(
    key TEXT PRIMARY KEY, ts TEXT, kind TEXT, score INTEGER, text TEXT, url TEXT,
    used INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS deliveries(alert_id TEXT PRIMARY KEY, ts TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS watches(
    target TEXT PRIMARY KEY, reason TEXT, created TEXT, until TEXT);
CREATE TABLE IF NOT EXISTS stock_watch(
    ticker TEXT PRIMARY KEY, name TEXT, aliases TEXT, reason TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS fund_profiles(
    ticker TEXT PRIMARY KEY, profile TEXT, fetched_at TEXT, checked_at TEXT);
CREATE TABLE IF NOT EXISTS scout_findings(
    url TEXT PRIMARY KEY, saved_at TEXT, sector TEXT, passages TEXT);
CREATE TABLE IF NOT EXISTS mutes(target TEXT PRIMARY KEY, until TEXT);
CREATE TABLE IF NOT EXISTS proposals(
    id INTEGER PRIMARY KEY, ts TEXT, name TEXT, value REAL, reason TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS runs(ts TEXT, job TEXT, result TEXT);
"""


class GovernanceError(RuntimeError):
    """A hard rule blocked the action."""


class StopRequested(GovernanceError):
    """The STOP file exists."""


class BudgetExceeded(GovernanceError):
    """The monthly Bedrock budget is used up."""


@contextmanager
def connect(settings: Settings) -> Iterator[sqlite3.Connection]:
    """Open sentinel.db with our tables; commit on success and always close."""
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(settings.db_path, timeout=30)
    try:
        db.executescript(SCHEMA)
        with db:
            yield db
    finally:
        db.close()


# --- tools and STOP ---------------------------------------------------------


def check_tool(settings: Settings, name: str) -> None:
    if name not in settings.governance.allowed_tools:
        raise GovernanceError(f"tool {name!r} is not on the allowlist")


def check_stop(settings: Settings) -> None:
    if (settings.root / settings.governance.stop_file).exists():
        raise StopRequested("STOP file present; no runs allowed")


# --- alert limits -----------------------------------------------------------


def quiet_hours(settings: Settings) -> tuple[time, time]:
    """Read 'Quiet hours: 22:00–07:00' from the owner's preferences file."""
    text = (settings.root / "memories/user/preferences.md").read_text()
    found = re.search(r"Quiet hours:\s*(\d{1,2}:\d{2})\s*[–—-]\s*(\d{1,2}:\d{2})", text)
    if not found:
        raise GovernanceError("no 'Quiet hours: HH:MM–HH:MM' line in preferences.md")
    start, end = (datetime.strptime(t, "%H:%M").time() for t in found.groups())
    return start, end


def in_quiet_hours(settings: Settings, now: datetime) -> bool:
    start, end = quiet_hours(settings)
    local = now.astimezone(ZoneInfo(settings.schedules.timezone)).time()
    if start <= end:
        return start <= local < end
    return local >= start or local < end


def alerts_today(settings: Settings, now: datetime) -> int:
    midnight = now.astimezone(ZoneInfo(settings.schedules.timezone)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    with connect(settings) as db:
        row = db.execute(
            "SELECT COUNT(*) FROM alerts WHERE verifier_ok = 1 AND ts >= ?",
            (midnight.astimezone(UTC).isoformat(),),
        ).fetchone()
    return row[0]


def may_alert(settings: Settings, score: int, now: datetime) -> bool:
    """Critical alerts always pass; others respect quiet hours and the daily cap."""
    if score >= CRITICAL:
        return True
    if in_quiet_hours(settings, now):
        return False
    return alerts_today(settings, now) < settings.thresholds.max_unscheduled_alerts_per_day


# --- Bedrock spend ----------------------------------------------------------


def cost_usd(settings: Settings, input_tokens: int, output_tokens: int) -> float:
    cloud = settings.models.cloud
    if input_tokens > cloud.long_context_tokens:
        rates = cloud.price_input_long, cloud.price_output_long
    else:
        rates = cloud.price_input, cloud.price_output
    return (input_tokens * rates[0] + output_tokens * rates[1]) / 1_000_000


def month_spend(settings: Settings) -> float:
    month = datetime.now(UTC).strftime("%Y-%m")
    with connect(settings) as db:
        row = db.execute(
            "SELECT COALESCE(SUM(usd), 0) FROM spend WHERE ts LIKE ?", (f"{month}%",)
        ).fetchone()
    return row[0]


def check_budget(settings: Settings, next_call_usd: float = 0.0) -> None:
    budget = settings.governance.bedrock_monthly_budget_usd
    spent = month_spend(settings)
    if spent + next_call_usd >= budget:
        raise BudgetExceeded(f"Bedrock spend ${spent:.2f} has reached the ${budget:.2f} cap")


def record_spend(settings: Settings, model: str, input_tokens: int, output_tokens: int) -> None:
    usd = cost_usd(settings, input_tokens, output_tokens)
    with connect(settings) as db:
        db.execute(
            "INSERT INTO spend VALUES (?, ?, ?, ?, ?)",
            (datetime.now(UTC).isoformat(), model, input_tokens, output_tokens, usd),
        )


# --- memory paths and privacy -----------------------------------------------


def check_memory_write(settings: Settings, relative: str) -> Path:
    """Return the real path if it is a Markdown file under user/ or agent/; otherwise raise."""
    memories = (settings.root / "memories").resolve()
    target = (memories / relative).resolve()
    writable = (memories / "user", memories / "agent")
    blocked = [(settings.root / p).resolve() for p in settings.governance.blocked_paths]
    if (
        target.suffix != ".md"
        or not any(target.is_relative_to(d) for d in writable)
        or any(target.is_relative_to(b) for b in blocked)
    ):
        raise GovernanceError(f"writing to memories/{relative} is not allowed")
    return target


_AMOUNT = re.compile(
    r"[₹$€£]|\b(?:rs\.?|inr)\s*\d|\d\s*(?:lakhs?|lacs?|crores?|cr)\b", re.IGNORECASE
)


def mentions_amount(text: str) -> bool:
    """True for text such as '₹5,000', 'Rs. 500' or '5 lakh', which must stay out of prompts."""
    return bool(_AMOUNT.search(text))


def shareable(text: str) -> str:
    """Tidy text that will reach the cloud model or Telegram; refuse amounts of money."""
    text = " ".join(redact(text).split())
    if mentions_amount(text):
        raise ValueError("leave amounts out of this field; it is shared with the cloud model")
    return text


_URL = re.compile(r"https?://\S+")
_IDENTIFIERS = re.compile(
    r"\b[A-Z]{5}\d{4}[A-Z]\b"  # Indian PAN
    r"|\b[A-Z]{0,4}\d(?:[ -]?\d){7,}\b"  # account, demat, card and phone numbers
)
_DATE = re.compile(r"(?:19|20)\d{2}-?\d{2}-?\d{2}")


def redact(text: str) -> str:
    """Mask long identifiers, leaving URLs and dates alone."""

    def mask(found: re.Match[str]) -> str:
        return found[0] if _DATE.fullmatch(found[0]) else "[redacted]"

    out, last = [], 0
    for url in _URL.finditer(text):
        out += [_IDENTIFIERS.sub(mask, text[last : url.start()]), url[0]]
        last = url.end()
    return "".join([*out, _IDENTIFIERS.sub(mask, text[last:])])
