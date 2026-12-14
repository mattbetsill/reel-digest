"""The idea agent: folds the user's messages about a project idea into that idea's page.

It runs with the filing agent's isolation (no Bash, web, MCP, plugins or host settings), but:
- it has no WebSearch: ideas are private, and a search would send their text out;
- it may write only idea pages under ideas/, never _index.md or anything else;
- it never writes the Log section: the service adds the user's words verbatim afterwards.

If the agent can't tell which idea a message is about, it asks instead of writing, and the
service shows the user buttons (IdeaQuestion).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from . import ideas
from .config import Config
from .file import AgentFailed, AgentRunner, UsageLimited, load_prompt, run_agent, tool_refusal
from .ideas import IDEAS_DIR, Part
from .repo import ContextRepo, resolve_in

log = logging.getLogger(__name__)

IDEA_TOOLS = ["Read", "Write", "Edit", "Glob", "Grep"]
NEW = "+new"  # target meaning "the user chose a new idea"

IDEA_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "outcome": {"type": "string", "enum": ["saved", "ask"]},
        "slug": {"type": "string"},
        "summary": {"type": "string"},
        "question": {"type": "string"},
        "candidates": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
    },
    "required": ["outcome", "slug", "summary", "question", "candidates"],
    "additionalProperties": False,
}


class IdeaQuestion(Exception):
    """The agent couldn't tell which idea the message belongs to. Nothing was written."""

    def __init__(self, question: str, candidates: list[str]):
        super().__init__(question)
        self.question = question
        self.candidates = candidates


@dataclass
class IdeaResult:
    slug: str
    path: str  # relative to the repo
    new_idea: bool
    summary: str
    related: int = 0
    unsorted_reason: str | None = None  # set when the words went to _unsorted.md instead
    commit: str | None = None
    refusals: list[str] = field(default_factory=list)


def idea_refusal(name: str, args: dict[str, Any], repo: ContextRepo) -> str | None:
    """Why the idea agent may not make this call, or None if it may."""
    if name in {"Write", "Edit", "MultiEdit"}:
        raw = str(args.get("file_path", ""))
        reason = repo.write_refusal(raw)
        if reason:
            return reason
        rel = resolve_in(repo.path, raw).relative_to(repo.path)
        if len(rel.parts) != 2 or rel.parts[0] != IDEAS_DIR or rel.suffix != ".md":
            return "the idea agent may only write idea pages, ideas/<slug>.md"
        if not ideas.valid_slug(rel.stem):
            return f"{rel.as_posix()}: idea file names are short kebab-case, like recipe-app.md"
        return None
    if name in {"Read", "Glob", "Grep", "StructuredOutput"}:
        return tool_refusal(name, args, repo, [])
    return f"{name} is not available to the idea agent"


def idea_message(parts: list[Part], target: str | None, today: str, repo: ContextRepo) -> str:
    existing = ideas.list_ideas(repo)
    lines = [f"Today: {today}", "", "Existing ideas (slug: title [status] - pitch):"]
    lines += [f"- {i.slug}: {i.title} [{i.status}] - {i.pitch or '(no pitch)'}" for i in existing]
    if not existing:
        lines.append("(none yet)")
    lines.append("")
    if target == NEW:
        lines.append("The user chose: this is a NEW idea. Create a new page. Do not ask.")
    elif target:
        lines.append(
            f"The user said this is about the idea '{target}'. Update {IDEAS_DIR}/{target}.md. "
            "Do not ask."
        )
    else:
        lines.append("Decide which idea this is about, as described under 'Which idea'.")
    lines += ["", f"The user's message{'s' if len(parts) > 1 else ''}, in order:"]
    for n, part in enumerate(parts, 1):
        how = "voice note, transcribed by speech-to-text" if part.kind == "voice" else "typed"
        lines += ["", f"--- message {n} ({how}) ---", part.text.strip()]
    return "\n".join(lines)


def _now(config: Config) -> datetime:
    return datetime.now(ZoneInfo(config.tz))


