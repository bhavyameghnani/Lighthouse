"""The sector section of the brief, its bot commands, and the amount-privacy check."""

import logging
import re

import pytest

from sentinel import portfolio, prices, sectors, store, telegram_bot
from sentinel.agent import owner_context
from sentinel.jobs import alert, brief, dreaming, heartbeat, monthly, weekly
from sentinel.jobs.alert import Draft, Evidence, Line, Verdict, Verdicts
from sentinel.jobs.heartbeat import Triage
from sentinel.models import IncompleteReply
from sentinel.news import NewsItem, save_new
from sentinel.portfolio import Asset, Sip
from sentinel.sectors import Company, Profile
from sentinel.store import WatchedStock
from sentinel.tools import make_tools

FUND = Profile(
    sectors={"financial_services": 0.3, "technology": 0.2, "healthcare": 0.1, "energy": 0.06},
    companies=[Company(name="Fictiva Oil", symbol="FICO.NS", share=0.08)],
)

FOUND = re.compile(r"^\[(\w+)\]\n(.+)$", re.M)  # source ID and first line
CLAIM = re.compile(r"^(\d+): (.+)$", re.M)


@pytest.fixture
def world(settings, monkeypatch):
    """One fund, a model that copies its sources word for word, and a log of what left the Mac."""
    (settings.root / "AGENTS.md").write_text("rules")
    settings.shadow_mode = False
    profiles = {"AAA": FUND, "FICO.NS": Profile(sectors={"energy": 1})}
    monkeypatch.setattr(sectors, "fetch_profile", lambda _, h: profiles.get(h.ticker))
    monkeypatch.setattr(prices, "latest_price", lambda *_: ("2027-01-04", 7.0))
    portfolio.save_asset(settings, Asset(ticker="AAA", name="Examplia Fund", value=1))
    sectors.refresh_profiles(settings)
    prompts, sent = [], []

    async def fake_ask(_, job, schema, system, prompt):
        prompts.append(f"{system}\n{prompt}")
        if schema is Triage:
            return Triage(reason="", event_type="notable_news", about_target=True, same_story_as=None)
        if schema is dreaming.Reflection:
            return dreaming.Reflection(lesson="Fewer duplicates.", proposal=None)
        found = dict(FOUND.findall(prompt))
        if schema is Draft:
            return Draft(title="T", question=None,
                         lines=[Line(text=t, source_ids=[i]) for i, t in found.items()])
        claims = dict(CLAIM.findall(prompt.split("Claims:")[1].split("Sources:")[0]))
        return Verdicts(verdicts=[
            Verdict(claim=int(n), supported=True, advice=False,
                    evidence=[Evidence(source_id=i, quote=t) for i, t in found.items() if t == text])
            for n, text in claims.items()])

    async def fake_send(_, text, alert_id=None):
        sent.append(text)
        return True

    async def no_memory(*_, **__):
        return []

    for module in (alert, heartbeat):
        monkeypatch.setattr(module, "ask", fake_ask)
        monkeypatch.setattr(module, "search_events", no_memory)
    monkeypatch.setattr("sentinel.models.ask", fake_ask)
    monkeypatch.setattr("sentinel.telegram_bot.send", fake_send)
    for module in (heartbeat, brief, telegram_bot):
        monkeypatch.setattr(module, "get_move", lambda *_: None)
    return settings, prompts, sent


def queue(settings, name: str, *targets: str) -> None:
    url = f"https://x.com/{name}"
    save_new(settings, [NewsItem(url=url, title=f"{name} headline", summary="", source="Wire",
                                 published=store.now_utc().isoformat())])
    store.save_triage(settings, url, list(targets), "notable_news", 1, "")
    store.enqueue(settings, url, "sector", 1, f"{name} headline", url)


async def test_brief_has_the_three_largest_sectors_with_news(world):
    settings, _, sent = world
    store.enqueue(settings, "m", "news", 1, "Main story", "https://x.com/main")
    queue(settings, "Pharma", "Sector: Healthcare")
    queue(settings, "Oil", "Company: Fictiva Oil")
    for i in range(3):
        queue(settings, f"Bank{i}", "Sector: Financials")
    queue(settings, "Chip", "Sector: Technology", "Company: Fictiva Oil")
    await brief.run(settings)
    top, _, rest = sent[0].partition("SECTOR WATCH\n")
    assert "Main story [1]" in top and "Bank" not in top
    order = [rest.index(x) for x in ("Financials · 30% of your portfolio", "Technology · 20%", "Healthcare · 10%")]
    assert order == sorted(order) and "Oil" not in rest
    assert rest.count("• Bank") == 2 and "[2] https://x.com/" in rest  # numbering continues
    assert store.queued(settings) == []


