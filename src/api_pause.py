"""Gemini 계정 단위 오류(월 지출 한도·권한·키 문제)가 나면 글쓰기를 '실패' 대신 '일시정지'한다.

2026-12-05 사용자 결정: 11-26~12-01 지출 한도(Spend cap, 403) 동안 작업 63~88이 전부 '실패'로 확정되고,
한도가 풀린 뒤에는 자동 등록이 새 주제(89번~)부터 써서 밀린 글이 건너뛰어졌다. 앞으로는
- 이런 오류면 작업을 대기열로 되돌리고 실행기 전체가 멈춘다(다음 작업도 똑같이 실패하므로).
  대기 글로 계속 세어져 새 자동 주제도 끼어들지 않는다.
- 1시간마다 아주 짧은 요청(probe)으로 풀렸는지 보고, 풀리면 멈췄던 작업부터 원래 순서(번호 순)로 이어서 쓴다.
- 7일 이상 멈췄던 글은 다시 쓰기 전에 최근 제도 변경을 확인해, 바뀐 내용이 있으면 텔레그램 버튼으로 묻는다
  (바뀐 내용이 없으면 묻지 않고 진행). 확인 단계는 orchestrator.process에 있다.
멈춤 상태는 파일(data/api_pause.json)에 남겨 실행기를 재시작해도 이어진다.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

PAUSE_CHECK_SECONDS = 60 * 60          # 멈춘 동안 풀렸는지 확인하는 간격
STALE_AFTER = timedelta(days=7)        # 이만큼 넘게 멈췄던 글은 다시 쓰기 전에 최근 제도 변경 확인
REMIND_HOURS = 20                      # 멈춤·답 안 한 확인 질문을 다시 알리는 최소 간격
STATE_FILE = "api_pause.json"
# 자료 '대신 읽기'(remote_reader)는 Gemini 403을 삼키고 자료 없음(PipelineError)으로 끝난다(11-28 작업 71·73).
# 이 문구가 있으면 Gemini 계정 문제로 자료를 못 읽은 것이라 실패가 아니라 멈춤으로 본다.
_READER_BLOCK = ("대신 읽기 사용 불가(401)", "대신 읽기 사용 불가(403)", "대신 읽기 사용 불가(400, API key)")
_KEY_WORDS = ("API key", "API_KEY")


def _chain(exc: BaseException | None, depth: int = 6):
    seen = 0
    while exc is not None and seen < depth:
        yield exc
        exc = exc.__cause__ or exc.__context__
        seen += 1


def is_account_block(exc: BaseException) -> bool:
    """다음 작업도 똑같이 실패할 Gemini 계정 단위 오류인가(지출 한도·권한 403, 인증 401, 잘못된 키 400)."""
    from google.genai import errors as genai_errors
    for e in _chain(exc):
        if isinstance(e, genai_errors.APIError):
            code = getattr(e, "code", None)
            if code in (401, 403):
                return True
            if code == 400 and any(w in str(e) for w in _KEY_WORDS):
                return True
        if any(m in str(e) for m in _READER_BLOCK):
            return True
    return False


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


def parse_time(value: Any) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


class PauseState:
    """멈춤 상태 파일. 없으면 정상 운영 중."""

    def __init__(self, data_dir: Path) -> None:
        self.path = Path(data_dir) / STATE_FILE

    def load(self) -> dict | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def start(self, error: str, job_id: int, now: datetime | None = None) -> bool:
        """멈춤 시작을 기록한다. 이미 멈춘 상태면 오류만 갱신하고 False(알림을 다시 보내지 않게)."""
        now = now or _now()
        old = self.load()
        if old:   # 이미 멈춘 상태(또는 풀린 줄 알고 다시 시작했는데 또 막힘): 다시 확인 단계로, 알림은 안 보냄
            old.pop("resumed_at", None)
            self._save({**old, "error": error[:500], "last_job": job_id})
            return False
        self._save({"since": _iso(now), "error": error[:500], "first_job": job_id, "last_job": job_id,
                    "reminded": _iso(now)})
        return True

    def mark_resumed(self, now: datetime | None = None) -> bool:
        """확인 요청이 통과했다. 상태는 첫 작업이 실제로 끝날 때 지운다(확인은 되는데 글쓰기는 또 막히는 경우
        한 시간마다 '다시 시작/일시정지' 알림이 반복되지 않게). 돌려준 값: '다시 시작' 알림을 보내야 하는지(처음 한 번)."""
        data = self.load()
        if not data:
            return False
        first = not data.get("resume_notified")
        self._save({**data, "resumed_at": _iso(now or _now()), "resume_notified": True})
        return first

    def due_reminder(self, now: datetime | None = None) -> dict | None:
        """멈춘 지 오래됐는데 마지막 알림 뒤 REMIND_HOURS가 지났으면 상태를 돌려주고 알림 시각을 갱신한다."""
        now = now or _now()
        data = self.load()
        last = parse_time((data or {}).get("reminded"))
        if not data or data.get("resumed_at") or (last and now - last < timedelta(hours=REMIND_HOURS)):
            return None
        self._save({**data, "reminded": _iso(now)})
        return data

    def clear(self) -> dict | None:
        data = self.load()
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        return data


def stale(paused_at: Any, now: datetime | None = None) -> bool:
    t = parse_time(paused_at)
    return bool(t) and (now or _now()) - t >= STALE_AFTER


def found_changes(gathered: dict) -> tuple[list[str], bool]:
    """모은 자료의 최근 변경 확인 결과 → (바뀐 내용 줄들, 확인 자체가 실패했는지).
    확정·논의 중 모두 본다(멈춘 사이 '내년부터 바뀜' 같은 예고가 나왔을 수 있음)."""
    memo = gathered.get("recent_changes") or {}
    lines = []
    for kind, label in (("confirmed", "확정"), ("pending", "논의·예정")):
        for e in memo.get(kind) or []:
            change = str(e.get("change") or "").strip()
            if change:
                lines.append(f"({label}) {change[:120]} — {e.get('date', '')} {str(e.get('title') or '')[:40]}".strip())
    failed = any(m in str(err) for err in gathered.get("errors") or []
                 for m in ("최근 변경 판정 실패", "최근 변경 찾기 실패"))
    return list(dict.fromkeys(lines)), failed
