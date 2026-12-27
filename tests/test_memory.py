import pytest

from sentinel.governance import GovernanceError
from sentinel import memory
from sentinel.memory import Event, _texts, cognee_env, read_memory, search_events, write_memory


def test_write_user_and_agent(settings):
    write_memory(settings, "agent/lessons.md", "account 1234567890")
    assert "[redacted]" in read_memory(settings, "agent")


@pytest.mark.parametrize(
    "path",
    ["org/dealing_rules.md", "user/../org/x.md", "ORG/x.md", "../config.md", "/tmp/x.md",
     "user/run.sh", "x.md"],
)
def test_other_writes_blocked(settings, path):
    with pytest.raises(GovernanceError):
        write_memory(settings, path, "x")
    assert (settings.root / "memories/org/dealing_rules.md").read_text() == "rules\n"


def test_symlink_into_org_blocked(settings):
    (settings.root / "memories/user/link.md").symlink_to(
        settings.root / "memories/org/dealing_rules.md"
    )
    with pytest.raises(GovernanceError):
        write_memory(settings, "user/link.md", "x")


def test_cognee_stays_local(settings):
    env = cognee_env(settings)
    assert all("localhost" in env[k] for k in ("LLM_ENDPOINT", "EMBEDDING_ENDPOINT"))
    assert env["TELEMETRY_DISABLED"] == "1"
    assert env["LITELLM_MODE"] == "PRODUCTION"  # keeps .env keys away from Cognee
    assert env["SYSTEM_ROOT_DIRECTORY"].startswith(str(settings.root / "data"))


def test_event_text_is_redacted():
    event = Event(date="2026-12-26", ticker="X", summary="a/c 1234567890", source="https://x.y/1")
    assert event.as_text() == "2026-12-26 | X | a/c [redacted] | Source: https://x.y/1"


def test_texts_flattens_results():
    assert _texts([{"text": "a"}, {"search_result": [{"text": "b"}]}, "c"]) == ["a", "b", "c"]


async def test_search_survives_an_empty_or_broken_store(settings, monkeypatch):
    def broken(_):
        raise RuntimeError

    (settings.root / "data/cognee/system").mkdir(parents=True)  # a folder is not proof of data
    assert await search_events(settings, "x") == []
    (settings.root / "data/cognee/has_events").touch()
    monkeypatch.setattr(memory, "load_cognee", broken)
    assert await search_events(settings, "x") == []
