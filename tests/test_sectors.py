import re
from datetime import timedelta

import pytest

from sentinel import news, sectors, store
from sentinel.governance import connect
from sentinel.ingest import Holding
from sentinel.jobs import dreaming, heartbeat
from sentinel.jobs.heartbeat import Triage
from sentinel.sectors import Company, Profile
from sentinel.store import WatchedStock

FUND = Profile(
    sectors={"financial_services": 0.4, "technology": 0.2, "energy": 0.01},
    companies=[Company(name="Fictiva Bank", symbol="FICB.NS", share=0.08),
               Company(name="Eternal", symbol="ETERNAL.NS", share=0.05)],
)
STOCK = Profile(sectors={"technology": 1})


@pytest.fixture
def owned(settings, monkeypatch):
    (settings.root / "data/holdings.csv").write_text(
        "ticker,name,weight,asset_class,kind\nAAA,Examplia Fund,50,equity,fund\n"
        "TECH,Samplewell Tech,10,equity,stock\nNEW,Third Fund,20,equity,fund\n"
        "PPF,PPF,20,fixed income,ppf\n"
    )
    found = {"AAA": FUND, "TECH": STOCK}
    monkeypatch.setattr(sectors, "fetch_profile", lambda _, h: found.get(h.ticker))
    sectors.refresh_profiles(settings)
    return settings, found


def test_exposure_combines_weights_and_reports_gaps(owned):
    settings, _ = owned
    known = sectors.exposure(settings)
    assert known.sectors == {"Financials": 20, "Technology": 20, "Energy": 0.5}
    assert known.uncovered == ["Third Fund"]  # not spread over other sectors; PPF is not expected
    assert known.companies["Fictiva Bank"] == {"Examplia Fund": 8}


def test_failed_refresh_keeps_old_data_and_waits_a_day(owned, monkeypatch):
    settings, found = owned
    calls = []
    monkeypatch.setattr(sectors, "fetch_profile", lambda _, h: calls.append(h.ticker))
    sectors.refresh_profiles(settings)
    assert calls == []  # fresh, or already tried today
    later = store.now_utc() + timedelta(days=50)
    monkeypatch.setattr(store, "now_utc", lambda: later)
    sectors.refresh_profiles(settings)
    assert sorted(calls) == ["AAA", "NEW", "TECH"]
    known = sectors.exposure(settings)
    assert known.sectors["Financials"] == 20 and known.stale == ["Examplia Fund", "Samplewell Tech"]


@pytest.mark.parametrize(("title", "targets"), [
    ("Banks see slower credit growth", ["Sector: Financials"]),
    ("IT stocks rally", ["Sector: Technology"]),
    ("He says it stocks rally gear", []),
    ("Crude oil jumps", []),  # Energy is below the 5% limit
    ("Fictiva Bank profit falls", ["Company: Fictiva Bank"]),
    ("Fictiva Bank Securities names new chief", []),
    ("Fictiva Bank CEO resigns", ["Company: Fictiva Bank"]),
    ("An eternal question", []),
    ("Eternal posts a loss", ["Company: Eternal"]),
])
def test_matching(owned, title, targets):
    settings, _ = owned
    item = news.NewsItem(url="u", title=title, summary="", source="s", published=None)
    found = news.match([item], sectors.patterns(settings, sectors.exposure(settings)))
    assert (found[0][1] if found else []) == targets


def test_every_configured_keyword_matches_itself(settings):
    for sector in settings.sectors.values():
        for word in sector.keywords:
            assert sectors._pattern(sector.keywords).search(f"x {word} y"), word


@pytest.mark.parametrize(("event", "about", "targets", "score"), [
    ("earnings_surprise", True, ["Company: Fictiva Bank"], 1),
    ("fraud_or_regulatory_action", True, ["Sector: Financials"], 1),
    ("tax_or_rule_change", True, ["Sector: Financials"], 2),
    ("tax_or_rule_change", True, ["Company: Fictiva Bank"], 1),
    ("notable_news", False, ["Sector: Financials"], 0),
    ("fraud_or_regulatory_action", True, ["Sector: Financials", "AAA"], 3),
    ("earnings_surprise", True, ["WATCHED"], 2),
])
def test_scores_of_indirect_news(event, about, targets, score):
    result = Triage(reason="", event_type=event, about_target=about, same_story_as=None)
    assert heartbeat.final_score(result, "Title", targets, {"AAA"}, {}) == score


