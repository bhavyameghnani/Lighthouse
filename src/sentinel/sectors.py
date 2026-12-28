"""What the funds hold: sector exposure, top companies, and the news that concerns them.

Yahoo lists only 8 to 10 companies per fund, so the look-through is partial.
"""

import json
import logging
import re
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import yfinance
from pydantic import BaseModel

from sentinel import store
from sentinel.config import Settings
from sentinel.governance import connect
from sentinel.ingest import Holding, read_holdings
from sentinel.news import short_name
from sentinel.prices import yahoo_symbol

log = logging.getLogger(__name__)
SECTOR, COMPANY = "Sector: ", "Company: "  # prefixes of indirect news targets
REFRESH_DAYS, STALE_DAYS = 7, 45
_NOT_A_COMPANY = re.compile(r"\b(etf|fund|treps|repo|t-?bills?|government|goi|gsec)\b|%", re.I)

# After a company's name, these mean a different company: SBI Life, L&T Finance, Cyient DLM.
_SUBSIDIARY = (
    r"(?!\s+(?:DLM|AMC|MF|Mutual Fund|Life|General|Cards?|Securities|Capital|Finance|Financial|"
    r"Payments|Africa|Technology Services|Technologies|Foundation|Ventures|Infra|Power|Realty)\b)"
)


class Company(BaseModel):
    name: str
    symbol: str
    share: float  # fraction of the fund


class Profile(BaseModel):
    sectors: dict[str, float]  # fraction of the whole fund, by Yahoo's sector name
    companies: list[Company] = []


class Exposure(BaseModel):
    sectors: dict[str, float]  # % of the portfolio, largest first
    companies: dict[str, dict[str, float]]  # company: {fund name: % of that fund}
    symbols: dict[str, str]  # company: Yahoo symbol
    uncovered: list[str]  # funds and stocks without sector data
    stale: list[str]


def is_indirect(target: str) -> bool:
    return target.startswith((SECTOR, COMPANY))


# --- profiles ---------------------------------------------------------------


def _company_name(name: str) -> str:
    name = re.sub(r"\s+(Ordinary Shares|Registered Shs)$|\s*\(.*?\)|^The ", "", name)
    return short_name(name).replace("|", "/")


def fetch_profile(settings: Settings, holding: Holding) -> Profile | None:
    """Sector weights of one fund or stock from Yahoo, or None if it has none."""
    quote = yfinance.Ticker(yahoo_symbol(settings, holding.ticker))
    try:
        if holding.kind == "stock":
            sector = (quote.info.get("sectorKey") or "").replace("-", "_")
            sector = sector.replace("real_estate", "realestate")  # funds spell it this way
            return Profile(sectors={sector: 1}) if sector else None
        fund = quote.funds_data
        # Sector weights describe only the shares in a fund, not its bonds, gold or cash.
        shares = (fund.asset_classes or {}).get("stockPosition", 1)
        sectors = {k: v * shares for k, v in (fund.sector_weightings or {}).items() if v > 0}
        rows = fund.top_holdings.reset_index().to_dict("records") if sectors else []
    except Exception as error:  # yfinance raises many types when Yahoo changes something
        log.warning("no sector data for %s (%s)", holding.ticker, type(error).__name__)
        return None
    companies = [
        Company(name=_company_name(r["Name"]), symbol=r["Symbol"], share=r["Holding Percent"])
        for r in rows
        if not _NOT_A_COMPANY.search(r["Name"])
    ]
    return Profile(sectors=sectors, companies=companies) if sectors else None


def refresh_profiles(settings: Settings) -> None:
    """Fetch missing or week-old profiles, trying each at most once a day. Failures keep old data."""
    now = store.now_utc()
    day_ago, week_ago = ((now - timedelta(days=d)).isoformat() for d in (1, REFRESH_DAYS))
    with connect(settings) as db:
        rows = db.execute("SELECT ticker, fetched_at, checked_at FROM fund_profiles").fetchall()
    known = {ticker: (fetched, checked) for ticker, fetched, checked in rows}

    def due(ticker: str) -> bool:
        fetched, checked = known.get(ticker, ("", ""))
        return (fetched or "") < week_ago and checked < day_ago

    wanted = [h for h in read_holdings(settings) if h.is_market(h.kind) and due(h.ticker)]
    if not wanted:
        return
    with ThreadPoolExecutor(max_workers=4) as pool:
        found = list(pool.map(lambda h: fetch_profile(settings, h), wanted))
    with connect(settings) as db:
        for holding, profile in zip(wanted, found, strict=True):
            db.execute(
                "INSERT INTO fund_profiles(ticker, checked_at) VALUES (?, ?) "
                "ON CONFLICT(ticker) DO UPDATE SET checked_at = excluded.checked_at",
                (holding.ticker, now.isoformat()),
            )
            if profile:
                db.execute(
                    "UPDATE fund_profiles SET profile = ?, fetched_at = ? WHERE ticker = ?",
                    (profile.model_dump_json(), now.isoformat(), holding.ticker),
                )


