"""Limits enforced in code: a tool allowlist, the owner's STOP file and a monthly spending cap."""

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import ToolMessage

# The file tools reach only the run's own state and /memories/. 'task' is left out on purpose:
# a subagent's model calls would not pass through this middleware.
ALLOWED = {
    "list_headlines", "read_article", "save_finding",
    "ls", "read_file", "write_file", "edit_file",
}


class LimitReached(RuntimeError):
    """The run must end: stopped by the owner, or over budget."""


def check_stop() -> None:
    path = os.environ.get("SCOUT_STOP_FILE")
    if path and Path(path).exists():
        raise LimitReached("STOP file present; no runs allowed")


def cost_usd(usage: dict[str, Any]) -> float:
    price_in = float(os.environ["SCOUT_PRICE_INPUT"])
    price_out = float(os.environ["SCOUT_PRICE_OUTPUT"])
    return (usage["input_tokens"] * price_in + usage["output_tokens"] * price_out) / 1_000_000


def month_spend() -> float:
    """Kept in a file, because the local server forgets its store when it restarts."""
    ledger = Path(os.environ["SCOUT_LEDGER"])
    spent = json.loads(ledger.read_text()) if ledger.exists() else {}
    return spent.get(datetime.now(UTC).strftime("%Y-%m"), 0.0)


def add_spend(usd: float) -> None:
    ledger = Path(os.environ["SCOUT_LEDGER"])
    draft = ledger.with_name(ledger.name + ".tmp")
    month = datetime.now(UTC).strftime("%Y-%m")
    draft.write_text(json.dumps({month: month_spend() + usd}))
    draft.replace(ledger)


class Limits(AgentMiddleware):
    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse:
        check_stop()
        if await asyncio.to_thread(month_spend) >= float(os.environ["SCOUT_MONTHLY_USD"]):
            raise LimitReached("the scout has used its budget for this month")
        tools = [t for t in request.tools if getattr(t, "name", "") in ALLOWED]
        response = await handler(request.override(tools=tools))
        used = [m.usage_metadata for m in response.result if getattr(m, "usage_metadata", None)]
        await asyncio.to_thread(add_spend, sum(map(cost_usd, used)))
        return response

    async def awrap_tool_call(self, request: Any, handler: Callable[[Any], Awaitable[Any]]) -> Any:
        check_stop()
        name = request.tool_call["name"]
        if name not in ALLOWED:
            text = f"tool {name!r} is not on the allowlist"
            return ToolMessage(text, tool_call_id=request.tool_call["id"], status="error")
        return await handler(request)
