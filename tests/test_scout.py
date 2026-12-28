"""The scout client: what it sends, what it accepts, and that nothing depends on it."""

import json

import httpx
import pytest

from sentinel import portfolio, scout, sectors, store
from sentinel.governance import StopRequested
from sentinel.jobs import brief
from sentinel.portfolio import Asset
from test_brief_sectors import world  # noqa: F401  (a fixture)

PASSAGE = "Fictiva Bank said on Monday that its bad loans had doubled in a year."


def finding(name="a", sector="Financials", **changes):
    now = store.now_utc().isoformat()
    return {"url": f"https://x.com/{name}", "title": f"{name} story", "summary": "", "source": "Wire",
            "published": now, "sector": sector, "passages": [PASSAGE], "saved_at": now} | changes


@pytest.fixture
def server(monkeypatch):
    """A stand-in for the scout that records every request."""
    state = {"items": [], "requests": [], "error": None}

    def post(url, json, timeout):
        state["requests"].append((url, json))
        if state["error"]:
            raise state["error"]
        return httpx.Response(200, json={"items": [{"value": v} for v in state["items"]]},
                              request=httpx.Request("POST", url))

    monkeypatch.setattr(scout.httpx, "post", post)
    return state


def unmatched(settings, name="a"):
    store.save_triage(settings, f"https://x.com/{name}", [], "unmatched", 0, "")


async def test_the_brief_uses_the_articles_own_words(world, server):  # noqa: F811
    settings, prompts, sent = world
    settings.scout.enabled = True
    server["items"] = [finding()]
    unmatched(settings)
    await brief.run(settings)
    assert "Financials · 30% of your portfolio\n• a story [1]" in sent[0]
    assert any(PASSAGE in p for p in prompts)


async def test_requests_never_depend_on_the_portfolio(world, server):  # noqa: F811
    settings, _, _ = world
    settings.scout.enabled = True
    scout.sync(settings)
    portfolio.save_asset(settings, Asset(ticker="ZZTOP", name="Secretia Fund", value=99))
    store.add_watch(settings, "Secretia", "mine", 5)
    scout.sync(settings)
    scout.scan_now(settings)
    assert server["requests"][0] == server["requests"][1]
    sent = json.dumps(server["requests"])
    assert not any(word in sent for word in ("ZZTOP", "Secretia", "Examplia", "AAA", "Financials"))


def test_the_scout_process_gets_no_other_secrets(settings, monkeypatch):
    for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "LANGSMITH_API_KEY"):
        monkeypatch.setenv(name, "private")
    env = scout.environment(settings)
    assert "private" not in env.values() and env["LANGSMITH_TRACING"] == "false"


@pytest.mark.parametrize("error", [httpx.ConnectError("down"), httpx.ReadTimeout("slow")])
async def test_the_brief_goes_out_without_the_scout(world, server, error):  # noqa: F811
    settings, _, sent = world
    settings.scout.enabled, server["error"] = True, error
    assert "sent" in await brief.run(settings) and sent


def test_off_means_no_requests(settings, server):
    assert scout.sync(settings) == "off" and not server["requests"]


def test_bad_and_old_findings_are_dropped(settings, server):
    settings.scout.enabled = True
    server["items"] = [
        finding("ok"), finding("old", saved_at="2020-01-01T00:00:00+00:00"),
        finding("naive", saved_at="2020-01-01T00:00:00"), finding("none", passages=[]),
        finding("js", url="javascript:alert(1)"), {"url": 5}, None,
    ]
    assert [f.title for f in scout.fetch(settings)] == ["ok story"]


def test_only_followed_unmuted_and_unmatched_stories_are_added(world, server):  # noqa: F811
    settings, _, _ = world
    settings.scout.enabled = True
    names = {"bank": "Financials", "flat": "Real estate", "chip": "Technology", "tip": "Financials"}
    server["items"] = [finding(n, s) for n, s in names.items()]
    for name in ("bank", "flat", "chip"):
        unmatched(settings, name)
    store.save_triage(settings, "https://x.com/tip", ["Sector: Financials"], "opinion_or_tips", 0, "")
    store.mute(settings, sectors.SECTOR + "Technology")
    assert scout.sync(settings) == "4 findings, 1 added to the brief"
    assert [x["url"] for x in store.queued(settings)] == ["https://x.com/bank"]
    assert scout.sync(settings).endswith("0 added to the brief")


def test_stop_blocks_the_scout(settings, server):
    settings.scout.enabled = True
    (settings.root / "STOP").touch()
    for action in (scout.sync, scout.scan_now, scout.serve):
        with pytest.raises(StopRequested):
            action(settings)
    assert not server["requests"]


def test_staging_replaces_code_and_keeps_state(settings, tmp_path):
    source, target = settings.root / "scout", tmp_path / "run"
    (source / "tests").mkdir(parents=True)
    (source / "agent.py").write_text("new")
    (source / ".env").write_text("secret")
    (target / ".mda").mkdir(parents=True)
    (target / "schedules").mkdir()
    (target / "schedules/removed.py").touch()
    scout.stage(settings, target)
    assert sorted(p.name for p in target.iterdir()) == [".mda", "agent.py"]
