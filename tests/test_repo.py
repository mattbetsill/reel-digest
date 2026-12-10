from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from reel_digest.repo import ContextRepo, RepoError

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not on PATH")


@pytest.fixture
def repo(tmp_path: Path) -> ContextRepo:
    r = ContextRepo(tmp_path / "context", "reel-digest", "reel-digest@localhost")
    r.bootstrap()
    return r


def test_bootstrap_creates_layout_and_commits(repo: ContextRepo):
    for name in ("index.md", "log.md", "profile.md", "categories.yaml", "inbox/.gitkeep"):
        assert (repo.path / name).exists(), name
    assert "EXAMPLE PROFILE" in (repo.path / "profile.md").read_text()
    assert not repo.is_dirty()
    assert "initialise context repo" in repo.git("log", "--format=%s")
    author = repo.git("log", "-1", "--format=%an <%ae>").strip()
    assert author == "reel-digest <reel-digest@localhost>"
    assert repo.bootstrap() is False, "second run changes nothing"


def test_bootstrap_keeps_user_profile(tmp_path: Path):
    path = tmp_path / "context"
    path.mkdir()
    (path / "profile.md").write_text("# Mine\n")
    ContextRepo(path, "n", "e@x").bootstrap()
    assert (path / "profile.md").read_text() == "# Mine\n"


def test_commit_returns_none_when_clean(repo: ContextRepo):
    assert repo.commit("nothing") is None
    (repo.path / "a.md").write_text("x")
    assert repo.commit("add a")


def test_discard_changes(repo: ContextRepo):
    (repo.path / "index.md").write_text("broken")
    (repo.path / "half-written").mkdir()
    (repo.path / "half-written" / "note.md").write_text("x")
    repo.discard_changes()
    assert not repo.is_dirty()
    assert "Index" in (repo.path / "index.md").read_text()


@pytest.mark.parametrize(
    "path",
    [
        "../escaped.txt",
        "/tmp/reel-digest-pwned.txt",
        "~/evil.md",
        ".git/hooks/post-commit",
        ".GIT/config",
        "profile.md",
        "./sub/../profile.md",
        "Profile.md",
        "categories.yaml",
        "",
    ],
)
def test_write_refused(repo: ContextRepo, path: str):
    assert repo.write_refusal(path) is not None


@pytest.mark.parametrize("path", ["books/2026-12-08-x.md", "index.md", "log.md", "inbox/n.md"])
def test_write_allowed(repo: ContextRepo, path: str):
    assert repo.write_refusal(path) is None
    assert repo.write_refusal(str(repo.path / path)) is None


def test_symlink_escape_refused(repo: ContextRepo, tmp_path: Path):
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (repo.path / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks not permitted here")
    assert repo.write_refusal("link/x.md") is not None


def test_read_limited_to_repo_and_job(repo: ContextRepo, tmp_path: Path):
    job = tmp_path / "jobs" / "X"
    job.mkdir(parents=True)
    assert repo.read_refusal("index.md", [job]) is None
    assert repo.read_refusal(str(job / "meta.json"), [job]) is None
    assert repo.read_refusal("~/.ssh/id_rsa", [job]) is not None
    assert repo.read_refusal(str(tmp_path / "jobs" / "OTHER" / "meta.json"), [job]) is not None


def test_find_note_by_shortcode(repo: ContextRepo):
    note = repo.path / "books" / "2026-12-08-x.md"
    note.parent.mkdir()
    note.write_text("---\ntitle: X\nshortcode: AbC123\n---\nbody\n")
    (repo.path / "books" / "_summary.md").write_text("shortcode: AbC123\n")
    assert repo.find_note("AbC123") == note
    assert repo.find_note("AbC12") is None


def test_bad_categories_yaml(repo: ContextRepo):
    (repo.path / "categories.yaml").write_text("categories: [unclosed\n")
    with pytest.raises(RepoError, match="not valid YAML"):
        repo.check_categories_file()
