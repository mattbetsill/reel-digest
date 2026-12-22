"""The context repo: bootstrap, git commits by the service, and path guards for the agent.

The agent never runs git. The service commits after each job, so the working tree is clean
between jobs and a failed agent run can be discarded with a checkout.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING

import yaml

from . import vault

if TYPE_CHECKING:
    from .config import Config

log = logging.getLogger(__name__)

# Files the user owns. The agent may read them but never write them.
PROTECTED_FILES = ("profile.md", "categories.yaml")
# Commits /undo may revert: filings, updates, moves and idea changes made by the service.
BOT_COMMIT_PREFIXES = ("reel:", "move:", "idea:")
NETWORK_TIMEOUT_S = 60

# Outcome of the latest sync with CONTEXT_GIT_REMOTE, for /status. One process, one repo.
SYNC_STATE: dict[str, object] = {"ok_at": None, "error": None}

INDEX_TEMPLATE = """# Index

Categories in this repo, one line each, with note counts. Maintained by reel-digest.

(no categories yet)
"""

LOG_TEMPLATE = """# Log

One line per filed reel, newest first: filed date | category | title | creator | path

"""


class RepoError(Exception):
    pass


def examples_dir() -> Path:
    """`examples/` from an installed wheel, or from a source checkout."""
    packaged = Path(__file__).parent / "examples"
    if packaged.is_dir():
        return packaged
    return Path(__file__).resolve().parents[2] / "examples"


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def resolve_in(base: Path, raw: str) -> Path:
    """Resolve a tool's path argument the way the agent's tools will (relative to cwd)."""
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = base / p
    # resolve() follows symlinks that exist, so a link pointing out of the repo is caught.
    return p.resolve()


class ContextRepo:
    def __init__(
        self,
        path: Path,
        name: str,
        email: str,
        *,
        remote: str = "",
        branch: str = "main",
        ssh_key: Path | None = None,
        known_hosts: Path | None = None,
    ):
        self.path = path.expanduser().resolve()
        self.name = name
        self.email = email
        self.remote = remote
        self.branch = branch
        self.ssh_key = ssh_key
        self.known_hosts = known_hosts

    @classmethod
    def from_config(cls, config: Config) -> ContextRepo:
        return cls(
            config.context_dir,
            config.context_git_name,
            config.context_git_email,
            remote=config.context_git_remote,
            branch=config.context_git_branch,
            ssh_key=config.context_git_ssh_key,
            known_hosts=config.state_dir / "known_hosts",
        )

    # ------------------------------------------------------------------ git
    def git(self, *args: str, check: bool = True, network: bool = False) -> str:
        if shutil.which("git") is None:
            raise RepoError("git not found on PATH")
        try:
            proc = self._run_git(args, network)
        except subprocess.TimeoutExpired as exc:
            raise RepoError(f"git {args[0]} timed out after {NETWORK_TIMEOUT_S} s") from exc
        if check and proc.returncode != 0:
            raise RepoError(f"git {args[0]} failed: {proc.stderr.strip() or proc.stdout.strip()}")
        return proc.stdout

    def _network_env(self) -> dict[str, str]:
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        if self.ssh_key:
            parts = [
                "ssh",
                "-i",
                self.ssh_key.as_posix(),
                "-o",
                "IdentitiesOnly=yes",
                "-o",
                "BatchMode=yes",
            ]
            if self.known_hosts:
                # Trust on first use, remembered in STATE_DIR (the container's HOME is tmpfs).
                parts += [
                    "-o",
                    "StrictHostKeyChecking=accept-new",
                    "-o",
                    f"UserKnownHostsFile={self.known_hosts.as_posix()}",
                ]
            env["GIT_SSH_COMMAND"] = shlex.join(parts)
        return env

    def _run_git(self, args: tuple[str, ...], network: bool) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "git",
                "-C",
                str(self.path),
                "-c",
                f"user.name={self.name}",
                "-c",
                f"user.email={self.email}",
                "-c",
                "core.autocrlf=false",
                *args,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self._network_env() if network else None,
            timeout=NETWORK_TIMEOUT_S if network else None,
        )

    def is_dirty(self) -> bool:
        return bool(self.git("status", "--porcelain").strip())

    def commit(self, message: str) -> str | None:
        """Stage everything and commit. Returns the new commit id, or None if nothing changed."""
        self.git("add", "-A")
        if not self.git("diff", "--cached", "--name-only").strip():
            return None
        self.git("commit", "-q", "-m", message)
        commit = self.git("rev-parse", "--short", "HEAD").strip()
        self.push()
        return commit

    # ----------------------------------------------------------------- sync
    # Optional: CONTEXT_GIT_REMOTE. Pull before changing the repo, push after each commit.
    # Sync never blocks filing: failures are logged and shown in /status, and the next
    # successful push catches up.

    def _remote_ref(self) -> str:
        return f"refs/remotes/origin/{self.branch}"

    def _ensure_remote(self) -> None:
        urls = self.git("remote", check=False).split()
        if "origin" in urls:
            self.git("remote", "set-url", "origin", self.remote)
        else:
            self.git("remote", "add", "origin", self.remote)

    def _sync_failed(self, what: str, exc: Exception) -> None:
        SYNC_STATE["error"] = f"{what}: {exc}"[:300]
        log.warning("notes sync: %s failed: %s", what, exc)

    def prepare(self, *, upgrade: bool = True) -> None:
        """Before the service changes the repo: commit outside edits, pull, update the layout."""
        if self.is_dirty():
            self.commit("manual: changes made outside reel-digest")
        self.pull()
        if upgrade:
            self._upgrade_layout()

    def _upgrade_layout(self) -> None:
        if self.is_dirty() or (self.remote and SYNC_STATE["error"]):
            return  # renaming files while out of step with the remote would cause conflicts
        try:
            vault.upgrade(self)
        except RepoError as exc:
            log.error("%s; the notes were left as they were", exc)

    def pull(self) -> None:
        """Bring in changes made elsewhere. Needs a clean tree; never loses local commits."""
        if not self.remote:
            return
        if self.is_dirty():
            return  # callers commit manual edits first; questions just skip the pull
        try:
            self._ensure_remote()
            self.git(
                "fetch",
                "-q",
                "origin",
                f"+refs/heads/{self.branch}:{self._remote_ref()}",
                network=True,
            )
        except RepoError as exc:
            if "couldn't find remote ref" in str(exc):
                return  # empty remote: the first push creates the branch
            self._sync_failed("fetch", exc)
            return
        remote = self._remote_ref()
        if self._is_ancestor(remote, "HEAD"):
            return  # nothing new there; anything local goes out with the next push
        if self._is_ancestor("HEAD", remote):
            self.git("merge", "-q", "--ff-only", remote)
            log.info("notes sync: fast-forwarded to %s", remote)
            return
        try:
            self.git("rebase", "-q", remote)
            log.info("notes sync: rebased local commits onto %s", remote)
        except RepoError as exc:
            self.git("rebase", "--abort", check=False)
            self._sync_failed("rebase onto remote changes (local copy kept)", exc)

    def _is_ancestor(self, a: str, b: str) -> bool:
        try:
            proc = self._run_git(("merge-base", "--is-ancestor", a, b), network=False)
        except subprocess.TimeoutExpired:
            return False
        return proc.returncode == 0

    def push(self) -> None:
        if not self.remote:
            return
        try:
            self._ensure_remote()
            self.git("push", "-q", "origin", f"HEAD:refs/heads/{self.branch}", network=True)
        except RepoError as exc:
            self._sync_failed("push", exc)
            return
        SYNC_STATE["ok_at"] = time.time()
        SYNC_STATE["error"] = None

    def discard_changes(self) -> None:
        """Throw away uncommitted changes (a failed agent run)."""
        self.git("checkout", "--", ".", check=False)
        self.git("clean", "-fdq")

    # ------------------------------------------------------------ bootstrap
    def bootstrap(self) -> bool:
        """Create the repo on first run. Returns True if anything was created."""
        created = False
        self.path.mkdir(parents=True, exist_ok=True)
        if not (self.path / ".git").exists():
            self.git("init", "-q")
            created = True
        for name, content in (("index.md", INDEX_TEMPLATE), ("log.md", LOG_TEMPLATE)):
            target = self.path / name
            if not target.exists():
                target.write_text(content, encoding="utf-8")
                created = True
        inbox = self.path / "inbox"
        if not inbox.exists():
            inbox.mkdir()
            (inbox / ".gitkeep").write_text("", encoding="utf-8")
            created = True
        for name in PROTECTED_FILES:
            target = self.path / name
            source = examples_dir() / name
            if not target.exists() and source.is_file():
                shutil.copyfile(source, target)
                created = True
                log.info("copied example %s into %s: edit it to describe you", name, self.path)
        if created:
            vault.add_obsidian_files(self)
            self.commit("reel-digest: initialise context repo")
        return created

    def check_categories_file(self) -> None:
        path = self.path / "categories.yaml"
        if not path.exists():
            return
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise RepoError(f"{path} is not valid YAML: {exc}") from exc
        if data is not None and not isinstance(data, dict):
            raise RepoError(f"{path} must be a mapping with a 'categories' key")

    # ---------------------------------------------------------------- lookup
    def find_note(self, shortcode: str) -> Path | None:
        """The note already filed for this shortcode, if any (dedupe)."""
        needle = re.compile(rf"^shortcode:\s*['\"]?{re.escape(shortcode)}['\"]?\s*$", re.M)
        for note in sorted(self.path.rglob("*.md")):
            if ".git" in note.relative_to(self.path).parts or note.name.startswith("_"):
                continue
            try:
                head = note.read_text(encoding="utf-8", errors="replace")[:4000]
            except OSError:
                continue
            if head.startswith("---") and needle.search(head):
                return note
        return None

    def filed_path(self, shortcode: str) -> str | None:
        """Repo path of a properly filed note (not an inbox placeholder), if there is one."""
        note = self.find_note(shortcode)
        if note is None or note.parent == self.path / "inbox":
            return None
        return note.relative_to(self.path).as_posix()

    # ---------------------------------------------------------------- guards
    def write_refusal(self, raw_path: str) -> str | None:
        """Why the agent may not write `raw_path`, or None if it may."""
        if not raw_path:
            return "no path given"
        target = resolve_in(self.path, raw_path)
        if not _inside(target, self.path):
            return f"{raw_path} is outside the context repo"
        rel = target.relative_to(self.path)
        if rel.parts and rel.parts[0].lower() == ".git":
            return "writing inside .git is not allowed"
        # Case-insensitive: Windows and macOS filesystems treat Profile.md as profile.md.
        if rel.as_posix().lower() in PROTECTED_FILES:
            return f"{rel.as_posix()} belongs to the user and is read-only"
        return None

    def read_refusal(self, raw_path: str, extra_roots: list[Path]) -> str | None:
        """Why the agent may not read `raw_path` (only the repo and the job folder are readable)."""
        target = resolve_in(self.path, raw_path or ".")
        roots = [self.path, *(r.resolve() for r in extra_roots)]
        if any(_inside(target, root) for root in roots):
            return None
        return f"{raw_path} is outside the context repo and the job folder"

    # ------------------------------------------------------------------ undo
    def undo_last(self) -> str:
        """Revert the latest bot filing or move not yet undone. Returns its subject."""
        self.prepare(upgrade=False)  # touching the note now would block its own undo
        records = self.git("log", "--format=%H%x1f%s%x1f%b%x1e").split("\x1e")
        commits: list[tuple[str, str]] = []
        reverted: set[str] = set()
        for record in records:
            parts = record.strip("\n").split("\x1f")
            if len(parts) < 3:
                continue
            sha, subject, body = parts[0], parts[1], parts[2]
            reverted.update(re.findall(r"This reverts commit ([0-9a-f]{7,40})", body))
            commits.append((sha, subject))
        for sha, subject in commits:
            if subject.startswith(BOT_COMMIT_PREFIXES) and sha not in reverted:
                self.git("revert", "--no-edit", sha, check=False)
                if self.git("status", "--porcelain").strip():
                    self.git("revert", "--abort", check=False)
                    raise RepoError(
                        f"Can't undo '{subject}' cleanly: later changes touch the same files."
                    )
                self.push()
                return subject
        raise RepoError("Nothing to undo.")

    # ------------------------------------------------------------ read views
    def recent(self, n: int) -> list[str]:
        path = self.path / "log.md"
        if not path.exists():
            return []
        lines = path.read_text(encoding="utf-8").splitlines()
        return [ln[2:].strip() for ln in lines if ln.startswith("- ")][:n]

    def categories(self) -> list[str]:
        path = self.path / "index.md"
        if not path.exists():
            return []
        out = []
        for line in path.read_text(encoding="utf-8").splitlines():
            m = re.match(r"- \[([^\]]+)\]\([^)]*\):?\s*(.*)", line)
            if m:
                out.append(f"{m.group(1)}: {m.group(2)}" if m.group(2) else m.group(1))
        return out

    def action_list(self, category: str) -> str | None:
        """The '## Action list' section of a category summary, or None if no such category."""
        if not re.match(r"^[A-Za-z0-9_-]+$", category):
            return None
        path = self.path / category / f"{category}.md"
        if not path.is_file():
            return None
        text = path.read_text(encoding="utf-8")
        m = re.search(r"^## Action list\s*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
        return (m.group(1) if m else text).strip()
