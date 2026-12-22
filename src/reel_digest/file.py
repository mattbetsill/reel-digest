"""The filing agent: turns a job folder into a note in the context repo, then commits it.

Isolation, in layers:
- Only Read/Write/Edit/Glob/Grep/WebSearch exist for the agent (no Bash, WebFetch, subagents,
  MCP servers, plugins, skills).
- No host settings, CLAUDE.md files or memory are loaded: setting sources are empty and the CLI
  gets its own config directory under STATE_DIR.
- A PreToolUse hook checks every call: writes only inside the repo (never .git/, profile.md or
  categories.yaml), reads only from the repo and the job folder.
- The service, not the agent, runs git.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import ideas, vault
from .config import Config
from .ingest import Job
from .repo import ContextRepo, resolve_in

log = logging.getLogger(__name__)

AGENT_TOOLS = ["Read", "Write", "Edit", "Glob", "Grep", "WebSearch"]
# Belt and braces: removed from the model's context even if a CLI default would add them.
BLOCKED_TOOLS = ["Bash", "WebFetch", "Task", "Agent", "NotebookEdit", "Skill", "KillShell"]
WRITE_TOOLS = {"Write", "Edit", "MultiEdit"}
READ_TOOLS = {"Read", "Glob", "Grep"}

RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "category": {"type": "string"},
        "note_path": {"type": "string"},
        "title": {"type": "string"},
        "summary": {"type": "string"},
        "actions": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
        "new_category": {"type": "boolean"},
        "updated_existing": {"type": "boolean"},
        "ideas": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "category",
        "note_path",
        "title",
        "summary",
        "actions",
        "new_category",
        "updated_existing",
        "ideas",
    ],
    "additionalProperties": False,
}


class UsageLimited(Exception):
    """Claude reported a usage limit. The queue should pause until `resets_at` (unix time)."""

    def __init__(self, message: str, resets_at: float | None = None):
        super().__init__(message)
        self.resets_at = resets_at


class AgentFailed(Exception):
    """The agent did not finish cleanly (turn limit, error, unusable result)."""


@dataclass
class FilingResult:
    shortcode: str
    category: str
    note_path: str
    title: str
    summary: str = ""
    actions: list[str] = field(default_factory=list)
    new_category: bool = False
    updated_existing: bool = False
    duplicate: bool = False
    ideas: list[str] = field(default_factory=list)  # idea slugs this reel was linked to
    inbox_reason: str | None = None
    commit: str | None = None
    refusals: list[str] = field(default_factory=list)


# run(prompt, system_prompt, config, repo, job_dir, refusals, **options) -> structured result.
# Options (tools, schema, refuse) let other agents reuse the runner; see ideas.py.
AgentRunner = Callable[..., Awaitable[dict]]


def load_prompt(name: str) -> str:
    return (Path(__file__).parent / "prompts" / f"{name}.md").read_text(encoding="utf-8")


# ----------------------------------------------------------------- tool guard


def tool_refusal(
    tool_name: str, tool_input: dict[str, Any], repo: ContextRepo, readable: list[Path]
) -> str | None:
    """Why the filing agent may not make this call, or None if it may."""
    if tool_name in WRITE_TOOLS:
        path = str(tool_input.get("file_path", ""))
        reason = repo.write_refusal(path)
        if reason or tool_name != "Write":
            return reason
        content = str(tool_input.get("content", ""))
        return vault.note_refusal(repo, resolve_in(repo.path, path), content)
    if tool_name == "Read":
        return repo.read_refusal(str(tool_input.get("file_path", "")), readable)
    if tool_name in ("Glob", "Grep"):
        reason = repo.read_refusal(str(tool_input.get("path") or "."), readable)
        if reason:
            return reason
        pattern = str(tool_input.get("pattern") or tool_input.get("glob") or "")
        rooted = pattern.startswith(("/", "\\", "~")) or re.match(r"^[A-Za-z]:", pattern)
        if tool_name == "Glob" and (rooted or ".." in Path(pattern).parts):
            # An absolute or escaping pattern searches outside the allowed folders.
            prefix = re.split(r"[*?\[{]", pattern, maxsplit=1)[0] or "/"
            return repo.read_refusal(prefix, readable)
        return None
    if tool_name in ("WebSearch", "StructuredOutput"):
        # StructuredOutput is how the SDK returns the result (output_format).
        return None
    return f"{tool_name} is not available to the filing agent"


def make_guard(repo: ContextRepo, readable: list[Path], refusals: list[str]):
    """The filing agent's PreToolUse hook."""
    return guard_hook(lambda name, args: tool_refusal(name, args, repo, readable), refusals)