def company_sector(settings: Settings, known: Exposure, company: str) -> str | None:
    """The sector of a company inside a fund. Looked up once, then kept with the profiles."""
    symbol = known.symbols.get(company)
    if not symbol:
        return None
    with connect(settings) as db:
        row = db.execute("SELECT profile FROM fund_profiles WHERE ticker = ?", (symbol,)).fetchone()
    if row and row[0]:
        profile = Profile(**json.loads(row[0]))
    else:
        stock = Holding(ticker=symbol, name=company, weight=0, asset_class="equity", kind="stock")
        found = fetch_profile(settings, stock)
        if not found:
            return None
        profile, now = found, store.now_utc().isoformat()
        with connect(settings) as db:
            db.execute(
                "INSERT OR REPLACE INTO fund_profiles VALUES (?, ?, ?, ?)",
                (symbol, profile.model_dump_json(), now, now),
            )
    key = next(iter(profile.sectors))
    return settings.sectors[key].name if key in settings.sectors else None


def exposure(settings: Settings) -> Exposure:
    """Combine portfolio weights with what each fund holds."""
    with connect(settings) as db:
        rows = db.execute(
            "SELECT ticker, profile, fetched_at FROM fund_profiles WHERE profile IS NOT NULL"
        ).fetchall()
    profiles = {t: (Profile(**json.loads(p)), datetime.fromisoformat(at)) for t, p, at in rows}
    result = Exposure(sectors={}, companies={}, symbols={}, uncovered=[], stale=[])
    totals: dict[str, float] = {}
    names: dict[str, str] = {}  # one name per symbol, as funds may spell it differently
    for h in read_holdings(settings):
        if not h.is_market(h.kind):
            continue
        if h.ticker not in profiles:
            result.uncovered.append(h.name)
            continue
        profile, fetched = profiles[h.ticker]
        if store.now_utc() - fetched > timedelta(days=STALE_DAYS):
            result.stale.append(h.name)
        for key, share in profile.sectors.items():
            totals[key] = totals.get(key, 0) + h.weight * share
        for c in profile.companies:
            name = names.setdefault(c.symbol, c.name)
            result.symbols[name] = c.symbol
            result.companies.setdefault(name, {})[h.name] = round(100 * c.share, 1)
    result.sectors = {
        settings.sectors[k].name if k in settings.sectors else k: round(v, 1)
        for k, v in sorted(totals.items(), key=lambda x: -x[1])
    }
    return result


# --- news -------------------------------------------------------------------


def _pattern(words: Iterable[str], exact: bool = False) -> re.Pattern[str]:
    """Match whole words. Words in capitals keep their case, so 'IT stocks' never means 'it'."""
    options = [
        re.escape(w) if exact or re.search(r"\b[A-Z]{2,}\b", w) else f"(?i:{re.escape(w)})"
        for w in words
    ]
    after = _SUBSIDIARY if exact else ""
    return re.compile(rf"(?<![\w&])(?:{'|'.join(options)})(?![\w&]){after}")


def patterns(settings: Settings, known: Exposure) -> dict[str, re.Pattern[str]]:
    """Patterns for the sectors that matter to this portfolio and the companies inside its funds."""
    least = settings.thresholds.sector_min_pct
    found = {
        SECTOR + s.name: _pattern(s.keywords)
        for s in settings.sectors.values()
        if known.sectors.get(s.name, 0) >= least
    }
    for name in known.companies:
        # Company names can be ordinary words, such as 'Eternal', so they must match exactly.
        found[COMPANY + name] = _pattern([name, *settings.company_names.get(name, [])], exact=True)
    return found


def describe(settings: Settings, targets: list[str]) -> str:
    """Plain sentences on why indirect and watchlist targets matter to the owner."""
    stocks = {w.ticker: w for w in store.watched_stocks(settings)}
    held = {h.ticker for h in read_holdings(settings)}
    known = exposure(settings) if any(map(is_indirect, targets)) else None
    lines = []
    for target in targets:
        if target in stocks and target not in held:
            why = f" Reason: {stocks[target].reason}." if stocks[target].reason else ""
            lines.append(f"{stocks[target].name} is on the owner's watchlist and is not held.{why}")
        elif known and target.startswith(SECTOR):
            name = target.removeprefix(SECTOR)
            if name in known.sectors:
                lines.append(f"{name} make up about {known.sectors[name]:.0f}% of the portfolio, "
                             "through funds and shares.")
        elif known and target.startswith(COMPANY):
            name = target.removeprefix(COMPANY)
            for fund, share in known.companies.get(name, {}).items():
                lines.append(f"{name} is a top holding of {fund}: {share}% of that fund.")
    return "\n".join(lines)
