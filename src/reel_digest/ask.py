"""The question agent: read-only answers from the context repo, one session per chat."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from .config import Config
from .file import UsageLimited, agent_env, guard_hook, load_prompt
from .repo import ContextRepo

log = logging.getLogger(__name__)

ASK_TOOLS = ["Read", "Glob", "Grep"]
SESSION_TTL_S = 30 * 60
ASK_MAX_TURNS = 30
ASK_TIMEOUT_S = 240
MAX_REPLY_CHARS = 3500  # Telegram allows 4096; the prompt aims for ~1200


def ask_refusal(name: str, args: dict[str, Any], repo: ContextRepo) -> str | None:
    if name == "Read":
        return repo.read_refusal(str(args.get("file_path", "")), [])
    if name in ("Glob", "Grep"):
        reason = repo.read_refusal(str(args.get("path") or "."), [])
        pattern = str(args.get("pattern") or "")
        if not reason and name == "Glob" and pattern.startswith(("/", "\\", "~")):
            reason = "absolute glob patterns are not allowed"
        if not reason and name == "Glob" and ".." in pattern:
            reason = "patterns may not leave the repository"
        return reason
    return f"{name} is not available when answering questions"


def question_message(question: str, config: Config) -> str:
    now = datetime.now(ZoneInfo(config.tz))
    return (
        f"Today is {now:%A %Y-%m-%d}, timezone {config.tz}.\n\n"
        f"Question from the user:\n{question.strip()}"
    )


AskRunner = Callable[[str, Config, ContextRepo, str | None], Awaitable[tuple[str, str | None]]]


async def run_ask(
    message: str, config: Config, repo: ContextRepo, resume: str | None
) -> tuple[str, str | None]:
    """Returns (answer text, session id)."""
    from claude_agent_sdk import (
        AssistantMessage,
        ClaudeAgentOptions,
        HookMatcher,
        RateLimitEvent,
        ResultError,
        ResultMessage,
        query,
    )

    refusals: list[str] = []
    (config.state_dir / "claude-config").mkdir(parents=True, exist_ok=True)
    options = ClaudeAgentOptions(
        tools=ASK_TOOLS,
        allowed_tools=ASK_TOOLS,
        permission_mode="dontAsk",
        system_prompt=load_prompt("ask"),
        setting_sources=[],
        mcp_servers={},
        strict_mcp_config=True,
        plugins=[],
        skills=[],
        cwd=str(repo.path),
        model=config.ask_model,
        max_turns=ASK_MAX_TURNS,
        resume=resume,
        hooks={
            "PreToolUse": [
                HookMatcher(
                    matcher=None,
                    hooks=[guard_hook(lambda n, a: ask_refusal(n, a, repo), refusals)],
                    on_failure="block",
                )
            ]
        },
        env=agent_env(config),
        verbatim_prompts=True,
        stderr=lambda line: log.debug("claude: %s", config.redact(line)),
    )
    result = None
    try:
        async for msg in query(prompt=message, options=options):
            if isinstance(msg, RateLimitEvent) and msg.rate_limit_info.status == "rejected":
                raise UsageLimited("Claude usage limit reached.", msg.rate_limit_info.resets_at)
            if isinstance(msg, AssistantMessage) and msg.error == "rate_limit":
                raise UsageLimited("Claude usage limit reached.")
            if isinstance(msg, ResultMessage):
                result = msg
    except ResultError as exc:
        if exc.api_error_status == 429:
            raise UsageLimited("Claude usage limit reached.") from exc
        if exc.subtype == "error_max_turns":
            return "That took too many steps to answer. Try a narrower question.", exc.session_id
        raise
    if result is None or not result.result:
        return "I couldn't come up with an answer. Try rephrasing.", None
    return result.result.strip(), result.session_id


class Asker:
    """Keeps one conversation per chat for SESSION_TTL_S so follow-ups work."""

    def __init__(self, config: Config, run: AskRunner = run_ask, clock=time.monotonic):
        self.config = config
        self.run = run
        self.clock = clock
        self._sessions: dict[int, tuple[str, float]] = {}
        self._lock = threading.Lock()

    def forget(self, chat_id: int) -> None:
        with self._lock:
            self._sessions.pop(chat_id, None)

    def answer(self, chat_id: int, question: str) -> str:
        repo = ContextRepo.from_config(self.config)
        repo.bootstrap()
        repo.pull()  # answer from the latest notes, including edits made elsewhere
        with self._lock:
            session = self._sessions.get(chat_id)
        resume = session[0] if session and self.clock() - session[1] < SESSION_TTL_S else None

        started = time.monotonic()
        text, session_id = asyncio.run(
            asyncio.wait_for(
                self.run(question_message(question, self.config), self.config, repo, resume),
                timeout=ASK_TIMEOUT_S,
            )
        )
        with self._lock:
            if session_id:
                self._sessions[chat_id] = (session_id, self.clock())
        log.info(
            "ask chat=%s resumed=%s took=%.0fs", chat_id, bool(resume), time.monotonic() - started
        )
        if len(text) > MAX_REPLY_CHARS:
            text = text[: MAX_REPLY_CHARS - 1].rsplit("\n", 1)[0] + "\n…"
        return text
