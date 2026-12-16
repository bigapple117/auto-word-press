import os
import signal
import subprocess
from unittest.mock import patch
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import audio_check, db
from src.config import load_settings
from tests.test_orchestrator import env  # noqa: F401


@pytest.mark.parametrize("script, heard, diffs", [
    ("안녕하세요. 반갑습니다!", "안녕하세요 반갑습니다", []),
    ("2.10과 3.3%", "이 점 일영과 삼 점 삼 퍼센트", []),
    ("이 점 일영과 삼 점 삼 퍼센트", "2.10과 3.3%", []),
    ("3.3%입니다", "3.3입니다", [["퍼센트", ""]]),
    ("2.10", "2.11", [["영", "일"]]),
    ("지금 Codex 사용", "지금 코덱스 사용", []),
    ("가나다라마바사", "카나타라파바하", [["가", "카"], ["다", "타"], ["마", "파"]]),
])
def test_check(tmp_path, script, heard, diffs):
    audio = tmp_path / "original.wav"
    audio.write_bytes(b"sound")
    (tmp_path / "script.txt").write_text(script)
    folders = []

    def run(cmd, **kwargs):
        folder = Path(kwargs["cwd"])
        folders.append(folder)
        assert list(folder.iterdir()) == [folder / "a.wav"]
        assert (folder / "a.wav").read_bytes() == b"sound"
        assert script not in cmd[5] and str(tmp_path) not in cmd[5]
        assert cmd[:5] == ["nice", "-n", "15", str(audio_check.BIN / "agy"), "-p"]
        assert cmd[-4:] == ["--mode", "plan", "--print-timeout", "100s"]
        assert kwargs["timeout"] == 120
        return SimpleNamespace(returncode=0, stdout=heard)

    result = audio_check.check(audio, script, run)
    assert [d[:2] for d in result["diffs"]] == diffs
    assert {k: v for k, v in result.items() if k != "diffs"} == {"ok": not diffs, "transcript": heard, "error": ""}
    assert len(folders) == 1 and not folders[0].exists()


def test_timeout_kills_group(tmp_path):
    with patch.object(os, "killpg", wraps=os.killpg) as killpg:
        with pytest.raises(subprocess.TimeoutExpired):
            audio_check._run_agy(["sh", "-c", "echo $$ > pid; sleep 5 & wait"],
                                 cwd=str(tmp_path), timeout=0.5)
        killpg.assert_called_once_with(int((tmp_path / "pid").read_text()), signal.SIGKILL)


def test_context_limits_only_displayed_fragments(tmp_path):
    audio = tmp_path / "a.wav"
    audio.touch()
    original, heard = "가" * 30, "나" * 31
    result = audio_check.check(audio, original, lambda *a, **kw: SimpleNamespace(returncode=0, stdout=heard))
    assert result["diffs"] == [[original, heard, f"…[{original[:20]}→{heard[:20]}]…"]]


def test_warning_shows_context():
    warning = audio_check.approval_warning({"error": "", "diffs": [["육", "오", "…매월최대[육→오]십오만원을줍…"]]})
    assert warning == "쇼츠 음성이 대본과 다르게 들림(영상 확인): …매월최대[육→오]십오만원을줍…"


@pytest.mark.parametrize("reason", ["agy 시간 초과", "agy 종료 코드 1", "들을 수 없음", "받아쓰기 결과 없음"])
def test_failure_warns_and_retries(env, monkeypatch, reason):
    orch, svc, conn, calls = env
    attempts = []

    def fake(audio, run):
        attempts.append(audio)
        if reason == "agy 시간 초과":
            raise subprocess.TimeoutExpired("agy", 120)
        if reason == "agy 종료 코드 1":
            raise RuntimeError(reason)
        return "음성을 들 을\n수 없었습니다." if reason == "들을 수 없음" else ""

    monkeypatch.setattr(audio_check, "transcribe", fake)
    job_id = db.create_job(conn, "주제")
    svc.telegram.fail_request = 1
    orch.run_once()
    assert "audio_check" not in db.get_job(conn, job_id)["checkpoint"]
    db.set_status(conn, job_id, "queued")
    orch.run_once()
    assert db.get_job(conn, job_id)["status"] == "awaiting_approval"
    assert f"쇼츠 음성 받아쓰기 확인 못 함: {reason}" in svc.telegram.requests[-1][2]
    assert "audio_check" not in db.get_job(conn, job_id)["checkpoint"]
    assert len(attempts) == 2 and calls["render"] == 1


@pytest.mark.parametrize("missing", [("video",), ("tts", "video"), ("tts",), ("content",), ()])
def test_regeneration_invalidates_check(env, monkeypatch, missing):
    orch, svc, conn, calls = env
    job_id = db.create_job(conn, "주제")
    svc.telegram.fail_request = 1
    orch.run_once()
    assert db.get_job(conn, job_id)["checkpoint"]["audio_check"]["ok"]
    if missing:
        db.clear_checkpoint(conn, job_id, missing)
    else:
        db.save_checkpoint(conn, job_id, "audio_check", {"error": "예전 오류"})
    db.set_status(conn, job_id, "queued")

    def fake(audio, run):
        cp = db.get_job(conn, job_id)["checkpoint"]
        assert "video" in cp and "audio_check" not in cp
        return " ".join(s["narration"] for s in cp["content"]["content"]["shorts"]["scenes"]) + "퍼센트"

    monkeypatch.setattr(audio_check, "transcribe", fake)
    orch.run_once()
    assert "쇼츠 음성이 대본과 다르게 들림(영상 확인): …가가가가가가[→퍼센트]…" in svc.telegram.requests[-1][2]


def test_redo_clears_audio_check(env):
    from scripts import jobctl

    _, svc, conn, _ = env
    job_id = db.create_job(conn, "주제", checkpoint={"audio_check": {"ok": True}})
    with patch("src.wp_client.WordPressClient.from_settings") as client:
        client.return_value.delete_job_media.return_value = []
        assert jobctl._run(SimpleNamespace(cmd="redo", job_id=job_id), svc.settings, conn) == 0
    assert "audio_check" not in db.get_job(conn, job_id)["checkpoint"]


def test_disabled(env, monkeypatch, tmp_path):
    orch, svc, conn, calls = env
    monkeypatch.delenv("AUDIO_CHECK", raising=False)
    config = tmp_path / "settings"
    assert load_settings(config).audio_check
    monkeypatch.setenv("AUDIO_CHECK", "off")
    svc.settings = replace(svc.settings, audio_check=load_settings(config).audio_check)
    monkeypatch.setattr(audio_check, "transcribe", lambda *args: pytest.fail("검사 꺼짐"))
    job_id = db.create_job(conn, "주제", checkpoint={"audio_check": {"error": "예전 결과"}})
    orch.run_once()
    job = db.get_job(conn, job_id)
    assert job["status"] == "awaiting_approval" and "audio_check" not in job["checkpoint"]
