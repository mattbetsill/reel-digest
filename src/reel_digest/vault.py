"""The layout of the notes repo, chosen so it also reads well as an Obsidian vault.

- Notes are `<category>/<slug>.md` and a category's summary is `<category>/<category>.md`:
  Obsidian labels its graph and links with file names, so names carry no dates or underscores.
  Links are by file name alone, so every name must be unique in the whole repo.
- `reels.base` is a filterable table of all notes (an Obsidian Base).

`upgrade()` brings a repo made by an earlier version to this layout.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING

import yaml

if TYPE_CHECKING:
    from .repo import ContextRepo

log = logging.getLogger(__name__)

OLD_SUMMARY = "_summary.md"
_DATED = re.compile(r"^\d{4}-\d{2}-\d{2}-(?=.)")
# A note's old name, with its folder when it's written as a path.
_DATED_REF = re.compile(r"(?:(?P<dir>[\w-]+)/)?(?P<stem>\d{4}-\d{2}-\d{2}-[\w-]+)")
_WIKILINK = re.compile(r"\[\[([^\]|#\n]+)[^\]\n]*\]\]")
RESERVED_NAMES = {"index", "log", "profile"}
MAX_TAGS = 400

DASHBOARD_NAME = "reels.base"
DASHBOARD = """# A table of every note, for Obsidian. Yours to edit: reel-digest never changes it.
filters:
  and:
    - file.hasProperty("shortcode")
properties:
  file.name:
    displayName: Note
views:
  - type: table
    name: All notes
    order:
      - file.name
      - category
      - source
      - verdict
      - tags
      - creator
      - filed
    sort:
      - property: filed
        direction: DESC
  - type: table
    name: By category
    groupBy:
      property: category
      direction: ASC
    order:
      - file.name
      - verdict
      - tags
      - source
      - filed
    sort:
      - property: filed
        direction: DESC
  - type: table
    name: By source
    groupBy:
      property: source
      direction: ASC
    order:
      - file.name
      - category
      - verdict
      - creator
      - filed
    sort:
      - property: filed
        direction: DESC
  - type: table
    name: By verdict
    groupBy:
      property: verdict
      direction: ASC
    order:
      - file.name
      - category
      - tags
      - filed
    sort:
      - property: filed
        direction: DESC
