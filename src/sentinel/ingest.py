"""Turn broker CSV exports in data/inbox/ into data/holdings.csv.

Market values are used in memory to compute weights and are never written out.
"""

import csv
import re
from pathlib import Path

from pydantic import BaseModel

from sentinel.config import Settings
from sentinel.governance import check_stop, redact
from sentinel.models import get_llm

FIELDS = ("ticker", "name", "weight", "asset_class")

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
}


class IngestError(ValueError):
    """The export could not be read safely."""


class ColumnMap(BaseModel):
    """Header text for each field; null when the export has no such column."""

    ticker: str | None = None
    name: str | None = None
    value: str | None = None
    quantity: str | None = None
    price: str | None = None
    asset_class: str | None = None
    currency: str | None = None

    def usable(self) -> bool:
        has_value = self.value or (self.quantity and self.price)
        return bool((self.ticker or self.name) and has_value)


class Holding(BaseModel):
    ticker: str
    name: str
    weight: float
    asset_class: str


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
        ColumnMap, method="json_schema"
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
    assert isinstance(guess, ColumnMap)
    return ColumnMap(**{k: v for k, v in guess.model_dump().items() if v in headers})


def parse_number(text: str) -> float | None:
    """Parse '₹1,23,456.70', 'Rs. 500' or '(12.5)' (negative); None if it is not a number."""
    cleaned = re.sub(r"rs\.?|inr|usd|[₹$€£,\s]", "", text.strip().lower())
    if re.fullmatch(r"\(\d+(\.\d+)?\)", cleaned):
        cleaned = "-" + cleaned[1:-1]
    return float(cleaned) if re.fullmatch(r"-?(\d+(\.\d*)?|\.\d+)", cleaned) else None


def _read_table(settings: Settings, path: Path) -> tuple[list[str], list[dict[str, str]], ColumnMap]:
    """Find the header row (exports often start with account details) and the rows below it."""
    rows = list(csv.reader(path.read_text(encoding="utf-8-sig").splitlines()))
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
            raise IngestError(f"{path.name}: no header row found")
        i, row = headers[0]
        # The local model sometimes confuses price with value, so its guess is never applied.
        guess = map_columns_with_llm(settings, row).model_dump(exclude_none=True)
        raise IngestError(
            f"{path.name}: unfamiliar columns {row}. Check this guess, correct it, and add it "
            f"to csv_columns in config.yaml: {guess}"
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


def parse_export(settings: Settings, path: Path) -> tuple[frozenset[str], list[tuple[Holding, float]]]:
    """Read one export. Returns its header set and (holding, market value) pairs."""
    headers, records, columns = _read_table(settings, path)

    def cell(record: dict[str, str], header: str | None) -> str:
        return record.get(header, "") if header else ""

    positions: list[tuple[Holding, float]] = []
    currencies: set[str] = set()
    for record in records:
        ticker, name = cell(record, columns.ticker), cell(record, columns.name)
        label = ticker or name
        if not label or re.match(r"(grand |sub ?)?total\b", label, re.IGNORECASE):
            continue
        value = parse_number(cell(record, columns.value))
        if value is None and columns.quantity and columns.price:
            quantity = parse_number(cell(record, columns.quantity))
            price = parse_number(cell(record, columns.price))
            value = quantity * price if quantity is not None and price is not None else None
        if value is None:
            # Footnotes fill one cell; a real position we cannot value must not vanish silently.
            if sum(map(bool, record.values())) < 3:
                continue
            raise IngestError(f"{path.name}: no market value for {redact(label)}")
        if value <= 0:
            continue
        currencies.add(cell(record, columns.currency).upper())
        holding = Holding(
            ticker=redact(ticker.upper() or name),
            name=redact(name or ticker),
            weight=0,
            asset_class=redact(_asset_class(cell(record, columns.asset_class), name)),
        )
        positions.append((holding, value))
    if len(currencies - {""}) > 1:
        raise IngestError(f"{path.name}: mixed currencies {sorted(currencies)} are not supported")
    if not positions:
        raise IngestError(f"{path.name}: no holdings found")
    return frozenset(headers), positions


def ingest(settings: Settings) -> tuple[list[Holding], list[str]]:
    """Rebuild holdings.csv from the inbox. Returns the holdings and any skipped files.

    Exports with the same columns are treated as versions of one report: the newest wins.
    Exports with different columns (another broker) are combined.
    """
    check_stop(settings)
    inbox = settings.root / "data" / "inbox"
    files = sorted(
        (f for f in inbox.iterdir() if f.suffix.lower() == ".csv"),
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )
    if not files:
        raise IngestError("no CSV files in data/inbox/")
    seen: set[frozenset[str]] = set()
    skipped: list[str] = []
    totals: dict[str, float] = {}
    merged: dict[str, Holding] = {}
    for path in files:
        layout, positions = parse_export(settings, path)
        if layout in seen:
            skipped.append(path.name)
            continue
        seen.add(layout)
        for holding, value in positions:
            merged.setdefault(holding.ticker, holding)
            totals[holding.ticker] = totals.get(holding.ticker, 0) + value
    grand_total = sum(totals.values())
    holdings = [
        h.model_copy(update={"weight": round(100 * totals[t] / grand_total, 2)})
        for t, h in merged.items()
    ]
    holdings.sort(key=lambda h: -h.weight)
    out = settings.root / "data" / "holdings.csv"
    draft = out.with_suffix(".tmp")
    with draft.open("w", newline="") as f:
        writer = csv.DictWriter(f, FIELDS)
        writer.writeheader()
        writer.writerows(h.model_dump() for h in holdings)
    draft.replace(out)
    return holdings, skipped


def read_holdings(settings: Settings) -> list[Holding]:
    path = settings.root / "data" / "holdings.csv"
    if not path.exists():
        return []
    with path.open(newline="") as f:
        return [Holding.model_validate(row) for row in csv.DictReader(f)]