def guard_hook(refuse: Callable[[str, dict[str, Any]], str | None], refusals: list[str]):
    """A PreToolUse hook that denies any call `refuse` objects to, and records it."""

    async def guard(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict:
        name = input_data.get("tool_name", "")
        reason = refuse(name, input_data.get("tool_input") or {})
        if reason is None:
            return {}
        refusals.append(f"{name}: {reason}")
        log.warning("refused %s: %s", name, reason)
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": f"Refused by reel-digest: {reason}",
            }
        }

    return guard


# ---------------------------------------------------------------- agent run


def agent_env(config: Config) -> dict[str, str]:
    env = {
        # Own config dir: no host settings, CLAUDE.md, memory, or session history leak in.
        "CLAUDE_CONFIG_DIR": str(config.state_dir / "claude-config"),
        # No telemetry, error reporting or auto-update traffic.
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
    }
    if config.claude_oauth_token:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = config.claude_oauth_token
        env["ANTHROPIC_API_KEY"] = ""
    else:
        env["ANTHROPIC_API_KEY"] = config.anthropic_api_key
        env["CLAUDE_CODE_OAUTH_TOKEN"] = ""
    return env


async def run_agent(
    prompt: str,
    system_prompt: str,
    config: Config,
    repo: ContextRepo,
    job_dir: Path | None,
    refusals: list[str],
    *,
    tools: list[str] | None = None,
    schema: dict[str, Any] | None = None,
    refuse: Callable[[str, dict[str, Any]], str | None] | None = None,
) -> dict:
    """Run one agent over the repo. Defaults are the filing agent's tools, result and guard."""
    from claude_agent_sdk import (
        AssistantMessage,
        ClaudeAgentOptions,
        HookMatcher,
        RateLimitEvent,
        ResultError,
        ResultMessage,
        query,
    )

    (config.state_dir / "claude-config").mkdir(parents=True, exist_ok=True)
    tools = tools if tools is not None else AGENT_TOOLS
    readable = [job_dir] if job_dir else []
    guard = guard_hook(refuse, refusals) if refuse else make_guard(repo, readable, refusals)
    options = ClaudeAgentOptions(
        tools=tools,
        allowed_tools=tools,
        disallowed_tools=BLOCKED_TOOLS,
        permission_mode="dontAsk",
        system_prompt=system_prompt,
        setting_sources=[],
        mcp_servers={},
        strict_mcp_config=True,
        plugins=[],
        skills=[],
        cwd=str(repo.path),
        add_dirs=[str(job_dir.resolve())] if job_dir else [],
        model=config.file_model,
        max_turns=config.file_max_turns,
        output_format={"type": "json_schema", "schema": schema or RESULT_SCHEMA},
        hooks={
            "PreToolUse": [
                HookMatcher(
                    matcher=None,
                    hooks=[guard],
                    on_failure="block",
                )
            ]
        },
        env=agent_env(config),
        verbatim_prompts=True,
        stderr=lambda line: log.debug("claude: %s", config.redact(line)),
    )

    result: ResultMessage | None = None
    try:
        async for message in query(prompt=prompt, options=options):
            if isinstance(message, RateLimitEvent) and message.rate_limit_info.status == "rejected":
                raise UsageLimited("Claude usage limit reached", message.rate_limit_info.resets_at)
            if isinstance(message, AssistantMessage) and message.error == "rate_limit":
                raise UsageLimited("Claude usage limit reached")
            if isinstance(message, ResultMessage):
                result = message
    except ResultError as exc:
        if exc.api_error_status == 429:
            raise UsageLimited("Claude usage limit reached") from exc
        if exc.subtype == "error_max_turns":
            raise AgentFailed(f"turn limit ({config.file_max_turns}) reached") from exc
        detail = config.redact(exc.result or exc.subtype or str(exc))[:200]
        raise AgentFailed(f"agent error: {detail}") from exc

    if result is None:
        raise AgentFailed("agent ended without a result")
    if result.is_error:
        raise AgentFailed(f"agent error: {result.subtype}")
    if not isinstance(result.structured_output, dict):
        raise AgentFailed("agent returned no structured result")
    log.info(
        "agent turns=%d cost_usd=%s duration=%.0fs",
        result.num_turns,
        result.total_cost_usd,
        result.duration_ms / 1000,
    )
    return result.structured_output


# ------------------------------------------------------------------ filing


def _today(config: Config) -> str:
    return datetime.now(ZoneInfo(config.tz)).date().isoformat()


