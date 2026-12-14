"""Project ideas: pages, the idea agent's limits, and linking reels to ideas.

Fake agents only: no network, no Claude. Like test_file.py, the fakes ask the real PreToolUse
guard before every write, so the write limits are tested as wired.
"""

from __future__ import annotations

import asyncio
import shutil
from datetime import datetime
from pathlib import Path

import pytest

from reel_digest import ideas
from reel_digest.config import Config
from reel_digest.file import AgentFailed, UsageLimited, file_job, guard_hook, load_prompt
from reel_digest.idea_agent import NEW, IdeaQuestion, idea_refusal, save_idea
from reel_digest.ideas import Part
from reel_digest.ingest import load_job
from reel_digest.repo import ContextRepo

from .conftest import FIXTURES

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not on PATH")

NOW = datetime(2026, 12, 13, 9, 30)


@pytest.fixture
def cfg(config: Config) -> Config:
    config.claude_oauth_token = "test-oauth-token"
    return config


@pytest.fixture
def repo(cfg: Config) -> ContextRepo:
    r = ContextRepo.from_config(cfg)
    r.bootstrap()
    return r


def page(title: str, pitch: str, status: str = "raw", related: str = "") -> str:
    rel = f"\n## Related reels\n{related}" if related else ""
    return (
        f"---\ntitle: {title}\nstatus: {status}\ncreated: 2026-12-01\nupdated: 2026-12-01\n"
        f"tags: [app]\n---\n\n## Pitch\n{pitch}\n\n## Features\n- one\n\n"
        f"## Open questions\n- which stack?\n{rel}\n## Log\n"
    )


def add_idea(repo: ContextRepo, slug: str, title: str, pitch: str, **kw) -> Path:
    path = repo.path / "ideas" / f"{slug}.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text(page(title, pitch, **kw), encoding="utf-8")
    ideas.write_index(repo)
    repo.commit(f"test: add {slug}")
    return path


async def guarded(refuse, refusals, repo, tool: str, path: str, text: str = "") -> bool:
    guard = guard_hook(refuse, refusals)
    decision = await guard(
        {"tool_name": tool, "tool_input": {"file_path": path, "content": text}}, None, {}
    )
    if decision:
        return False
    target = repo.path / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return True


def idea_agent(result: dict, writes: dict[str, str] | None = None, seen: list | None = None):
    async def run(prompt, system, config, repo, job_dir, refusals, **kw):
        assert kw["tools"] == ["Read", "Write", "Edit", "Glob", "Grep"], "no web for ideas"
        assert kw["schema"]["required"][0] == "outcome"
        assert "Related reels" in system
        if seen is not None:
            seen.append(prompt)
        for path, text in (writes or {}).items():
            await guarded(kw["refuse"], refusals, repo, "Write", path, text)
        return {"slug": "", "summary": "", "question": "", "candidates": [], **result}

    return run


# -------------------------------------------------------------------- pages


def test_log_is_verbatim_newest_first(tmp_path):
    path = tmp_path / "x.md"
    path.write_text(page("X", "A thing."), encoding="utf-8")
    ideas.append_log(path, [Part("text", "first line\nsecond line")], NOW)
    ideas.append_log(path, [Part("voice", "later, spoken")], datetime(2026, 12, 14, 8, 0))
    body = ideas.section(path.read_text(encoding="utf-8"), "Log")
    assert body.splitlines() == [
        "- 2026-12-14 08:00 (voice note, transcribed): later, spoken",
        "- 2026-12-13 09:30: first line",
        "  second line",
    ]


def test_log_section_is_created_when_missing(tmp_path):
    path = tmp_path / "x.md"
    path.write_text("---\ntitle: X\n---\n\n## Pitch\nP.\n", encoding="utf-8")
    ideas.append_log(path, [Part("text", "hello")], NOW)
    assert ideas.section(path.read_text(encoding="utf-8"), "Log") == "- 2026-12-13 09:30: hello"


