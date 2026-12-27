"""Phase 0 check: the local model returns a tool call. Run: uv run python ops/check_phase0.py"""

from langchain_ollama import ChatOllama


def read_holdings(asset_class: str) -> str:
    """Return the owner's holdings in one asset class, e.g. 'equity'."""
    return ""


llm = ChatOllama(model="qwen3:8b", num_ctx=16384, keep_alive="10m", temperature=0)
reply = llm.bind_tools([read_holdings]).invoke("Which equity holdings do I have? Use the tool.")
print(reply.tool_calls)
assert reply.tool_calls and reply.tool_calls[0]["name"] == "read_holdings", "no tool call returned"
