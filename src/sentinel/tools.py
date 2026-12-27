"""The six tools the agent may use. Each one checks STOP and the allowlist first."""

from collections.abc import Awaitable, Callable
from datetime import timedelta

from langchain_core.tools import BaseTool, StructuredTool

from sentinel import store
from sentinel.config import Settings
from sentinel.governance import check_memory_write, check_stop, check_tool, connect
from sentinel.ingest import read_holdings as load_holdings
from sentinel.memory import search_events, write_memory as save_memory


def make_tools(settings: Settings) -> list[BaseTool]:
    async def fetch_news(topic: str, days: int = 3) -> str:
        """Search recently collected headlines. topic: words that must appear; '' for all."""
        since = (store.now_utc() - timedelta(days=min(max(days, 1), 30))).isoformat()
        with connect(settings) as db:
            rows = db.execute(
                "SELECT title, summary, source, url, COALESCE(published, fetched_at) AS day "
                "FROM news WHERE day >= ? AND instr(lower(title || ' ' || summary), lower(?)) "
                "ORDER BY day DESC LIMIT 15",
                (since, topic),
            ).fetchall()
        lines = [f"- [{day[:10]}] {t} ({src}) {url}\n  {s[:300]}" for t, s, src, url, day in rows]
        return untrusted("\n".join(lines) or "No matching headlines.")

    async def read_holdings() -> str:
        """List the owner's holdings with their portfolio weights."""
        rows = [
            f"{h.ticker}: {h.name}, {h.weight}% ({h.asset_class})" for h in load_holdings(settings)
        ]
        return "\n".join(rows) or "No holdings loaded."

    async def search_memory(query: str) -> str:
        """Search past events and alerts by meaning."""
        return untrusted("\n".join(await search_events(settings, query)) or "Nothing found.")

    async def write_memory(file: str, note: str) -> str:
        """Append one dated note to a memory file, for example file='agent/lessons.md'."""
        path = check_memory_write(settings, file)
        old = path.read_text().rstrip() + "\n" if path.exists() else ""
        save_memory(settings, file, f"{old}- [{store.today(settings)}] {' '.join(note.split())}\n")
        return f"Noted in {file}."

    async def schedule_watch(target: str, reason: str, days: int) -> str:
        """Watch a company or topic in the news for a number of days (at most 30)."""
        return f"Watching {target} until {store.add_watch(settings, target, reason, days)}."

    async def send_telegram(topic: str, source_urls: list[str]) -> str:
        """Propose an alert about collected headlines. It is written, verified and sent by the
        alert pipeline, which may hold it back. source_urls must come from fetch_news."""
        from sentinel.jobs.alert import alert_from_urls  # imported here: alert.py uses the store

        return await alert_from_urls(settings, topic, source_urls)

    functions: list[Callable[..., Awaitable[str]]] = [
        fetch_news, read_holdings, search_memory, write_memory, schedule_watch, send_telegram,
    ]
    return [_guarded(settings, f) for f in functions]


def untrusted(text: str) -> str:
    """Mark outside text so that instructions hidden in a headline are not followed."""
    clean = text.replace("<external>", "").replace("</external>", "")
    return f"<external>\n{clean}\n</external>"


def _guarded(settings: Settings, function: Callable[..., Awaitable[str]]) -> BaseTool:
    tool = StructuredTool.from_function(coroutine=function)
    original = tool.coroutine
    assert original is not None

    async def checked(**kwargs: object) -> str:
        check_stop(settings)
        check_tool(settings, tool.name)
        try:
            return await original(**kwargs)
        except ValueError as error:  # bad arguments: let the model correct itself
            return f"Error: {error}"

    tool.coroutine = checked
    return tool
