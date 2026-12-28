"""Daily and weekly price moves from Yahoo Finance. Only ticker symbols leave the machine."""

import logging

import yfinance
from pydantic import BaseModel

from sentinel import portfolio
from sentinel.config import Settings

log = logging.getLogger(__name__)
WEEK_SESSIONS = 5


class Move(BaseModel):
    ticker: str
    as_of: str
    daily_pct: float
    weekly_pct: float


def yahoo_symbol(settings: Settings, ticker: str) -> str:
    if symbol := portfolio.symbols(settings).get(ticker):
        return symbol
    return ticker if "." in ticker else ticker + settings.prices.default_suffix


def compute_move(ticker: str, closes: list[tuple[str, float]]) -> Move | None:
    """Compare the latest close with the previous one and with five sessions earlier."""
    if len(closes) <= WEEK_SESSIONS:
        return None
    last_date, last = closes[-1]

    def change(previous: float) -> float:
        return round(100 * (last / previous - 1), 2)

    return Move(
        ticker=ticker,
        as_of=last_date,
        daily_pct=change(closes[-2][1]),
        weekly_pct=change(closes[-1 - WEEK_SESSIONS][1]),
    )


def get_move(settings: Settings, ticker: str) -> Move | None:
    """None means the price is unavailable; callers must say so rather than assume no move."""
    try:
        history = yfinance.Ticker(yahoo_symbol(settings, ticker)).history(period="1mo")
    except Exception as error:  # yfinance raises many types when Yahoo changes something
        log.warning("no price for %s (%s)", ticker, type(error).__name__)
        return None
    if history.empty:
        log.warning("no price for %s", ticker)
        return None
    closes = [(str(day.date()), float(c)) for day, c in history["Close"].dropna().items()]
    return compute_move(ticker, closes)


def latest_price(settings: Settings, ticker: str) -> tuple[str, float] | None:
    """The date and value of the last close, if it is in the owner's currency."""
    try:
        quote = yfinance.Ticker(yahoo_symbol(settings, ticker))
        closes = quote.history(period="1mo")["Close"].dropna()
        currency = quote.history_metadata.get("currency")
    except Exception as error:  # yfinance raises many types when Yahoo changes something
        log.warning("no price for %s (%s)", ticker, type(error).__name__)
        return None
    if closes.empty or currency != settings.prices.currency:
        log.warning("no %s price for %s", settings.prices.currency, ticker)
        return None
    return str(closes.index[-1].date()), float(closes.iloc[-1])
