import re
from datetime import date, timedelta

import pytest

from sentinel import store
from sentinel.governance import StopRequested, connect
from sentinel.jobs import alert, brief, dreaming, heartbeat, monthly, weekly
from sentinel.jobs.alert import Candidate, Draft, Evidence, Line, Source, Verdict, Verdicts
from sentinel.jobs.heartbeat import Triage
from sentinel.models import IncompleteReply
from sentinel.news import NewsItem, save_new
from sentinel.prices import Move

class SimulatedCrash(BaseException):
    """Not an Exception, so no handler can swallow it, like a killed process."""


NEWS = Source(id="news1", url="https://x.com/a", text="Wire: SEBI bars Examplia fund manager for 6 months")


@pytest.fixture
def world(settings, monkeypatch):
    """Settings with one holding, no network, and a fake model that approves honest quotes."""
    settings.shadow_mode = False
    settings.aliases, settings.themes = {"EXAMPLMC": ["Examplia Mutual Fund"]}, {"Rates": ["repo rate"]}
    (settings.root / "AGENTS.md").write_text("rules")
    (settings.root / "data/holdings.csv").write_text(
        "ticker,name,weight,asset_class\nEXAMPLMC,Examplia Mid Cap Fund,100,equity\n"
    )
    settings_sent = []
    replies = {
        Triage: Triage(reason="r", event_type="fraud_or_regulatory_action", about_target=True,
                       same_story_as=None),
        Draft: Draft(title="SEBI bars manager", question=None,
                     lines=[Line(text="SEBI barred the manager.", source_ids=["news1"])]),
        Verdicts: Verdicts(verdicts=[
            Verdict(claim=i, supported=True, advice=False,
                    evidence=[Evidence(source_id="news1", quote="SEBI bars Examplia")])
            for i in (0, 1)]),
    }

    async def fake_ask(_, job, schema, system, prompt):
        return replies[schema]

    async def fake_send(_, text, alert_id=None):
        settings_sent.append((text, alert_id))
        return True

    async def no_memory(*_, **__):
        return []

    for module in (alert, heartbeat):
        monkeypatch.setattr(module, "ask", fake_ask)
        monkeypatch.setattr(module, "search_events", no_memory)
    monkeypatch.setattr("sentinel.telegram_bot.send", fake_send)
    monkeypatch.setattr(alert, "may_alert", lambda *_: True)
    for module in (heartbeat, brief):
        monkeypatch.setattr(module, "get_move", lambda *_: None)
    return settings, replies, settings_sent


def headline(title="SEBI bars Examplia Mutual Fund manager", url="https://x.com/a") -> NewsItem:
    return NewsItem(url=url, title=title, summary="SEBI bars Examplia", source="Wire",
                    published=store.now_utc().isoformat())


def candidate(key="k") -> Candidate:
    return Candidate(key=key, targets=["EXAMPLMC"], topic="price_move", score=2, headline="H",
                     sources=[NEWS])


# --- verifier ---


async def check(world, claims, verdicts):
    settings, replies, _ = world
    replies[Verdicts] = Verdicts(verdicts=verdicts)
    draft = Draft(title="T", question=None, lines=[Line(text=c, source_ids=[]) for c in claims])
    return await alert.verify(settings, draft, [NEWS])


def verdict(claim, quote="SEBI bars Examplia", supported=True, advice=False, source="news1"):
    return Verdict(claim=claim, supported=supported, advice=advice,
                   evidence=[Evidence(source_id=source, quote=quote)])


async def test_verifier_drops_unproven_lines(world):
    result = await check(world, ["ok", "invented quote", "advice", "wrong source", "unsupported"], [
        verdict(1), verdict(2, quote="fund lost 40%"), verdict(3, advice=True),
        verdict(4, source="news9"), verdict(5, supported=False),
    ])
    assert [line.text for line in result.lines] == ["ok"]
    assert result.title == ""  # no verdict was given for the title
    assert "https://x.com/a" in alert.render(result, [NEWS], "fallback")


async def test_verifier_rejects_everything(world):
    assert await check(world, ["a"], []) is None


async def test_long_drafts_are_checked_in_groups(world, monkeypatch):
    calls = []

    async def fake(_, job, schema, system, prompt):
        claims = [int(n) for n in re.findall(r"^(\d+): ", prompt, re.M)]
        calls.append(claims)
        if 3 in claims:
            raise IncompleteReply
        return Verdicts(verdicts=[verdict(n) for n in claims])

    monkeypatch.setattr(alert, "ask", fake)
    result = await check(world, [f"c{i}" for i in range(1, 8)], [])
    assert calls == [[0, 1, 2], [3, 4, 5], [6, 7]]
    assert [line.text for line in result.lines] == ["c1", "c2", "c6", "c7"]  # unproven ones go


# --- alerts ---


async def test_alert_sent_once(world):
    settings, _, sent = world
    assert await alert.raise_alert(settings, candidate()) == "sent"
    assert await alert.raise_alert(settings, candidate()) == "duplicate"
    assert len(sent) == 1 and sent[0][1] == store.make_id("k")


