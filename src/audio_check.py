"""쇼츠 음성만 받아쓴 뒤 대본과 비교해 승인 요청에 경고한다."""
import difflib
import os
import re
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

from src.gemini_tts import spoken_text
from src.news_gate import BIN, GEMINI_MODEL

AUDIO_TIMEOUT = 120
PROMPT = ("a.wav 음성을 직접 듣고 들리는 그대로 한글로 받아 적어 줘. "
          "설명 없이 받아쓰기만 출력해. 못 들으면 들을 수 없음이라고만 답해.")


def _run_agy(cmd: list[str], *, timeout: float, cwd: str) -> subprocess.CompletedProcess[str]:
    with subprocess.Popen(cmd, cwd=cwd, start_new_session=True, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # 자식이 파이프를 계속 잡을 수 있으므로 다시 communicate하지 않는다.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def transcribe(audio: str | Path, run: Callable[..., Any] = _run_agy) -> str:
    with tempfile.TemporaryDirectory(prefix="audio-check-") as tmp:
        shutil.copyfile(audio, Path(tmp) / "a.wav")
        result = run(["nice", "-n", "15", str(BIN / "agy"), "-p", PROMPT, "--model", GEMINI_MODEL,
                      "--mode", "plan", "--print-timeout", "100s"], timeout=AUDIO_TIMEOUT, cwd=tmp)
        if result.returncode:
            raise RuntimeError(f"agy 종료 코드 {result.returncode}")
        return result.stdout.strip()


def _normalize(text: str) -> str:
    return re.sub("[^가-힣0-9a-zA-Z]", "", spoken_text(text))


def check(audio: str | Path, script: str, run: Callable[..., Any] = _run_agy) -> dict[str, Any]:
    transcript = ""
    diffs = []
    error = ""
    try:
        transcript = transcribe(audio, run)
        heard = _normalize(transcript)
        if not heard or "들을수없" in re.sub(r"\s+", "", transcript):
            raise ValueError("들을 수 없음" if heard else "받아쓰기 결과 없음")
        expected = _normalize(script)
        matcher = difflib.SequenceMatcher(None, expected, heard, autojunk=False)
        for tag, i, j, k, end in matcher.get_opcodes():
            if tag == "equal" or re.search("[a-zA-Z]", expected[i:j]):
                continue
            # 소수점 아래 한 자리도 중요하므로 한 글자 차이도 남긴다.
            original, actual = expected[i:j], heard[k:end]
            context = f"…{expected[max(0, i - 6):i]}[{original[:20]}→{actual[:20]}]{expected[j:j + 6]}…"
            diffs.append([original, actual, context])
            if len(diffs) == 3:
                break
    except subprocess.TimeoutExpired:
        error = "agy 시간 초과"
    except Exception as exc:  # 받아쓰기·비교 실패로 승인 요청을 막지 않는다.
        error = str(exc)[:200] or type(exc).__name__
    return {"ok": not error and not diffs, "diffs": diffs, "transcript": transcript, "error": error}


def approval_warning(result: dict[str, Any]) -> str:
    if result["error"]:
        return f"쇼츠 음성 받아쓰기 확인 못 함: {result['error']}"
    if result["diffs"]:
        # 바뀐 글자만으로는 위치를 알기 어려워 앞뒤 몇 글자를 함께 보여 준다([대본→들림]).
        details = ", ".join(d[2] if len(d) > 2 else f"[{d[0][:30]}→{d[1][:30]}]" for d in result["diffs"])
        return f"쇼츠 음성이 대본과 다르게 들림(영상 확인): {details}"
    return ""
