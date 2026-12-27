"""Cognee event memory (fully local) and scoped Markdown memory files."""

import json
import logging
import os
from pathlib import Path
from types import ModuleType

from pydantic import BaseModel

from sentinel.config import Settings
from sentinel.governance import check_memory_write, redact

log = logging.getLogger(__name__)

DATASET = "sentinel_events"
OLLAMA = "http://localhost:11434"


class Event(BaseModel):
    date: str
    ticker: str
    summary: str
    source: str

    def as_text(self) -> str:
        return redact(f"{self.date} | {self.ticker} | {self.summary} | Source: {self.source}")


# --- Markdown files ---------------------------------------------------------


def read_memory(settings: Settings, scope: str) -> str:
    """All Markdown files in user/, agent/ or org/, each under its own heading."""
    if scope not in ("user", "agent", "org"):
        raise ValueError(f"unknown memory scope {scope!r}")
    files = sorted((settings.root / "memories" / scope).glob("*.md"))
    return "\n\n".join(f"## memories/{scope}/{f.name}\n{f.read_text()}" for f in files)


def write_memory(settings: Settings, relative: str, text: str) -> None:
    """Replace one file under user/ or agent/. Identifiers are masked; org/ raises."""
    path = check_memory_write(settings, relative)
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_name(path.name + ".tmp")
    draft.write_text(redact(text))
    draft.replace(path)


# --- Cognee -----------------------------------------------------------------


def cognee_env(settings: Settings) -> dict[str, str]:
    """Settings that keep Cognee on this machine: Ollama models and embedded stores."""
    local = settings.models.local
    base = settings.root / "data" / "cognee"
    return {
        "LLM_PROVIDER": "ollama",
        "LLM_MODEL": local.chat,
        "LLM_ENDPOINT": OLLAMA,
        "LLM_API_KEY": "ollama",
        "LLM_MAX_COMPLETION_TOKENS": "4096",
        "LLM_MAX_CONCURRENT_REQUESTS": "1",
        "LLM_ARGS": json.dumps({"num_ctx": local.num_ctx, "think": False}),
        "OLLAMA_NUM_CTX": str(local.num_ctx),
        "EMBEDDING_PROVIDER": "ollama",
        "EMBEDDING_MODEL": local.embeddings,
        "EMBEDDING_ENDPOINT": f"{OLLAMA}/api/embed",
        "EMBEDDING_DIMENSIONS": "768",
        "EMBEDDING_BATCH_SIZE": "5",
        "EMBEDDING_MAX_CONCURRENT_REQUESTS": "1",
        "HUGGINGFACE_TOKENIZER": "nomic-ai/nomic-embed-text-v1.5",
        "DB_PROVIDER": "sqlite",
        "VECTOR_DB_PROVIDER": "lancedb",
        "GRAPH_DATABASE_PROVIDER": "ladybug",
        "DATA_ROOT_DIRECTORY": str(base / "data"),
        "SYSTEM_ROOT_DIRECTORY": str(base / "system"),
        "CACHE_ROOT_DIRECTORY": str(base / "cache"),
        "COGNEE_LOGS_DIR": str(base / "logs"),
        "ENABLE_BACKEND_ACCESS_CONTROL": "false",
        "CACHING": "false",
        "LOG_LEVEL": "WARNING",  # INFO logs include search queries
        "TELEMETRY_DISABLED": "1",
        "COGNEE_TRACING_ENABLED": "false",
        # LiteLLM, used by Cognee, otherwise loads our .env and downloads a price list.
        "LITELLM_MODE": "PRODUCTION",
        "LITELLM_LOCAL_MODEL_COST_MAP": "True",
    }


def load_cognee(settings: Settings) -> ModuleType:
    """Import Cognee only after its environment is set; it reads settings on import."""
    os.environ.update(cognee_env(settings))
    # Otherwise Cognee loads our .env, with keys it should not see, into the environment.
    empty = settings.root / "data/cognee/empty.env"
    empty.parent.mkdir(parents=True, exist_ok=True)
    empty.touch()
    os.environ["COGNEE_ENV_FILE"] = str(empty)
    import cognee

    return cognee


async def add_events(settings: Settings, events: list[Event]) -> None:
    """Store events and link them in the graph. Uses the local model, so it is slow."""
    cognee = load_cognee(settings)
    await cognee.add([e.as_text() for e in events], dataset_name=DATASET)
    await cognee.cognify(datasets=[DATASET])
    _has_events(settings).touch()


def _has_events(settings: Settings) -> Path:
    """Marks that something has been stored; Cognee raises when an empty store is searched."""
    return settings.root / "data/cognee/has_events"


async def search_events(settings: Settings, query: str, top_k: int = 5) -> list[str]:
    """Return stored event texts closest to the query, without calling a chat model.

    Past events are helpful context, not essential, so a failure is logged and returns nothing.
    """
    if not _has_events(settings).exists():
        return []
    try:
        cognee = load_cognee(settings)
        results = await cognee.search(
            query, query_type=cognee.SearchType.CHUNKS, datasets=[DATASET], top_k=top_k
        )
    except Exception as error:
        log.warning("memory search failed (%s)", type(error).__name__)
        return []
    return [text for r in results for text in _texts(r)]


def _texts(result: object) -> list[str]:
    """Flatten Cognee's result objects, dicts and lists to the chunk texts inside them."""
    if isinstance(result, str):
        return [result]
    if isinstance(result, list):
        return [text for item in result for text in _texts(item)]
    if isinstance(result, dict):
        return [result["text"]] if "text" in result else _texts(result.get("search_result", []))
    return _texts(getattr(result, "search_result", []))
