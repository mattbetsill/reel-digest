"""Configuration: everything environment-specific comes from env vars (optionally a .env file).

Validation is per feature, so `reel-digest ingest` does not demand a Telegram token, while the
bot refuses to start without one. All problems are collected and reported together.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

TRANSCRIBE_PROVIDERS = ("groq", "openai", "local")
DEFAULT_BASE_URLS = {"groq": "https://api.groq.com/openai/v1"}
DEFAULT_TRANSCRIBE_MODEL = {"groq": "whisper-large-v3", "openai": "whisper-1"}


class ConfigError(Exception):
    """Raised with a human-readable list of every problem found."""

    def __init__(self, problems: Iterable[str]):
        self.problems = list(problems)
        super().__init__("Configuration problems:\n" + "\n".join(f"  - {p}" for p in self.problems))


def load_dotenv(path: Path, environ: dict[str, str]) -> None:
    """Minimal .env reader: KEY=VALUE lines, # comments, optional quotes.

    Values already present in the environment win, so container secrets override the file.
    """
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :]
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].strip()
        if key and key not in environ:
            environ[key] = value


def _url_credentials(url: str) -> str:
    """The user:token part of an https://user:token@host/... remote, which must be redacted."""
    m = re.match(r"^[a-z][a-z0-9+.-]*://([^/@]+)@", url, re.I)
    return m.group(1) if m else ""


def _xdg(var: str, fallback: str) -> Path:
    base = os.environ.get(var) or str(Path.home() / fallback)
    return Path(base) / "reel-digest"


