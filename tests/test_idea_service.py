"""The chat side of ideas: /idea, idea mode, voice notes, buttons, /ideas and /help."""

from __future__ import annotations

import asyncio
import json
import shutil
import threading
import time

import pytest

from reel_digest import ideas
from reel_digest.config import Config
from reel_digest.idea_agent import NEW, IdeaQuestion, IdeaResult
from reel_digest.jobs import DONE, QUEUED, WAITING, AwaitingChoice, JobStore, Worker
from reel_digest.service import COMMANDS, HELP, HELP_TOPICS, Service
from reel_digest.transcribe import TranscriptionError

from .test_ideas import add_idea

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not on PATH")


@pytest.fixture
def cfg(config: Config) -> Config:
    config.claude_oauth_token = "test-oauth-token"
    config.hint_window_s = 60
    config.idea_window_s = 120
    return config


class FakeAsker:
    def __init__(self):
        self.questions = []

    def answer(self, chat_id, question):
        self.questions.append(question)
        return "an answer"


def make_service(cfg, **kw):
    sent: list[tuple[int, str]] = []
    asked: list[tuple[int, str, list]] = []
    svc = Service(
        cfg,
        lambda c, t: sent.append((c, t)),
        send_buttons=lambda c, t, b: asked.append((c, t, b)),
        asker=kw.pop("asker", FakeAsker()),
        transcribe_fn=kw.pop("transcribe_fn", lambda path, config: f"spoken {path.stem}"),
        **kw,
    )
    svc.repo.bootstrap()
    return svc, sent, asked


def jobs(svc, kind=None):
    rows = []
    while (job := svc.store.next_ready()) is not None:
        rows.append(job)
        svc.store.mark(job.id, DONE)
    return [j for j in rows if kind is None or j.kind == kind]


def voice_file(cfg, name="v1"):
    path = cfg.jobs_dir / "incoming" / f"{name}.ogg"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"ogg")
    return path


def test_idea_with_text_is_queued_with_newlines(cfg):
    svc, _, _ = make_service(cfg)
    assert svc.cmd_idea(1, "a recipe app\nthat builds lists") == "Saving your idea."
    [job] = jobs(svc, "idea")
    assert json.loads(job.source) == {
        "parts": [{"text": "a recipe app\nthat builds lists"}],
        "target": None,
    }


def test_name_before_colon_targets_an_existing_idea_only(cfg):
    svc, _, _ = make_service(cfg)
    add_idea(svc.repo, "recipe-app", "Recipe app", "Lists.")
    svc.cmd_idea(1, "Recipe App: add pantry tracking")
    svc.cmd_idea(1, "note: this one is new")
    a, b = (json.loads(j.source) for j in jobs(svc, "idea"))
    assert a == {"parts": [{"text": "add pantry tracking"}], "target": "recipe-app"}
    assert b == {"parts": [{"text": "note: this one is new"}], "target": None}


def test_idea_mode_collects_text_and_voice_then_saves_once(cfg):
    async def scenario():
        svc, sent, asked = make_service(cfg)
        add_idea(svc.repo, "recipe-app", "Recipe app", "Lists.")
        assert svc.cmd_idea(1, "recipe-app:").startswith("Idea mode for recipe-app")
        svc.on_text(1, "pantry tracking")
        voice = voice_file(cfg)
        svc.on_voice(1, voice)
        assert svc.cmd_idea(1, "and barcode scanning") == "Added."
        assert jobs(svc) == [] and asked == [], "nothing saved or asked while listening"
        svc.close_idea_window(1)  # what the timer does
        [job] = jobs(svc, "idea")
        assert json.loads(job.source) == {
            "parts": [
                {"text": "pantry tracking"},
                {"voice": str(voice)},
                {"text": "and barcode scanning"},
            ],
            "target": "recipe-app",
        }
        assert sent[-1] == (1, "Saving your idea (3 messages).")

    asyncio.run(scenario())


def test_idea_mode_timer_resets_on_each_message(cfg):
    async def scenario():
        cfg.idea_window_s = 10
        svc, _, _ = make_service(cfg)
        svc.cmd_idea(1, "")
        first = svc.idea_windows[1].handle.when()
        await asyncio.sleep(0.05)
        svc.on_text(1, "more")
        assert svc.idea_windows[1].handle.when() > first

    asyncio.run(scenario())


