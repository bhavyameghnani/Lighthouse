import os

import pytest

from sentinel import ingest as ing
from sentinel.governance import StopRequested

EXPORT = """Client ID,AB1234
Demat account,1208160012345678

Symbol,Company Name,Quantity Available,Closing Price (Rs.),Present Value (Rs.)
INFY,Infosys Ltd,10,"1,500.00","₹15,000.00"
GOLDBEES,Sample Gold ETF,50,100,"5,000"
SOLD,Old Co,0,10,0
Total,,,,"20,000"
"""


def put(settings, name: str, text: str, mtime: int = 0) -> None:
    path = settings.root / "data/inbox" / name
    path.write_text(text)
    os.utime(path, (mtime, mtime))


def test_ingest_writes_only_weights(settings):
    put(settings, "a.csv", EXPORT)
    holdings, _ = ing.ingest(settings)
    assert (settings.root / "data/holdings.csv").read_text().splitlines() == [
        "ticker,name,weight,asset_class,kind",
        "INFY,Infosys Ltd,75.0,equity,stock",
        "GOLDBEES,Sample Gold ETF,25.0,gold,fund",
    ]
    assert ing.read_holdings(settings) == holdings


def test_newest_export_replaces_same_layout_and_other_brokers_combine(settings):
    put(settings, "old.csv", "Symbol,Qty,LTP\nOLD,1,100\n", 1)
    put(settings, "new.csv", "Symbol,Qty,LTP\nINFY,1,100\n", 2)
    put(settings, "other.csv", "Ticker,Name,Market Value\nINFY,Infosys,100\nTCS,TCS,200\n", 1)
    holdings, skipped = ing.ingest(settings)
    assert {h.ticker: h.weight for h in holdings} == {"INFY": 50.0, "TCS": 50.0}
    assert skipped == ["old.csv"]


def test_unvalued_position_is_an_error(settings):
    put(settings, "a.csv", "Symbol,Qty,LTP\nINFY,1,N/A\n")
    with pytest.raises(ing.IngestError, match="no market value for INFY"):
        ing.ingest(settings)
    assert not (settings.root / "data/holdings.csv").exists()


def test_mixed_currencies_rejected(settings):
    put(settings, "a.csv", "Symbol,Market Value,Currency\nINFY,100,INR\nAAPL,100,USD\n")
    with pytest.raises(ing.IngestError, match="mixed currencies"):
        ing.ingest(settings)


def test_guessed_columns_need_confirmation(settings, monkeypatch):
    seen = []

    def fake(_, headers):
        seen.append(headers)
        return ing.ColumnMap(ticker="Paper", value="Worth Now")

    monkeypatch.setattr(ing, "map_columns_with_llm", fake)
    put(settings, "a.csv", "Paper,Bought For,Worth Now\nINFY,80,100\n")
    with pytest.raises(ing.IngestError, match="csv_columns"):
        ing.ingest(settings)
    assert seen == [["Paper", "Bought For", "Worth Now"]]  # headers only, no values

    settings.csv_columns.append({"ticker": "Paper", "value": "Worth Now"})
    assert ing.ingest(settings)[0][0].weight == 100
    assert len(seen) == 1


def test_stop_blocks_ingest(settings):
    (settings.root / "STOP").touch()
    with pytest.raises(StopRequested):
        ing.ingest(settings)


@pytest.mark.parametrize(
    ("text", "number"),
    [("₹1,23,456.70", 123456.7), ("(12.5)", -12.5), ("Rs. 500", 500), ("N/A", None), ("", None)],
)
def test_parse_number(text, number):
    assert ing.parse_number(text) == number
