"""The owner's assets and SIPs, with amounts, in data/portfolio.db.

Amounts stay in this file's database. Everything else in Sentinel, including every model prompt,
sees only the weights that publish() writes to data/holdings.csv.
"""

import json
import logging
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from sentinel.config import Settings
from sentinel.governance import shareable
from sentinel.ingest import Holding, Kind, Position, read_holdings, write_holdings
from sentinel.store import today

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS assets(
    ticker TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, asset_class TEXT NOT NULL,
    units REAL, invested REAL, value REAL, value_date TEXT, weight REAL,
    symbol TEXT NOT NULL DEFAULT '', aliases TEXT NOT NULL DEFAULT '[]',
    price REAL, price_date TEXT, source TEXT NOT NULL DEFAULT 'manual');
CREATE TABLE IF NOT EXISTS sips(
    id INTEGER PRIMARY KEY, ticker TEXT NOT NULL REFERENCES assets(ticker) ON DELETE CASCADE,
    amount REAL NOT NULL, day INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1);
"""


class Asset(BaseModel):
    ticker: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=120)
    kind: Kind = "fund"
    asset_class: str = Field(default="equity", min_length=1, max_length=40)
    units: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    invested: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    value: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    value_date: str | None = None
    weight: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    symbol: str = Field(default="", max_length=30, pattern=r"^[A-Za-z0-9.^=&-]*$")
    aliases: list[str] = []
    price: float | None = None  # set by imports and refresh(), not by the owner
    price_date: str | None = None
    source: Literal["manual", "inbox", "upload"] = "manual"

    @field_validator("ticker", "name", "asset_class")
    @classmethod
    def safe_to_share(cls, text: str) -> str:
        """These fields reach the cloud model through holdings.csv."""
        return shareable(text)

    def worth(self) -> float | None:
        """Units at the latest price, otherwise the value the owner entered."""
        if self.units is not None and self.price is not None:
            return self.units * self.price
        return self.value


class Sip(BaseModel):
    id: int | None = None
    ticker: str
    amount: float = Field(gt=0, allow_inf_nan=False)
    day: int = Field(ge=1, le=31)
    active: bool = True


class Summary(BaseModel):
    """How holdings.csv was computed. 'missing' assets are not in it, or block rupee weights."""

    mode: Literal["amounts", "percentages"]
    missing: list[str]
    holdings: list[Holding]


def _path(settings: Settings) -> Path:
    return settings.root / "data" / "portfolio.db"


def exists(settings: Settings) -> bool:
    return _path(settings).exists()


@contextmanager
def _open(settings: Settings) -> Iterator[sqlite3.Connection]:
    """Open portfolio.db. The first time, start from the weights already in holdings.csv."""
    path = _path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys = ON")
        db.executescript(SCHEMA)
        with db:
            if db.execute("PRAGMA user_version").fetchone()[0] == 0:
                for h in read_holdings(settings):
                    kind = guess_kind(settings, h.ticker, h.name, h.asset_class)
                    seed = Asset(**h.model_dump(exclude={"kind"}), kind=kind, source="inbox")
                    _put(db, seed)
                db.execute("PRAGMA user_version = 1")
        with db:
            yield db
    finally:
        db.close()


def _put(db: sqlite3.Connection, asset: Asset) -> None:
    row = asset.model_dump() | {"aliases": json.dumps(asset.aliases)}
    # An upsert, not REPLACE: replacing the row would delete the asset's SIPs.
    updates = ", ".join(f"{c} = excluded.{c}" for c in row if c != "ticker")
    db.execute(
        f"INSERT INTO assets({', '.join(row)}) VALUES ({', '.join(f':{c}' for c in row)}) "
        f"ON CONFLICT(ticker) DO UPDATE SET {updates}",
        row,
    )


def _all(db: sqlite3.Connection) -> list[Asset]:
    rows = db.execute("SELECT * FROM assets ORDER BY name").fetchall()
    return [Asset(**(dict(r) | {"aliases": json.loads(r["aliases"])})) for r in rows]


def guess_kind(settings: Settings, ticker: str, name: str, asset_class: str) -> Kind:
    text = f"{name} {asset_class}".lower()
    if ticker in settings.prices.symbols:  # mapped by hand, which only funds need
        return "fund"
    rules: tuple[tuple[Kind, str], ...] = (
        ("fund", r"\b(fund|etf|mutual|scheme|direct plan|growth)\b"),
        ("fd", r"\b(fd|fixed deposit|deposit)\b"),
        ("ppf", r"\b(ppf|public provident)\b"),
        ("epf", r"\b(epf|provident)\b"),
        ("bond", r"\b(bonds?|debentures?|fixed income)\b"),
        ("cash", r"\bcash\b"),
    )
    return next((kind for kind, pattern in rules if re.search(pattern, text)), "stock")


# --- assets and SIPs --------------------------------------------------------


def assets(settings: Settings) -> list[Asset]:
    with _open(settings) as db:
        return _all(db)


def save_asset(settings: Settings, asset: Asset) -> Summary:
    """Add or change an asset. The price is kept only while it still belongs to the same symbol."""
    with _open(settings) as db:
        old = next((a for a in _all(db) if a.ticker == asset.ticker), None)
        same = old is not None and old.symbol == asset.symbol
        kept = {"price": old.price, "price_date": old.price_date} if old and same else {}
        kept |= {"source": old.source} if old else {}
        blank = {"price": None, "price_date": None}
        dated = {} if asset.value is None or asset.value_date else {"value_date": today(settings)}
        _put(db, asset.model_copy(update=blank | kept | dated))
    return publish(settings)


def delete_asset(settings: Settings, ticker: str) -> Summary:
    """Remove an asset and its SIPs."""
    with _open(settings) as db:
        db.execute("DELETE FROM assets WHERE ticker = ?", (ticker,))
    return publish(settings)


def sips(settings: Settings) -> list[Sip]:
    if not exists(settings):
        return []
    with _open(settings) as db:
        return [Sip(**dict(r)) for r in db.execute("SELECT * FROM sips ORDER BY day, id")]


def save_sip(settings: Settings, sip: Sip) -> None:
    with _open(settings) as db:
        if not db.execute("SELECT 1 FROM assets WHERE ticker = ?", (sip.ticker,)).fetchone():
            raise ValueError(f"unknown asset {sip.ticker}")
        db.execute(
            "INSERT INTO sips(id, ticker, amount, day, active) "
            "VALUES (:id, :ticker, :amount, :day, :active) ON CONFLICT(id) DO UPDATE SET "
            "ticker = excluded.ticker, amount = excluded.amount, day = excluded.day, "
            "active = excluded.active",
            sip.model_dump(),
        )


def delete_sip(settings: Settings, sip_id: int) -> None:
    with _open(settings) as db:
        db.execute("DELETE FROM sips WHERE id = ?", (sip_id,))


# --- lookups used by news and prices ----------------------------------------


def symbols(settings: Settings) -> dict[str, str]:
    """Yahoo symbols by ticker: those in the database win over config.local.yaml."""
    known = dict(settings.prices.symbols)
    if exists(settings):
        known |= {a.ticker: a.symbol for a in assets(settings) if a.symbol}
    return known


def aliases(settings: Settings) -> dict[str, list[str]]:
    """Extra names by ticker: those in the database win over config.local.yaml."""
    known = dict(settings.aliases)
    if exists(settings):
        known |= {a.ticker: a.aliases for a in assets(settings) if a.aliases}
    return known


# --- import -----------------------------------------------------------------


def _name_key(name: str) -> frozenset[str]:
    """The words that tell funds apart, so 'X Mid Cap Fund - Direct Growth' equals 'X Mid Cap'."""
    common = {"fund", "direct", "plan", "growth", "option", "the", "ltd", "limited"}
    return frozenset(re.findall(r"\w+", name.lower())) - common


def find_owned(owned: list[Asset], position: Position) -> str | None:
    """The asset a row belongs to: the same code, or else the same name if only one has it."""
    if any(a.ticker == position.ticker for a in owned):
        return position.ticker
    key = _name_key(position.name)
    same = [a.ticker for a in owned if key and _name_key(a.name) == key]
    return same[0] if len(same) == 1 else None


def combine(positions: list[Position]) -> list[Position]:
    """Add up positions in the same security, for example two folios of one fund."""
    merged: dict[str, Position] = {}
    for p in positions:
        old = merged.get(p.ticker)
        if old is None:
            merged[p.ticker] = p
            continue
        both_units = old.units is not None and p.units is not None
        both_costs = old.invested is not None and p.invested is not None
        merged[p.ticker] = old.model_copy(update={
            "value": old.value + p.value,
            "units": old.units + p.units if both_units else None,
            "invested": old.invested + p.invested if both_costs else None,
        })
    return list(merged.values())


def apply_import(
    settings: Settings,
    positions: list[Position],
    percent: bool,
    source: Literal["inbox", "upload"],
    remove: list[str] | None = None,
) -> Summary:
    """Save imported positions, all or nothing. Names and kinds the owner edited are kept."""
    day = today(settings)
    with _open(settings) as db:
        known = {a.ticker: a for a in _all(db)}
        for p in combine(positions):
            asset = known.get(p.ticker) or Asset(
                ticker=p.ticker, name=p.name, asset_class=p.asset_class,
                kind=guess_kind(settings, p.ticker, p.name, p.asset_class),
            )
            changes: dict[str, object] = {"source": source}
            if percent:
                changes["weight"] = p.value
            elif p.units:
                changes |= {"units": p.units, "price": p.value / p.units, "price_date": day,
                            "value": None, "value_date": None}
            else:
                changes |= {"units": None, "value": p.value, "value_date": day}
            if p.invested is not None and not percent:
                changes["invested"] = p.invested
            # Build it again rather than copy it, so that the imported numbers are validated.
            _put(db, Asset(**(asset.model_dump() | changes)))
        db.executemany("DELETE FROM assets WHERE ticker = ?", [(t,) for t in remove or []])
    return publish(settings)


# --- weights ----------------------------------------------------------------


def publish(settings: Settings) -> Summary:
    """Write holdings.csv.

    Percentages and amounts are never mixed: amounts are used once every asset has one. Until
    then the last known percentages are used, and assets without one are left out and reported.
    """
    with _open(settings) as db:
        db.execute("BEGIN IMMEDIATE")  # the UI and a job may publish at the same time
        owned = _all(db)
        worth = {a.ticker: a.worth() for a in owned}
        total = sum(v for v in worth.values() if v is not None)
        missing = [a.ticker for a in owned if worth[a.ticker] is None]
        if owned and not missing and total > 0:
            mode: Literal["amounts", "percentages"] = "amounts"
            shares = {t: 100 * (v or 0) / total for t, v in worth.items()}
            db.executemany(
                "UPDATE assets SET weight = ? WHERE ticker = ?", [(s, t) for t, s in shares.items()]
            )
        else:
            mode = "percentages"
            known = {a.ticker: a.weight for a in owned if a.weight is not None}
            known_total = sum(known.values())
            shares = {t: 100 * w / known_total for t, w in known.items()} if known_total else {}
        holdings = [
            Holding(ticker=a.ticker, name=a.name, weight=round(shares[a.ticker], 2),
                    asset_class=a.asset_class, kind=a.kind)
            for a in owned
            if shares.get(a.ticker)
        ]
        holdings.sort(key=lambda h: -h.weight)
        if holdings or not owned:  # never replace good weights with nothing
            write_holdings(settings, holdings)
    return Summary(mode=mode, missing=missing, holdings=holdings)


def refresh(settings: Settings, only: str | None = None) -> list[str]:
    """Update prices of assets held in units, then the weights. Returns tickers without a price."""
    from sentinel.prices import latest_price  # imported here: prices.py looks up symbols above

    if not exists(settings):
        return []
    failed = []
    for asset in assets(settings):
        if only not in (None, asset.ticker) or asset.units is None or not Holding.is_market(asset.kind):
            continue
        found = latest_price(settings, asset.ticker)
        if found is None:
            failed.append(asset.ticker)
            continue
        with _open(settings) as db:
            db.execute(
                "UPDATE assets SET price_date = ?, price = ? WHERE ticker = ?",
                (*found, asset.ticker),
            )
    publish(settings)
    return failed