def test_tidy_related_closes_gaps():
    text = "## Pitch\nP.\n\n## Related reels\n- [[a]] x\n\n- [[b]] y\n\n\n## Log\n- entry\n"
    assert ideas.tidy_related(text) == (
        "## Pitch\nP.\n\n## Related reels\n- [[a]] x\n- [[b]] y\n\n## Log\n- entry\n"
    )
    assert ideas.tidy_related("## Related reels\n- [[a]] x\n\n") == "## Related reels\n- [[a]] x\n"
    assert ideas.tidy_related("no section") == "no section"


def test_filing_job_message_lists_ideas(repo, tmp_path):
    from reel_digest.file import job_message

    add_idea(repo, "recipe-app", "Recipe app", "Lists.")
    dest = tmp_path / "jobs" / "job_speech"
    shutil.copytree(FIXTURES / "job_speech", dest)
    message = job_message(load_job(dest), "2026-12-13", None, repo)
    assert "Check this reel against each one (step 9):" in message
    assert "- recipe-app: Recipe app - Lists." in message


def test_index_list_find_and_status(repo):
    add_idea(repo, "recipe-app", "Recipe app", "Shopping lists from reels.")
    add_idea(repo, "price-tracker", "Price tracker", "Alerts when prices drop.")
    index = (repo.path / "ideas" / "_index.md").read_text(encoding="utf-8")
    assert "- [Recipe app](recipe-app.md) | raw | Shopping lists from reels." in index
    assert [i.slug for i in ideas.find_ideas(repo, "Recipe App")] == ["recipe-app"]
    assert [i.slug for i in ideas.find_ideas(repo, "price")] == ["price-tracker"]
    assert ideas.find_ideas(repo, "nothing-like-it") == []

    subject = ideas.set_status(repo, "recipe-app", "building", "2026-12-13")
    assert subject == "idea: status ideas/recipe-app.md raw -> building"
    assert ideas.read_idea(repo.path / "ideas" / "recipe-app.md").status == "building"
    assert "| building |" in (repo.path / "ideas" / "_index.md").read_text(encoding="utf-8")
    assert not repo.is_dirty()
    assert repo.undo_last() == subject, "/undo covers idea changes"
    assert ideas.read_idea(repo.path / "ideas" / "recipe-app.md").status == "raw"


def test_describe_shows_questions_related_and_latest(repo):
    path = add_idea(repo, "recipe-app", "Recipe app", "Lists.", related="- [[r1]] (x) helps\n")
    ideas.append_log(path, [Part("text", "add pantry")], NOW)
    text = ideas.describe(ideas.read_idea(path))
    assert "Recipe app (recipe-app) - raw" in text
    assert "- which stack?" in text and "Related reels (1):" in text
    assert "2026-12-13 09:30: add pantry" in text


# ------------------------------------------------------------- write limits


def test_idea_agent_writes_only_idea_pages(repo):
    def refused(tool, path):
        return idea_refusal(tool, {"file_path": path}, repo)

    assert refused("Write", "ideas/recipe-app.md") is None
    assert refused("Edit", str(repo.path / "ideas" / "recipe-app.md")) is None
    for bad in (
        "ideas/_index.md",
        "ideas/_unsorted.md",
        "ideas/Recipe App.md",
        "ideas/sub/x.md",
        "profile.md",
        "web-app-security/note.md",
        "log.md",
        "../outside.md",
    ):
        assert refused("Write", bad), bad
    assert idea_refusal("Read", {"file_path": "profile.md"}, repo) is None
    assert idea_refusal("Read", {"file_path": "/etc/passwd"}, repo)
    for tool in ("WebSearch", "WebFetch", "Bash"):
        assert idea_refusal(tool, {}, repo), tool


# ----------------------------------------------------------------- the agent


