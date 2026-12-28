"""Run jobs one at a time, on demand or on the schedule in config.yaml."""

import asyncio
import fcntl
import importlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from sentinel import store
from sentinel.config import Settings, get_settings
from sentinel.governance import StopRequested, check_stop

log = logging.getLogger(__name__)

JOBS = {  # job name: schedule name in config.yaml
    "news": "news_poll", "heartbeat": "heartbeat", "brief": "morning_brief",
    "weekly": "weekly_review", "monthly": "monthly_admin", "dreaming": "dreaming",
}
CATCH_UP_SECONDS = {"news": 300, "heartbeat": 600}  # others may start up to 3 hours late
WEEKDAYS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat", "sun")


@asynccontextmanager
async def _exclusive(settings: Settings) -> AsyncIterator[None]:
    """Allow one job at a time, including jobs started from another terminal."""
    path = settings.root / "data" / "sentinel.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(1)
        yield


async def _poll_news(settings: Settings) -> str:
    from sentinel import scout
    from sentinel.news import poll

    result = f"{len(await asyncio.to_thread(poll, settings))} new headlines"
    if settings.scout.enabled:
        result += f"; scout: {await asyncio.to_thread(scout.sync, settings)}"
    return result


async def run_job(name: str) -> str:
    """Run one job and record the outcome. Errors are logged, never raised."""
    settings = get_settings()
    try:
        check_stop(settings)
        # Polling is quick and uses no model, so it need not wait for a long job.
        if name == "news":
            result = await _poll_news(settings)
        else:
            async with _exclusive(settings):
                result = await importlib.import_module(f"sentinel.jobs.{name}").run(settings)
    except StopRequested:
        result = "stopped: the STOP file is present"
    except Exception as error:
        log.exception("job %s failed", name)
        result = f"failed: {type(error).__name__}"
    store.log_run(settings, name, result)
    log.info("%s: %s", name, result)
    return result


def cron_trigger(expression: str, timezone: str) -> CronTrigger:
    """Standard cron, where Sunday is 0. APScheduler counts from Monday, so use day names."""
    minute, hour, day, month, weekday = expression.split()
    names = []
    for part in weekday.split(","):
        if part == "*":
            names.append("*")
            continue
        first, _, last = part.partition("-")
        start, end = int(first), int(last or first)
        names += [WEEKDAYS[d] for d in range(start, end + 1)]
    return CronTrigger(
        minute=minute, hour=hour, day=day, month=month, day_of_week=",".join(names),
        timezone=timezone,
    )


def build_scheduler(settings: Settings) -> AsyncIOScheduler:
    schedules = settings.schedules.model_dump()
    timezone = settings.schedules.timezone
    scheduler = AsyncIOScheduler(timezone=timezone)
    for name, key in JOBS.items():
        scheduler.add_job(
            run_job, cron_trigger(schedules[key], timezone), args=[name], id=name,
            coalesce=True, max_instances=1,
            misfire_grace_time=CATCH_UP_SECONDS.get(name, 3 * 3600),
        )
    return scheduler
