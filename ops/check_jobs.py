"""Phase 5 live check: run every job with real models in a temporary copy of the project.

Two INVENTED headlines exercise the alert path. Messages are printed, not sent.
"""

import asyncio
import logging
import os
import shutil
import tempfile
import time
from datetime import date, timedelta
from pathlib import Path

from sentinel import store, telegram_bot
from sentinel.config import get_settings
from sentinel.governance import connect, month_spend
from sentinel.jobs import alert, brief, dreaming, heartbeat, monthly, weekly
from sentinel.memory import search_events
from sentinel.news import NewsItem, save_new

INVENTED = [
    ("https://example.com/invented-1",
     "SEBI bars Examplia Mutual Fund from launching new schemes for six months",
     "The regulator cited front-running by two dealers. Existing schemes are not affected and "
     "investors can still redeem, SEBI said in an order on Sunday."),
    ("https://example.com/invented-2", "Mutual fund SIP inflows touch a record in November",
     "Monthly SIP inflows rose to a record, AMFI data showed."),
]


async def show(settings, text, alert_id=None):
    print(f"\n--- message ({len(text)} characters) ---\n{text}\n---", flush=True)
    return True


async def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    real = get_settings()
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        shutil.copytree(real.root / "memories", root / "memories")
        (root / "data").mkdir()
        for name in ("AGENTS.md", "config.yaml", "data/holdings.csv"):
            shutil.copy(real.root / name, root / name)
        settings = real.model_copy(update={"root": root, "shadow_mode": False})
        due = date.fromisoformat(store.today(settings)) + timedelta(days=6)
        goals = root / "memories/user/goals.md"
        goals.write_text(goals.read_text() + f"| Invented car insurance | {due} | yearly |\n")
        telegram_bot.send = show
        alert.may_alert = lambda *_: True  # ignore quiet hours so the check works at any time

        now = store.now_utc().isoformat()
        save_new(settings, [
            NewsItem(url=u, title=t, summary=s, source="Invented Wire", published=now)
            for u, t, s in INVENTED
        ])

        async def timed(name, job):
            start = time.time()
            print(f"\n=== {name}: {await job.run(settings)} ({time.time() - start:.0f}s)", flush=True)

        await timed("heartbeat", heartbeat)
        await timed("heartbeat again", heartbeat)
        await asyncio.gather(timed("brief", brief), timed("weekly", weekly),
                             timed("monthly", monthly))
        with connect(settings) as db:
            [(alert_id, topic)] = db.execute("SELECT id, topic FROM alerts").fetchall()
            for i in range(2):  # two more alerts of the same kind, so three taps make a pattern
                db.execute(f"INSERT INTO alerts SELECT 'copy{i}', ts, ticker, topic, score, text, "
                           "sources, verifier_ok FROM alerts WHERE id = ?", (alert_id,))
        for key in (alert_id, "copy0", "copy1"):
            store.record_feedback(settings, key, "down")
        before = heartbeat.learned_rules(settings)
        await timed("dreaming", dreaming)
        assert "AWS_ACCESS_KEY_ID" not in os.environ, "a library loaded .env"
        found = await search_events(settings, "Examplia Mutual Fund penalty", top_k=1)
        print("memory search after dreaming:", found)
        print("learned rules before:", before, "after:", heartbeat.learned_rules(settings))
        for name in ("agent/security_narratives.md", "agent/lessons.md", "agent/metrics.md"):
            path = root / "memories" / name
            print(f"\n[{name}]\n{path.read_text() if path.exists() else '(not written)'}")
        print(f"cost of this check: ${month_spend(settings):.5f}, alert topic: {topic}")


asyncio.run(main())
