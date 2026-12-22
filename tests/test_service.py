from __future__ import annotations

import asyncio
import shutil

import pytest

from reel_digest.ask import Asker, ask_refusal, question_message
from reel_digest.config import Config
from reel_digest.file import FilingResult, UsageLimited
from reel_digest.ingest import DownloadFailed, load_job
from reel_digest.jobs import Paused
from reel_digest.links import ReelLink
from reel_digest.repo import ContextRepo
from reel_digest.service import Service, format_reply

from .conftest import FIXTURES

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not on PATH")


@pytest.fixture
def cfg(config: Config) -> Config:
    config.claude_oauth_token = "t"
    config.hint_window_s = 60
    return config


class FakeAsker:
    def __init__(self):
        self.questions = []

    def answer(self, chat_id, question):
        self.questions.append((chat_id, question))
        return "an answer"


def make_service(cfg, tmp_path, **kw):
    sent: list[tuple[int, str]] = []
    svc = Service(cfg, lambda c, t: sent.append((c, t)), asker=kw.pop("asker", FakeAsker()), **kw)
    svc.repo.bootstrap()
    return svc, sent


def queued(svc):
    rows = []
    while (job := svc.store.next_ready()) is not None:
        rows.append(job)
        svc.store.mark(job.id, "done")
    return rows


def test_hints_go_to_the_most_recent_reel(cfg, tmp_path):
    async def scenario():
        svc, sent = make_service(cfg, tmp_path)
        svc.on_text(1, "https://www.instagram.com/reel/AAAAA1/?igsh=x")
        svc.on_text(1, "book rec")
        assert queued(svc) == [], "A waits while its window is open"
        svc.on_text(1, "https://www.instagram.com/reel/BBBBB2/")
        [a] = queued(svc)
        assert (a.shortcode, a.hint) == ("AAAAA1", "book rec"), "a new reel closes A's window"
        assert a.source == "https://www.instagram.com/reel/AAAAA1/"
        svc.on_text(1, "for the homelab")
        svc.close_window(1)
        [b] = queued(svc)
        assert (b.shortcode, b.hint) == ("BBBBB2", "for the homelab")
        assert [t for _, t in sent if t.startswith("Got it")] and len(sent) == 2

    asyncio.run(scenario())


def test_several_links_in_one_message(cfg, tmp_path):
    async def scenario():
        svc, _ = make_service(cfg, tmp_path)
        svc.on_text(
            1,
            "https://www.instagram.com/reel/AAAAA1/ "
            "https://www.instagram.com/reel/BBBBB2/ book rec",
        )
        svc.close_window(1)
        jobs = queued(svc)
        assert [(j.shortcode, j.hint) for j in jobs] == [("AAAAA1", ""), ("BBBBB2", "book rec")]

    asyncio.run(scenario())


def test_same_reel_again_keeps_its_window(cfg, tmp_path):
    async def scenario():
        svc, sent = make_service(cfg, tmp_path)
        svc.on_text(1, "https://www.instagram.com/reel/AAAAA1/")
        svc.on_text(1, "https://www.instagram.com/reel/AAAAA1/?igsh=y book rec")
        svc.close_window(1)
        assert [(j.shortcode, j.hint) for j in queued(svc)] == [("AAAAA1", "book rec")]
        assert len(sent) == 1

    asyncio.run(scenario())


def test_window_closes_by_timer(cfg, tmp_path):
    cfg.hint_window_s = 1

    async def scenario():
        svc, _sent = make_service(cfg, tmp_path)
        svc.on_text(1, "https://www.instagram.com/reel/AAAAA1/")
        await asyncio.sleep(1.3)
        assert 1 not in svc.windows
        assert [j.shortcode for j in queued(svc)] == ["AAAAA1"]

    asyncio.run(scenario())


def test_text_outside_window_is_a_question(cfg, tmp_path):
    async def scenario():
        asker = FakeAsker()
        svc, _sent = make_service(cfg, tmp_path, asker=asker)
        svc.on_text(5, "what have I saved on security?")
        op = svc.worker.ops.popleft()
        assert op.run() == "an answer"
        assert asker.questions == [(5, "what have I saved on security?")]

    asyncio.run(scenario())


