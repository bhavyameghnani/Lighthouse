"""The market scout: a Managed Agents (beta) project in scout/ that researches public news.

Traffic goes one way. Lighthouse sends the same fixed requests whatever the owner holds, fetches
every finding, and decides here which ones matter. If the scout is off or broken, nothing else is.
"""

import json
import logging
import os
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import AwareDatetime, BaseModel, Field, ValidationError, field_validator

from sentinel import sectors, store
from sentinel.config import Settings, secret
from sentinel.governance import check_stop, connect, redact
from sentinel.news import NewsItem, canonical_url, save_new

log = logging.getLogger(__name__)
ASSISTANT = "lighthouse-scout"
SEARCH = {"namespace_prefix": ["findings"], "limit": 100}
SCAN = {
    "assistant_id": ASSISTANT,
    "input": {"messages": [{"role": "user", "content": "Run the morning scan."}]},
}
# The beta's CLI cannot run from a path with a space in it, so it runs from a copy.
# The copy also holds the scout's memory and findings, in .mda/.
RUN_DIR = Path.home() / ".lighthouse-scout"
PASSED_ON = ("PATH", "HOME", "TMPDIR", "LANG")


class Finding(BaseModel):
    """One article. Its passages were copied from the page by code, not written by a model."""

    url: str = Field(max_length=1000)
    title: str = Field(min_length=1, max_length=400)
    summary: str = Field(max_length=1000)
    source: str = Field(max_length=200)
    published: AwareDatetime
    sector: str
    passages: list[str] = Field(min_length=1, max_length=4)
    saved_at: AwareDatetime

    @field_validator("url")
    @classmethod
    def web_address(cls, url: str) -> str:
        if urlsplit(url).scheme != "https":
            raise ValueError("not an https address")
        return canonical_url(url)

    @field_validator("passages")
    @classmethod
    def short(cls, passages: list[str]) -> list[str]:
        return [" ".join(redact(p).split())[:600] for p in passages]


def fetch(settings: Settings) -> list[Finding]:
    """Every recent finding. Malformed ones are dropped."""
    reply = httpx.post(f"{settings.scout.url}/store/items/search", json=SEARCH, timeout=10)
    reply.raise_for_status()
    oldest = store.now_utc() - timedelta(hours=settings.scout.max_age_hours)
    found = []
    for item in reply.json()["items"]:
        try:
            finding = Finding(**item["value"])
        except (KeyError, TypeError, ValidationError):
            log.warning("ignored a malformed scout finding")
            continue
        if finding.saved_at >= oldest:
            found.append(finding)
    return found


def _add_missed(settings: Settings, finding: Finding, followed: set[str]) -> bool:
    """Queue a story on a followed sector whose headline had none of our keywords."""
    from sentinel.jobs.heartbeat import learned_rules  # imported here: it needs this package's jobs

    target = sectors.SECTOR + finding.sector
    if finding.sector not in followed or target in store.muted(settings):
        return False
    if learned_rules(settings).get(target):
        return False
    with connect(settings) as db:
        row = db.execute(
            "SELECT event_type FROM triage WHERE url = ?", (finding.url,)
        ).fetchone()
    if not row or row[0] != "unmatched":  # triage comes first, and what it decided stands
        return False
    store.save_triage(settings, finding.url, [target], "notable_news", 1, "found by the scout")
    text = f"{finding.title}\n{finding.summary}".strip()
    return store.enqueue(settings, finding.url, "sector", 1, text, finding.url)


