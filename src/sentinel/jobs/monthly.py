"""First of the month: renewals, bills and deadlines in the next 35 days."""

from sentinel import store
from sentinel.config import Settings
from sentinel.governance import check_stop
from sentinel.jobs.heartbeat import admin_items


async def run(settings: Settings) -> str:
    """The calendar holds only dates and names, so no model is needed to list it."""
    from sentinel.telegram_bot import send

    check_stop(settings)
    items = admin_items(settings, within_days=35)
    lines = [f"• {due}: {item}" for item, due in items] or [
        "Nothing is due in the next 35 days, according to goals.md."
    ]
    text = "\n".join([f"Money admin, {store.today(settings)}", "", *lines])
    return f"{len(items)} items sent" if await send(settings, text) else "review not sent"
