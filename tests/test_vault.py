"""The notes layout: names, tags, and the upgrade from dated names and _summary.md."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from reel_digest import vault
from reel_digest.file import job_message, load_prompt, tool_refusal
from reel_digest.ingest import load_job
from reel_digest.repo import SYNC_STATE, ContextRepo, RepoError

from .conftest import FIXTURES

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not on PATH")


@pytest.fixture
def repo(tmp_path: Path) -> ContextRepo:
    r = ContextRepo(tmp_path / "notes", "Bot", "bot@example.invalid")
    r.bootstrap()
    return r


def put(repo: ContextRepo, rel: str, text: str) -> Path:
    path = repo.path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")
    return path


def note(code: str, body: str = "", url: str = "https://www.instagram.com/reel/x/") -> str:
    return (
        f"---\ntitle: T\nurl: {url}\nshortcode: {code}\nfiled: 2026-12-01\n"
        f"tags: [backups, linux]\n---\n\n{body}\n"
    )


def old_layout(repo: ContextRepo) -> None:
    put(repo, "homelab/2026-12-01-backups.md", note("A", "See [[2026-12-02-dune|Dune]]."))
    put(repo, "homelab/2026-12-03-backups.md", note("B", url="null"))
    put(repo, "books/2026-12-02-dune.md", note("C").replace("\n", "\r\n"))
    put(repo, "homelab/_summary.md", "# Homelab\n\n- [[2026-12-01-backups]] x\n")
    put(repo, "books/_summary.md", "# Books\n\n- [[2026-12-02-dune]] x\n")
    put(repo, "index.md", "- [books](books/_summary.md): B (1 notes)\n")
    put(repo, "log.md", "- 2026-12-03 | homelab | T | @a | homelab/2026-12-03-backups.md\n")
    put(
        repo,
        "ideas/app.md",
        "## Related reels\n- [[2026-12-03-backups]] y\n\n## Log\n- 2026-12-03 10:00: hi\n",
    )
    repo.commit("old layout")


def test_upgrade_renames_and_relinks_in_one_commit(repo: ContextRepo):
    old_layout(repo)
    before = int(repo.git("rev-list", "--count", "HEAD"))
    repo.prepare()

    def read(rel: str) -> str:
        return (repo.path / rel).read_bytes().decode()

    assert "[[dune|Dune]]" in read("homelab/backups.md"), "the older note keeps the plain name"
    assert "shortcode: B\nsource: video\n" in read("homelab/backups-2.md")
    assert "shortcode: C\r\nsource: instagram\r\n" in read("books/dune.md"), "line endings kept"
    assert "[[backups]]" in read("homelab/homelab.md")
    assert "(books/books.md)" in read("index.md")
    assert read("log.md") == "- 2026-12-03 | homelab | T | @a | homelab/backups-2.md\n"
    assert "[[backups-2]] y" in read("ideas/app.md")
    assert "- 2026-12-03 10:00: hi" in read("ideas/app.md"), "dates in text are not names"
    assert not list(repo.path.rglob("_summary.md")) and not list(repo.path.rglob("2026-*.md"))
    assert vault.broken_links(repo) == set()
    assert int(repo.git("rev-list", "--count", "HEAD")) == before + 1 and not repo.is_dirty()

    head = repo.git("rev-parse", "HEAD")
    repo.prepare()
    assert repo.git("rev-parse", "HEAD") == head, "nothing to do the second time"


def test_upgrade_puts_everything_back_if_a_link_would_break(repo: ContextRepo, monkeypatch):
    old_layout(repo)
    head = repo.git("rev-parse", "HEAD")
    monkeypatch.setattr(vault, "_relink", lambda text, renames: text)
    repo.prepare()  # logs the problem, doesn't stop the bot
    assert repo.git("rev-parse", "HEAD") == head and not repo.is_dirty()
    assert (repo.path / "homelab" / "2026-12-01-backups.md").is_file()


def test_upgrade_waits_while_sync_is_failing(repo: ContextRepo, monkeypatch):
    old_layout(repo)
    repo.remote = str(repo.path.parent / "missing.git")
    monkeypatch.setitem(SYNC_STATE, "error", None)
    repo.prepare()
    assert SYNC_STATE["error"]
    assert (repo.path / "homelab" / "_summary.md").is_file()


def test_undo_of_a_filing_from_before_the_upgrade_refuses_cleanly(repo: ContextRepo):
    put(repo, "homelab/homelab.md", "# H\n")
    repo.commit("start")
    put(repo, "homelab/2026-12-01-backups.md", note("A"))
    repo.commit("reel: homelab/2026-12-01-backups.md (A)")
    repo.prepare()
    head = repo.git("rev-parse", "HEAD")
    with pytest.raises(RepoError, match="later changes touch the same files"):
        repo.undo_last()
    assert repo.git("rev-parse", "HEAD") == head and not repo.is_dirty()

    put(repo, "homelab/restic.md", note("B"))
    repo.commit("reel: homelab/restic.md (B)")
    assert repo.undo_last() == "reel: homelab/restic.md (B)", "new filings undo as usual"
    assert repo.find_note("B") is None and repo.find_note("A") is not None


def test_dashboard_and_ignore_rules(repo: ContextRepo):
    base = repo.path / vault.DASHBOARD_NAME
    assert "shortcode" in base.read_text() and not repo.is_dirty()
    put(repo, ".obsidian/workspace.json", "{}")
    assert not repo.is_dirty(), "Obsidian's settings are ignored"
    base.unlink()
    repo.commit("manual: remove the dashboard")
    repo.prepare()
    repo.bootstrap()
    assert not base.exists(), "a dashboard the user deleted stays deleted"


def write(repo: ContextRepo, rel: str, text: str) -> str | None:
    return tool_refusal("Write", {"file_path": rel, "content": text}, repo, [])


def test_a_note_cannot_replace_or_shadow_another(repo: ContextRepo):
    put(repo, "homelab/backups.md", note("A"))
    put(repo, "homelab/homelab.md", "# H\n")
    assert "already has that name" in write(repo, "homelab/backups.md", note("B"))
    assert "already has that name" in write(repo, "books/Backups.md", note("B"))
    assert "already has that name" in write(repo, "books/homelab.md", note("B"))
    assert "taken" in write(repo, "books/books.md", note("B"))
    assert "taken" in write(repo, "books/index.md", note("B"))
    assert write(repo, "homelab/backups.md", note("A")) is None, "updating a note"
    assert write(repo, "books/backups.md", note("A")) is None, "moving a note"
    assert write(repo, "homelab/homelab.md", "# Summary\n") is None


def test_agent_gets_the_tags_in_use(repo: ContextRepo, tmp_path: Path):
    put(repo, "homelab/a.md", note("A"))
    put(repo, "homelab/b.md", note("B").replace("linux", "Docker"))
    put(repo, "homelab/broken.md", "---\nshortcode: Z\ntags: [unclosed\n---\n")
    assert vault.tag_counts(repo) == [("backups", 2), ("docker", 1), ("linux", 1)]
    job = load_job(shutil.copytree(FIXTURES / "job_speech", tmp_path / "job"))
    message = job_message(job, "2026-12-13", None, repo)
    assert "backups (2), docker (1), linux (1)" in message
    assert "_summary.md" not in "".join(load_prompt(p) for p in ("file", "ask", "idea"))
