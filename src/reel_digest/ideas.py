"""Project idea pages in the context repo: reading, listing, the index, and the dated log.

Each idea is one page, `ideas/<slug>.md`. The idea agent (idea_agent.py) writes the synthesized
sections. The service, not the agent, owns three things so they stay exact:

- the `## Log` section: every message, word for word and dated, newest first;
- `ideas/_index.md`: one line per idea, regenerated after every change;
- the `status` and `updated` fields when /idea status changes them.

The filing agent may add a reel to an idea's `## Related reels` section and nothing else;
`keep_only_related_reels` undoes any other change it makes under ideas/.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

import yaml

if TYPE_CHECKING:
    from .repo import ContextRepo

log = logging.getLogger(__name__)

IDEAS_DIR = "ideas"
INDEX_NAME = "_index.md"
UNSORTED_NAME = "_unsorted.md"
STATUSES = ("raw", "exploring", "building", "shelved", "done")
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
MAX_SLUG = 50  # keeps Telegram button data under its 64-byte limit
RELATED = "Related reels"

INDEX_HEADER = """# Ideas

One line per project idea: title, status, pitch. Maintained by reel-digest; edit the idea pages,
not this file.

"""

UNSORTED_HEADER = """# Unsorted idea messages

Messages reel-digest couldn't add to an idea page, kept word for word. Send them again with
/idea to file them, then delete them here.

## Log

"""


@dataclass
class Idea:
    slug: str
    title: str
    status: str
    pitch: str
    updated: str
    path: Path


@dataclass
class Part:
    """One message of an idea: typed text, or a transcribed voice note."""

    kind: str  # text | voice
    text: str


def valid_slug(slug: str) -> bool:
    return bool(SLUG_RE.match(slug)) and len(slug) <= MAX_SLUG


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug[:MAX_SLUG].rstrip("-")


def ideas_dir(repo: ContextRepo) -> Path:
    return repo.path / IDEAS_DIR


def idea_pages(repo: ContextRepo) -> list[Path]:
    folder = ideas_dir(repo)
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.glob("*.md") if not p.name.startswith("_"))


# ------------------------------------------------------------------ parsing


def split_frontmatter(text: str) -> tuple[dict, str]:
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end < 0:
        return {}, text
    try:
        data = yaml.safe_load(text[3:end]) or {}
    except yaml.YAMLError:
        data = {}
    body = text[end + 4 :].lstrip("\n")
    return (data if isinstance(data, dict) else {}), body


def section(text: str, heading: str) -> str | None:
    """The body of `## heading`, or None if the page has no such section."""
    m = re.search(rf"^## {re.escape(heading)}[ \t]*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    return m.group(1).strip() if m else None


def _without_section(text: str, heading: str) -> str:
    text = re.sub(rf"^## {re.escape(heading)}[ \t]*\n.*?(?=^## |\Z)", "", text, flags=re.M | re.S)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def tidy_related(text: str) -> str:
    """One bullet per line under Related reels, no gaps, one blank line before the next heading."""
    m = re.search(rf"^## {RELATED}[ \t]*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    if m is None:
        return text
    bullets = [ln for ln in m.group(1).splitlines() if ln.strip()]
    tail = "\n" if m.end() < len(text) else ""
    return text[: m.start(1)] + "\n".join(bullets) + "\n" + tail + text[m.end() :]


def read_idea(path: Path) -> Idea:
    text = path.read_text(encoding="utf-8")
    fm, _ = split_frontmatter(text)
    pitch = section(text, "Pitch") or ""
    return Idea(
        slug=path.stem,
        title=str(fm.get("title") or path.stem),
        status=str(fm.get("status") or "raw"),
        pitch=" ".join(pitch.split()),
        updated=str(fm.get("updated") or ""),
        path=path,
    )


def list_ideas(repo: ContextRepo) -> list[Idea]:
    """Every idea, most recently updated first."""
    out = []
    for page in idea_pages(repo):
        try:
            out.append(read_idea(page))
        except OSError as exc:
            log.warning("can't read %s: %s", page, exc)
    out.sort(key=lambda i: i.slug)
    return sorted(out, key=lambda i: i.updated, reverse=True)  # stable: same day stays a-z


def find_ideas(repo: ContextRepo, name: str) -> list[Idea]:
    """Ideas matching a name the user typed: an exact slug, else slug or title matches."""
    ideas = list_ideas(repo)
    want = slugify(name)
    exact = [i for i in ideas if i.slug == want]
    if exact or not want:
        return exact
    return [i for i in ideas if want in i.slug or want in slugify(i.title)]


def set_field(text: str, key: str, value: str) -> str:
    """Set a top-level frontmatter field, adding it if missing."""
    if not text.startswith("---"):
        return f"---\n{key}: {value}\n---\n\n{text}"
    end = text.find("\n---", 3)
    head, rest = text[:end], text[end:]
    pattern = re.compile(rf"^{re.escape(key)}:.*$", re.M)
    if pattern.search(head):
        head = pattern.sub(f"{key}: {value}", head, count=1)
    else:
        head = f"{head}\n{key}: {value}"
    return head + rest


# ---------------------------------------------------------------------- log


def log_entries(parts: list[Part], when: datetime) -> str:
    stamp = when.strftime("%Y-%m-%d %H:%M")
    out = []
    for part in parts:
        label = f"{stamp} (voice note, transcribed)" if part.kind == "voice" else stamp
        lines = part.text.strip().splitlines() or [""]
        out.append(f"- {label}: {lines[0]}")
        out += [f"  {line}" if line.strip() else "" for line in lines[1:]]
    return "\n".join(out) + "\n"


def append_log(path: Path, parts: list[Part], when: datetime) -> None:
    """Add the messages under `## Log`, newest first, creating the section if needed."""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    entries = log_entries(parts, when)
    m = re.search(r"^## Log[ \t]*\n", text, re.M)
    if m is None:
        text = text.rstrip("\n") + "\n\n## Log\n\n" + entries
    else:
        at = m.end()
        while text[at : at + 1] == "\n":
            at += 1
        text = text[:at].rstrip("\n") + "\n\n" + entries + text[at:]
    path.write_text(text, encoding="utf-8")


def log_lines(text: str, n: int) -> list[str]:
    body = section(text, "Log") or ""
    return [ln[2:] for ln in body.splitlines() if ln.startswith("- ")][:n]


def save_unsorted(repo: ContextRepo, parts: list[Part], when: datetime) -> str:
    """Keep the user's words when no idea page could take them. Returns the repo path."""
    path = ideas_dir(repo) / UNSORTED_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(UNSORTED_HEADER, encoding="utf-8")
    append_log(path, parts, when)
    return f"{IDEAS_DIR}/{UNSORTED_NAME}"