def test_reels_and_idea_mode_end_each_other(cfg):
    async def scenario():
        svc, _, _ = make_service(cfg)
        svc.on_text(1, "https://www.instagram.com/reel/AAAAA1/")
        svc.cmd_idea(1, "")  # idea mode: the reel's hint window closes, the reel is queued
        assert [j.shortcode for j in jobs(svc, "link")] == ["AAAAA1"]
        svc.on_text(1, "a thought")
        svc.on_text(1, "https://www.instagram.com/reel/BBBBB2/")  # ends idea mode
        assert 1 not in svc.idea_windows
        [idea] = jobs(svc, "idea")
        assert json.loads(idea.source)["parts"] == [{"text": "a thought"}]

    asyncio.run(scenario())


def test_empty_idea_mode_saves_nothing(cfg):
    async def scenario():
        svc, sent, _ = make_service(cfg)
        svc.cmd_idea(1, "")
        svc.close_idea_window(1)
        assert jobs(svc) == [] and sent[-1][1] == "Idea mode ended; nothing to save."

    asyncio.run(scenario())


def test_voice_outside_idea_mode_asks_with_buttons(cfg):
    svc, _, asked = make_service(cfg)
    voice = voice_file(cfg)
    svc.on_voice(1, voice)
    [(chat, text, buttons)] = asked
    assert (chat, text) == (1, "Voice note: save it as an idea, or is it a question?")
    job_id = int(buttons[0][1].split(":")[1])
    assert svc.store.get(job_id).status == WAITING
    assert [b[0] for b in buttons] == ["Save as idea", "Ask"]
    assert svc.on_choice(2, buttons[0][1]).startswith("That choice"), "other chats can't answer"
    assert svc.on_choice(1, buttons[0][1]) == "Voice note: saving it as an idea."
    [job] = jobs(svc, "idea")
    assert json.loads(job.source)["parts"] == [{"voice": str(voice)}]
    assert svc.on_choice(1, buttons[1][1]).startswith("That choice"), "only once"


def test_voice_question_is_transcribed_and_asked(cfg):
    asker = FakeAsker()
    svc, _, asked = make_service(cfg, asker=asker)
    voice = voice_file(cfg)
    svc.on_voice(1, voice)
    svc.on_choice(1, asked[0][2][1][1])
    op = svc.worker.ops.popleft()
    assert op.run() == 'Heard: "spoken v1"\n\nan answer'
    assert asker.questions == ["spoken v1"] and not voice.exists()


def test_process_idea_transcribes_once_and_replies(cfg):
    calls = []

    def idea_fn(parts, target, config):
        calls.append((parts, target))
        return IdeaResult("recipe-app", "ideas/recipe-app.md", True, "a recipe app", related=2)

    svc, _, _ = make_service(cfg, idea_fn=idea_fn)
    voice = voice_file(cfg)
    svc._enqueue_idea(1, [{"text": "typed"}, {"voice": str(voice)}], None)
    job = svc.store.next_ready()
    reply, path = svc.process_reel(job)
    assert path == "ideas/recipe-app.md"
    assert reply == ("New idea: recipe-app: a recipe app\nRelated reels: 2 (/ideas recipe-app)")
    [(parts, target)] = calls
    assert target is None
    assert [(p.kind, p.text) for p in parts] == [("text", "typed"), ("voice", "spoken v1")]
    assert not voice.exists()
    assert json.loads(svc.store.get(job.id).source)["parts"][1] == {"voice_text": "spoken v1"}


def test_process_idea_reports_untranscribable_voice(cfg):
    def deaf(path, config):
        raise TranscriptionError("no speech detected")

    svc, _, _ = make_service(cfg, transcribe_fn=deaf, idea_fn=lambda *a: pytest.fail("ran"))
    svc._enqueue_idea(1, [{"voice": str(voice_file(cfg))}], None)
    reply, path = svc.process_reel(svc.store.next_ready())
    assert (reply, path) == ("Couldn't save that idea: no speech detected.", None)


