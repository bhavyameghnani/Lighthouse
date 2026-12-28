from datetime import date

import pytest
from fastapi.testclient import TestClient

from sentinel import goals, portfolio, prices, store
from sentinel.config import ROOT
from sentinel.jobs import heartbeat, monthly, weekly
from sentinel.portfolio import Asset, Sip
from sentinel.web.app import create_app

URL = "http://127.0.0.1:8765"


@pytest.fixture
def client(settings, monkeypatch) -> TestClient:
    monkeypatch.setattr(prices, "latest_price", lambda *_: ("2027-01-04", 50.0))
    return TestClient(create_app(settings), base_url=URL, headers={"Origin": URL},
                      raise_server_exceptions=False)


def asset(**changes) -> dict:
    return {"asset": {"ticker": "AAA", "name": "Examplia Fund"} | changes, "new": True}


def test_other_websites_cannot_read_or_change_anything(client, settings):
    assert client.get("/api/state", headers={"Host": "evil.example"}).status_code == 400
    for headers in ({"Origin": "http://evil.example"}, {"Origin": "null"},
                    {"Origin": "http://127.0.0.1:9999"}):
        assert client.post("/api/assets", json=asset(), headers=headers).status_code == 403
    plain = {"Content-Type": "text/plain"}
    assert client.post("/api/assets", content="{}", headers=plain).status_code == 403
    del client.headers["Origin"]
    assert client.post("/api/assets", json=asset()).status_code == 403
    assert portfolio.assets(settings) == []


def test_size_limit_and_headers(client):
    big = {"name": "a.csv", "text": "x" * 2_100_000}
    assert client.post("/api/import/preview", json=big).status_code == 413
    page = client.get("/")
    assert page.status_code == 200 and "default-src 'self'" in page.headers["content-security-policy"]


def test_asset_with_units_is_priced_and_duplicates_are_refused(client):
    state = client.post("/api/assets", json=asset(units=10, invested=400)).json()
    assert state["assets"][0]["worth"] == 500 and state["mode"] == "amounts"
    again = client.post("/api/assets", json=asset())
    assert again.status_code == 422 and "already" in again.json()["error"]
    bad = client.post("/api/assets", json=asset(ticker="B", units=-1))
    assert bad.status_code == 422 and bad.json()["error"].startswith("units:")
    assert client.post("/api/assets/delete", json={"ticker": "AAA"}).json()["assets"] == []


def test_import_preview_saves_nothing(client, settings):
    portfolio.save_asset(settings, Asset(ticker="OLD", name="Old Fund", value=10))
    upload = {"name": "x.csv", "text": "Symbol,Name,Units,NAV\nAAA,A Fund,10,50\n"}
    shown = client.post("/api/import/preview", json=upload).json()
    assert shown["percent"] is False
    assert shown["rows"][0]["match"] is None and shown["rows"][0]["value"] == 500
    assert [a.ticker for a in portfolio.assets(settings)] == ["OLD"]
    state = client.post("/api/import/apply", json=upload | {"percent": False, "remove": ["OLD"]}).json()
    assert [a["ticker"] for a in state["assets"]] == ["AAA"]
    assert not list((settings.root / "data/inbox").iterdir())


def test_rows_without_codes_update_the_asset_with_that_name(client, settings):
    for ticker, name in (("EXMC", "Examplia Mid Cap"), ("EXSC", "Examplia Small Cap")):
        portfolio.save_asset(settings, Asset(ticker=ticker, name=name, value=10))
    text = "Scheme Name,Units,NAV\nExamplia Mid Cap Fund - Direct Growth,10,50\nExamplia Large Cap Fund,1,50\n"
    upload = {"name": "x.csv", "text": text}
    rows = client.post("/api/import/preview", json=upload).json()["rows"]
    assert [r["match"] for r in rows] == ["EXMC", None]
    body = upload | {"percent": False, "match": {rows[0]["ticker"]: "EXMC"}}
    state = client.post("/api/import/apply", json=body).json()
    assert {a["name"]: a["worth"] for a in state["assets"]} == {
        "Examplia Mid Cap": 500, "Examplia Small Cap": 10, "Examplia Large Cap Fund": 50}
    gone = body | {"match": {rows[0]["ticker"]: "NOPE"}}
    assert client.post("/api/import/apply", json=gone).status_code == 422


def test_unfamiliar_columns_can_be_chosen(client, monkeypatch):
    def offline(*_):
        raise ConnectionError

    monkeypatch.setattr("sentinel.ingest.map_columns_with_llm", offline)
    upload = {"name": "x.csv", "text": "Paper,Bought For,Worth Now\nAAA,80,900\n"}
    reply = client.post("/api/import/preview", json=upload)
    assert reply.status_code == 422 and reply.json()["headers"] == ["Paper", "Bought For", "Worth Now"]
    chosen = upload | {"columns": {"name": "Paper", "value": "Worth Now", "invested": "Bought For"}}
    [row] = client.post("/api/import/preview", json=chosen).json()["rows"]
    assert (row["value"], row["invested"]) == (900, 80)


