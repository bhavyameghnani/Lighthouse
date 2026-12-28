"""Read broker CSV exports, and read and write data/holdings.csv.

Amounts go only to portfolio.py's private database. holdings.csv holds weights.
"""

import csv
import logging
import re
from typing import Literal

from pydantic import BaseModel

from sentinel.config import Settings
from sentinel.governance import check_stop, redact
from sentinel.models import get_llm

log = logging.getLogger(__name__)
FIELDS = ("ticker", "name", "weight", "asset_class", "kind")
Kind = Literal["fund", "stock", "bond", "fd", "ppf", "epf", "gold", "cash", "other"]

SYNONYMS: dict[str, tuple[str, ...]] = {
    "ticker": ("ticker", "symbol", "tradingsymbol", "scripcode", "scrip", "instrument", "stocksymbol"),
    "name": ("name", "companyname", "company", "securityname", "stockname", "schemename",
             "description", "scripname", "security"),
    "value": ("marketvalue", "currentvalue", "curval", "presentvalue", "valueatmarketprice",
              "currentmarketvalue", "closingvalue", "value"),
    "quantity": ("quantity", "qty", "quantityavailable", "units", "shares", "netqty"),
    "price": ("ltp", "lasttradedprice", "lastprice", "currentprice", "marketprice",
              "closingprice", "previousclosingprice", "nav", "price"),
    "asset_class": ("assetclass", "assettype", "type", "category", "instrumenttype"),
    "currency": ("currency", "ccy"),
    "invested": ("invested", "investedvalue", "investedamount", "amountinvested",
                 "investmentvalue", "investedamt", "costvalue", "purchasevalue", "buyvalue"),
}


class IngestError(ValueError):
    """The export could not be read safely."""


class UnfamiliarColumns(IngestError):
    """The owner has to say which column is which."""

    def __init__(self, message: str, headers: list[str], guess: dict[str, str]) -> None:
        super().__init__(message)
        self.headers, self.guess = headers, guess


class ColumnGuess(BaseModel):
    """Header text for each field; null when the export has no such column."""

    ticker: str | None = None
    name: str | None = None
    value: str | None = None
    quantity: str | None = None
    price: str | None = None
    asset_class: str | None = None
    currency: str | None = None


class ColumnMap(ColumnGuess):
    invested: str | None = None  # not guessed: asking for it made the local model less accurate

    def usable(self) -> bool:
        has_value = self.value or (self.quantity and self.price)
        return bool((self.ticker or self.name) and has_value)


class Holding(BaseModel):
    ticker: str
    name: str
    weight: float
    asset_class: str
    kind: Kind = "fund"  # files written before this column existed held only funds

    @staticmethod
    def is_market(kind: str) -> bool:
        """Only these have a market price and are worth looking for in headlines."""
        return kind in ("fund", "stock")


class Position(BaseModel):
    """One row of an export. 'value' is an amount or a percentage, depending on the file."""

    ticker: str
    name: str
    asset_class: str
    value: float
    units: float | None = None
    invested: float | None = None


class Export(BaseModel):
    layout: frozenset[str]
    positions: list[Position]
    looks_like_percent: bool


def _key(header: str) -> str:
    header = re.sub(r"\(.*?\)", "", header.lower())  # drop units such as "(Rs.)"
    return re.sub(r"[^a-z]", "", header)


def map_columns(headers: list[str]) -> ColumnMap:
    by_key = {_key(h): h for h in reversed(headers)}  # the first duplicate wins
    found = {
        field: next((by_key[s] for s in names if s in by_key), None)
        for field, names in SYNONYMS.items()
    }
    return ColumnMap(**found)


def map_columns_with_llm(settings: Settings, headers: list[str]) -> ColumnMap:
    """Suggest a mapping for unfamiliar exports. Sends only the headers, only to the local model."""
    llm = get_llm(settings, "raw_statement_parsing").with_structured_output(
        ColumnGuess, method="json_schema"
    )
    guess = llm.invoke(
        "Match the column headers of a broker's holdings export to these fields:\n"
        "- ticker: the security's symbol or code\n"
        "- name: the security, share, stock or fund held\n"
        "- value: total worth of the position today (never what was paid, invested or gained)\n"
        "- quantity: number of shares or units held\n"
        "- price: price of one unit today (never the purchase or average price)\n"
        "- asset_class: kind of security, such as equity or bond\n"
        "- currency: currency code\n"
        "Copy headers exactly. Use each header at most once. Use null when no header fits.\n"
        f"Headers: {headers}"
    )
    assert isinstance(guess, ColumnGuess)
    return ColumnMap(**{k: v for k, v in guess.model_dump().items() if v in headers})


def parse_number(text: str) -> float | None:
    """Parse '₹1,23,456.70', 'Rs. 500' or '(12.5)' (negative); None if it is not a number."""
    cleaned = re.sub(r"rs\.?|inr|usd|[₹$€£,\s]", "", text.strip().lower())
    if re.fullmatch(r"\(\d+(\.\d+)?\)", cleaned):
        cleaned = "-" + cleaned[1:-1]
    return float(cleaned) if re.fullmatch(r"-?(\d+(\.\d*)?|\.\d+)", cleaned) else None