def test_ambiguous_idea_waits_for_a_button(cfg):
    targets = []

    def idea_fn(parts, target, config):
        targets.append(target)
        if target is None:
            raise IdeaQuestion("Recipe app or meal planner?", ["recipe-app", "meal-planner"])
        return IdeaResult(target, f"ideas/{target}.md", False, "added")

    svc, _, asked = make_service(cfg, idea_fn=idea_fn)
    svc._enqueue_idea(1, [{"text": "shopping list"}], None)
    job = svc.store.next_ready()
    with pytest.raises(AwaitingChoice):
        svc.process_reel(job)
    [(_, question, buttons)] = asked
    assert question == "Recipe app or meal planner?"
    assert [b[0] for b in buttons] == ["recipe-app", "meal-planner", "New idea"]
    assert buttons[2][1] == f"i:{job.id}:{NEW}"

    svc.store.mark(job.id, WAITING)  # what the worker does on AwaitingChoice
    assert svc.on_choice(1, buttons[1][1]) == "Adding it to meal-planner."
    again = svc.store.next_ready()
    assert again.id == job.id and again.status == QUEUED
    assert svc.process_reel(again)[0] == "Added to meal-planner: added"
    assert targets == [None, "meal-planner"]


def test_worker_parks_waiting_jobs_and_ideas_skip_the_daily_cap(tmp_path):
    store = JobStore(tmp_path / "s.db")
    sent = []

    def process(job):
        if job.source == "ask":
            raise AwaitingChoice()
        return "saved", "ideas/x.md"

    worker = Worker(store, process, lambda c, t: sent.append(t), daily_cap=1)
    store.mark(store.add("link", 1, "u", "R1", ""), DONE)  # cap already used up today
    asking = store.add("idea", 1, "ask", None, "")
    saving = store.add("idea", 1, "save", None, "")
    worker.start()
    try:
        end = time.monotonic() + 5
        while store.get(saving).status != DONE and time.monotonic() < end:
            time.sleep(0.01)
    finally:
        worker.stop()
    assert store.get(asking).status == WAITING
    assert store.get(saving).status == DONE and sent == ["saved"]
    assert store.filed_today() == 1, "ideas don't count as filed reels"
    assert store.queued_count() == 0


def test_ideas_listing_and_detail(cfg):
    svc, _, _ = make_service(cfg)
    assert svc.cmd_ideas([]).startswith("No ideas yet")
    add_idea(svc.repo, "recipe-app", "Recipe app", "Shopping lists from reels.")
    add_idea(svc.repo, "recipe-scaler", "Recipe scaler", "Scales recipes.")
    assert "- recipe-app [raw] Shopping lists from reels." in svc.cmd_ideas([])
    assert svc.cmd_ideas(["recipe"]) == "Which one? recipe-app, recipe-scaler"
    assert svc.cmd_ideas(["recipe-app"]).startswith("Recipe app (recipe-app) - raw")
    assert "No idea matches" in svc.cmd_ideas(["zzz"])


def test_idea_status_runs_on_the_worker(cfg):
    svc, _, _ = make_service(cfg)
    add_idea(svc.repo, "recipe-app", "Recipe app", "Lists.")
    assert svc.cmd_idea(1, "status recipe-app nonsense").startswith("Usage: /idea status")
    assert svc.cmd_idea(1, "status recipe app building").startswith("Usage"), "one word names"
    assert svc.cmd_idea(1, "status recipe-app building") == "Setting recipe-app to building."
    assert svc.worker.ops.popleft().run() == "recipe-app is now building."
    page = svc.repo.path / "ideas" / "recipe-app.md"
    assert ideas.read_idea(page).status == "building"


def test_help_topics_and_command_menu(cfg):
    svc, _, _ = make_service(cfg)
    assert svc.cmd_help([]) == HELP
    assert "/idea" in HELP and "/help ideas" in HELP
    ideas_help = svc.cmd_help(["ideas"])
    assert "2 minutes" in ideas_help and "{" not in ideas_help
    assert svc.cmd_help(["idea"]) == ideas_help
    assert svc.cmd_help(["reels"]) == HELP_TOPICS["reels"]
    assert svc.cmd_help(["nonsense"]) == HELP
    names = [c for c, _ in COMMANDS]
    assert {"idea", "ideas", "help", "status"} <= set(names)
    assert all(len(d) <= 256 and c.islower() for c, d in COMMANDS)


def test_send_buttons_defaults_to_plain_text(cfg):
    sent = []
    svc = Service(cfg, lambda c, t: sent.append(t), asker=FakeAsker())
    svc.repo.bootstrap()
    svc.on_voice(1, voice_file(cfg))
    assert sent == ["Voice note: save it as an idea, or is it a question?"]


def test_close_idea_window_is_safe_from_a_timer_thread(cfg):
    # The timer calls close_idea_window on the event loop; a missing window is a no-op.
    svc, _, _ = make_service(cfg)
    t = threading.Thread(target=svc.close_idea_window, args=(1,))
    t.start()
    t.join()
