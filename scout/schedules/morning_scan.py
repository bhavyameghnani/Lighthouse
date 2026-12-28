"""One scan before Lighthouse writes its 08:30 brief."""

from managed_deepagents import define_schedule

schedule = define_schedule(
    cron="30 7 * * 1-5",
    timezone="Asia/Kolkata",
    prompt="Run the morning scan.",
)