def sync(settings: Settings) -> str:
    """Bring in new findings. Uses no model. Never raises for a scout that is down."""
    if not settings.scout.enabled:
        return "off"
    check_stop(settings)
    try:
        findings = fetch(settings)
    except (httpx.HTTPError, json.JSONDecodeError, KeyError, TypeError) as error:
        log.warning("scout not reachable (%s)", type(error).__name__)
        return "not reachable"
    save_new(settings, [
        NewsItem(**f.model_dump(include={"url", "title", "summary", "source"}),
                 published=f.published.isoformat())
        for f in findings
    ])
    with connect(settings) as db:
        db.executemany(
            "INSERT OR REPLACE INTO scout_findings VALUES (?, ?, ?, ?)",
            [(f.url, f.saved_at.isoformat(), f.sector, json.dumps(f.passages)) for f in findings],
        )
    least = settings.thresholds.sector_min_pct
    followed = {n for n, share in sectors.exposure(settings).sectors.items() if share >= least}
    added = sum(_add_missed(settings, f, followed) for f in findings)
    return f"{len(findings)} findings, {added} added to the brief"


def with_passages(settings: Settings, items: list[dict[str, str]]) -> list[dict[str, str]]:
    """Add the article's own words to queued stories, so that the verifier has more to check."""
    if not settings.scout.enabled:
        return items
    with connect(settings) as db:
        found = dict(db.execute("SELECT url, passages FROM scout_findings").fetchall())
    return [
        x | {"text": "\n".join([x["text"], *json.loads(found[x["url"]])])}
        if x["url"] in found else x
        for x in items
    ]


# --- running it -------------------------------------------------------------


def environment(settings: Settings) -> dict[str, str]:
    """Only what the scout needs: no Telegram token, no LangSmith key, nothing about the owner."""
    cloud = settings.models.cloud
    env = {k: os.environ[k] for k in PASSED_ON if k in os.environ}
    keys = ("AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")
    env |= {k: value for k in keys if (value := secret(k))}
    return env | {
        "AWS_REGION": cloud.region,
        "BEDROCK_MODEL_ID": cloud.model_id,
        "LANGSMITH_TRACING": "false",
        "LANGGRAPH_CLI_NO_ANALYTICS": "1",
        "SCOUT_STOP_FILE": str(settings.root / settings.governance.stop_file),
        "SCOUT_LEDGER": str(settings.root / "data" / "scout_spend.json"),
        "SCOUT_MONTHLY_USD": str(settings.scout.monthly_budget_usd),
        "SCOUT_PRICE_INPUT": str(cloud.price_input),
        "SCOUT_PRICE_OUTPUT": str(cloud.price_output),
    }


def stage(settings: Settings, target: Path = RUN_DIR) -> Path:
    """Replace the project's files in the target, keeping its hidden folders: state and packages."""
    for old in target.glob("[!.]*"):
        shutil.rmtree(old) if old.is_dir() else old.unlink()
    skip = shutil.ignore_patterns(".*", "__pycache__", "tests")
    shutil.copytree(settings.root / "scout", target, ignore=skip, dirs_exist_ok=True)
    return target


def serve(settings: Settings) -> int:
    """Run the scout on this Mac until Ctrl-C. Nothing is deployed."""
    check_stop(settings)
    address = urlsplit(settings.scout.url)
    if address.hostname != "127.0.0.1":
        raise SystemExit("scout.url must be on 127.0.0.1 to run the scout here")
    command = ["uv", "run", "--no-dev", "mda", "dev", "--no-browser", "--no-reload",
               "--hostname", "127.0.0.1", "--port", str(address.port or 2024)]
    try:
        return subprocess.run(command, cwd=stage(settings), env=environment(settings)).returncode
    except KeyboardInterrupt:
        return 0


def scan_now(settings: Settings) -> str:
    """Ask a running scout for a scan, wait for it, and bring in what it found."""
    check_stop(settings)
    try:
        reply: Any = httpx.post(f"{settings.scout.url}/runs/wait", json=SCAN, timeout=300)
        reply.raise_for_status()
        result = reply.json()
    except httpx.HTTPError as error:
        return f"failed: scout not reachable ({type(error).__name__}); start it with 'sentinel scout'"
    if "__error__" in result:
        return f"failed: {result['__error__'].get('message', 'the scan ended with an error')}"
    return f"scan finished; {sync(settings)}"
