"""유튜브·네이버 클립 로그인 상태를 미리 확인하고, 풀리면 한 번 알린 뒤 다시 로그인되면 이어 올리게 돕는다.

상태는 data/login_watch.json에 서비스별(youtube, clip)로 원자 저장한다.
두 업로드 스레드가 같은 파일을 쓰므로 프로세스 안 잠금(_LOCK)을 쓰고, 외부 호출(probe·send) 중에는 잠금을 잡지 않는다.
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from src import digest
from src.clip_upload import ClipLoginRequired
from src.youtube_upload import is_login_required as is_youtube_login_error

log = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")
FILE = "login_watch.json"
DAILY_CHECK_HOUR = 8             # 매일 KST 8시 이후 첫 확인 때 하루 1번
YOUTUBE_RETRY_SECONDS = 10 * 60  # 풀린 동안 유튜브 재확인 간격(10분)
CLIP_RETRY_SECONDS = 60 * 60     # 풀린 동안 클립 재확인 간격(60분)
CLIP_CHECK_HOURS = (8, 22)       # 풀린 동안 클립 재확인 허용 시간대(KST 8시~22시)
ERROR_RETRY_SECONDS = 60 * 60    # 연결 오류 등 비-로그인 예외 뒤 재확인 간격(1시간)

_LOCK = threading.Lock()
_LABELS = {"youtube": "유튜브", "clip": "네이버 클립"}


def _default_entry() -> dict[str, Any]:
    return {
        "ok": True,
        "checked_day": None,
        "checked_at": None,
        "down_at": None,
        "notified_at": None,
        "retry_after": None,
        "digest_day": None,
    }


def _load(data_dir: Path) -> dict[str, dict[str, Any]]:
    try:
        raw = json.loads((data_dir / FILE).read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data_dir: Path, state: dict[str, Any]) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    tmp = (data_dir / FILE).with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(data_dir / FILE)


def _entry(state: dict[str, Any], service: str) -> dict[str, Any]:
    raw = state.get(service)
    if not isinstance(raw, dict):
        return _default_entry()
    out = _default_entry()
    out.update(raw)
    out["ok"] = bool(raw.get("ok", True))
    return out


def _as_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _retry_seconds(service: str) -> int:
    return YOUTUBE_RETRY_SECONDS if service == "youtube" else CLIP_RETRY_SECONDS


def _is_login_error(service: str, exc: BaseException) -> bool:
    if service == "youtube":
        return is_youtube_login_error(exc)
    if service == "clip":
        return isinstance(exc, ClipLoginRequired)
    return False


def _expired_message(service: str) -> str:
    label = _LABELS.get(service, service)
    if service == "youtube":
        how = "Claude에게 '유튜브 다시 로그인'이라고 말해 주세요."
    else:
        how = "에이서 원격 화면의 클립용 크롬에서 네이버에 다시 로그인해 주세요."
    return (
        f"[{label}] 로그인이 풀려 쇼츠 자동 업로드를 잠시 멈췄습니다.\n"
        f"{how}\n"
        "다시 로그인하시면 밀린 영상은 하루 한도에 맞춰 자동으로 이어서 올립니다."
    )


def _recovered_message(service: str, queued_count: int) -> str:
    label = _LABELS.get(service, service)
    if queued_count > 0:
        return (f"[{label}] 다시 로그인된 것을 확인했습니다. "
                f"밀린 영상 {queued_count}편을 하루 한도에 맞춰 이어서 올립니다.")
    return f"[{label}] 다시 로그인된 것을 확인했습니다. 대기 중인 밀린 영상은 없습니다."


def _count(queued_count: int | Callable[[], int]) -> int:
    try:
        return max(0, int(queued_count() if callable(queued_count) else queued_count))
    except Exception:  # noqa: BLE001
        return 0


def _try_send_expired(data_dir: Path, service: str, send: Callable[[str], Any],
                      local_iso: str) -> bool:
    """풀림 알림을 보내고 성공했을 때만 notified_at을 기록한다."""
    try:
        send(_expired_message(service))
    except Exception:  # noqa: BLE001 - 전송 실패면 다음 확인 때 다시 보낸다
        log.exception("%s 로그인 풀림 알림 전송 실패", _LABELS.get(service, service))
        return False
    with _LOCK:
        state = _load(data_dir)
        entry = _entry(state, service)
        if not entry["ok"]:
            entry["notified_at"] = local_iso
            state[service] = entry
            _save(data_dir, state)
    return True


def _record_daily_digest(data_dir: Path, service: str, today_str: str,
                         queued_count: int | Callable[[], int]) -> None:
    """풀린 상태로 하루가 바뀌었으면 하루 요약에 한 줄 남긴다(서비스마다 하루 1번)."""
    with _LOCK:
        state = _load(data_dir)
        entry = _entry(state, service)
        if entry["ok"] or entry.get("digest_day") == today_str:
            return
    n = _count(queued_count)
    label = _LABELS.get(service, service)
    digest.add(data_dir, f"{label}: 아직 로그인이 풀려 있어 영상 {n}편이 밀려 있습니다")
    with _LOCK:
        state = _load(data_dir)
        entry = _entry(state, service)
        if not entry["ok"]:
            entry["digest_day"] = today_str
            state[service] = entry
            _save(data_dir, state)


def is_ok(data_dir: Path, service: str) -> bool:
    """저장된 상태가 정상인지(파일이 없거나 깨지면 정상으로 본다)."""
    with _LOCK:
        return _entry(_load(data_dir), service)["ok"]


def mark_expired(
    data_dir: Path,
    service: str,
    send: Callable[[str], Any],
    *,
    now: datetime | None = None,
) -> None:
    """업로드 중 로그인 풀림을 만났을 때 상태를 풀림으로 기록하고 아직 안 보냈으면 한 번 알린다."""
    local = (now or datetime.now(timezone.utc)).astimezone(KST)
    local_iso = local.isoformat(timespec="seconds")
    today_str = local.date().isoformat()
    now_ts = local.timestamp()

    with _LOCK:
        state = _load(data_dir)
        entry = _entry(state, service)
        need_notify = not entry.get("notified_at")
        entry["ok"] = False
        entry["checked_day"] = today_str
        entry["checked_at"] = local_iso
        entry["down_at"] = entry.get("down_at") or local_iso
        entry["retry_after"] = now_ts + _retry_seconds(service)
        entry["digest_day"] = entry.get("digest_day") or today_str
        state[service] = entry
        _save(data_dir, state)

    if need_notify:
        _try_send_expired(data_dir, service, send, local_iso)


def check_if_due(
    data_dir: Path,
    service: str,
    probe: Callable[[], Any],
    send: Callable[[str], Any],
    queued_count: int | Callable[[], int] = 0,
    now: datetime | None = None,
) -> bool:
    """필요한 시점이면 로그인을 확인하고, 업로드를 진행해도 되면 True, 풀린 상태면 False."""
    local = (now or datetime.now(timezone.utc)).astimezone(KST)
    local_iso = local.isoformat(timespec="seconds")
    today_str = local.date().isoformat()
    now_ts = local.timestamp()

    with _LOCK:
        entry = _entry(_load(data_dir), service)

    retry_after = _as_float(entry.get("retry_after"))
    retry_ready = retry_after is None or now_ts >= retry_after

    if entry["ok"]:
        due = local.hour >= DAILY_CHECK_HOUR and entry.get("checked_day") != today_str and retry_ready
        if not due:
            return True
        return _probe_from_ok(data_dir, service, probe, send, local_iso, today_str, now_ts)

    # 풀린 상태: 클립은 KST 8~22시에만 재확인
    in_window = True if service != "clip" else (CLIP_CHECK_HOURS[0] <= local.hour < CLIP_CHECK_HOURS[1])
    if not (in_window and retry_ready):
        if not entry.get("notified_at"):
            _try_send_expired(data_dir, service, send, local_iso)
        return False
    return _probe_from_down(data_dir, service, probe, send, queued_count, local_iso, today_str, now_ts)


def _probe_from_ok(
    data_dir: Path,
    service: str,
    probe: Callable[[], Any],
    send: Callable[[str], Any],
    local_iso: str,
    today_str: str,
    now_ts: float,
) -> bool:
    label = _LABELS.get(service, service)
    try:
        probe()
    except Exception as exc:  # noqa: BLE001
        if _is_login_error(service, exc):
            log.warning("%s 로그인 확인: 로그인이 풀림(%s)", label, exc)
            with _LOCK:
                state = _load(data_dir)
                entry = _entry(state, service)
                entry.update({
                    "ok": False,
                    "checked_day": today_str,
                    "checked_at": local_iso,
                    "down_at": entry.get("down_at") or local_iso,
                    "notified_at": entry.get("notified_at"),
                    "retry_after": now_ts + _retry_seconds(service),
                    "digest_day": entry.get("digest_day") or today_str,
                })
                need_notify = not entry.get("notified_at")
                state[service] = entry
                _save(data_dir, state)
            if need_notify:
                _try_send_expired(data_dir, service, send, local_iso)
            return False
        log.warning("%s 로그인 확인 중 연결·일시 오류(업로드는 막지 않음, 1시간 뒤 재확인): %s", label, exc)
        with _LOCK:
            state = _load(data_dir)
            entry = _entry(state, service)
            if entry["ok"]:
                entry["checked_at"] = local_iso
                entry["retry_after"] = now_ts + ERROR_RETRY_SECONDS
                state[service] = entry
                _save(data_dir, state)
        return True

    with _LOCK:
        state = _load(data_dir)
        state[service] = {
            "ok": True,
            "checked_day": today_str,
            "checked_at": local_iso,
            "down_at": None,
            "notified_at": None,
            "retry_after": None,
            "digest_day": None,
        }
        _save(data_dir, state)
    return True


def _probe_from_down(
    data_dir: Path,
    service: str,
    probe: Callable[[], Any],
    send: Callable[[str], Any],
    queued_count: int | Callable[[], int],
    local_iso: str,
    today_str: str,
    now_ts: float,
) -> bool:
    label = _LABELS.get(service, service)
    try:
        probe()
    except Exception as exc:  # noqa: BLE001
        is_login = _is_login_error(service, exc)
        interval = _retry_seconds(service) if is_login else ERROR_RETRY_SECONDS
        if is_login:
            log.info("%s 로그인 재확인: 아직 풀려 있음(%s)", label, exc)
        else:
            log.warning("%s 로그인 재확인 중 연결·일시 오류(1시간 뒤 재확인): %s", label, exc)
        with _LOCK:
            state = _load(data_dir)
            entry = _entry(state, service)
            entry["checked_at"] = local_iso
            if is_login:
                entry["checked_day"] = today_str
            entry["retry_after"] = now_ts + interval
            need_notify = not entry.get("notified_at")
            state[service] = entry
            _save(data_dir, state)
        if need_notify:
            _try_send_expired(data_dir, service, send, local_iso)
        _record_daily_digest(data_dir, service, today_str, queued_count)
        return False

    with _LOCK:
        state = _load(data_dir)
        state[service] = {
            "ok": True,
            "checked_day": today_str,
            "checked_at": local_iso,
            "down_at": None,
            "notified_at": None,
            "retry_after": None,
            "digest_day": None,
        }
        _save(data_dir, state)
    n = _count(queued_count)
    try:
        send(_recovered_message(service, n))
    except Exception:  # noqa: BLE001 - 복구 알림 실패가 업로드 재개를 막지 않게
        log.exception("%s 로그인 복구 알림 전송 실패", label)
    return True
