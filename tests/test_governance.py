import os
from datetime import UTC, datetime

import pytest
from langchain_core.language_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from sentinel import governance as g, models
from sentinel.config import Models, load_settings, secret
from sentinel.models import SpendGuard, get_cloud_llm

NOON = datetime(2026, 12, 28, 6, 30, tzinfo=UTC)  # 12:00 in Kolkata


def add_alert(settings, ts: datetime, ok: int = 1) -> None:
    with g.connect(settings) as db:
        db.execute(
            "INSERT INTO alerts VALUES (?, ?, 'X', 't', 2, '', '', ?)",
            (os.urandom(4).hex(), ts.isoformat(), ok),
        )


def test_allowlist(settings):
    g.check_tool(settings, "fetch_news")
    for name in ("place_order", "write_file", "execute", "task"):
        with pytest.raises(g.GovernanceError):
            g.check_tool(settings, name)


def test_stop_file(settings):
    g.check_stop(settings)
    (settings.root / "STOP").touch()
    with pytest.raises(g.StopRequested):
        g.check_stop(settings)


@pytest.mark.parametrize(
    ("utc", "quiet"),
    [((16, 29), False), ((16, 30), True), ((20, 0), True), ((1, 29), True), ((1, 30), False)],
)
def test_quiet_hours_use_local_time(settings, utc, quiet):
    assert g.in_quiet_hours(settings, datetime(2026, 12, 28, *utc, tzinfo=UTC)) is quiet


def test_alert_cap(settings):
    add_alert(settings, datetime(2026, 12, 27, 18, 29, tzinfo=UTC))  # 23:59 the day before
    add_alert(settings, NOON, ok=0)  # rejected by the verifier
    add_alert(settings, datetime(2026, 12, 27, 18, 30, tzinfo=UTC))  # 00:00 today
    add_alert(settings, NOON)
    assert g.may_alert(settings, 2, NOON)
    add_alert(settings, NOON)
    assert not g.may_alert(settings, 2, NOON)
    assert g.may_alert(settings, 3, NOON)


def test_quiet_hours_hold_all_but_critical(settings):
    night = datetime(2026, 12, 28, 20, 0, tzinfo=UTC)
    assert not g.may_alert(settings, 2, night)
    assert g.may_alert(settings, 3, night)


def test_long_prompts_cost_more(settings):
    assert g.cost_usd(settings, 100_000, 0) == pytest.approx(0.011)
    assert g.cost_usd(settings, 100_001, 0) == pytest.approx(0.055, rel=1e-3)


def fake_cloud(settings) -> GenericFakeChatModel:
    usage = {"input_tokens": 1000, "output_tokens": 100, "total_tokens": 1100}
    reply = AIMessage("ok", usage_metadata=usage)
    return GenericFakeChatModel(messages=iter([reply]), callbacks=[SpendGuard(settings)])


def test_cloud_call_is_recorded(settings):
    fake_cloud(settings).invoke("hi")
    assert g.month_spend(settings) == pytest.approx(g.cost_usd(settings, 1000, 100))


def test_cloud_call_refused_over_budget(settings):
    g.record_spend(settings, "m", 100_000_000, 0)
    with pytest.raises(g.BudgetExceeded):
        fake_cloud(settings).invoke("hi")


async def test_cloud_call_refused_when_stopped(settings):
    (settings.root / "STOP").touch()
    with pytest.raises(g.StopRequested):
        await fake_cloud(settings).ainvoke("hi")


def test_cloud_model_needs_real_id(settings):
    with pytest.raises(RuntimeError, match="BEDROCK_MODEL_ID"):
        get_cloud_llm(settings)


def test_statements_cannot_be_routed_to_cloud(settings):
    raw = settings.models.model_dump()
    raw["routing"]["raw_statement_parsing"] = "cloud"
    with pytest.raises(ValidationError):
        Models(**raw)


def test_tracing_hides_content(settings):
    assert os.environ["LANGSMITH_HIDE_INPUTS"] == os.environ["LANGSMITH_HIDE_OUTPUTS"] == "true"
    assert os.environ["LANGSMITH_TRACING"] == "false"  # no key set


def test_redact():
    text = "a/c 1234567890, 1234 5678 9012 3456, IN30012345678901, ABCDE1234F on 2026-12-26"
    assert g.redact(text) == "a/c [redacted], [redacted], [redacted], [redacted] on 2026-12-26"
    url = "see https://x.com/articleshow/126012345678.cms"
    assert g.redact(url) == url
    assert g.redact("profit of 24,500 crore, up 12.5% in FY2026-27") == (
        "profit of 24,500 crore, up 12.5% in FY2026-27"
    )


def test_env_file_keys_stay_out_of_the_environment(settings):
    (settings.root / ".env").write_text("AWS_ACCESS_KEY_ID=x\nTELEGRAM_BOT_TOKEN=y\n")
    load_settings(settings.root)
    assert secret("AWS_ACCESS_KEY_ID") == "x"
    assert "AWS_ACCESS_KEY_ID" not in os.environ and "TELEGRAM_BOT_TOKEN" not in os.environ


@pytest.mark.parametrize(("stops", "ok"), [(["max_tokens", "end_turn"], True), (["max_tokens"] * 2, False)])
async def test_cut_off_replies_are_retried_not_trusted(settings, monkeypatch, stops, ok):
    replies = iter(stops)

    class Fake:
        def with_structured_output(self, *_, **__):
            return self

        async def ainvoke(self, _):
            raw = AIMessage("", response_metadata={"stopReason": next(replies)})
            return {"raw": raw, "parsed": settings.prices}

    monkeypatch.setattr(models, "get_llm", lambda *_: Fake())
    call = models.ask(settings, "verification", type(settings.prices), "", "")
    if ok:
        assert await call == settings.prices
    else:
        with pytest.raises(models.IncompleteReply):
            await call


def test_private_settings_are_merged(settings):
    (settings.root / "config.local.yaml").write_text(
        "aliases: {ABC: [Abc Corp]}\nprices: {symbols: {ABC: X.BO}}\n"
    )
    merged = load_settings(settings.root)
    assert merged.aliases == {"ABC": ["Abc Corp"]} and merged.prices.symbols == {"ABC": "X.BO"}
    assert merged.prices.default_suffix == settings.prices.default_suffix
