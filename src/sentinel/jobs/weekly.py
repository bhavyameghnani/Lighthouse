"""Sunday review: allocation drift, goals, active watches and Sentinel's own metrics."""

import re

from sentinel import store
from sentinel.config import Settings
from sentinel.governance import check_stop, month_spend
from sentinel.ingest import read_holdings
from sentinel.jobs.alert import Source, compose

BUCKETS = {"equities": "equity", "fixed income": "fixed income", "cash": "cash", "gold": "gold"}


def drift(settings: Settings) -> str:
    """Compare holdings with the target allocation table in goals.md."""
    actual: dict[str, float] = {}
    for h in read_holdings(settings):
        actual[h.asset_class] = actual.get(h.asset_class, 0) + h.weight
    rows = [f"{name} is {share:.1f}% of the portfolio." for name, share in actual.items()]
    path = settings.root / "memories/user/goals.md"
    text = path.read_text() if path.exists() else ""
    section = text.partition("## Target allocation")[2].split("\n## ")[0]
    targets = re.findall(
        r"^\|\s*([^|]+?)\s*\|\s*(\d+(?:\.\d+)?)\s*%?\s*\|\s*±?\s*(\d+(?:\.\d+)?)", section, re.M
    )
    for bucket, target, tolerance in targets:
        share = actual.get(BUCKETS.get(bucket.lower(), bucket.lower()), 0)
        gap = share - float(target)
        state = "outside" if abs(gap) > float(tolerance) else "within"
        rows.append(
            f"{bucket}: {share:.1f}% against a target of {target}%, a gap of {gap:+.1f} points, "
            f"{state} the ±{tolerance} tolerance."
        )
    if not targets:
        rows.append("No target allocation is set in goals.md, so drift cannot be measured.")
    return "\n".join(rows)


def metrics(settings: Settings) -> str:
    rows = []
    for days in (7, 30):
        r = store.feedback_rates(settings, days)
        rated = r["up"] + r["down"] + r["mute"]
        useful = f"{100 * r['up'] / rated:.0f}% useful" if rated else "no feedback yet"
        rows.append(
            f"Last {days} days: {r['sent']} alerts sent, {rated} rated, {useful}, "
            f"{r['down'] + r['mute']} marked as noise or muted."
        )
    rows.append(f"Estimated Bedrock spend this month: ${month_spend(settings):.2f}.")
    return "\n".join(rows)


async def run(settings: Settings) -> str:
    from sentinel.telegram_bot import send

    check_stop(settings)
    watching = [f"Watching {t} until {until}: {why}." for t, why, _, until in store.watches(settings)]
    sources = [
        Source(id="allocation", text=drift(settings)),
        Source(id="metrics", text=metrics(settings)),
        Source(id="watches", text="\n".join(watching) or "There are no active watches."),
    ]
    title = f"Sunday review, {store.today(settings)}"
    task = (
        f"Write the weekly review with the title '{title}', in at most 8 lines: allocation "
        "against target, then active watches, then how useful Sentinel's alerts were."
    )
    text = await compose(settings, "morning_brief", task, sources, title)
    facts = "\n\n".join([title, *(s.text for s in sources)])  # computed here, so safe to send
    return "review sent" if await send(settings, text or facts) else "review not sent"
