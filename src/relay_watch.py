"""한국 통로(집 노트북 에이서 경유) 끊김 알림.

통로가 끊기면 source_fetcher는 조용히 Gemini 대신 읽기로 넘어가서 아무도 모른다(2026-12-07 에이서 재설치 때
하루 가까이 끊긴 채였음). 실행기가 CHECK_SECONDS마다 확인하고, ALERT_AFTER_SECONDS 넘게 계속 끊겨 있으면
텔레그램으로 한 번 알리고, 다시 이어지면 복구를 알린다. 잠깐 끊긴 것(집 인터넷·재부팅)은 알리지 않는다.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from src import source_fetcher

log = logging.getLogger(__name__)

CHECK_SECONDS = 600              # 10분마다 확인
ALERT_AFTER_SECONDS = 3600       # 1시간 넘게 계속 끊겨 있을 때만 알림
STATE_FILE = "relay_watch.json"
KST = timezone(timedelta(hours=9))


@dataclass
class Deps:
    telegram: Any                                  # send_text(text)
    data_dir: Path
    probe: Callable[[], bool] = source_fetcher.relay_ready


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(path: Path, state: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _kst(ts: datetime) -> str:
    return ts.astimezone(KST).strftime("%m-%d %H:%M")


def _span(seconds: float) -> str:
    minutes = int(seconds // 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}시간 {minutes}분" if hours else f"{minutes}분"


def check(deps: Deps, now: datetime | None = None) -> str | None:
    """한 번 확인. 알림을 보냈으면 그 내용을, 아니면 None."""
    now = now or datetime.now(timezone.utc)
    path = deps.data_dir / STATE_FILE
    state = _load(path)
    try:
        down_since = datetime.fromisoformat(state["down_since"]) if state.get("down_since") else None
    except ValueError:
        down_since = None
    alerted = bool(state.get("alerted"))

    if deps.probe():
        if down_since is None:
            return None
        note = None
        if alerted:
            note = (f"✅ 한국 통로 다시 연결됨 ({_kst(down_since)}부터 약 "
                    f"{_span((now - down_since).total_seconds())} 끊겨 있었음)")
            try:
                deps.telegram.send_text(note)
            except Exception:  # noqa: BLE001 - 복구 알림 실패는 다음 확인 때 다시 보내지 않는다(기록만)
                log.exception("한국 통로 복구 알림 실패")
        _save(path, {})
        return note

    if down_since is None:
        _save(path, {"down_since": now.isoformat(), "alerted": False})
        return None
    if alerted or (now - down_since).total_seconds() < ALERT_AFTER_SECONDS:
        return None
    note = (f"⚠️ 한국 통로가 {_kst(down_since)}부터 끊겨 있어요({_span((now - down_since).total_seconds())}째).\n"
            "해외에서 막힌 정부 사이트(마이홈·국토부 등)는 지금 Gemini 대신 읽기로 넘어갑니다.\n"
            "집 노트북(에이서)의 전원·인터넷을 확인하거나 Claude에게 '한국 통로 확인해 줘'라고 말해 주세요.")
    try:
        deps.telegram.send_text(note)
    except Exception:  # noqa: BLE001 - 못 보냈으면 다음 확인 때 다시 보낸다
        log.exception("한국 통로 끊김 알림 실패")
        return None
    _save(path, {"down_since": down_since.isoformat(), "alerted": True})
    return note