def _read_table(
    settings: Settings, name: str, text: str
) -> tuple[list[str], list[dict[str, str]], ColumnMap]:
    """Find the header row (exports often start with account details) and the rows below it."""
    rows = list(csv.reader(text.splitlines()))
    rows = [[cell.strip() for cell in row] for row in rows]
    top = [(i, row) for i, row in enumerate(rows[:40]) if sum(map(bool, row)) >= 3]
    confirmed = [ColumnMap(**c) for c in settings.csv_columns]
    for i, row in top:
        known = (c for c in confirmed if set(c.model_dump(exclude_none=True).values()) <= set(row))
        columns = next(known, None) or map_columns(row)
        if columns.usable():
            break
    else:
        # A header row has no numeric cells, unlike the data below it.
        headers = [(i, r) for i, r in top if not any(parse_number(c) is not None for c in r)]
        if not headers:
            raise IngestError(f"{name}: no header row found")
        i, row = headers[0]
        # The local model sometimes confuses price with value, so its guess is never applied.
        try:
            guess = map_columns_with_llm(settings, row).model_dump(exclude_none=True)
        except Exception as error:  # Ollama may be off; the owner can still choose the columns
            log.warning("no column guess (%s)", type(error).__name__)
            guess = {}
        raise UnfamiliarColumns(
            f"{name}: unfamiliar columns {row}. Check this guess, correct it, and add it "
            f"to csv_columns in config.yaml: {guess}",
            row,
            guess,
        )
    records = [dict(zip(row, cells, strict=False)) for cells in rows[i + 1 :] if any(cells)]
    return row, records, columns


def _asset_class(raw: str, name: str) -> str:
    text = f"{raw} {name}".lower()
    rules = (
        ("cash", r"\bcash\b|liquid|money market"),
        ("fixed income", r"\bbonds?\b|\bdebt\b|gilt|fixed income|debenture|g-?sec|treasury"),
        ("gold", r"\bgold\b"),
    )
    for label, pattern in rules:
        if re.search(pattern, text):
            return label
    return raw.lower() if raw else "equity"


def parse_export(settings: Settings, name: str, content: bytes) -> Export:
    """Read one export, given its file name and content."""
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise IngestError(f"{name}: not a UTF-8 text file; export it again as CSV") from None
    headers, records, columns = _read_table(settings, name, text)

    def cell(record: dict[str, str], header: str | None) -> str:
        return record.get(header, "") if header else ""

    positions: list[Position] = []
    currencies: set[str] = set()
    for record in records:
        ticker, security = cell(record, columns.ticker), cell(record, columns.name)
        label = ticker or security
        if not label or re.match(r"(grand |sub ?)?total\b", label, re.IGNORECASE):
            continue
        units = parse_number(cell(record, columns.quantity))
        value = parse_number(cell(record, columns.value))
        if value is None and units is not None:
            price = parse_number(cell(record, columns.price))
            value = units * price if price is not None else None
        if value is None:
            # Footnotes fill one cell; a real position we cannot value must not vanish silently.
            if sum(map(bool, record.values())) < 3:
                continue
            raise IngestError(f"{name}: no market value for {redact(label)}")
        if value <= 0:
            continue
        currencies.add(cell(record, columns.currency).upper())
        positions.append(Position(
            ticker=redact(ticker.upper() or security),
            name=redact(security or ticker),
            asset_class=redact(_asset_class(cell(record, columns.asset_class), security)),
            value=value,
            units=units if units and units > 0 else None,
            invested=parse_number(cell(record, columns.invested)),
        ))
    if len(currencies - {""}) > 1:
        raise IngestError(f"{name}: mixed currencies {sorted(currencies)} are not supported")
    if not positions:
        raise IngestError(f"{name}: no holdings found")
    # Percentages come as one column adding up to 100; quantity × price is always an amount.
    total = sum(p.value for p in positions)
    percent = bool(columns.value) and not columns.quantity and abs(total - 100) <= 2
    return Export(layout=frozenset(headers), positions=positions, looks_like_percent=percent)


def ingest(settings: Settings) -> tuple[list[Holding], list[str]]:
    """Load the inbox into the portfolio. Returns the holdings and any skipped files.

    Exports with the same columns are treated as versions of one report: the newest wins.
    Exports with different columns (another broker) are combined. Assets that came from the inbox
    and are no longer in it are removed; assets added in the admin UI are kept.
    """
    from sentinel import portfolio  # imported here: portfolio.py uses this module

    check_stop(settings)
    inbox = settings.root / "data" / "inbox"
    files = sorted(
        (f for f in inbox.iterdir() if f.suffix.lower() == ".csv"),
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )
    if not files:
        raise IngestError("no CSV files in data/inbox/")
    exports: dict[frozenset[str], Export] = {}
    skipped: list[str] = []
    for path in files:
        export = parse_export(settings, path.name, path.read_bytes())
        if export.layout in exports:
            skipped.append(path.name)
        else:
            exports[export.layout] = export
    if len({e.looks_like_percent for e in exports.values()}) > 1:
        raise IngestError("some files hold percentages and others amounts; use one or the other")
    positions = [p for e in exports.values() for p in e.positions]
    present = {p.ticker for p in positions}
    gone = [
        a.ticker for a in portfolio.assets(settings)
        if a.source == "inbox" and a.ticker not in present
    ]
    percent = next(iter(exports.values())).looks_like_percent
    summary = portfolio.apply_import(settings, positions, percent, "inbox", gone)
    return summary.holdings, skipped


def write_holdings(settings: Settings, holdings: list[Holding]) -> None:
    out = settings.root / "data" / "holdings.csv"
    draft = out.with_suffix(".tmp")
    with draft.open("w", newline="") as f:
        writer = csv.DictWriter(f, FIELDS)
        writer.writeheader()
        writer.writerows(h.model_dump() for h in holdings)
    draft.replace(out)


def read_holdings(settings: Settings) -> list[Holding]:
    path = settings.root / "data" / "holdings.csv"
    if not path.exists():
        return []
    with path.open(newline="") as f:
        return [Holding.model_validate(row) for row in csv.DictReader(f)]