def test_new_idea_gets_page_log_index_and_commit(cfg, repo):
    seen: list[str] = []
    run = idea_agent(
        {"outcome": "saved", "slug": "recipe-app", "summary": "new recipe app idea"},
        {"ideas/recipe-app.md": page("Recipe app", "Lists.", status="")},
        seen,
    )
    result = save_idea([Part("text", "a recipe app")], None, cfg, run=run, now=NOW)
    assert (result.slug, result.new_idea, result.path) == (
        "recipe-app",
        True,
        "ideas/recipe-app.md",
    )
    text = (repo.path / result.path).read_text(encoding="utf-8")
    assert "status: raw" in text and "updated: 2026-12-13" in text
    assert "- 2026-12-13 09:30: a recipe app" in text
    assert "recipe-app.md" in (repo.path / "ideas" / "_index.md").read_text(encoding="utf-8")
    assert repo.git("log", "-1", "--format=%s").strip() == "idea: new ideas/recipe-app.md"
    assert not repo.is_dirty()
    assert "(none yet)" in seen[0] and "--- message 1 (typed) ---" in seen[0]


def test_update_and_target(cfg, repo):
    add_idea(repo, "recipe-app", "Recipe app", "Lists.")
    seen: list[str] = []
    run = idea_agent(
        {"outcome": "saved", "slug": "recipe-app", "summary": "pantry added"},
        {"ideas/recipe-app.md": page("Recipe app", "Lists, and a pantry.", status="exploring")},
        seen,
    )
    parts = [Part("text", "pantry tracking"), Part("voice", "and a barcode scanner")]
    result = save_idea(parts, "recipe-app", cfg, run=run, now=NOW)
    assert (result.new_idea, result.summary) == (False, "pantry added")
    assert "Update ideas/recipe-app.md. Do not ask." in seen[0]
    assert "voice note, transcribed by speech-to-text" in seen[0]
    text = (repo.path / result.path).read_text(encoding="utf-8")
    assert "status: exploring" in text, "the service leaves the user's status alone"
    assert "(voice note, transcribed): and a barcode scanner" in text
    assert repo.git("log", "-1", "--format=%s").strip() == "idea: update ideas/recipe-app.md"


def test_ambiguous_asks_and_writes_nothing(cfg, repo):
    add_idea(repo, "recipe-app", "Recipe app", "Lists.")
    add_idea(repo, "meal-planner", "Meal planner", "Plans meals.")
    run = idea_agent(
        {"outcome": "ask", "question": "Which idea?", "candidates": ["meal-planner", "ghost"]},
        {"ideas/recipe-app.md": "half-written"},
    )
    with pytest.raises(IdeaQuestion) as exc:
        save_idea([Part("text", "add a shopping list")], None, cfg, run=run, now=NOW)
    assert exc.value.candidates == ["meal-planner"], "only ideas that exist"
    assert not repo.is_dirty()


def test_failures_keep_the_words_in_unsorted(cfg, repo):
    async def broken(*args, **kw):
        raise AgentFailed("turn limit (40) reached")

    result = save_idea([Part("text", "my precious idea")], None, cfg, run=broken, now=NOW)
    assert result.unsorted_reason == "turn limit (40) reached"
    text = (repo.path / "ideas" / "_unsorted.md").read_text(encoding="utf-8")
    assert "- 2026-12-13 09:30: my precious idea" in text
    assert repo.git("log", "-1", "--format=%s").strip().startswith("idea: unsorted")

    # Asking without real choices, or ignoring the user's pick, also lands in _unsorted.
    add_idea(repo, "recipe-app", "Recipe app", "Lists.")
    asks = idea_agent({"outcome": "ask", "question": "?", "candidates": ["nope"]})
    assert save_idea([Part("text", "x")], None, cfg, run=asks, now=NOW).unsorted_reason
    wrong = idea_agent(
        {"outcome": "saved", "slug": "recipe-app"}, {"ideas/recipe-app.md": page("R", "P")}
    )
    assert save_idea([Part("text", "y")], NEW, cfg, run=wrong, now=NOW).unsorted_reason
    assert not repo.is_dirty()