async def test_rejected_alert_is_not_sent(world):
    settings, replies, sent = world
    replies[Verdicts] = Verdicts(verdicts=[])
    assert await alert.raise_alert(settings, candidate()) == "rejected"
    assert sent == []


async def test_shadow_mode_logs_only(world):
    settings, _, sent = world
    settings.shadow_mode = True
    assert await alert.raise_alert(settings, candidate()) == "shadow"
    assert sent == []


async def test_capped_alert_goes_to_brief(world, monkeypatch):
    settings, _, sent = world
    monkeypatch.setattr(alert, "may_alert", lambda *_: False)
    assert await alert.raise_alert(settings, candidate()) == "queued"
    assert sent == [] and store.queued(settings)[0]["url"] == "https://x.com/a"


async def test_crash_while_sending_moves_alert_to_brief(world, monkeypatch):
    settings, _, _ = world

    async def crash(*_, **__):
        raise SimulatedCrash

    monkeypatch.setattr("sentinel.telegram_bot.send", crash)
    with pytest.raises(SimulatedCrash):
        await alert.raise_alert(settings, candidate())
    alert.recover_unsent(settings)
    alert.recover_unsent(settings)
    assert len(store.queued(settings)) == 1


async def test_agent_alerts_need_collected_sources(world):
    settings, _, _ = world
    with pytest.raises(ValueError):
        await alert.alert_from_urls(settings, "t", ["https://made.up"])
    save_new(settings, [headline()])
    assert await alert.alert_from_urls(settings, "t", ["https://x.com/a"]) == "Alert result: sent"


# --- heartbeat ---


async def test_heartbeat_quiet_without_matches(world):
    settings, _, sent = world
    save_new(settings, [headline("Cricket final today").model_copy(update={"summary": ""})])
    assert (await heartbeat.run(settings)).startswith("HEARTBEAT_OK")
    assert sent == [] and store.untriaged(settings) == []


async def test_heartbeat_escalates_once(world):
    settings, _, sent = world
    save_new(settings, [headline()])
    assert "escalated 1" in await heartbeat.run(settings)
    assert (await heartbeat.run(settings)).startswith("HEARTBEAT_OK")
    assert len(sent) == 1


async def test_heartbeat_skips_muted_and_old(world):
    settings, _, sent = world
    store.mute(settings, "EXAMPLMC")
    save_new(settings, [headline()])
    await heartbeat.run(settings)
    old = headline("Examplia Mutual Fund old", "https://x.com/b").model_copy(
        update={"published": "2020-01-01T00:00:00+00:00", "summary": ""})
    with connect(settings) as db:
        db.execute("DELETE FROM mutes")
    save_new(settings, [old])
    await heartbeat.run(settings)
    assert sent == []


async def test_failed_triage_goes_to_brief(world, monkeypatch):
    settings, _, _ = world

    async def fail(*_):
        raise TimeoutError

    monkeypatch.setattr(heartbeat, "ask", fail)
    save_new(settings, [headline()])
    await heartbeat.run(settings)
    assert [q["kind"] for q in store.queued(settings)] == ["unsorted news"]
    assert store.untriaged(settings) == []


@pytest.mark.parametrize(
    ("close", "earlier_score", "kept"), [(0.9, 3, 0), (0.5, 3, None), (0.9, 1, None)]
)
async def test_duplicates_need_similar_titles(world, monkeypatch, close, earlier_score, kept):
    settings, replies, _ = world
    (settings.root / "memories/user/preferences.md").touch()
    replies[Triage] = triage(same=0)

    async def similarity(*_):
        return close

    monkeypatch.setattr(heartbeat, "similarity", similarity)
    result = await heartbeat.triage_item(settings, headline(), ["EXAMPLMC"], [("earlier story", earlier_score)])
    assert result.same_story_as == kept


async def test_stop_halts_heartbeat(world):
    settings, _, _ = world
    (settings.root / "STOP").touch()
    with pytest.raises(StopRequested):
        await heartbeat.run(settings)


def triage(event="fraud_or_regulatory_action", about=True, same=None) -> Triage:
    return Triage(reason="", event_type=event, about_target=about, same_story_as=same)


@pytest.mark.parametrize(
    ("result", "targets", "learned", "score"),
    [
        (triage(), ["H"], {}, 3),
        (triage(), ["Theme"], {}, 2),
        (triage(about=False), ["H"], {}, 1),
        (triage(same=0), ["H"], {}, 0),
        (triage(), ["H"], {"fraud_or_regulatory_action": 1}, 2),
        (triage("price_target"), ["H"], {"H": 1}, 0),
    ],
)
def test_scores(result, targets, learned, score):
    assert heartbeat.final_score(result, "Title", targets, {"H"}, learned) == score


