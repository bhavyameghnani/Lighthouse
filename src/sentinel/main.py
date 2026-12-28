"""Command line and long-running process.

sentinel                    start the bot and the scheduler
sentinel run <job>          run one job now: news, heartbeat, brief, weekly, monthly, dreaming
sentinel web                open the admin UI on this Mac
sentinel scout              run the market scout on this Mac (Managed Agents beta)
sentinel scout now          ask the running scout for a scan
sentinel ingest             rebuild holdings.csv from data/inbox/
sentinel ask "<question>"   one agent turn in the terminal
sentinel resume             finish an agent turn that was interrupted
sentinel status             show the same text as /status
"""

import asyncio
import logging
import signal
import sys
from datetime import timedelta

from sentinel import store, telegram_bot
from sentinel.config import Settings, get_settings
from sentinel.governance import connect
from sentinel.scheduler import JOBS, build_scheduler, run_job

log = logging.getLogger("sentinel")
TERMINAL_THREAD = "terminal"


def _recently_started(settings: Settings) -> bool:
    """Avoid a message per restart if the process is crash-looping."""
    since = (store.now_utc() - timedelta(minutes=10)).isoformat()
    with connect(settings) as db:
        query = "SELECT 1 FROM runs WHERE job = 'start' AND ts > ?"
        return db.execute(query, (since,)).fetchone() is not None


async def serve() -> None:
    settings = get_settings()
    stopping = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stopping.set)
    scheduler = build_scheduler(settings)
    scheduler.start()
    app = telegram_bot.build_app() if telegram_bot.is_configured() else None
    try:
        if app and app.updater:
            await app.initialize()
            await app.start()
            await app.updater.start_polling(allowed_updates=["message", "callback_query"])
            if not _recently_started(settings):
                await telegram_bot._send(await telegram_bot.status(settings, []), [])
        else:
            log.warning("Telegram is not set up in .env; running the scheduler only")
        store.log_run(settings, "start", "ok")
        log.info("Sentinel is running")
        await stopping.wait()
        log.info("shutting down")
    finally:
        scheduler.shutdown(wait=False)
        if app and app.updater:
            if app.updater.running:
                await app.updater.stop()
            if app.running:
                await app.stop()
            await app.shutdown()


async def command(args: list[str]) -> str:
    settings = get_settings()
    match args:
        case ["run", job] if job in JOBS:
            return await run_job(job)
        case ["ingest"]:
            from sentinel.ingest import ingest

            holdings, skipped = ingest(settings)
            rows = [f"{h.ticker:12} {h.weight:6.2f}%  {h.name}" for h in holdings]
            return "\n".join([*rows, *(f"skipped older file: {name}" for name in skipped)])
        case ["scout", "now"]:
            from sentinel.scout import scan_now

            return await asyncio.to_thread(scan_now, settings)
        case ["ask", question]:
            from sentinel.agent import run_turn

            return await run_turn(settings, TERMINAL_THREAD, question)
        case ["resume"]:
            from sentinel.agent import run_turn

            return await run_turn(settings, TERMINAL_THREAD, None)
        case ["status"]:
            return await telegram_bot.status(settings, [])
    raise SystemExit(__doc__)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # These log request URLs, and Telegram URLs contain the bot token.
    for name in ("httpx", "httpcore", "telegram", "apscheduler", "botocore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    args = sys.argv[1:]
    if not args:
        asyncio.run(serve())
        return
    if args == ["web"]:
        from sentinel.web.app import serve as serve_web

        serve_web(get_settings())
        return
    if args == ["scout"]:
        from sentinel.scout import serve as serve_scout

        raise SystemExit(serve_scout(get_settings()))
    result = asyncio.run(command(args))
    print(result)
    if result.startswith("failed"):
        raise SystemExit(1)