async def test_company_news_goes_under_the_companys_sector(world):
    settings, _, sent = world
    queue(settings, "Oil", "Company: Fictiva Oil")
    await brief.run(settings)
    assert "Energy · 6% of your portfolio\n• Oil headline (held by Examplia Fund) [1]" in sent[0]


async def test_no_section_without_sector_news(world):
    settings, _, sent = world
    await brief.run(settings)
    assert "SECTOR WATCH" not in sent[0]


async def test_brief_is_sent_when_the_section_fails(world, monkeypatch):
    settings, _, sent = world
    queue(settings, "Bank", "Sector: Financials")

    async def boom(*_):
        raise TimeoutError

    monkeypatch.setattr(brief.sector_watch, "build", boom)
    assert "sent" in await brief.run(settings)
    assert "SECTOR WATCH" not in sent[0]


async def test_one_failing_sector_does_not_cost_the_others(world, monkeypatch):
    settings, _, sent = world
    queue(settings, "Bank", "Sector: Financials")
    queue(settings, "Pharma", "Sector: Healthcare")
    write = alert.write

    async def flaky(settings, job, task, sources):
        if "'Financials'" in task:
            raise IncompleteReply
        return await write(settings, job, task, sources)

    monkeypatch.setattr(brief.sector_watch, "write", flaky)
    await brief.run(settings)
    assert "Healthcare · 10%" in sent[0] and "Financials ·" not in sent[0]


async def test_commands(world):
    settings, _, _ = world
    queue(settings, "Bank", "Sector: Financials")
    text = await telegram_bot.show_sectors(settings, [])
    assert "Financials: 30.0%\n  • Bank headline\n    https://x.com/Bank" in text
    assert "empty" in await telegram_bot.show_watchlist(settings, [])
    store.save_watched_stock(settings, WatchedStock(ticker="WAT", name="Watchly"))
    assert "Watchly (WAT): no price available" in await telegram_bot.show_watchlist(settings, [])


async def test_amounts_never_leave_portfolio_db(world, monkeypatch, caplog):
    """Run every job and look for the owner's amounts in everything they produce."""
    settings, prompts, sent = world
    caplog.set_level(logging.DEBUG)
    # Units 1234.5 at a price of 7 are worth 8641.5.
    portfolio.save_asset(settings, Asset(ticker="AAA", name="Examplia Fund", units=1234.5, invested=73571))
    portfolio.save_asset(settings, Asset(ticker="FD1", name="Bank deposit", kind="fd", value=91827))
    day = int(store.today(settings)[-2:])
    portfolio.save_sip(settings, Sip(ticker="AAA", amount=64646, day=day))
    portfolio.refresh(settings)
    queue(settings, "Bank", "Sector: Financials")
    save_new(settings, [NewsItem(url="https://x.com/z", title="Examplia Fund news", summary="",
                                 source="Wire", published=store.now_utc().isoformat())])
    stored = []

    async def fake_add(_, events):
        stored.extend(e.as_text() for e in events)

    monkeypatch.setattr(dreaming, "add_events", fake_add)
    await alert.raise_alert(settings, alert.Candidate(
        key="k", targets=["AAA"], topic="t", score=3, headline="H", sources=[alert.Source(id="n", text="x")]))
    for job in (heartbeat, brief, weekly, monthly, dreaming):
        assert "FAILED" not in await job.run(settings)
    tools = {t.name: t for t in make_tools(settings)}
    replies = [await tools["read_holdings"].ainvoke({}), owner_context(settings)]
    replies += [await c(settings, []) for n, c in telegram_bot.COMMANDS.items()
                if n in ("status", "sectors", "watchlist")]
    files = [p.read_bytes().decode(errors="ignore") for p in settings.root.rglob("*")
             if p.is_file() and not p.name.startswith("portfolio.db")]
    everything = "\n".join([*prompts, *sent, *replies, *stored, *files, caplog.text])
    assert len(prompts) > 5 and len(sent) >= 3 and "Examplia Fund" in everything  # it did run
    for amount in ("1234", "73571", "91827", "64646", "8641", "100468"):
        assert amount not in everything.replace(",", ""), amount
