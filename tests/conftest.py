import shutil

import pytest

from sentinel.config import ROOT, Settings, load_settings


@pytest.fixture
def settings(tmp_path, monkeypatch) -> Settings:
    """Settings rooted in a temporary copy, so tests never touch real data or .env."""
    for name in ("BEDROCK_MODEL_ID", "AWS_REGION", "AWS_PROFILE", "LANGSMITH_API_KEY",
                 "AWS_ACCESS_KEY_ID", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        monkeypatch.delenv(name, raising=False)
    for name in ("LANGSMITH_TRACING", "LANGSMITH_HIDE_INPUTS", "LANGSMITH_HIDE_OUTPUTS",
                 "LANGSMITH_PROJECT"):
        monkeypatch.setenv(name, "")
    shutil.copy(ROOT / "config.yaml", tmp_path)
    for scope in ("user", "agent", "org"):
        (tmp_path / "memories" / scope).mkdir(parents=True)
    (tmp_path / "memories/user/preferences.md").write_text("- Quiet hours: 22:00–07:00\n")
    (tmp_path / "memories/org/dealing_rules.md").write_text("rules\n")
    (tmp_path / "data/inbox").mkdir(parents=True)
    monkeypatch.setattr("sentinel.sectors.fetch_profile", lambda *_: None)  # no network
    return load_settings(tmp_path)
