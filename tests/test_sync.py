"""CONTEXT_GIT_REMOTE sync, against a local bare repo standing in for GitHub (no network)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from reel_digest import repo as repo_mod
from reel_digest.config import Config
from reel_digest.repo import ContextRepo

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not on PATH")


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@x", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


@pytest.fixture(autouse=True)
def fresh_sync_state():
    repo_mod.SYNC_STATE.update(ok_at=None, error=None)


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    return bare


def make_repo(tmp_path: Path, remote: Path, name: str = "context") -> ContextRepo:
    r = ContextRepo(tmp_path / name, "bot", "bot@x", remote=remote.as_uri())
    r.bootstrap()
    return r


def other_clone(tmp_path: Path, remote: Path) -> Path:
    """A second machine editing the notes, e.g. the user's laptop."""
    clone = tmp_path / "laptop"
    subprocess.run(["git", "clone", "-q", "-b", "main", remote.as_uri(), str(clone)], check=True)
    return clone


def test_commit_pushes_to_main(tmp_path, remote):
    r = make_repo(tmp_path, remote)
    assert "initialise" in git(remote, "log", "--oneline", "main"), "bootstrap commit pushed"
    (r.path / "books").mkdir()
    (r.path / "books" / "a.md").write_text("a\n")
    r.commit("reel: books/a.md (A)")
    assert "reel: books/a.md" in git(remote, "log", "--oneline", "main")
    assert repo_mod.SYNC_STATE["error"] is None and repo_mod.SYNC_STATE["ok_at"]


def test_pull_fast_forwards_edits_made_elsewhere(tmp_path, remote):
    r = make_repo(tmp_path, remote)
    laptop = other_clone(tmp_path, remote)
    (laptop / "profile.md").write_text("# About me\nedited on the laptop\n")
    git(laptop, "commit", "-qam", "edit profile")
    git(laptop, "push", "-q", "origin", "HEAD:main")
    r.prepare()
    assert "edited on the laptop" in (r.path / "profile.md").read_text()


def test_diverged_histories_are_rebased_and_pushed(tmp_path, remote):
    r = make_repo(tmp_path, remote)
    laptop = other_clone(tmp_path, remote)
    (laptop / "profile.md").write_text("# About me\nlaptop edit\n")
    git(laptop, "commit", "-qam", "edit profile")
    git(laptop, "push", "-q", "origin", "HEAD:main")

    (r.path / "homelab").mkdir()
    (r.path / "homelab" / "b.md").write_text("b\n")
    r.commit("reel: homelab/b.md (B)")  # push rejected: remote moved on
    assert "push" in str(repo_mod.SYNC_STATE["error"])

    r.prepare()  # next job: rebase onto the remote...
    r.push()  # ...and the push catches up
    log = git(remote, "log", "--oneline", "main")
    assert "edit profile" in log and "reel: homelab/b.md" in log
    assert repo_mod.SYNC_STATE["error"] is None


def test_conflict_keeps_local_copy_and_reports(tmp_path, remote):
    r = make_repo(tmp_path, remote)
    laptop = other_clone(tmp_path, remote)
    (laptop / "index.md").write_text("laptop version\n")
    git(laptop, "commit", "-qam", "laptop index")
    git(laptop, "push", "-q", "origin", "HEAD:main")
    (r.path / "index.md").write_text("server version\n")
    r.commit("reel: index (C)")

    r.prepare()
    assert (r.path / "index.md").read_text() == "server version\n"
    assert not (r.path / ".git" / "rebase-merge").exists(), "rebase aborted"
    assert not r.is_dirty()
    assert "rebase" in str(repo_mod.SYNC_STATE["error"])


def test_unreachable_remote_never_breaks_filing(tmp_path):
    r = ContextRepo(tmp_path / "c", "bot", "bot@x", remote=(tmp_path / "missing.git").as_uri())
    r.bootstrap()
    (r.path / "x.md").write_text("x\n")
    assert r.commit("reel: x.md (X)") is not None
    r.prepare()
    assert repo_mod.SYNC_STATE["error"]


def test_no_remote_is_a_no_op(tmp_path):
    r = ContextRepo(tmp_path / "c", "bot", "bot@x")
    r.bootstrap()
    r.prepare()
    r.push()
    assert git(r.path, "remote") == ""
    assert repo_mod.SYNC_STATE == {"ok_at": None, "error": None}


def test_undo_is_pushed(tmp_path, remote):
    r = make_repo(tmp_path, remote)
    (r.path / "a.md").write_text("a\n")
    r.commit("reel: a.md (A)")
    r.undo_last()
    assert git(remote, "log", "-1", "--format=%s", "main").startswith("Revert")


def test_ssh_key_sets_git_ssh_command(tmp_path):
    r = ContextRepo(
        tmp_path / "c",
        "b",
        "b@x",
        remote="git@example.test:me/notes.git",
        ssh_key=Path("/run/secrets/notes key"),
        known_hosts=tmp_path / "known_hosts",
    )
    cmd = r._network_env()["GIT_SSH_COMMAND"]
    assert "-i '/run/secrets/notes key'" in cmd and "IdentitiesOnly=yes" in cmd
    assert "StrictHostKeyChecking=accept-new" in cmd and "known_hosts" in cmd


def test_remote_credentials_are_redacted():
    cfg = Config.from_env({"CONTEXT_GIT_REMOTE": "https://me:ghp_secret123@example.test/n.git"})
    assert "ghp_secret123" not in cfg.redact("pushing to https://me:ghp_secret123@example.test")
    assert "ghp_secret123" not in cfg.describe()["CONTEXT_GIT_REMOTE"]


def test_ssh_key_without_remote_is_a_config_problem(tmp_path):
    key = tmp_path / "k"
    key.write_text("x")
    cfg = Config.from_env({"CONTEXT_GIT_SSH_KEY": str(key)})
    with pytest.raises(Exception, match="CONTEXT_GIT_REMOTE is empty"):
        cfg.validate()
