from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from reel_digest.config import Config

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def config(tmp_path: Path) -> Config:
    cfg = Config.from_env(
        {
            "TRANSCRIBE_API_KEY": "test-transcribe-key",
            "CONTEXT_DIR": str(tmp_path / "context"),
            "JOBS_DIR": str(tmp_path / "jobs"),
            "STATE_DIR": str(tmp_path / "state"),
        }
    )
    cfg.validate("ingest")
    return cfg


@pytest.fixture
def fake_job(tmp_path: Path) -> Path:
    """A copy of the recorded job folder, safe to modify."""
    dest = tmp_path / "jobs" / "FAKE123abc"
    shutil.copytree(FIXTURES / "job_speech", dest)
    return dest


def have_ffmpeg() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


needs_ffmpeg = pytest.mark.skipif(not have_ffmpeg(), reason="ffmpeg/ffprobe not on PATH")