def _unsorted(
    repo: ContextRepo, parts: list[Part], when: datetime, reason: str, refusals: list[str]
) -> IdeaResult:
    rel = ideas.save_unsorted(repo, parts, when)
    commit = repo.commit(f"idea: unsorted ({reason})")
    return IdeaResult(
        slug="",
        path=rel,
        new_idea=False,
        summary="",
        unsorted_reason=reason,
        commit=commit,
        refusals=refusals,
    )


def save_idea(
    parts: list[Part],
    target: str | None,
    config: Config,
    *,
    run: AgentRunner = run_agent,
    now: datetime | None = None,
) -> IdeaResult:
    """Add the messages to an idea page (or a new one) and commit.

    Raises IdeaQuestion (repo clean) when the agent needs the user to pick an idea, and
    UsageLimited (repo clean) so the caller can pause. Any other failure keeps the words in
    ideas/_unsorted.md.
    """
    now = now or _now(config)
    today = now.date().isoformat()
    repo = ContextRepo.from_config(config)
    repo.bootstrap()
    repo.prepare()
    before = {i.slug for i in ideas.list_ideas(repo)}
    if target and target != NEW and target not in before:
        target = None  # the idea was renamed or removed since the user picked it

    refusals: list[str] = []
    try:
        data = asyncio.run(
            asyncio.wait_for(
                run(
                    idea_message(parts, target, today, repo),
                    load_prompt("idea"),
                    config,
                    repo,
                    None,
                    refusals,
                    tools=IDEA_TOOLS,
                    schema=IDEA_SCHEMA,
                    refuse=lambda name, args: idea_refusal(name, args, repo),
                ),
                timeout=config.file_timeout_s,
            )
        )
        if data.get("outcome") == "ask":
            repo.discard_changes()
            candidates = [c for c in data.get("candidates") or [] if c in before][:3]
            if target or not candidates:
                raise AgentFailed("the agent asked which idea, but had no real choices to offer")
            raise IdeaQuestion(str(data.get("question") or "Which idea is this?"), candidates)
        slug = str(data.get("slug", ""))
        path = repo.path / IDEAS_DIR / f"{slug}.md"
        if not ideas.valid_slug(slug) or not path.is_file():
            raise AgentFailed(f"agent reported an idea page that doesn't exist: {slug!r}")
        if target and target != NEW and slug != target:
            raise AgentFailed(f"agent wrote to {slug} instead of {target}")
        if target == NEW and slug in before:
            raise AgentFailed(f"asked for a new idea, but the agent updated {slug}")
    except (UsageLimited, IdeaQuestion):
        repo.discard_changes()
        raise
    except (AgentFailed, TimeoutError) as exc:
        reason = str(exc) if isinstance(exc, AgentFailed) else "timed out"
        log.warning("idea failed: %s; keeping the words in %s", reason, ideas.UNSORTED_NAME)
        repo.discard_changes()
        return _unsorted(repo, parts, now, reason, refusals)

    new_idea = slug not in before
    text = path.read_text(encoding="utf-8")
    text = ideas.tidy_related(ideas.set_field(text, "updated", today))
    if new_idea:
        fm, _ = ideas.split_frontmatter(text)
        if str(fm.get("status")) not in ideas.STATUSES:
            text = ideas.set_field(text, "status", "raw")
        if not fm.get("created"):
            text = ideas.set_field(text, "created", today)
    path.write_text(text, encoding="utf-8")
    ideas.append_log(path, parts, now)
    ideas.write_index(repo)
    rel = f"{IDEAS_DIR}/{slug}.md"
    commit = repo.commit(f"idea: {'new' if new_idea else 'update'} {rel}")
    log.info("idea slug=%s new=%s refusals=%d", slug, new_idea, len(refusals))
    return IdeaResult(
        slug=slug,
        path=rel,
        new_idea=new_idea,
        summary=" ".join(str(data.get("summary", "")).split()),
        related=ideas.related_count(path),
        commit=commit,
        refusals=refusals,
    )
