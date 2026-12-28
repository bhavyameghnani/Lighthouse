"""Owner-only Telegram bot: sends messages, records feedback, and takes a few commands."""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.error import TelegramError
from telegram.ext import (
    Application, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, ContextTypes,
    MessageHandler, TypeHandler, filters,
)

from sentinel import sectors, store
from sentinel.config import Settings, get_settings, secret
from sentinel.governance import alerts_today, check_stop, connect, month_spend
from sentinel.memory import search_events
from sentinel.prices import get_move

log = logging.getLogger(__name__)
SIGNALS = {"up": "👍 useful", "down": "👎 noise", "mute": "🔕 mute 7d", "explain": "❓ explain"}
Reply = Callable[[Settings, list[str]], Awaitable[str]]


def owner_chat() -> int | None:
    value = secret("TELEGRAM_CHAT_ID").strip()
    return int(value) if re.fullmatch(r"\d+", value) else None  # private chats only


def is_configured() -> bool:
    return bool(secret("TELEGRAM_BOT_TOKEN") and owner_chat())


async def _send(text: str, buttons: list[tuple[str, str]]) -> bool:
    chat = owner_chat()
    if not is_configured() or chat is None:
        log.warning("Telegram is not set up in .env; message not sent")
        return False
    keyboard = [[InlineKeyboardButton(label, callback_data=data) for label, data in buttons]]
    try:
        async with Bot(secret("TELEGRAM_BOT_TOKEN")) as bot:
            await bot.send_message(
                chat,
                text[:4096],
                reply_markup=InlineKeyboardMarkup(keyboard) if buttons else None,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
    except TelegramError as error:
        log.error("Telegram send failed (%s)", type(error).__name__)
        return False
    return True


async def send(settings: Settings, text: str, alert_id: str | None = None) -> bool:
    """Send to the owner. Alerts get feedback buttons. False if it was not delivered."""
    check_stop(settings)
    buttons = [(label, f"fb:{alert_id}:{s}") for s, label in SIGNALS.items()] if alert_id else []
    return await _send(text, buttons)


async def send_proposal(
    settings: Settings, number: int, name: str, value: float, reason: str
) -> bool:
    current = getattr(settings.thresholds, name)
    text = f"Proposed change: {name} from {current:g} to {value:g}\nWhy: {reason}"
    return await _send(text, [("Approve", f"prop:{number}:yes"), ("Decline", f"prop:{number}:no")])


# --- commands ---------------------------------------------------------------


async def status(settings: Settings, args: list[str]) -> str:
    paused = (settings.root / settings.governance.stop_file).exists()
    with connect(settings) as db:
        rows = db.execute(
            "SELECT job, MAX(ts), result FROM runs WHERE job != 'start' GROUP BY job"
        ).fetchall()
    lines = [
        f"Sentinel is {'PAUSED' if paused else 'running'}"
        + (" in shadow mode (alerts are logged, not sent)" if settings.shadow_mode else ""),
        f"Alerts today: {alerts_today(settings, store.now_utc())}",
        f"Queued for the next brief: {len(store.queued(settings))}",
        f"Active watches: {len(store.watches(settings))}",
        f"Bedrock this month (estimate): ${month_spend(settings):.2f} "
        f"of ${settings.governance.bedrock_monthly_budget_usd:.0f}",
        "", "Last runs (UTC):",
        *(f"{job}: {ts[:16].replace('T', ' ')} {result[:80]}" for job, ts, result in rows),
    ]
    return "\n".join(lines)


async def pause(settings: Settings, args: list[str]) -> str:
    (settings.root / settings.governance.stop_file).touch()
    return "Paused. No jobs will run until you send /resume."


async def resume(settings: Settings, args: list[str]) -> str:
    (settings.root / settings.governance.stop_file).unlink(missing_ok=True)
    return "Resumed."


async def watch(settings: Settings, args: list[str]) -> str:
    """/watch <target> <days> <reason>: the target may be several words."""
    at = next((i for i, a in enumerate(args) if i > 0 and a.isdigit()), None)
    if at is None or at == len(args) - 1:
        return "Use: /watch <target> <days> <reason>"
    target, reason = " ".join(args[:at]), " ".join(args[at + 1 :])
    try:
        until = store.add_watch(settings, target, reason, int(args[at]))
    except ValueError as error:
        return f"Not added: {error}"
    return f"Watching {target} until {until}."


async def brief(settings: Settings, args: list[str]) -> str:
    from sentinel.scheduler import run_job

    result = await run_job("brief")
    return "" if result.startswith("brief sent") else f"Brief: {result}"


def _latest(settings: Settings, target: str, count: int) -> list[str]:
    stories = store.recent_stories(settings, target, hours=72)[:count]
    return [f"  • {s['title']}\n    {s['url']}" for s in stories]


async def show_sectors(settings: Settings, args: list[str]) -> str:
    """Exposure and the latest headlines. Titles are shown as published, without a model."""
    known = sectors.exposure(settings)
    if not known.sectors:
        return "No sector data yet. It is collected at the next heartbeat."
    least = settings.thresholds.sector_min_pct
    lines = ["Your sectors, as a share of the portfolio:"]
    for name, share in known.sectors.items():
        lines.append(f"{name}: {share:.1f}%" + ("" if share >= least else " (not followed)"))
        lines += _latest(settings, sectors.SECTOR + name, 1)
    if known.uncovered:
        lines += ["", f"No sector data for: {', '.join(known.uncovered)}"]
    return "\n".join(lines)


async def show_watchlist(settings: Settings, args: list[str]) -> str:
    stocks = store.watched_stocks(settings)
    if not stocks:
        return "Your watchlist is empty. Add stocks in the admin UI: uv run sentinel web"
    moves = await asyncio.gather(
        *(asyncio.to_thread(get_move, settings, s.ticker) for s in stocks)
    )
    lines = []
    for stock, move in zip(stocks, moves, strict=True):
        change = (
            f"{move.daily_pct:+}% on {move.as_of}, {move.weekly_pct:+}% over five sessions"
            if move else "no price available"
        )
        lines += [f"{stock.name} ({stock.ticker}): {change}", *_latest(settings, stock.ticker, 2)]
    return "\n".join(lines)


async def show_help(settings: Settings, args: list[str]) -> str:
    return (
        "I send briefs and alerts, and understand these commands:\n"
        "/status - what I am doing\n"
        "/brief - send a brief now\n"
        "/sectors - what your funds hold, with the latest news\n"
        "/watchlist - the stocks you follow\n"
        "/watch <target> <days> <reason> - follow a topic, for example: "
        "/watch RBI policy 10 rate decision\n"
        "/pause - stop all jobs\n"
        "/resume - start them again"
    )


COMMANDS: dict[str, Reply] = {
    "start": show_help, "help": show_help,
    "status": status, "pause": pause, "resume": resume, "watch": watch, "brief": brief,
    "sectors": show_sectors, "watchlist": show_watchlist,
}


# --- button taps ------------------------------------------------------------


async def explain(settings: Settings, alert_id: str) -> str:
    """More detail on an alert, written and verified from its stored sources."""
    from sentinel.jobs.alert import Source, compose, holdings_source, news_source

    with connect(settings) as db:
        found = db.execute(
            "SELECT ticker, text, sources FROM alerts WHERE id = ?", (alert_id,)
        ).fetchone()
        links = found[2].split("\n") if found else []
        marks = ",".join("?" * len(links))
        news = db.execute(
            f"SELECT url, title, summary, source, published FROM news WHERE url IN ({marks})", links
        ).fetchall()
    if not found:
        return "I no longer have that alert."
    fields = ("url", "title", "summary", "source", "published")
    stories = [dict(zip(fields, row, strict=True)) for row in news]
    for target in found[0].split("|"):
        stories += store.recent_stories(settings, target, hours=24 * 7)[:4]
    unique = list({s["url"]: s for s in stories}.values())
    sources = [news_source(f"news{i}", s) for i, s in enumerate(unique, start=1)]
    past = await search_events(settings, found[1][:300])
    sources += [Source(id=f"past{i}", text=t) for i, t in enumerate(past, start=1)]
    sources += [Source(id="alert", text=found[1]), holdings_source(settings)]
    task = (
        "The owner asked for more detail on the alert in source 'alert'. In up to 8 lines, add "
        "background, related events and which holdings it touches. Do not repeat the alert."
    )
    text = await compose(settings, "alert_writing", task, sources, "More detail")
    return text or "I have no further confirmed detail on this."


def apply_proposal(settings: Settings, number: int, approved: bool) -> str:
    """Change one threshold in config.yaml after the owner approves it."""
    with connect(settings) as db:
        row = db.execute(
            "UPDATE proposals SET status = ? WHERE id = ? AND status IN ('new', 'asked') "
            "RETURNING name, value",
            ("approved" if approved else "declined", number),
        ).fetchone()
        if not row:
            return "That proposal was already handled."
        name, value = row
        if not approved:
            return f"Declined. {name} is unchanged."
        path = settings.root / "config.yaml"
        text, changed = re.subn(
            rf"^(  {re.escape(name)}: )[\d.]+", rf"\g<1>{value:g}", path.read_text(), flags=re.M
        )
        if changed != 1:
            raise RuntimeError(f"could not find {name} in config.yaml")
        path.write_text(text)
    get_settings.cache_clear()
    return f"Approved. {name} is now {value:g}."


async def handle_tap(settings: Settings, data: str) -> tuple[str, str]:
    """Process one button. Returns a short notice and an optional full reply."""
    kind, _, rest = data.partition(":")
    key, _, action = rest.partition(":")
    if kind == "fb" and action in SIGNALS:
        store.record_feedback(settings, key, action)
        reply = await explain(settings, key) if action == "explain" else ""
        return f"Recorded: {SIGNALS[action]}", reply
    if kind == "prop" and key.isdigit() and action in ("yes", "no"):
        return "Done", apply_proposal(settings, int(key), action == "yes")
    raise ValueError("unknown button")


# --- wiring -----------------------------------------------------------------


async def _reject_strangers(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs before every other handler; nothing from another chat or user gets past it."""
    owner = owner_chat()
    chat, user = update.effective_chat, update.effective_user
    if owner is None or not chat or not user or chat.id != owner or user.id != owner:
        log.warning("ignored a Telegram update from someone other than the owner")
        raise ApplicationHandlerStop


def _command(reply: Reply) -> Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[None]]:
    async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        text = await reply(get_settings(), context.args or [])
        if text and update.effective_message:
            await update.effective_message.reply_text(
                text[:4096], link_preview_options=LinkPreviewOptions(is_disabled=True)
            )

    return handler


async def _on_tap(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    await query.answer()  # at once, because an explanation can take a while
    try:
        notice, reply = await handle_tap(get_settings(), query.data or "")
    except Exception as error:
        log.exception("button failed")
        notice, reply = f"That did not work ({type(error).__name__}).", ""
    if update.effective_message:
        await update.effective_message.reply_text(
            (reply or notice)[:4096], link_preview_options=LinkPreviewOptions(is_disabled=True)
        )


def build_app() -> Application:
    # Concurrent updates keep /pause working while a brief or explanation is being written.
    app = (
        Application.builder().token(secret("TELEGRAM_BOT_TOKEN")).concurrent_updates(True)
    ).build()
    app.add_handler(TypeHandler(Update, _reject_strangers), group=-1)
    for name, reply in COMMANDS.items():
        app.add_handler(CommandHandler(name, _command(reply)))
    app.add_handler(MessageHandler(filters.ALL, _command(show_help)))  # anything else
    app.add_handler(CallbackQueryHandler(_on_tap))
    return app