def _frontmatter(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    if not text.startswith("---"):
        return out
    for line in text.split("\n---", 1)[0].splitlines()[1:]:
        key, sep, value = line.partition(":")
        if sep:
            out[key.strip()] = value.strip().strip("\"'")
    return out


def job_message(job: Job, today: str, existing: Path | None, repo: ContextRepo) -> str:
    lines = [
        f"Job folder: {job.dir.resolve()}",
        f"Filed date: {today}",
        f"Frames: {', '.join(job.meta.get('frames', [])) or 'none'}",
    ]
    if existing is not None:
        rel = existing.relative_to(repo.path).as_posix()
        lines.append(
            f"This reel is already filed at {rel}. The user sent a new hint: update that note "
            "as described under 'Updating an existing note'."
        )
    else:
        lines.append("File this reel as a new note.")
    known = ideas.list_ideas(repo)
    if known:
        lines += ["", "The user's project ideas. Check this reel against each one (step 9):"]
        lines += [f"- {i.slug}: {i.title} - {i.pitch or '(no pitch)'}" for i in known]
    tags = vault.tag_counts(repo)
    if tags:
        lines += ["", "Tags already in use, with how many notes have each. Reuse these (step 5):"]
        lines.append(", ".join(f"{tag} ({n})" for tag, n in tags))
    return "\n".join(lines)


def _prepend_log(repo: ContextRepo, line: str) -> None:
    path = repo.path / "log.md"
    text = path.read_text(encoding="utf-8") if path.exists() else "# Log\n\n"
    lines = text.splitlines()
    at = next((i for i, ln in enumerate(lines) if ln.startswith("- ")), len(lines))
    lines.insert(at, line)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _remove_log_line(repo: ContextRepo, rel: str) -> None:
    path = repo.path / "log.md"
    if path.exists():
        lines = path.read_text(encoding="utf-8").splitlines()
        kept = [ln for ln in lines if not (ln.startswith("- ") and ln.rstrip().endswith(rel))]
        path.write_text("\n".join(kept) + "\n", encoding="utf-8")


def file_to_inbox(job: Job, repo: ContextRepo, today: str, reason: str) -> FilingResult:
    """A minimal note the service writes itself when the agent can't finish."""
    meta = job.meta
    code = meta["shortcode"]
    caption = (meta.get("caption") or "").strip()
    first_line = caption.splitlines()[0][:80] if caption else ""
    if meta.get("source") == "youtube":  # a real title, and descriptions often start with ads
        first_line = meta.get("title") or first_line
    title = first_line or f"Reel {code}"
    rel = f"inbox/{code}.md"
    hint = (job.dir / "hint.txt").read_text(encoding="utf-8").strip()
    transcript = (job.dir / "transcript.md").read_text(encoding="utf-8").strip()
    body = f"""---
title: {json.dumps(title, ensure_ascii=False)}
url: {meta.get("url") or "null"}
shortcode: {code}
source: {meta.get("source") or "video"}
creator: {json.dumps(meta.get("creator")) if meta.get("creator") else "null"}
posted: {meta.get("date") or "null"}
filed: {today}
category: inbox
tags: []
hint: {json.dumps(hint, ensure_ascii=False) if hint else "null"}
transcript: {meta.get("transcript")}
verdict: unchecked
status: inbox
---

## Idea
Not analysed: {reason}. Send it again to file it properly.

## Caption
{caption or "(none)"}

## Transcript
{transcript}
"""
    (repo.path / rel).write_text(body, encoding="utf-8")
    _remove_log_line(repo, rel)  # a retry that failed again
    _prepend_log(repo, f"- {today} | inbox | {title} | {meta.get('creator') or '-'} | {rel}")
    commit = repo.commit(f"reel: {rel} ({code}) [inbox: {reason}]")
    return FilingResult(
        shortcode=code,
        category="inbox",
        note_path=rel,
        title=title,
        summary=f"Filed to inbox without analysis ({reason}).",
        inbox_reason=reason,
        commit=commit,
    )


def file_job(
    job: Job,
    config: Config,
    *,
    run: AgentRunner = run_agent,
    today: str | None = None,
) -> FilingResult:
    """File one ingested job. Raises UsageLimited (repo left clean) so the caller can pause."""
    started = time.monotonic()
    repo = ContextRepo.from_config(config)
    repo.bootstrap()
    repo.check_categories_file()
    repo.prepare()

    today = today or _today(config)
    code = job.meta["shortcode"]
    hint = (job.dir / "hint.txt").read_text(encoding="utf-8").strip()
    existing = repo.find_note(code)
    inbox_note: Path | None = None
    if existing is not None and existing.parent == repo.path / "inbox":
        # Only a placeholder from a failed run: file it properly, then drop the placeholder.
        inbox_note, existing = existing, None
    if existing is not None and not hint:
        fm = _frontmatter(existing.read_text(encoding="utf-8"))
        rel = existing.relative_to(repo.path).as_posix()
        log.info("file id=%s duplicate of %s", code, rel)
        return FilingResult(
            shortcode=code,
            category=fm.get("category", existing.parent.name),
            note_path=rel,
            title=fm.get("title", existing.stem),
            duplicate=True,
        )

    refusals: list[str] = []
    ideas_before = ideas.snapshot(repo)
    try:
        data = asyncio.run(
            asyncio.wait_for(
                run(
                    job_message(job, today, existing, repo),
                    load_prompt("file"),
                    config,
                    repo,
                    job.dir,
                    refusals,
                ),
                timeout=config.file_timeout_s,
            )
        )
        note = resolve_in(repo.path, str(data.get("note_path", "")))
        if repo.write_refusal(str(note)) or not note.is_file():
            raise AgentFailed(f"agent reported a note that doesn't exist: {data.get('note_path')}")
    except UsageLimited:
        repo.discard_changes()
        raise
    except (AgentFailed, TimeoutError) as exc:
        reason = (
            str(exc)
            if isinstance(exc, AgentFailed)
            else f"timed out after {config.file_timeout_s} s"
        )
        log.warning("file id=%s failed: %s; filing to inbox", code, reason)
        repo.discard_changes()
        result = file_to_inbox(job, repo, today, reason)
        result.refusals = refusals
        return result

    linked = ideas.keep_only_related_reels(repo, ideas_before, refusals)
    if existing is not None and existing.resolve() != note:
        existing.unlink(missing_ok=True)  # the agent moved the note; it cannot delete files
    if inbox_note is not None and inbox_note.resolve() != note:
        _remove_log_line(repo, inbox_note.relative_to(repo.path).as_posix())
        inbox_note.unlink(missing_ok=True)
    rel = note.relative_to(repo.path).as_posix()
    prefix = "reel: update" if existing is not None else "reel:"
    commit = repo.commit(f"{prefix} {rel} ({code})")
    result = FilingResult(
        shortcode=code,
        category=str(data["category"]),
        note_path=rel,
        title=str(data["title"]),
        summary=str(data["summary"]),
        actions=[str(a) for a in data.get("actions", [])][:3],
        new_category=bool(data.get("new_category")),
        updated_existing=existing is not None,
        ideas=[s for s in (str(x) for x in data.get("ideas") or []) if s in linked],
        commit=commit,
        refusals=refusals,
    )
    log.info(
        "file id=%s category=%s note=%s refusals=%d took=%.0fs",
        code,
        result.category,
        rel,
        len(refusals),
        time.monotonic() - started,
    )
    return result


# -------------------------------------------------------------------- move

CATEGORY_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def move_note(
    shortcode: str,
    category: str,
    config: Config,
    *,
    run: AgentRunner = run_agent,
    today: str | None = None,
) -> FilingResult:
    """Recategorise a filed note. The agent rewrites it and both summaries; the service commits."""
    from .repo import RepoError

    if not CATEGORY_RE.match(category):
        raise RepoError(f"category names are short kebab-case, like web-app-security: {category!r}")
    repo = ContextRepo.from_config(config)
    repo.bootstrap()
    repo.prepare()
    note = repo.find_note(shortcode)
    if note is None:
        raise RepoError(f"No filed note has shortcode {shortcode}.")
    old_rel = note.relative_to(repo.path).as_posix()
    if note.parent.name == category:
        raise RepoError(f"{old_rel} is already in {category}.")

    target = repo.path / category / note.name
    message = "\n".join(
        [
            f"Filed date: {today or _today(config)}",
            "There is no job folder: this is a request from the user to recategorise a note.",
            f"Move the note {old_rel} to the category '{category}', following 'Updating an "
            f"existing note' with that category. Write it at {category}/{note.name} with "
            f"`category: {category}` in its frontmatter, then update both categories' "
            "summaries, the counts in index.md, and that reel's line in log.md.",
        ]
    )
    refusals: list[str] = []
    try:
        data = asyncio.run(
            asyncio.wait_for(
                run(message, load_prompt("file"), config, repo, None, refusals),
                timeout=config.file_timeout_s,
            )
        )
        if not target.is_file():
            raise AgentFailed(f"the note did not appear at {category}/{note.name}")
    except UsageLimited:
        repo.discard_changes()
        raise
    except (AgentFailed, TimeoutError) as exc:
        repo.discard_changes()
        reason = str(exc) or f"timed out after {config.file_timeout_s} s"
        raise AgentFailed(f"move failed: {reason}") from exc

    note.unlink(missing_ok=True)
    new_rel = target.relative_to(repo.path).as_posix()
    commit = repo.commit(f"move: {old_rel} -> {new_rel} ({shortcode})")
    return FilingResult(
        shortcode=shortcode,
        category=category,
        note_path=new_rel,
        title=str(data.get("title", note.stem)),
        summary=str(data.get("summary", "")),
        new_category=bool(data.get("new_category")),
        updated_existing=True,
        commit=commit,
        refusals=refusals,
    )
