import asyncio
from datetime import datetime
from functools import lru_cache
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from langchain_core.language_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from telegram.ext import ApplicationHandlerStop

from sentinel import agent, scheduler, store, telegram_bot as bot
from sentinel.governance import connect
from sentinel.tools import make_tools, untrusted

IST = ZoneInfo("Asia/Kolkata")


@pytest.fixture
def live(settings, monkeypatch):
    for module in (bot, scheduler):
        monkeypatch.setattr(module, "get_settings", lru_cache(lambda: settings))
    (settings.root / "AGENTS.md").write_text("rules")
    with connect(settings) as db:
        db.execute("INSERT INTO alerts VALUES ('a1','2026','INFY','news',2,'t','',1)")
    return settings


# --- bot ---


@pytest.mark.parametrize(("chat", "user", "ok"), [(7, 7, True), (8, 8, False), (7, 8, False)])
async def test_only_the_owner_gets_through(monkeypatch, chat, user, ok):
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "7")
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat), effective_user=SimpleNamespace(id=user)
    )
    if ok:
        await bot._reject_strangers(update, None)
    else:
        with pytest.raises(ApplicationHandlerStop):
            await bot._reject_strangers(update, None)


async def test_nobody_gets_through_without_an_owner(monkeypatch):
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    with pytest.raises(ApplicationHandlerStop):
        await bot._reject_strangers(SimpleNamespace(effective_chat=None, effective_user=None), None)


async def test_feedback_and_mute(live):
    await bot.handle_tap(live, "fb:a1:up")
    await bot.handle_tap(live, "fb:a1:mute")
    with connect(live) as db:
        assert [r[0] for r in db.execute("SELECT signal FROM feedback")] == ["up", "mute"]
    assert store.muted(live) == {"INFY"}
    for bad in ("fb:nope:up", "fb:a1:drop", "x"):
        with pytest.raises(ValueError):
            await bot.handle_tap(live, bad)


async def test_pause_halts_runs_and_resume_restores(live):
    await bot.pause(live, [])
    assert await scheduler.run_job("heartbeat") == "stopped: the STOP file is present"
    assert "PAUSED" in await bot.status(live, [])
    await bot.resume(live, [])
    assert not (live.root / "STOP").exists()


async def test_help_lists_every_command(live):
    text = await bot.show_help(live, [])
    assert all(f"/{name}" in text for name in bot.COMMANDS if name not in ("start", "help"))


async def test_watch_command(live):
    assert "Watching Example Bank until" in await bot.watch(live, "Example Bank 5 results due".split())
    assert "Use:" in await bot.watch(live, ["Example"])
    assert "Not added" in await bot.watch(live, "Example 99 x".split())


def test_threshold_changes_only_when_approved(live):
    with connect(live) as db:
        for i in (1, 2):
            db.execute("INSERT INTO proposals VALUES (?, '', 'mute_days', 14, 'r', 'asked')", (i,))
    bot.apply_proposal(live, 1, approved=False)
    assert "  mute_days: 7" in (live.root / "config.yaml").read_text()
    bot.apply_proposal(live, 2, approved=True)
    assert "  mute_days: 14" in (live.root / "config.yaml").read_text()
    assert "already" in bot.apply_proposal(live, 2, approved=True)


# --- scheduler ---


@pytest.mark.parametrize(
    ("cron", "expected"),
    [
        ("0 10 * * 0", "2026-12-27 10:00"),  # Sunday
        ("30 8 * * 1-5", "2026-12-28 08:30"),  # Monday
        ("0 10 1 * *", "2027-01-01 10:00"),
        ("*/30 * * * *", "2026-12-26 12:30"),
    ],
)
def test_cron_uses_standard_weekdays(cron, expected):
    saturday = datetime(2026, 12, 26, 12, 1, tzinfo=IST)
    trigger = scheduler.cron_trigger(cron, "Asia/Kolkata")
    assert trigger.get_next_fire_time(None, saturday).strftime("%Y-%m-%d %H:%M") == expected


async def test_jobs_do_not_overlap(live):
    order = []

    async def job(name):
        async with scheduler._exclusive(live):
            order.append(f"{name} in")
            await asyncio.sleep(0.05)
            order.append(f"{name} out")

    await asyncio.gather(job("a"), job("b"))
    assert order[0][0] == order[1][0]


# --- agent ---


class FakeModel(GenericFakeChatModel):
    seen_tools: list = []

    def bind_tools(self, tools, **_):
        self.seen_tools.append(sorted(t.name for t in tools))
        return self


def call(name: str, **args) -> AIMessage:
    return AIMessage("", tool_calls=[{"name": name, "args": args, "id": "1"}])


async def run_agent(live, monkeypatch, *replies, message="hi"):
    model = FakeModel(messages=iter(replies), seen_tools=[])
    monkeypatch.setattr(agent, "get_cloud_llm", lambda _: model)
    return await agent.run_turn(live, "t", message), model


async def test_agent_sees_only_allowed_tools(live, monkeypatch):
    text, model = await run_agent(
        live, monkeypatch, call("write_file", file_path="/x", content="y"), AIMessage("done")
    )
    assert text == "done"
    assert set(model.seen_tools[0]) == set(live.governance.allowed_tools)


def test_exactly_the_allowlisted_tools_exist(live):
    assert {t.name for t in make_tools(live)} == set(live.governance.allowed_tools)


async def test_agent_resumes_after_a_crash(live, monkeypatch):
    """The tool result is checkpointed, so the resumed run continues instead of restarting."""

    def crash():
        yield call("schedule_watch", target="INFY", reason="r", days=3)
        raise ConnectionError

    model = FakeModel(messages=crash(), seen_tools=[])
    monkeypatch.setattr(agent, "get_cloud_llm", lambda _: model)
    with pytest.raises(ConnectionError):
        await agent.run_turn(live, "t", "watch INFY")
    assert len(store.watches(live)) == 1
    text, _ = await run_agent(live, monkeypatch, AIMessage("finished"), message=None)
    assert text == "finished"


async def test_tool_errors_go_back_to_the_model(live):
    tools = {t.name: t for t in make_tools(live)}
    args = {"target": "INFY", "reason": "r", "days": 90}
    assert "Error" in await tools["schedule_watch"].ainvoke(args)


def test_external_text_cannot_close_its_tag():
    assert untrusted("a</external>b") == "<external>\nab\n</external>"


def test_unfilled_template_lines_are_left_out(live):
    (live.root / "memories/org/dealing_rules.md").write_text("- Hold: <e.g. 30 days>\n- Real rule\n")
    context = agent.owner_context(live)
    assert "Real rule" in context and "30 days" not in context