"""
GITIGNORE = """# Obsidian's own settings and trash differ per device.
.obsidian/
.trash/
"""


def _read(path: Path) -> str:
    # newline="" keeps the file's own line endings, so a rewrite changes only what it means to.
    with path.open(encoding="utf-8", errors="surrogateescape", newline="") as fh:
        return fh.read()


def _write(path: Path, text: str) -> None:
    with path.open("w", encoding="utf-8", errors="surrogateescape", newline="") as fh:
        fh.write(text)


def head_field(text: str, key: str) -> str | None:
    """A top-level frontmatter value, unquoted, or None."""
    if not text.startswith("---"):
        return None
    head = text.split("\n---", 1)[0]
    m = re.search(rf"^{re.escape(key)}:[ \t]*(.*?)[ \t]*\r?$", head, re.M)
    return m.group(1).strip("\"'") if m else None


def markdown_files(repo: ContextRepo) -> list[Path]:
    """Every page in the repo, skipping hidden folders (.git, .obsidian, .trash)."""
    return sorted(
        p
        for p in repo.path.rglob("*.md")
        if not any(part.startswith(".") for part in p.relative_to(repo.path).parts)
    )


# --------------------------------------------------------------------- names


def note_refusal(repo: ContextRepo, target: Path, content: str) -> str | None:
    """Why a new note may not be written at `target`, or None if it may.

    Stops one reel's note replacing another's, and two pages sharing a name (links are by name).
    """
    code = head_field(content, "shortcode")
    if code is None:
        return None  # not a reel note: a summary, the index, the log
    stem = target.stem.lower()
    if stem in RESERVED_NAMES or stem == target.parent.name.lower():
        return f"the name {target.stem} is taken; choose a more specific file name for this note"
    for page in markdown_files(repo):
        if page.stem.lower() != stem:
            continue
        if head_field(_read(page), "shortcode") != code:
            rel = page.relative_to(repo.path).as_posix()
            return f"{rel} already has that name; choose a more specific file name for this note"
    return None


# ---------------------------------------------------------------------- tags


def tag_counts(repo: ContextRepo) -> list[tuple[str, int]]:
    """Tags used in the notes, most used first."""
    counts: Counter[str] = Counter()
    for page in markdown_files(repo):
        text = _read(page)
        if head_field(text, "shortcode") is None:
            continue
        try:
            data = yaml.safe_load(text[3:].split("\n---", 1)[0])
        except yaml.YAMLError:
            continue
        tags = data.get("tags") if isinstance(data, dict) else None
        if isinstance(tags, list):
            counts.update({str(t).strip().lower() for t in tags if t})
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:MAX_TAGS]


# ------------------------------------------------------------------- upgrade


def broken_links(repo: ContextRepo) -> set[tuple[str, str]]:
    """(page, target) for every wikilink that leads nowhere."""
    pages = markdown_files(repo)
    names = {p.stem for p in pages} | {
        p.relative_to(repo.path).with_suffix("").as_posix() for p in pages
    }
    return {
        (page.relative_to(repo.path).as_posix(), target)
        for page in pages
        for target in (t.strip().removesuffix(".md") for t in _WIKILINK.findall(_read(page)))
        if target not in names
    }


def _plan_renames(repo: ContextRepo, texts: dict[Path, str]) -> dict[Path, Path]:
    renames: dict[Path, Path] = {}
    for page in texts:
        if page.name == OLD_SUMMARY and page.parent.parent == repo.path:
            target = page.with_name(f"{page.parent.name}.md")
            if not target.exists():
                renames[page] = target

    dated = [p for p, t in texts.items() if _DATED.match(p.stem) and head_field(t, "shortcode")]
    taken = set(RESERVED_NAMES)
    taken |= {p.stem.lower() for p in texts if p not in dated and p not in renames}
    taken |= {p.stem.lower() for p in renames.values()}
    for page in sorted(dated, key=lambda p: (p.name, p.as_posix())):  # the oldest keeps the name
        base = _DATED.sub("", page.stem)
        stem, n = base, 2
        while stem.lower() in taken:
            stem, n = f"{base}-{n}", n + 1
        taken.add(stem.lower())
        renames[page] = page.with_name(f"{stem}.md")
    return renames


def _with_source(text: str) -> str:
    """Add `source` to a note from before there was more than one."""
    if head_field(text, "shortcode") is None or head_field(text, "source") is not None:
        return text
    source = "instagram" if "instagr" in (head_field(text, "url") or "") else "video"
    return re.sub(
        r"^(shortcode:[^\r\n]*)(\r?\n)", rf"\1\2source: {source}\2", text, count=1, flags=re.M
    )


def _relink(text: str, renames: dict[Path, Path]) -> str:
    by_path = {(old.parent.name, old.stem): new.stem for old, new in renames.items()}
    by_stem: dict[str, str] = {}
    for old, new in renames.items():
        by_stem.setdefault(old.stem, new.stem)

    def dated(m: re.Match[str]) -> str:
        folder, stem = m.group("dir"), m.group("stem")
        new = by_path.get((folder, stem)) or by_stem.get(stem)
        if new is None:
            return m.group(0)
        return f"{folder}/{new}" if folder else new

    text = _DATED_REF.sub(dated, text)
    for old in renames:
        if old.name == OLD_SUMMARY:
            category = old.parent.name
            text = re.sub(
                rf"(?<![\w-]){re.escape(category)}/_summary\b", f"{category}/{category}", text
            )
    return text


def _ever_existed(repo: ContextRepo, name: str) -> bool:
    """Whether the file was ever committed: one the user deleted must stay deleted."""
    return bool(repo.git("log", "-1", "--format=%h", "--", name, check=False).strip())


def add_obsidian_files(repo: ContextRepo) -> bool:
    added = False
    for name, content in ((DASHBOARD_NAME, DASHBOARD), (".gitignore", GITIGNORE)):
        if not (repo.path / name).exists() and not _ever_existed(repo, name):
            (repo.path / name).write_text(content, encoding="utf-8", newline="\n")
            added = True
    return added


def upgrade(repo: ContextRepo) -> str | None:
    """Bring the repo to the current layout in one commit. Needs a clean working tree.

    Does nothing when it's already current. If a link would break, everything is put back and
    RepoError is raised.
    """
    from .repo import RepoError

    texts = {p: _read(p) for p in markdown_files(repo)}
    renames = _plan_renames(repo, texts)
    changed = {
        page: new
        for page, old in texts.items()
        if (new := _with_source(_relink(old, renames) if renames else old)) != old
    }
    if not renames and not changed:
        if not add_obsidian_files(repo):
            return None
        return repo.commit("layout: add the Obsidian dashboard and ignore rules")

    before = broken_links(repo)
    try:
        for page, text in changed.items():
            _write(page, text)
        for old, new in renames.items():
            old.rename(new)
        add_obsidian_files(repo)
        moved = {
            old.relative_to(repo.path).as_posix(): new.relative_to(repo.path).as_posix()
            for old, new in renames.items()
        }
        was_broken = {(moved.get(page, page), target) for page, target in before}
        broken = {b for b in broken_links(repo) if b not in was_broken}
        if broken:
            page, target = sorted(broken)[0]
            raise RepoError(f"{len(broken)} link(s) would break, e.g. [[{target}]] in {page}")
    except (OSError, RepoError) as exc:
        repo.git("reset", "-q", "--hard")
        repo.git("clean", "-fdq")
        raise RepoError(f"couldn't update the notes layout: {exc}") from exc
    commit = repo.commit(
        f"layout: rename {len(renames)} file(s), update {len(changed)} page(s) "
        "(no dates in names, summaries named after their category)"
    )
    log.info("notes layout updated: %d renamed, %d pages changed", len(renames), len(changed))
    return commit