GOALS = """# Goals

## Target allocation
Reviewed yearly.

| Bucket | Target % | Drift tolerance |
|---|---|---|
| Equities | 70 | ±5 |

## Themes I care about
- rates

## Money admin calendar
| Item | Due | Repeats |
|---|---|---|
| e.g. card bill | | monthly |
"""


def test_tables_are_edited_in_place(client, settings):
    path = settings.root / "memories/user/goals.md"
    path.write_text(GOALS)
    assert goals.read_table(settings, "bills") == []  # examples are not data
    rows = [["Equities", "65", "4"], ["Gold", "10%", ""]]
    state = client.post("/api/tables/targets", json={"rows": rows}).json()
    assert state["targets"] == [["Equities", "65", "±4"], ["Gold", "10", "±5"]]
    expected = GOALS.replace("| Equities | 70 | ±5 |", "| Equities | 65 | ±4 |\n| Gold | 10 | ±5 |")
    assert path.read_text() == expected
    client.post("/api/tables/bills", json={"rows": [["Car insurance", "2027-03-31", "yearly"]]})
    client.post("/api/tables/goals", json={"rows": [["House", "2030", "mostly debt"]]})
    text = path.read_text()
    assert "- rates" in text and "Reviewed yearly." in text and "Car insurance" in text
    assert goals.read_table(settings, "goals") == [["House", "2030", "mostly debt"]]


def test_a_target_can_be_left_blank(client, settings):
    """The starter file lists Equities, Fixed income and Cash without percentages."""
    template = (ROOT / "templates/memories/user/goals.md").read_text()
    (settings.root / "memories/user/goals.md").write_text(template)
    rows = client.get("/api/state").json()["targets"]
    assert [r[0] for r in rows] == ["Equities", "Fixed income", "Cash"]
    rows[0][1] = "75"
    state = client.post("/api/tables/targets", json={"rows": rows}).json()
    assert state["targets"] == [["Equities", "75", "±5"], ["Fixed income", "", "±5"], ["Cash", "", "±3"]]
    assert "against a target of 75%" in weekly.drift(settings) and "Cash:" not in weekly.drift(settings)


@pytest.mark.parametrize(("table", "row"), [
    ("goals", ["House", "2030", "save ₹50 lakh"]), ("targets", ["Gold", "ten", ""]),
    ("bills", ["Tax", "31 March", "yearly"]), ("bills", ["Tax", "2027-03-31", "weekly"]),
    ("goals", ["", "2030", ""]),
])
def test_bad_rows_are_refused(client, settings, table, row):
    assert client.post(f"/api/tables/{table}", json={"rows": [row]}).status_code == 422
    assert not (settings.root / "memories/user/goals.md").exists()


def test_watchlist(client, settings):
    stock = {"ticker": "EXMP", "name": "Examplia Ltd", "aliases": ["Examplia"], "reason": "results"}
    client.post("/api/watchlist", json=stock)
    assert store.watched_stocks(settings)[0].aliases == ["Examplia"]
    assert client.post("/api/watchlist", json=stock | {"ticker": "a b"}).status_code == 422
    assert client.post("/api/watchlist/delete", json={"ticker": "EXMP"}).json()["watchlist"] == []


async def test_sip_reminders_name_the_fund_but_not_the_amount(settings, monkeypatch):
    monkeypatch.setattr(store, "today", lambda _: "2027-02-26")
    monkeypatch.setattr(heartbeat, "get_move", lambda *_: None)
    for ticker in ("AAA", "BBB"):
        portfolio.save_asset(settings, Asset(ticker=ticker, name=f"{ticker} Fund", value=1))
        portfolio.save_sip(settings, Sip(ticker=ticker, amount=7357, day=31))
    portfolio.save_sip(settings, Sip(ticker="AAA", amount=7357, day=27, active=False))
    assert heartbeat.sip_items(settings, 3) == [("SIP: AAA Fund, BBB Fund", date(2027, 2, 28))]
    await heartbeat.run(settings)
    await heartbeat.run(settings)
    queued = [x["text"] for x in store.queued(settings)]
    assert queued == ["SIP: AAA Fund, BBB Fund is due on 2027-02-28."]
    sent = []

    async def fake_send(_, text):
        sent.append(text)
        return True

    monkeypatch.setattr("sentinel.telegram_bot.send", fake_send)
    await monthly.run(settings)
    assert "2027-02-28: SIP" in sent[0] and "7357" not in sent[0]
