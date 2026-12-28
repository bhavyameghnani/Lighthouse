import pytest
from pydantic import ValidationError

from sentinel import ingest as ing
from sentinel import news, portfolio as pf, prices
from sentinel.portfolio import Asset, Sip


def seed(settings, *rows: str) -> None:
    text = "\n".join(["ticker,name,weight,asset_class", *rows]) + "\n"
    (settings.root / "data/holdings.csv").write_text(text)


def weights(settings) -> dict[str, float]:
    return {h.ticker: h.weight for h in ing.read_holdings(settings)}


def test_old_holdings_become_percentages(settings):
    settings.prices.symbols["EXMC"] = "0PEXAMPLE.BO"
    seed(settings, "EXMC,Examplia Mid Cap,60,equity", "SMPL,Samplewell Fund,40,hybrid")
    owned = {a.ticker: a for a in pf.assets(settings)}
    assert owned["EXMC"].weight == 60 and owned["EXMC"].kind == "fund"
    assert all(a.worth() is None for a in owned.values())
    assert pf.publish(settings).mode == "percentages"
    assert weights(settings) == {"EXMC": 60, "SMPL": 40}


def test_amounts_are_used_only_once_every_asset_has_one(settings):
    seed(settings, "AAA,Examplia Fund,60,equity", "BBB,Samplewell Fund,40,equity")
    first = pf.save_asset(settings, Asset(ticker="AAA", name="Examplia Fund", weight=60, value=9000))
    assert (first.mode, first.missing) == ("percentages", ["BBB"])
    assert weights(settings) == {"AAA": 60, "BBB": 40}
    second = pf.save_asset(settings, Asset(ticker="BBB", name="Samplewell Fund", value=1000))
    assert (second.mode, second.missing) == ("amounts", [])
    assert weights(settings) == {"AAA": 90, "BBB": 10}
    # A new asset without a value is reported; the others keep their latest weights.
    third = pf.save_asset(settings, Asset(ticker="CCC", name="Third Fund"))
    assert third.missing == ["CCC"] and weights(settings) == {"AAA": 90, "BBB": 10}


def test_holdings_never_contain_amounts(settings):
    pf.save_asset(settings, Asset(ticker="AAA", name="Examplia Fund", value=73571, invested=61234))
    text = (settings.root / "data/holdings.csv").read_text()
    assert "73571" not in text and "61234" not in text
    for name in ("FD ₹5,000", "Deposit 5 lakh", "Rs. 500 plan"):
        with pytest.raises(ValidationError, match="leave amounts out"):
            Asset(ticker="X", name=name)


def test_refresh_values_units_and_keeps_the_last_price_on_failure(settings, monkeypatch):
    pf.save_asset(settings, Asset(ticker="AAA", name="Examplia Fund", units=10))
    pf.save_asset(settings, Asset(ticker="PPF", name="PPF", kind="ppf", value=1000))
    monkeypatch.setattr(prices, "latest_price", lambda *_: ("2027-01-04", 300.0))
    assert pf.refresh(settings) == []
    assert weights(settings) == {"AAA": 75, "PPF": 25}
    monkeypatch.setattr(prices, "latest_price", lambda *_: None)
    assert pf.refresh(settings) == ["AAA"]
    assert weights(settings) == {"AAA": 75, "PPF": 25}


def test_a_new_symbol_drops_the_old_price(settings, monkeypatch):
    monkeypatch.setattr(prices, "latest_price", lambda *_: ("2027-01-04", 300.0))
    pf.save_asset(settings, Asset(ticker="AAA", name="Examplia Fund", units=10, symbol="A.BO"))
    pf.refresh(settings)
    pf.save_asset(settings, Asset(ticker="AAA", name="Examplia Fund", units=20, symbol="A.BO"))
    assert pf.assets(settings)[0].price == 300
    pf.save_asset(settings, Asset(ticker="AAA", name="Examplia Fund", units=20, symbol="B.BO"))
    assert pf.assets(settings)[0].price is None