def test_known_reel_without_hint_replies_with_path(cfg, tmp_path):
    async def scenario():
        svc, sent = make_service(cfg, tmp_path)
        note = svc.repo.path / "books" / "x.md"
        note.parent.mkdir()
        note.write_text("---\ntitle: X\nshortcode: AAAAA1\n---\n")
        svc.on_text(1, "https://www.instagram.com/reel/AAAAA1/")
        svc.close_window(1)
        assert sent[-1] == (1, "Already filed: books/x.md")
        assert queued(svc) == []
        # With a hint it is queued, to update the note.
        svc.on_text(1, "https://www.instagram.com/reel/AAAAA1/ actually for the homelab")
        svc.close_window(1)
        assert [j.hint for j in queued(svc)] == ["actually for the homelab"]

    asyncio.run(scenario())


def test_same_reel_twice_in_queue_merges_hint(cfg, tmp_path):
    async def scenario():
        svc, sent = make_service(cfg, tmp_path)
        svc.on_text(1, "https://www.instagram.com/reel/AAAAA1/")
        svc.close_window(1)
        svc.on_text(1, "https://www.instagram.com/reel/AAAAA1/ book rec")
        svc.close_window(1)
        assert "added your hint" in sent[-1][1]
        jobs = queued(svc)
        assert len(jobs) == 1 and jobs[0].hint == "book rec"

    asyncio.run(scenario())


def test_video_uses_caption_as_hint(cfg, tmp_path):
    async def scenario():
        svc, _sent = make_service(cfg, tmp_path)
        video = tmp_path / "v.mp4"
        video.write_bytes(b"x")
        svc.on_video(1, video, "screen recording of a cli tool")
        svc.close_window(1)
        [job] = queued(svc)
        assert job.kind == "video" and job.source == str(video)
        assert job.hint == "screen recording of a cli tool"

    asyncio.run(scenario())


def test_process_reel_formats_reply_and_cleans_up(cfg, tmp_path):
    job_dir = tmp_path / "jobs" / "FAKE123abc"
    shutil.copytree(FIXTURES / "job_speech", job_dir)

    def fake_ingest(source, config, hint=""):
        return load_job(job_dir)

    def fake_file(job, config):
        return FilingResult(
            "FAKE123abc",
            "web-app-security",
            "web-app-security/x.md",
            "T",
            summary="Three headers.",
            actions=["a", "b", "c", "d"],
            new_category=True,
        )

    cfg.reply_max_actions = 2
    svc, _ = make_service(cfg, tmp_path, ingest_fn=fake_ingest, file_fn=fake_file)
    job_id = svc.store.add(
        "link", 1, "https://www.instagram.com/reel/FAKE123abc/", "FAKE123abc", ""
    )
    reply, path = svc.process_reel(svc.store.get(job_id))
    assert (
        reply
        == "Three headers.\nweb-app-security -> web-app-security/x.md (new category)\n- a\n- b"
    )
    assert path == "web-app-security/x.md"
    assert not job_dir.exists(), "job folder removed after filing"


def test_download_failure_suggests_video(cfg, tmp_path):
    def failing_ingest(source, config, hint=""):
        raise DownloadFailed(
            "Couldn't download that reel (login required). Try sending the video file instead."
        )

    svc, _ = make_service(cfg, tmp_path, ingest_fn=failing_ingest)
    job_id = svc.store.add("link", 1, "u", "X", "")
    reply, path = svc.process_reel(svc.store.get(job_id))
    assert "sending the video" in reply and path is None


def test_usage_limit_keeps_sent_video_for_retry(cfg, tmp_path):
    incoming = cfg.jobs_dir / "incoming"
    incoming.mkdir(parents=True)
    video = incoming / "abc.mp4"
    video.write_bytes(b"x")
    job_dir = tmp_path / "jobs" / "vid-1"
    shutil.copytree(FIXTURES / "job_speech", job_dir)

    def limited(job, config):
        raise UsageLimited("limit", resets_at=1_900_000_000)

    svc, _ = make_service(
        cfg, tmp_path, ingest_fn=lambda s, c, hint="": load_job(job_dir), file_fn=limited
    )
    job_id = svc.store.add("video", 1, str(video), None, "")
    with pytest.raises(Paused) as err:
        svc.process_reel(svc.store.get(job_id))
    assert err.value.until == 1_900_000_000
    assert video.exists()


