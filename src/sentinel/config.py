"""Load config.yaml and .env, validate them, and expose typed settings."""

import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from dotenv import dotenv_values
from pydantic import BaseModel, Field, model_validator

ROOT = Path(os.environ.get("SENTINEL_HOME", Path(__file__).resolve().parents[2]))

Route = Literal["local", "cloud"]


class LocalModel(BaseModel):
    chat: str
    embeddings: str
    num_ctx: int = 16384
    keep_alive: str = "10m"


class CloudModel(BaseModel):
    model_id: str
    region: str
    max_tokens: int = 1500
    # USD per million tokens. The "long" rates apply above long_context_tokens.
    price_input: float = Field(gt=0)
    price_output: float = Field(gt=0)
    price_input_long: float = Field(gt=0)
    price_output_long: float = Field(gt=0)
    long_context_tokens: int = 100_000


class Models(BaseModel):
    local: LocalModel
    cloud: CloudModel
    routing: dict[str, Route]

    @model_validator(mode="after")
    def statements_stay_local(self) -> "Models":
        if self.routing.get("raw_statement_parsing") != "local":
            raise ValueError("raw_statement_parsing must be routed to 'local' (privacy rule)")
        return self


class Thresholds(BaseModel):
    price_move_daily_pct: float
    price_move_weekly_pct: float
    escalate_at_score: int
    max_unscheduled_alerts_per_day: int
    watch_max_days: int
    mute_days: int
    sector_min_pct: float = 5


class Governance(BaseModel):
    bedrock_monthly_budget_usd: float
    stop_file: str
    allowed_tools: list[str]
    blocked_paths: list[str]


class NewsSource(BaseModel):
    type: Literal["rss"]
    url: str


class Observability(BaseModel):
    langsmith_project: str
    hide_inputs: bool = True
    hide_outputs: bool = True


class Prices(BaseModel):
    default_suffix: str = ""
    currency: str = "INR"  # prices in any other currency are not used to value assets
    symbols: dict[str, str] = {}


class Sector(BaseModel):
    name: str
    keywords: list[str]


class Web(BaseModel):
    port: int = 8765  # the admin UI always listens on this Mac only


class Scout(BaseModel):
    enabled: bool = False
    url: str = "http://127.0.0.1:2024"
    max_age_hours: int = 36
    monthly_budget_usd: float = Field(default=2, gt=0)


class Schedules(BaseModel, extra="allow"):
    timezone: str


class Settings(BaseModel):
    shadow_mode: bool = True
    models: Models
    schedules: Schedules
    thresholds: Thresholds
    governance: Governance
    observability: Observability
    news_sources: list[NewsSource]
    aliases: dict[str, list[str]] = {}
    themes: dict[str, list[str]] = {}
    sectors: dict[str, Sector] = {}
    company_names: dict[str, list[str]] = {}
    csv_columns: list[dict[str, str]] = []
    prices: Prices = Prices()
    web: Web = Web()
    scout: Scout = Scout()
    root: Path = ROOT

    @property
    def db_path(self) -> Path:
        return self.root / "data" / "sentinel.db"


def is_placeholder(value: str) -> bool:
    """True for empty values and the '<fill me in>' markers used in config.yaml."""
    return not value or bool(re.fullmatch(r"<.*>", value))


_env_file: dict[str, str] = {}


def secret(name: str) -> str:
    """A value from the environment or .env, or ''.

    .env is not copied into the environment, because every library in the process could read it
    there. Cognee, for one, switches to S3 storage when it finds AWS keys.
    """
    return os.environ.get(name) or _env_file.get(name, "")


def _merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    """Overlay extra on base; nested mappings are combined, anything else is replaced."""
    merged = dict(base)
    for key, value in extra.items():
        both = isinstance(value, dict) and isinstance(base.get(key), dict)
        merged[key] = _merge(base[key], value) if both else value
    return merged


def load_settings(root: Path = ROOT) -> Settings:
    _env_file.clear()
    _env_file.update({k: v for k, v in dotenv_values(root / ".env").items() if v})
    raw = yaml.safe_load((root / "config.yaml").read_text())
    private = root / "config.local.yaml"
    if private.exists():
        raw = _merge(raw, yaml.safe_load(private.read_text()) or {})
    cloud = raw["models"]["cloud"]
    cloud["model_id"] = secret("BEDROCK_MODEL_ID") or cloud["model_id"]
    cloud["region"] = secret("AWS_REGION") or cloud["region"]
    raw["news_sources"] = [s for s in raw["news_sources"] if not is_placeholder(s["url"])]
    settings = Settings(**raw, root=root)
    _configure_tracing(settings.observability)
    return settings


def _configure_tracing(obs: Observability) -> None:
    """Trace only when a key exists, and hide content before any client is created."""
    for name in ("LANGSMITH_API_KEY", "LANGSMITH_ENDPOINT", "LANGSMITH_PROJECT"):
        if value := secret(name):
            os.environ[name] = value  # LangSmith can only be configured this way
    os.environ["LANGSMITH_TRACING"] = "true" if secret("LANGSMITH_API_KEY") else "false"
    os.environ["LANGSMITH_HIDE_INPUTS"] = str(obs.hide_inputs).lower()
    os.environ["LANGSMITH_HIDE_OUTPUTS"] = str(obs.hide_outputs).lower()
    if not os.environ.get("LANGSMITH_PROJECT"):
        os.environ["LANGSMITH_PROJECT"] = obs.langsmith_project


@lru_cache
def get_settings() -> Settings:
    return load_settings()
