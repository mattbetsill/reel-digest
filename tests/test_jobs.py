from __future__ import annotations

import threading
import time
from pathlib import Path

from reel_digest.jobs import DONE, FAILED, QUEUED, RUNNING, JobStore, Op, Paused, Worker


class Clock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def test_store_lifecycle(tmp_path: Path):
    clock = Clock()
    store = JobStore(tmp_path / "s.db", clock=clock)
    a = store.add("link", 1, "https://x/reel/A/", "A", "")
    b = store.add("link", 1, "https://x/reel/B/", "B", "hint")
    assert store.next_ready().id == a
    assert store.find_active("B").hint == "hint"
    store.set_hint(b, "hint\nmore")
    assert store.get(b).hint == "hint\nmore"

    store.mark(a, RUNNING)
    assert store.requeue_interrupted() == 1 and store.get(a).status == QUEUED
    store.mark(a, DONE, note_path="x/a.md")
    assert store.filed_today() == 1 and store.queued_count() == 1
    assert store.find_active("A") is None

    store.mark(b, QUEUED, not_before=clock.t + 100)
    assert store.next_ready() is None and store.earliest_deferred() == clock.t + 100
    clock.t += 101
    assert store.next_ready().id == b


def run_until(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met")


def make_worker(tmp_path, process, cap=40, clock=None):
    store = JobStore(tmp_path / "s.db", clock=clock or time.time)
    sent: list[tuple[int, str]] = []
    worker = Worker(store, process, lambda c, t: sent.append((c, t)), cap, clock=clock or time.time)
    return store, worker, sent


def test_worker_runs_ops_before_reels_one_at_a_time(tmp_path):
    order: list[str] = []
    running = threading.Lock()

    def process(job):
        assert running.acquire(blocking=False), "two tasks at once"
        order.append(f"reel {job.shortcode}")
        running.release()
        return f"filed {job.shortcode}", f"x/{job.shortcode}.md"

    store, worker, sent = make_worker(tmp_path, process)
    store.add("link", 7, "u1", "R1", "")
    store.add("link", 7, "u2", "R2", "")
    worker.submit(Op(7, "q", lambda: order.append("question") or "answer"))
    worker.start()
    try:
        run_until(lambda: len(sent) == 3)
    finally:
        worker.stop()
    assert order == ["question", "reel R1", "reel R2"]
    assert sent == [(7, "answer"), (7, "filed R1"), (7, "filed R2")]
    assert store.filed_today() == 2


def test_failure_is_reported_and_worker_survives(tmp_path):
    def process(job):
        if job.shortcode == "BAD":
            raise RuntimeError("boom")
        return "ok", "x.md"

    store, worker, sent = make_worker(tmp_path, process)
    bad = store.add("link", 1, "u", "BAD", "")
    store.add("link", 1, "u", "GOOD", "")
    worker.start()
    try:
        run_until(lambda: len(sent) == 2)
    finally:
        worker.stop()
    assert "boom" in sent[0][1] and sent[1] == (1, "ok")
    assert store.get(bad).status == FAILED and "boom" in worker.last_error


def test_usage_limit_pauses_queue_and_requeues(tmp_path):
    clock = Clock()
    calls = []

    def process(job):
        calls.append(job.id)
        if len(calls) == 1:
            raise Paused(clock.t + 600, "Claude usage limit reached.")
        return "ok", "x.md"

    store, worker, sent = make_worker(tmp_path, process, clock=clock)
    job = store.add("link", 3, "u", "A", "")
    worker._run_reel(store.next_ready())
    assert store.get(job).status == QUEUED
    assert "Pausing the queue" in sent[0][1]
    assert worker._next() is None, "paused: no reels picked"
    clock.t += 601
    worker._run_reel(worker._next())
    assert store.get(job).status == DONE and len(sent) == 2


def test_daily_cap_defers_until_midnight_and_notifies_once(tmp_path):
    clock = Clock()
    store, worker, sent = make_worker(tmp_path, lambda j: ("ok", "x.md"), cap=1, clock=clock)
    done = store.add("link", 1, "u", "A", "")
    store.mark(done, DONE, note_path="a.md")
    b = store.add("link", 1, "u", "B", "")
    c = store.add("link", 1, "u", "C", "")
    worker._run_reel(store.get(b))
    worker._run_reel(store.get(c))
    assert store.get(b).not_before == store.next_midnight()
    assert len(sent) == 1 and "Daily limit of 1" in sent[0][1]
