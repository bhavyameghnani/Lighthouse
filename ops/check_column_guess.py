"""Check the local model's column matching on unfamiliar (invented) broker headers."""

from sentinel.config import get_settings
from sentinel.ingest import map_columns_with_llm

CASES = [  # headers, expected name or ticker header, expected (value) or (quantity, price)
    (["Paper", "Bought For", "Worth Now", "Kind"], "Paper", ("Worth Now",)),
    (["Share", "Held", "Avg Cost", "Rate Today", "Gain"], "Share", ("Held", "Rate Today")),
    (["Fund", "Invested Amt", "Mkt Val Today", "P&L"], "Fund", ("Mkt Val Today",)),
    (["Code", "Holding Of", "No. of Shares", "Purchase Rate", "Close"], "Code",
     ("No. of Shares", "Close")),
]
passed = 0
for headers, label, amounts in CASES:
    m = map_columns_with_llm(get_settings(), headers)
    ok = label in (m.ticker, m.name) and ((m.value,) == amounts or
                                          (m.value is None and (m.quantity, m.price) == amounts))
    passed += ok
    print("ok  " if ok else "FAIL", headers, "->", m.model_dump(exclude_none=True))
print(f"{passed}/{len(CASES)} correct")
