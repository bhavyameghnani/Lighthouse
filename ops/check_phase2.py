"""Phase 2 live check: store 3 invented events in a throwaway Cognee store and search them."""

import asyncio
import tempfile
import time
from pathlib import Path

from sentinel.config import get_settings
from sentinel.memory import Event, add_events, load_cognee, search_events

EVENTS = [
    Event(date="2026-12-01", ticker="AAA", source="https://example.com/1",
          summary="Aster Foods cut its dividend after weak rural demand"),
    Event(date="2026-12-02", ticker="BBB", source="https://example.com/2",
          summary="Boreal Bank's chief executive resigned; the CFO takes over"),
    Event(date="2026-12-03", ticker="CCC", source="https://example.com/3",
          summary="Cobalt Motors recalled 40,000 electric scooters over battery fires"),
]
QUERIES = {
    "AAA": "lower shareholder payout",
    "BBB": "management change at a lender",
    "CCC": "product safety problem with vehicles",
}


async def main() -> None:
    with tempfile.TemporaryDirectory() as folder:
        settings = get_settings().model_copy(update={"root": Path(folder)})
        start = time.time()
        await add_events(settings, EVENTS)
        print(f"added 3 events in {time.time() - start:.0f}s")
        for ticker, query in QUERIES.items():
            start = time.time()
            hits = await search_events(settings, query, top_k=1)
            print(f"{query!r} -> {hits} ({time.time() - start:.1f}s)")
            assert hits and ticker in hits[0], f"expected {ticker}"
        from cognee.infrastructure.databases.graph import get_graph_engine

        load_cognee(settings)
        nodes, edges = await (await get_graph_engine()).get_graph_data()
        print(f"graph: {len(nodes)} nodes, {len(edges)} edges")
        print("entities:", sorted(n[1].get("name", "") for n in nodes if n[1].get("type") == "Entity"))


asyncio.run(main())