@pytest.mark.parametrize(("title", "score"), [
    ("Nifty Bank sinks 5%", 2), ("Nifty Bank slips 0.4%", 1),
    ("Four blind spots for investors in Indian stocks in 2027", 1),
])
def test_a_large_sector_move_needs_a_figure(title, score):
    result = Triage(reason="", event_type="large_sector_or_rate_move", about_target=True,
                    same_story_as=None)
    assert heartbeat.final_score(result, title, ["Sector: Financials"], set(), {}) == score


async def test_heartbeat_queues_sector_news_and_alerts_on_watchlist(owned, monkeypatch):
    settings, _ = owned
    store.save_watched_stock(settings, WatchedStock(ticker="WATCH", name="Watchly Ltd", reason="results"))
    now = store.now_utc().isoformat()
    titles = {"s": "Banks see slower credit growth", "c": "Fictiva Bank profit falls",
              "w": "Watchly profit doubles"}
    news.save_new(settings, [
        news.NewsItem(url=f"https://x.com/{k}", title=t, summary="", source="Wire", published=now)
        for k, t in titles.items()])
    order, alerts, moves = [], [], []

    async def fake_triage(_, item, targets, earlier):
        order.append(item.title)
        return Triage(reason="", event_type="earnings_surprise", about_target=True, same_story_as=None)

    async def fake_alert(_, event):
        alerts.append(event)
        return "shadow"

    monkeypatch.setattr(heartbeat, "triage_item", fake_triage)
    monkeypatch.setattr(heartbeat, "raise_alert", fake_alert)
    monkeypatch.setattr(heartbeat, "get_move", lambda _, ticker: moves.append(ticker))
    await heartbeat.run(settings)
    assert order[0] == titles["w"]  # direct matches go first
    assert [(a.targets, a.score) for a in alerts] == [(["WATCH"], 2)]
    assert sorted(moves) == ["AAA", "NEW", "TECH", "WATCH"]
    queued = {x["url"][-1]: x for x in store.queued(settings)}
    assert {x["kind"] for x in queued.values()} == {"sector"}
    assert queued["c"]["text"] == titles["c"]  # code adds the fund later, not the model
    why = sectors.describe(settings, ["Company: Fictiva Bank", "Sector: Financials"])
    assert "Fictiva Bank is a top holding of Examplia Fund: 8.0% of that fund." in why
    assert "Financials make up about 20% of the portfolio" in why
    assert "watchlist and is not held. Reason: results." in sectors.describe(settings, ["WATCH"])


async def test_indirect_news_stays_out_of_narratives_and_long_term_memory(owned, monkeypatch):
    settings, _ = owned
    now = store.now_utc().isoformat()
    for url, target, score in (("a", "Sector: Financials", 1), ("b", "Company: Eternal", 1),
                               ("c", "AAA", 1), ("d", "Sector: Financials", 2)):
        news.save_new(settings, [news.NewsItem(url=url, title=f"title {url}", summary="", source="s",
                                               published=now)])
        store.save_triage(settings, url, [target], "notable_news", score, "")
    stored, written = [], []

    async def fake_add(_, events):
        stored.extend(e.source for e in events)

    async def fake_write(_, job, task, sources):
        written.append(re.search(r"narrative for (.+?) in", task)[1])

    async def fake_verify(*_):
        return None

    monkeypatch.setattr(dreaming, "add_events", fake_add)
    monkeypatch.setattr(dreaming, "write", fake_write)
    monkeypatch.setattr(dreaming, "verify", fake_verify)
    await dreaming.remember_events(settings)
    await dreaming.update_narratives(settings)
    assert sorted(stored) == ["c", "d"] and written == ["Examplia Fund"]


def test_watched_stock_that_is_also_held_counts_as_held(owned):
    settings, _ = owned
    store.save_watched_stock(settings, WatchedStock(ticker="TECH", name="Samplewell Tech"))
    assert heartbeat.watched_as_holdings(settings) == []
    assert sectors.describe(settings, ["TECH"]) == ""


@pytest.mark.parametrize(("raw", "name"), [
    ("Max Healthcare Institute Ltd Ordinary Shares", "Max Healthcare Institute"),
    ("Century Plyboards (India) Ltd", "Century Plyboards"), ("The Federal Bank Ltd", "Federal Bank"),
])
def test_company_names_are_shortened(raw, name):
    assert sectors._company_name(raw) == name
    assert Holding.is_market("stock")
