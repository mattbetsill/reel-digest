import logging
from pathlib import Path

import pytest

from reel_digest.config import Config, ConfigError, RedactingFilter, load_dotenv


def test_defaults():
    cfg = Config.from_env({})
    assert cfg.transcribe_provider == "groq"
    assert cfg.transcribe_base_url == "https://api.groq.com/openai/v1"
    assert cfg.transcribe_model == "whisper-large-v3"
    assert cfg.file_model == cfg.ask_model == "sonnet"
    assert (cfg.max_duration_s, cfg.max_frames, cfg.reply_max_actions) == (600, 12, 3)


def test_both_claude_credentials_refused():
    cfg = Config.from_env({"CLAUDE_CODE_OAUTH_TOKEN": "a", "ANTHROPIC_API_KEY": "b"})
    with pytest.raises(ConfigError, match="Both CLAUDE_CODE_OAUTH_TOKEN and ANTHROPIC_API_KEY"):
        cfg.validate("claude")


def test_no_claude_credentials_refused():
    with pytest.raises(ConfigError, match="Set ANTHROPIC_API_KEY"):
        Config.from_env({}).validate("claude")


def test_telegram_needs_allowlist():
    cfg = Config.from_env({"TELEGRAM_BOT_TOKEN": "t"})
    with pytest.raises(ConfigError, match="ALLOWED_TELEGRAM_USER_IDS is empty"):
        cfg.validate("telegram")
    cfg = Config.from_env({"TELEGRAM_BOT_TOKEN": "t", "ALLOWED_TELEGRAM_USER_IDS": "1, 22,333"})
    cfg.validate("telegram")
    assert cfg.allowed_user_ids == {1, 22, 333}


def test_all_problems_reported_together():
    cfg = Config.from_env(
        {"MAX_FRAMES": "lots", "ALLOWED_TELEGRAM_USER_IDS": "me", "TRANSCRIBE_PROVIDER": "nope"}
    )
    with pytest.raises(ConfigError) as err:
        cfg.validate()
    assert len(err.value.problems) == 3


def test_ingest_needs_key_unless_local():
    with pytest.raises(ConfigError, match="TRANSCRIBE_API_KEY"):
        Config.from_env({}).validate("ingest")
    Config.from_env({"TRANSCRIBE_PROVIDER": "local"}).validate("ingest")
    Config.from_env({"GROQ_API_KEY": "k"}).validate("ingest")


def test_openai_provider_needs_base_url():
    with pytest.raises(ConfigError, match="TRANSCRIBE_BASE_URL"):
        Config.from_env({"TRANSCRIBE_PROVIDER": "openai", "TRANSCRIBE_API_KEY": "k"}).validate(
            "ingest"
        )


def test_dotenv_real_env_wins(tmp_path: Path):
    f = tmp_path / ".env"
    f.write_text('# c\nA=from_file\nB="quoted # not comment"\nC=x # comment\nexport D=d\n')
    env = {"A": "from_env"}
    load_dotenv(f, env)
    assert env == {"A": "from_env", "B": "quoted # not comment", "C": "x", "D": "d"}


def test_secrets_redacted_from_logs():
    cfg = Config.from_env({"TELEGRAM_BOT_TOKEN": "123:SECRET"})
    record = logging.LogRecord("x", logging.INFO, "", 0, "token is %s", ("123:SECRET",), None)
    RedactingFilter(cfg).filter(record)
    assert record.getMessage() == "token is [REDACTED]"
    assert "SECRET" not in str(cfg.describe())
