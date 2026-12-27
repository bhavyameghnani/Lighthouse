"""Local and cloud models, chosen by job name from config.models.routing."""

from typing import Any, TypeVar
from uuid import UUID

from langchain_aws import ChatBedrockConverse
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage
from langchain_core.outputs import LLMResult
from langchain_ollama import ChatOllama, OllamaEmbeddings
from pydantic import BaseModel, SecretStr

from sentinel.config import Settings, is_placeholder, secret
from sentinel.governance import check_budget, check_stop, cost_usd, record_spend


class SpendGuard(BaseCallbackHandler):
    """Refuse cloud calls when stopped or over budget; record what each call cost."""

    raise_error = True
    run_inline = True

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def on_chat_model_start(
        self,
        serialized: dict[str, Any],
        messages: list[list[BaseMessage]],
        *,
        run_id: UUID,
        **kwargs: Any,
    ) -> None:
        check_stop(self.settings)
        # Three characters per token overestimates English, so the check errs on the safe side.
        prompt = sum(len(str(m.content)) for batch in messages for m in batch) // 3
        worst = cost_usd(self.settings, prompt, self.settings.models.cloud.max_tokens)
        check_budget(self.settings, worst)

    def on_llm_end(self, response: LLMResult, **kwargs: Any) -> None:
        for generation in (g for batch in response.generations for g in batch):
            usage = getattr(getattr(generation, "message", None), "usage_metadata", None)
            if usage:
                record_spend(
                    self.settings,
                    self.settings.models.cloud.model_id,
                    usage["input_tokens"],
                    usage["output_tokens"],
                )


def get_local_llm(settings: Settings) -> ChatOllama:
    local = settings.models.local
    return ChatOllama(
        model=local.chat,
        num_ctx=local.num_ctx,
        keep_alive=local.keep_alive,
        temperature=0,
        num_predict=600,  # without limits a small model can repeat itself forever
        client_kwargs={"timeout": 90},
        reasoning=False,  # thinking made a trivial call about 18x slower
    )


def get_cloud_llm(settings: Settings) -> ChatBedrockConverse:
    """Haiku on Bedrock. For structured output use method="json_schema"."""
    cloud = settings.models.cloud
    if is_placeholder(cloud.model_id) or is_placeholder(cloud.region):
        raise RuntimeError("set BEDROCK_MODEL_ID and AWS_REGION in .env first")
    keys = {
        name: SecretStr(value)
        for name in ("aws_access_key_id", "aws_secret_access_key")
        if (value := secret(name.upper()))
    }
    return ChatBedrockConverse(
        model=cloud.model_id,
        region_name=cloud.region,
        credentials_profile_name=secret("AWS_PROFILE") or None,
        **keys,
        max_tokens=cloud.max_tokens,
        reasoning_effort="low",  # reasoning counts towards max_tokens
        callbacks=[SpendGuard(settings)],
    )


def get_embeddings(settings: Settings) -> OllamaEmbeddings:
    return OllamaEmbeddings(model=settings.models.local.embeddings)


def get_llm(settings: Settings, job: str) -> BaseChatModel:
    route = settings.models.routing[job]
    return get_local_llm(settings) if route == "local" else get_cloud_llm(settings)


T = TypeVar("T", bound=BaseModel)


class IncompleteReply(RuntimeError):
    """The model's reply was cut off or did not fit the schema."""


async def ask(settings: Settings, job: str, schema: type[T], system: str, prompt: str) -> T:
    """One structured call to whichever model the job is routed to, retried once if incomplete."""
    llm = get_llm(settings, job).with_structured_output(
        schema, method="json_schema", include_raw=True
    )
    for _ in range(2):
        check_stop(settings)
        reply = await llm.ainvoke([("system", system), ("human", prompt)])
        details = reply["raw"].response_metadata
        # A reply that was cut off can still parse, with its last items silently missing.
        cut_off = "max_tokens" in (details.get("stopReason"), details.get("stop_reason")) or (
            details.get("done_reason") == "length"
        )
        if isinstance(reply["parsed"], schema) and not cut_off:
            return reply["parsed"]
    raise IncompleteReply(f"{job}: no complete {schema.__name__} after two attempts")
