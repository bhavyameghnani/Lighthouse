"""Morning brief: queued items, price moves and proposals, on one phone screen."""

import asyncio
import logging

from sentinel import portfolio, scout, store
from sentinel.config import Settings
from sentinel.governance import GovernanceError, check_stop, connect
from sentinel.ingest import read_holdings
from sentinel.jobs import sector_watch
from sentinel.jobs.alert import Draft, Line, Source, holdings_source, render, verify, write
from sentinel.prices import get_move

log = logging.getLogger(__name__)
MAX_ITEMS = 12
ALWAYS_SHOWN = ("admin", "watch", "unconfirmed alert", "unsorted news")  # not left to a model


async def price_source(settings: Settings) -> Source:
    def moves() -> list[str]:
        rows = []
        for h in read_holdings(settings):
            if not h.is_market(h.kind):
                continue
            move = get_move(settings, h.ticker)
            rows.append(
                f"{h.name} ({h.weight}% of the portfolio) moved {move.daily_pct:+}% on "
                f"{move.as_of} and {move.weekly_pct:+}% over five sessions."
                if move else f"No price was available for {h.name}."
            )
        return rows

    return Source(id="prices", text="\n".join(await asyncio.to_thread(moves)) or "No prices.")


async def main_part(settings: Settings, task: str, sources: list[Source]) -> Draft | None:
    return await verify(settings, await write(settings, "morning_brief", task, sources), sources)


async def sector_part(
    settings: Settings, items: list[dict[str, str]]
) -> tuple[list[sector_watch.Section], list[Source]]:
    """The brief still goes out when this part fails."""
    try:
        chosen = await asyncio.to_thread(sector_watch.choose, settings, items)
        return await sector_watch.build(settings, chosen)
    except Exception as error:
        log.warning("no sector section (%s)", type(error).__name__)
        return [], []


async def run(settings: Settings) -> str:
    from sentinel.telegram_bot import send, send_proposal

    check_stop(settings)
    try:
        await asyncio.to_thread(portfolio.refresh, settings)
    except Exception as error:  # yesterday's weights are good enough for a brief
        log.warning("weights not refreshed (%s)", type(error).__name__)
    try:
        await asyncio.to_thread(scout.sync, settings)
    except GovernanceError:
        raise
    except Exception as error:  # the scout is an extra; the brief goes out without it
        log.warning("scout findings not used (%s)", type(error).__name__)
    items = scout.with_passages(settings, store.queued(settings))
    fixed = [x for x in items if x["kind"] in ALWAYS_SHOWN]
    news = [x for x in items if x["kind"] not in (*ALWAYS_SHOWN, "sector")]
    sector_news = [x for x in items if x["kind"] == "sector"]
    sources = [
        Source(id=f"item{i}", text=f"{x['kind']}: {x['text']}", url=x["url"])
        for i, x in enumerate(news[:MAX_ITEMS], start=1)
    ]
    sources += [holdings_source(settings), await price_source(settings)]
    title = f"Morning brief, {store.today(settings)}"
    task = (
        f"Write the morning brief with the title '{title}'. At most 7 lines and 110 words, most "
        "important first. Cover only items "
        "that matter to these holdings, skipping opinion and duplicates. Use one line for how the "
        "holdings moved. If nothing matters, say so in one line."
    )
    draft, (sections, sector_sources) = await asyncio.gather(
        main_part(settings, task, sources), sector_part(settings, sector_news)
    )
    nothing = Line(text="Nothing else could be confirmed for today's brief.", source_ids=[])
    draft = draft or Draft(title=title, lines=[nothing], question=None)
    if sections:
        sections[0] = (f"SECTOR WATCH\n{sections[0][0]}", sections[0][1])
    text = render(draft, sources + sector_sources, title, sections)
    if fixed:
        notes = [f"• {x['text']}" + (f"\n  {x['url']}" if x["url"] else "") for x in fixed]
        text = "\n".join(["Please note:", *notes, "", text])
    check_stop(settings)
    sent = await send(settings, text)
    if not sent:
        return "brief not sent; items kept for next time"
    store.mark_used(settings, [x["key"] for x in items])
    with connect(settings) as db:
        proposals = db.execute(
            "SELECT id, name, value, reason FROM proposals WHERE status = 'new'"
        ).fetchall()
    for number, name, value, reason in proposals:
        if await send_proposal(settings, number, name, value, reason):
            with connect(settings) as db:
                db.execute("UPDATE proposals SET status = 'asked' WHERE id = ?", (number,))
    return f"brief sent from {len(items)} queued items"