@pytest.mark.parametrize(
    ("title", "score"),
    [("Nifty up 0.4%", 1), ("Nifty sinks 4.1%", 2), ("RBI cuts repo rate to 1.5%", 2), ("Crash?", 1),
     ("Sensex settles 340 pts higher, Nifty above 25,350", 1), ("Sensex plunges 2,900 points", 2),
     ("Sensex settles 340 pts higher; Adani Ports, DRL rise 2%", 1),
     ("Sensex plunges 2,900 points; IT index slips 1%", 2), ("Midcaps crash in worst day", 2),
     ("India's decade-long winning run at risk as AI hedge fades", 1)],
)
def test_small_moves_and_questions_are_capped(title, score):
    result = triage("large_sector_or_rate_move")
    assert heartbeat.final_score(result, title, ["Theme"], set(), {}) == score


async def test_price_move_alerts_once(world, monkeypatch):
    settings, replies, sent = world
    replies[Verdicts] = Verdicts(verdicts=[verdict(1, quote="moved -5.0%", source="price")])
    big = Move(ticker="EXAMPLMC", as_of="2026-12-24", daily_pct=-5.0, weekly_pct=-10.1)
    calm = big.model_copy(update={"as_of": "2026-12-28", "daily_pct": 0.1})  # weekly still high
    for move in (big, big, calm):
        monkeypatch.setattr(heartbeat, "get_move", lambda *_, m=move: m)
        await heartbeat.run(settings)
    assert len(sent) == 1
    assert sent[0][0].startswith("Examplia Mid Cap Fund moved -5.0% in one day and -10.1%")


@pytest.mark.parametrize(
    ("due", "repeats", "expected"),
    [
        ("2027-01-05", "", date(2027, 1, 5)),
        ("2026-01-05", "", None),
        ("2020-02-29", "yearly", date(2027, 2, 28)),
        ("2026-01-31", "monthly", date(2027, 1, 31)),
        ("soon", "monthly", None),
    ],
)
def test_next_due(due, repeats, expected):
    assert heartbeat.next_due(due, repeats, date(2027, 1, 1)) == expected


async def test_admin_deadline_queued_once(world):
    settings, _, _ = world
    due = date.fromisoformat(store.today(settings)) + timedelta(days=5)
    (settings.root / "memories/user/goals.md").write_text(
        "## Money admin calendar\n| Item | Due | Repeats |\n|---|---|---|\n"
        f"| Car insurance | {due} | yearly |\n| e.g. card bill | | monthly |\n"
    )
    await heartbeat.run(settings)
    await heartbeat.run(settings)
    assert [q["text"] for q in store.queued(settings)] == [f"Car insurance is due on {due}."]
    assert await monthly.run(settings) == "1 items sent"


# --- brief, weekly, dreaming ---


async def test_brief_keeps_items_until_sent(world, monkeypatch):
    settings, _, sent = world
    store.enqueue(settings, "a", "news", 1, "SEBI bars Examplia", "https://x.com/a")

    async def fail(*_, **__):
        return False

    with monkeypatch.context() as m:
        m.setattr("sentinel.telegram_bot.send", fail)
        await brief.run(settings)
        assert len(store.queued(settings)) == 1
    assert "sent" in await brief.run(settings)
    assert store.queued(settings) == [] and len(sent) == 1


async def test_brief_always_shows_deadlines(world):
    """Even when the model leaves them out, or nothing it wrote passes the verifier."""
    settings, replies, sent = world
    replies[Verdicts] = Verdicts(verdicts=[])
    store.enqueue(settings, "a", "admin", 1, "Car insurance is due on 2027-01-02.")
    await brief.run(settings)
    assert "Car insurance is due on 2027-01-02." in sent[0][0]


def test_drift(world):
    settings, _, _ = world
    (settings.root / "memories/user/goals.md").write_text(
        "## Target allocation\n| Bucket | Target % | Drift tolerance |\n|---|---|---|\n"
        "| Equities | 80 | ±5 |\n| Cash | 0 | ±3 |\n"
    )
    text = weekly.drift(settings)
    assert "+20.0 points, outside" in text and "Cash: 0.0%" in text


async def test_feedback_lowers_later_scores(world):
    """The before/after check: three 👎 on a topic make the next one score lower."""
    settings, _, _ = world
    for i in range(3):
        await alert.raise_alert(settings, candidate(f"k{i}"))
        if i == 2:
            dreaming.learn_feedback(settings)
            assert heartbeat.learned_rules(settings) == {}  # two taps are not a pattern
        store.record_feedback(settings, store.make_id(f"k{i}"), "down")
    dreaming.learn_feedback(settings)
    assert heartbeat.learned_rules(settings) == {"price_move": 1, "EXAMPLMC": 1}


def test_watch_limits_and_file(world):
    settings, _, _ = world
    with pytest.raises(ValueError):
        store.add_watch(settings, "TCS results", "x", 31)
    store.add_watch(settings, "TCS results", "earnings", 5)
    text = (settings.root / "memories/agent/watchlist.md").read_text()
    assert "| TCS results | earnings |" in text
    assert store.watchlist_topics(settings) == []


async def test_dreaming_continues_after_a_failed_step(world, monkeypatch):
    settings, _, _ = world

    async def boom(_):
        raise RuntimeError

    monkeypatch.setattr(dreaming, "update_narratives", boom)
    result = await dreaming.run(settings)
    assert result.startswith("failed") and "metrics: updated" in result
