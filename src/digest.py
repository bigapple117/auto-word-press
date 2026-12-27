"""사람이 바로 할 일이 없는 소식(스스로 고친 글, 보관한 글 등)을 모아 하루 한 번만 텔레그램으로 보낸다
(2026-12-27 사용자 결정: 매번 묻거나 알리지 않고 하루 한 번 요약)."""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, time, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")
FILE = "digest.json"
SEND_AT = time(8, 30)            # 아침 자동 발행(8시) 결과까지 담기게
MAX_ITEMS = 100
MAX_CHARS = 3500                 # 텔레그램 한 메시지(4096자) 안
_LOCK = threading.Lock()         # 여러 스레드(글쓰기·아침 발행·업로드)가 함께 쓴다


def _load(data_dir: Path) -> dict[str, Any]:
    try:
        state = json.loads((data_dir / FILE).read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data_dir: Path, state: dict[str, Any]) -> None:
    tmp = (data_dir / FILE).with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(data_dir / FILE)


def add(data_dir: Path, text: str) -> None:
    """한 줄을 다음 요약에 넣는다. 보조 기능이라 실패해도 하던 일은 계속한다."""
    try:
        with _LOCK:
            state = _load(data_dir)
            state["items"] = [*(state.get("items") or []), text.strip()][-MAX_ITEMS:]
            _save(data_dir, state)
    except Exception:  # noqa: BLE001
        log.exception("하루 요약에 넣지 못함: %s", text)


def send_if_due(data_dir: Path, send: Callable[[str], Any], now: datetime | None = None) -> bool:
    """오늘 아직 안 보냈고 모인 것이 있으면 보낸다. 전송에 실패하면(예외) 다음 확인 때 다시 보낸다."""
    local = (now or datetime.now(timezone.utc)).astimezone(KST)
    if local.time() < SEND_AT:
        return False
    today = local.date().isoformat()
    with _LOCK:
        state = _load(data_dir)
        items = list(state.get("items") or [])
        if not items or state.get("sent") == today:
            return False
    body, shown = "[하루 요약] 따로 하실 일은 없습니다.", 0
    for item in items:
        if len(body) + len(item) + 3 > MAX_CHARS:
            break
        body, shown = f"{body}\n- {item}", shown + 1
    if shown < len(items):
        body += f"\n그 밖에 {len(items) - shown}건은 다음 요약에"
    send(body)
    with _LOCK:                  # 다 못 실은 소식과 보내는 사이 새로 들어온 소식은 남긴다
        state = _load(data_dir)
        _save(data_dir, {"sent": today, "items": (state.get("items") or [])[shown:]})
    return True
