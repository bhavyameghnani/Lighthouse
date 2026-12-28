"""Phase 3 live check: ingest, poll news and fetch prices.

Uses the real inbox if it has a CSV; otherwise an invented portfolio in a temporary folder.
"""

import tempfile
from pathlib import Path

from sentinel import portfolio
from sentinel.config import get_settings
from sentinel.governance import redact
from sentinel.ingest import ingest
from sentinel.news import holding_patterns, match, poll, topic_patterns
from sentinel.prices import get_move

SAMPLE = """Client ID,ZZ0000
Demat account,1200000000000000
Symbol,Company Name,Quantity,LTP
RELIANCE,Reliance Industries Ltd,10,100
HDFCBANK,HDFC Bank Ltd,10,100
INFY,Infosys Ltd,10,100
TCS,Tata Consultancy Services Ltd,10,100
"""

settings = get_settings()
with tempfile.TemporaryDirectory() as folder:
    if not list((settings.root / "data/inbox").glob("*.[cC][sS][vV]")):
        print("inbox is empty: using an INVENTED sample portfolio")
        settings = settings.model_copy(update={"root": Path(folder)})
        (Path(folder) / "data/inbox").mkdir(parents=True)
        (Path(folder) / "data/inbox/sample.csv").write_text(SAMPLE)
    holdings, skipped = ingest(settings)
    text = (settings.root / "data/holdings.csv").read_text()
    print(text, f"skipped: {skipped}", sep="")
    assert redact(text) == text, "holdings.csv contains something like an account number"

    items = poll(settings)
    matched = match(
        items,
        holding_patterns(holdings, portfolio.aliases(settings)) | topic_patterns(settings.themes),
    )
    print(f"new items: {len(items)}, matched: {len(matched)}, second poll: {len(poll(settings))}")
    for item, tickers in matched[:8]:
        print(f"  {tickers} {item.title} ({item.source})")
    for holding in holdings:
        print(get_move(settings, holding.ticker) or f"{holding.ticker}: price unavailable")