# -------------------------------------------------------------------- index


def write_index(repo: ContextRepo) -> None:
    lines = [
        f"- [{i.title}]({i.slug}.md) | {i.status} | {i.pitch or '(no pitch yet)'}"
        for i in sorted(list_ideas(repo), key=lambda i: i.slug)
    ]
    if not lines:
        return
    path = ideas_dir(repo) / INDEX_NAME
    path.write_text(INDEX_HEADER + "\n".join(lines) + "\n", encoding="utf-8")


def set_status(repo: ContextRepo, slug: str, status: str, today: str) -> str:
    """Change an idea's status and commit. Returns the commit subject."""
    from .repo import RepoError

    if status not in STATUSES:
        raise RepoError(f"Status must be one of: {', '.join(STATUSES)}.")
    repo.prepare()
    path = ideas_dir(repo) / f"{slug}.md"
    if not path.is_file():
        raise RepoError(f"No idea called {slug}.")
    text = path.read_text(encoding="utf-8")
    old = read_idea(path).status
    if old == status:
        raise RepoError(f"{slug} is already {status}.")
    text = set_field(set_field(text, "status", status), "updated", today)
    path.write_text(text, encoding="utf-8")
    write_index(repo)
    subject = f"idea: status {IDEAS_DIR}/{slug}.md {old} -> {status}"
    repo.commit(subject)
    return subject


# ------------------------------------------------- the filing agent's limits


def snapshot(repo: ContextRepo) -> dict[str, str]:
    folder = ideas_dir(repo)
    if not folder.is_dir():
        return {}
    return {p.name: p.read_text(encoding="utf-8") for p in folder.glob("*.md")}


def keep_only_related_reels(
    repo: ContextRepo, before: dict[str, str], refusals: list[str]
) -> set[str]:
    """Undo anything the filing agent changed under ideas/ other than a Related reels section.

    Returns the slugs of the ideas that exist, for checking the agent's reported links.
    """
    folder = ideas_dir(repo)
    after = {p.name: p for p in folder.glob("*.md")} if folder.is_dir() else {}
    for name, path in after.items():
        old = before.get(name)
        new = path.read_text(encoding="utf-8")
        if old is None:
            path.unlink()
            refusals.append(f"ideas/{name}: the filing agent may not create idea pages")
        elif new != old and (
            name.startswith("_") or _without_section(new, RELATED) != _without_section(old, RELATED)
        ):
            path.write_text(old, encoding="utf-8")
            refusals.append(f"ideas/{name}: changed outside '{RELATED}'; restored")
        elif new != old:
            path.write_text(tidy_related(new), encoding="utf-8")
    for name, old in before.items():
        if name not in after:
            (folder / name).write_text(old, encoding="utf-8")
    for line in refusals:
        if line.startswith("ideas/"):
            log.warning("filing agent: %s", line)
    return {p.stem for p in idea_pages(repo)}


# ------------------------------------------------------------------- views


def describe(idea: Idea, n_log: int = 3) -> str:
    """A phone-sized view of one idea for /ideas <name>."""
    text = idea.path.read_text(encoding="utf-8")
    lines = [f"{idea.title} ({idea.slug}) - {idea.status}"]
    if idea.pitch:
        lines.append(idea.pitch)
    questions = [
        ln for ln in (section(text, "Open questions") or "").splitlines() if ln.startswith("- ")
    ]
    if questions:
        lines += ["", "Open questions:", *questions[:5]]
    related = [ln for ln in (section(text, RELATED) or "").splitlines() if ln.startswith("- ")]
    if related:
        lines += ["", f"Related reels ({len(related)}):", *related[:5]]
    recent = log_lines(text, n_log)
    if recent:
        lines += ["", "Latest:", *(f"- {r}" for r in recent)]
    lines += ["", f"{IDEAS_DIR}/{idea.slug}.md"]
    return "\n".join(lines)


def related_count(path: Path) -> int:
    text = path.read_text(encoding="utf-8")
    return sum(1 for ln in (section(text, RELATED) or "").splitlines() if ln.startswith("- "))