@dataclass
class Config:
    # Claude
    claude_oauth_token: str = ""
    anthropic_api_key: str = ""
    file_model: str = "sonnet"
    ask_model: str = "sonnet"
    file_max_turns: int = 60
    file_timeout_s: int = 900
    # Telegram
    telegram_bot_token: str = ""
    allowed_user_ids: frozenset[int] = frozenset()
    # Transcription
    transcribe_provider: str = "groq"
    transcribe_api_key: str = ""
    transcribe_base_url: str = ""
    transcribe_model: str = ""
    max_requests_per_min: int = 20
    max_requests_per_day: int = 2000
    max_audio_s_per_hour: int = 7200
    max_audio_s_per_day: int = 28800
    max_file_mb: int = 25
    local_whisper_model: str = "small"
    local_whisper_device: str = "auto"
    local_whisper_compute_type: str = "int8"
    # Paths
    context_dir: Path = field(
        default_factory=lambda: _xdg("XDG_DATA_HOME", ".local/share") / "context"
    )
    jobs_dir: Path = field(default_factory=lambda: _xdg("XDG_CACHE_HOME", ".cache") / "jobs")
    state_dir: Path = field(default_factory=lambda: _xdg("XDG_STATE_HOME", ".local/state"))
    context_git_name: str = "reel-digest"
    context_git_email: str = "reel-digest@localhost"
    # Ingest
    ytdlp_cookies_file: Path | None = None
    context_git_remote: str = ""
    context_git_branch: str = "main"
    context_git_ssh_key: Path | None = None
    max_duration_s: int = 600
    max_frames: int = 12
    # Behaviour
    hint_window_s: int = 60
    idea_window_s: int = 120
    reply_max_actions: int = 3
    daily_reel_cap: int = 40
    tz: str = "UTC"

    problems: list[str] = field(default_factory=list, repr=False)

    # ------------------------------------------------------------------ loading
    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Config:
        """Parse env vars. Type errors are recorded, not raised; call `validate()` next."""
        env = dict(os.environ if environ is None else environ)
        cfg = cls()
        problems = cfg.problems

        def s(name: str, default: str = "") -> str:
            return env.get(name, "").strip() or default

        def i(name: str, default: int, minimum: int = 0) -> int:
            raw = env.get(name, "").strip()
            if not raw:
                return default
            try:
                value = int(raw)
            except ValueError:
                problems.append(f"{name} must be a whole number, got {raw!r}")
                return default
            if value < minimum:
                problems.append(f"{name} must be at least {minimum}, got {value}")
                return default
            return value

        def p(name: str, default: Path) -> Path:
            raw = env.get(name, "").strip()
            return Path(raw).expanduser() if raw else default

        cfg.claude_oauth_token = s("CLAUDE_CODE_OAUTH_TOKEN")
        cfg.anthropic_api_key = s("ANTHROPIC_API_KEY")
        cfg.file_model = s("FILE_MODEL", cfg.file_model)
        cfg.ask_model = s("ASK_MODEL", cfg.ask_model)
        cfg.file_max_turns = i("FILE_MAX_TURNS", 60, minimum=5)
        cfg.file_timeout_s = i("FILE_TIMEOUT_S", 900, minimum=60)

        cfg.telegram_bot_token = s("TELEGRAM_BOT_TOKEN")
        ids: set[int] = set()
        for part in s("ALLOWED_TELEGRAM_USER_IDS").replace(" ", "").split(","):
            if not part:
                continue
            if part.lstrip("-").isdigit():
                ids.add(int(part))
            else:
                problems.append(
                    f"ALLOWED_TELEGRAM_USER_IDS must be comma-separated numeric IDs, got {part!r}"
                )
        cfg.allowed_user_ids = frozenset(ids)

        provider = s("TRANSCRIBE_PROVIDER", "groq").lower()
        if provider not in TRANSCRIBE_PROVIDERS:
            problems.append(
                f"TRANSCRIBE_PROVIDER must be one of {', '.join(TRANSCRIBE_PROVIDERS)}, "
                f"got {provider!r}"
            )
        cfg.transcribe_provider = provider
        cfg.transcribe_api_key = s("TRANSCRIBE_API_KEY") or (
            s("GROQ_API_KEY") if provider == "groq" else ""
        )
        cfg.transcribe_base_url = s("TRANSCRIBE_BASE_URL", DEFAULT_BASE_URLS.get(provider, ""))
        cfg.transcribe_model = s("TRANSCRIBE_MODEL", DEFAULT_TRANSCRIBE_MODEL.get(provider, ""))
        cfg.max_requests_per_min = i("TRANSCRIBE_MAX_REQUESTS_PER_MIN", 20)
        cfg.max_requests_per_day = i("TRANSCRIBE_MAX_REQUESTS_PER_DAY", 2000)
        cfg.max_audio_s_per_hour = i("TRANSCRIBE_MAX_AUDIO_S_PER_HOUR", 7200)
        cfg.max_audio_s_per_day = i("TRANSCRIBE_MAX_AUDIO_S_PER_DAY", 28800)
        cfg.max_file_mb = i("TRANSCRIBE_MAX_FILE_MB", 25, minimum=1)
        cfg.local_whisper_model = s("LOCAL_WHISPER_MODEL", cfg.local_whisper_model)
        cfg.local_whisper_device = s("LOCAL_WHISPER_DEVICE", cfg.local_whisper_device)
        cfg.local_whisper_compute_type = s(
            "LOCAL_WHISPER_COMPUTE_TYPE", cfg.local_whisper_compute_type
        )

        cfg.context_dir = p("CONTEXT_DIR", cfg.context_dir)
        cfg.jobs_dir = p("JOBS_DIR", cfg.jobs_dir)
        cfg.state_dir = p("STATE_DIR", cfg.state_dir)
        cfg.context_git_name = s("CONTEXT_GIT_NAME", cfg.context_git_name)
        cfg.context_git_email = s("CONTEXT_GIT_EMAIL", cfg.context_git_email)

        cookies = s("YTDLP_COOKIES_FILE")
        cfg.ytdlp_cookies_file = Path(cookies).expanduser() if cookies else None
        cfg.context_git_remote = s("CONTEXT_GIT_REMOTE")
        cfg.context_git_branch = s("CONTEXT_GIT_BRANCH", cfg.context_git_branch)
        ssh_key = s("CONTEXT_GIT_SSH_KEY")
        cfg.context_git_ssh_key = Path(ssh_key).expanduser() if ssh_key else None
        cfg.max_duration_s = i("MAX_DURATION_S", 600, minimum=1)
        cfg.max_frames = i("MAX_FRAMES", 12, minimum=1)

        cfg.hint_window_s = i("HINT_WINDOW_S", 60)
        cfg.idea_window_s = i("IDEA_WINDOW_S", 120, minimum=10)
        cfg.reply_max_actions = i("REPLY_MAX_ACTIONS", 3)
        cfg.daily_reel_cap = i("DAILY_REEL_CAP", 40, minimum=1)
        cfg.tz = s("TZ", "UTC")
        return cfg

    @classmethod
    def load(cls, env_file: Path | None = Path(".env")) -> Config:
        environ = dict(os.environ)
        if env_file is not None:
            load_dotenv(env_file, environ)
        return cls.from_env(environ)

    # --------------------------------------------------------------- validation
    def validate(self, *features: str) -> None:
        """Check what the given features need: 'ingest', 'claude', 'telegram'."""
        problems = list(self.problems)

        try:
            ZoneInfo(self.tz)
        except (ZoneInfoNotFoundError, ValueError):
            problems.append(f"TZ must be an IANA timezone name like Europe/Berlin, got {self.tz!r}")

        if "ingest" in features:
            if self.transcribe_provider in ("groq", "openai"):
                if not self.transcribe_api_key:
                    problems.append(
                        f"TRANSCRIBE_API_KEY is required for TRANSCRIBE_PROVIDER="
                        f"{self.transcribe_provider}"
                    )
                if not self.transcribe_base_url:
                    problems.append(
                        "TRANSCRIBE_BASE_URL is required for TRANSCRIBE_PROVIDER=openai "
                        "(e.g. https://api.openai.com/v1)"
                    )
            if self.ytdlp_cookies_file and not self.ytdlp_cookies_file.is_file():
                problems.append(f"YTDLP_COOKIES_FILE does not exist: {self.ytdlp_cookies_file}")

        if self.context_git_ssh_key and not self.context_git_remote:
            problems.append("CONTEXT_GIT_SSH_KEY is set but CONTEXT_GIT_REMOTE is empty.")
        if self.context_git_ssh_key and not self.context_git_ssh_key.is_file():
            problems.append(f"CONTEXT_GIT_SSH_KEY does not exist: {self.context_git_ssh_key}")

        if "claude" in features:
            if self.claude_oauth_token and self.anthropic_api_key:
                problems.append(
                    "Both CLAUDE_CODE_OAUTH_TOKEN and ANTHROPIC_API_KEY are set. Set only one, "
                    "so you know which account is billed: the OAuth token uses your Claude plan, "
                    "the API key bills your API account per use."
                )
            elif not (self.claude_oauth_token or self.anthropic_api_key):
                problems.append(
                    "Set CLAUDE_CODE_OAUTH_TOKEN (from `claude setup-token`) or ANTHROPIC_API_KEY."
                )

        if "telegram" in features or "telegram-setup" in features:
            if not self.telegram_bot_token:
                problems.append("TELEGRAM_BOT_TOKEN is required.")
            if not self.allowed_user_ids and "telegram-setup" not in features:
                problems.append(
                    "ALLOWED_TELEGRAM_USER_IDS is empty. Run `reel-digest bot --setup` and "
                    "send /whoami to the bot to find your ID."
                )

        if problems:
            raise ConfigError(problems)

    # ------------------------------------------------------------------ secrets
    def secrets(self) -> list[str]:
        return [
            v
            for v in (
                self.claude_oauth_token,
                self.anthropic_api_key,
                self.telegram_bot_token,
                self.transcribe_api_key,
                _url_credentials(self.context_git_remote),
            )
            if v
        ]

    def redact(self, text: str) -> str:
        for secret in self.secrets():
            text = text.replace(secret, "[REDACTED]")
        return text

    def describe(self) -> dict[str, str]:
        """Config for display, with secrets shown only as set/unset."""

        def flag(v: str) -> str:
            return "set" if v else "unset"

        return {
            "CLAUDE_CODE_OAUTH_TOKEN": flag(self.claude_oauth_token),
            "ANTHROPIC_API_KEY": flag(self.anthropic_api_key),
            "FILE_MODEL": self.file_model,
            "ASK_MODEL": self.ask_model,
            "FILE_MAX_TURNS": str(self.file_max_turns),
            "FILE_TIMEOUT_S": str(self.file_timeout_s),
            "TELEGRAM_BOT_TOKEN": flag(self.telegram_bot_token),
            "ALLOWED_TELEGRAM_USER_IDS": str(len(self.allowed_user_ids)) + " id(s)",
            "TRANSCRIBE_PROVIDER": self.transcribe_provider,
            "TRANSCRIBE_API_KEY": flag(self.transcribe_api_key),
            "TRANSCRIBE_BASE_URL": self.transcribe_base_url,
            "TRANSCRIBE_MODEL": self.transcribe_model,
            "CONTEXT_DIR": str(self.context_dir),
            "JOBS_DIR": str(self.jobs_dir),
            "STATE_DIR": str(self.state_dir),
            "YTDLP_COOKIES_FILE": str(self.ytdlp_cookies_file or "unset"),
            "CONTEXT_GIT_REMOTE": self.redact(self.context_git_remote) or "unset (no sync)",
            "CONTEXT_GIT_SSH_KEY": str(self.context_git_ssh_key or "unset"),
            "MAX_DURATION_S": str(self.max_duration_s),
            "MAX_FRAMES": str(self.max_frames),
            "TZ": self.tz,
        }


class RedactingFilter(logging.Filter):
    """Strips configured secrets from every log record."""

    def __init__(self, config: Config):
        super().__init__()
        self.config = config

    def filter(self, record: logging.LogRecord) -> bool:
        if self.config.secrets():
            record.msg = self.config.redact(record.getMessage())
            record.args = None
        return True


def setup_logging(config: Config, level: int = logging.INFO) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    handler.addFilter(RedactingFilter(config))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    # httpx logs full request URLs at INFO; keep them out of the journal.
    logging.getLogger("httpx").setLevel(logging.WARNING)