def test_usage_limit_leaves_repo_clean(cfg, repo):
    async def limited(prompt, system, config, repo_, job_dir, refusals, **kw):
        (repo_.path / "ideas").mkdir(exist_ok=True)
        (repo_.path / "ideas" / "x.md").write_text("partial")
        raise UsageLimited("limit")

    with pytest.raises(UsageLimited):
        save_idea([Part("text", "x")], None, cfg, run=limited, now=NOW)
    assert not repo.is_dirty() and not (repo.path / "ideas" / "x.md").exists()


def test_prompts_mention_ideas():
    assert "ideas/_index.md" in load_prompt("file") and "Fits your ideas" in load_prompt("file")
    assert "ideas/<slug>.md" in load_prompt("ask")
    assert "Never write the `## Log` section" in load_prompt("idea")


# ------------------------------------------------------- reels <-> ideas


def test_filing_links_a_reel_to_several_ideas_and_nothing_else(cfg, repo, tmp_path):
    add_idea(repo, "recipe-app", "Recipe app", "Lists.")
    add_idea(repo, "price-tracker", "Price tracker", "Prices.")
    add_idea(repo, "homelab-dash", "Homelab dash", "Graphs.")
    dest = tmp_path / "jobs" / "job_speech"
    shutil.copytree(FIXTURES / "job_speech", dest)
    (dest / "hint.txt").write_text("")
    job = load_job(dest)

    async def agent(prompt, system, config, repo_, job_dir, refusals):
        rel = "web-app-security/2026-12-13-scraper.md"
        code = load_job(job_dir).meta["shortcode"]
        (repo_.path / "web-app-security").mkdir(exist_ok=True)
        (repo_.path / rel).write_text(f"---\ntitle: Scraper\nshortcode: {code}\n---\n")
        line = "- [[2026-12-13-scraper]] (web-app-security) scrapes pages\n"
        for slug in ("recipe-app", "price-tracker"):
            p = repo_.path / "ideas" / f"{slug}.md"
            p.write_text(
                p.read_text().replace("\n## Log\n", f"\n## Related reels\n{line}\n## Log\n")
            )
        dash = repo_.path / "ideas" / "homelab-dash.md"
        dash.write_text(dash.read_text().replace("Graphs.", "Hijacked pitch."))
        (repo_.path / "ideas" / "_index.md").write_text("tampered")
        (repo_.path / "ideas" / "new-idea.md").write_text("made up")
        return {
            "category": "web-app-security",
            "note_path": rel,
            "title": "Scraper",
            "summary": "A scraper.",
            "actions": [],
            "new_category": True,
            "updated_existing": False,
            "ideas": ["recipe-app", "price-tracker", "made-up"],
        }

    result = file_job(job, cfg, run=agent, today="2026-12-13")
    assert result.ideas == ["recipe-app", "price-tracker"]
    for slug in ("recipe-app", "price-tracker"):
        path = repo.path / "ideas" / f"{slug}.md"
        assert ideas.related_count(path) == 1
    dash = (repo.path / "ideas" / "homelab-dash.md").read_text()
    assert "Graphs." in dash and "Hijacked" not in dash
    assert "tampered" not in (repo.path / "ideas" / "_index.md").read_text()
    assert not (repo.path / "ideas" / "new-idea.md").exists()
    assert len([r for r in result.refusals if r.startswith("ideas/")]) == 3
    assert not repo.is_dirty()


def test_idea_page_collects_many_reels(cfg, repo):
    related = "".join(f"- [[2026-12-1{n}-r{n}]] (x) reason {n}\n" for n in range(4))
    path = add_idea(repo, "recipe-app", "Recipe app", "Lists.", related=related)
    assert ideas.related_count(path) == 4


def test_guard_hook_records_idea_refusals(repo):
    refusals: list[str] = []

    def refuse(name, args):
        return idea_refusal(name, args, repo)

    ok = asyncio.run(guarded(refuse, refusals, repo, "Write", "profile.md", "x"))
    assert not ok and refusals and "read-only" in refusals[0]