def test_deposits_are_not_matched_in_headlines(settings):
    held = [
        ing.Holding(ticker="PPF", name="PPF", weight=50, asset_class="fixed income", kind="ppf"),
        ing.Holding(ticker="AAA", name="Examplia", weight=50, asset_class="equity", kind="stock"),
    ]
    assert list(news.holding_patterns(held, {})) == ["AAA"]


def test_import_keeps_edits_and_adds_up_folios(settings):
    pf.save_asset(settings, Asset(ticker="AAA", name="My name", kind="stock", value=1))
    pf.save_sip(settings, Sip(ticker="AAA", amount=500, day=5))
    export = ing.parse_export(
        settings, "x.csv", b"Symbol,Name,Units,NAV,Invested Amount\nAAA,Other,10,50,400\nAAA,Other,10,50,400\n"
    )
    assert not export.looks_like_percent
    pf.apply_import(settings, export.positions, percent=False, source="upload")
    [asset] = pf.assets(settings)
    assert (asset.name, asset.kind) == ("My name", "stock")
    assert (asset.units, asset.price, asset.invested) == (20, 50, 800)
    assert len(pf.sips(settings)) == 1  # updating an asset must not delete its SIPs


def test_percentages_and_amounts_cannot_be_combined(settings):
    inbox = settings.root / "data/inbox"
    (inbox / "a.csv").write_text("Symbol,Name,Value\nAAA,A Fund,60\nBBB,B Fund,40\n")
    (inbox / "b.csv").write_text("Ticker,Company,Market Value\nCCC,C Fund,5000\n")
    with pytest.raises(ing.IngestError, match="percentages"):
        ing.ingest(settings)


def test_ingest_removes_sold_inbox_assets_but_keeps_manual_ones(settings):
    path = settings.root / "data/inbox/a.csv"
    path.write_text("Symbol,Name,Market Value\nAAA,A Fund,600\nBBB,B Fund,400\n")
    ing.ingest(settings)
    pf.save_asset(settings, Asset(ticker="FD1", name="Bank deposit", kind="fd", value=600))
    path.write_text("Symbol,Name,Market Value\nAAA,A Fund,600\n")
    ing.ingest(settings)
    assert weights(settings) == {"AAA": 50, "FD1": 50}


def test_failed_import_changes_nothing(settings):
    pf.save_asset(settings, Asset(ticker="AAA", name="A Fund", value=100))
    bad = [ing.Position(ticker="AAA", name="A", asset_class="equity", value=500),
           ing.Position(ticker="BBB", name="", asset_class="equity", value=500)]
    with pytest.raises(ValidationError):
        pf.apply_import(settings, bad, percent=False, source="upload")
    assert [(a.ticker, a.value) for a in pf.assets(settings)] == [("AAA", 100)]


def test_sips_need_an_asset_and_go_with_it(settings):
    with pytest.raises(ValueError, match="unknown asset"):
        pf.save_sip(settings, Sip(ticker="NOPE", amount=500, day=5))
    pf.save_asset(settings, Asset(ticker="AAA", name="A Fund", value=100))
    pf.save_sip(settings, Sip(ticker="AAA", amount=500, day=31))
    pf.delete_asset(settings, "AAA")
    assert pf.sips(settings) == [] and weights(settings) == {}


def test_database_symbols_and_aliases_win(settings):
    settings.prices.symbols["AAA"], settings.aliases["AAA"] = "OLD.BO", ["Old"]
    assert prices.yahoo_symbol(settings, "AAA") == "OLD.BO"
    assert not (settings.root / "data/portfolio.db").exists()  # looking up creates nothing
    pf.save_asset(settings, Asset(ticker="AAA", name="A", value=1, symbol="NEW.BO", aliases=["New"]))
    assert prices.yahoo_symbol(settings, "AAA") == "NEW.BO"
    assert pf.aliases(settings)["AAA"] == ["New"]