def test_commands(cfg, tmp_path):
    svc, _ = make_service(cfg, tmp_path)
    repo = svc.repo
    (repo.path / "log.md").write_text(
        "# Log\n\nheader\n\n- 2026-12-08 | books | Dune | @a | books/dune.md\n"
        "- 2026-12-07 | homelab | Backups | @b | homelab/backups.md\n"
    )
    (repo.path / "index.md").write_text(
        "# Index\n\n- [books](books/books.md): Book recs (1 notes)\n"
    )
    (repo.path / "books").mkdir()
    (repo.path / "books" / "books.md").write_text(
        "# Books\n\n## What I've collected\nx\n\n## Action list\n- [ ] Read Dune\n\n## Notes\n- y\n"
    )
    assert svc.cmd_recent(["1"]) == "1. 2026-12-08 Dune\n   books/dune.md"
    assert svc.cmd_categories() == "- books: Book recs (1 notes)"
    assert svc.cmd_summary(["books"]) == "books action list:\n- [ ] Read Dune"
    assert "No category 'nope'" in svc.cmd_summary(["nope"])
    assert "No category" in svc.cmd_summary(["../etc"])
    assert svc.cmd_move(1, ["onlyone"]).startswith("Usage")
    status = svc.cmd_status()
    assert (
        "Queue: 0" in status and "Filed today: 0 of 40" in status and "Last error: none" in status
    )


def test_format_reply_variants(cfg):
    dup = FilingResult("A", "books", "books/x.md", "X", duplicate=True)
    assert format_reply(dup, cfg) == "Already filed: books/x.md"
    inbox = FilingResult("A", "inbox", "inbox/x.md", "X", inbox_reason="timed out")
    assert "timed out" in format_reply(inbox, cfg) and "inbox/x.md" in format_reply(inbox, cfg)
    cfg.reply_max_actions = 0
    full = FilingResult("A", "books", "books/x.md", "X", summary="S.", actions=["a"])
    assert format_reply(full, cfg) == "S.\nbooks -> books/x.md"


# ------------------------------------------------------------------- asking


def test_ask_guard_is_read_only(tmp_path):
    repo = ContextRepo(tmp_path / "c", "n", "e@x")
    repo.path.mkdir()
    assert ask_refusal("Read", {"file_path": "log.md"}, repo) is None
    assert ask_refusal("Grep", {"pattern": "csp"}, repo) is None
    assert ask_refusal("Glob", {"pattern": "**/*.md"}, repo) is None
    for name, args in [
        ("Write", {"file_path": "x.md"}),
        ("Edit", {"file_path": "log.md"}),
        ("Read", {"file_path": "~/.ssh/id_rsa"}),
        ("Glob", {"pattern": "/home/**"}),
        ("Glob", {"pattern": "../**"}),
        ("WebSearch", {"query": "x"}),
        ("Bash", {"command": "ls"}),
    ]:
        assert ask_refusal(name, args, repo) is not None, name


def test_asker_keeps_session_for_30_minutes(cfg):
    calls = []
    now = [0.0]

    async def fake_run(message, config, repo, resume):
        calls.append(resume)
        return f"answer {len(calls)}", f"session-{len(calls)}"

    asker = Asker(cfg, run=fake_run, clock=lambda: now[0])
    asker.answer(1, "first")
    now[0] += 60
    asker.answer(1, "follow-up")
    asker.answer(2, "other chat")
    now[0] += 31 * 60
    asker.answer(1, "much later")
    assert calls == [None, "session-1", None, None]


def test_question_message_has_date_and_tz(cfg):
    cfg.tz = "America/New_York"
    msg = question_message("what did I save last week?", cfg)
    assert "timezone America/New_York" in msg and "what did I save last week?" in msg


def test_tiktok_share_link_already_filed_is_not_downloaded_again(cfg, tmp_path):
    real = ReelLink("tt-7123", "https://www.tiktok.com/@a/video/7123", "tiktok")
    seen = []

    def ingest_fn(source, config, hint=""):
        seen.append(source)
        raise DownloadFailed("stop here")

    async def scenario():
        svc, _ = make_service(cfg, tmp_path, resolve_fn=lambda link: real, ingest_fn=ingest_fn)
        note = svc.repo.path / "books" / "x.md"
        note.parent.mkdir()
        note.write_text("---\ntitle: X\nshortcode: tt-7123\n---\n")
        svc.on_text(1, "https://vm.tiktok.com/ZMnew1/")
        svc.close_window(1)
        [job] = queued(svc)
        assert svc.process_reel(job) == ("Already filed: books/x.md", "books/x.md")
        assert seen == []
        job.hint = "for the homelab"
        assert svc.process_reel(job)[0] == "stop here"
        assert seen == [real.url]

    asyncio.run(scenario())
