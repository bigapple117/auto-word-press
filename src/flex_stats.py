"""Flex 요금 요청 결과를 시간대별로 모은다(2026-12-01).

Flex(50% 할인)는 Google 쪽이 붐비면 503으로 거절한다. 어느 시간대가 덜 붐비는지 알아야
자동 주제 시각을 옮길 수 있어, 글 작업의 Flex 요청과 매시간 시험 요청(scripts/flex_probe.py)의
결과를 data/flex_log.csv 한 파일에 쌓는다. 비밀값·글 내용은 적지 않는다.
"""
from __future__ import annotations

import csv
import fcntl
import threading
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

FIELDS = ("time_utc", "kind", "model", "result", "seconds")
KST = timezone(timedelta(hours=9))
_LOCK = threading.Lock()


def log_path(settings: Any) -> Path:
    return Path(settings.data_dir) / "flex_log.csv"


def outcome(exc: BaseException) -> str:
    """오류를 짧은 이름으로: 숫자 코드(503·429·403 …), 시간 초과는 timeout, 나머지는 error."""
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return str(code)
    name = exc.__class__.__name__.lower()
    return "timeout" if "timeout" in name else "error"


def record(path: Path | None, kind: str, model: str, result: str, seconds: float,
           now: datetime | None = None) -> None:
    """한 줄 덧붙인다. 기록 실패가 글 작업을 막으면 안 되므로 오류는 삼킨다."""
    if path is None:
        return
    now = now or datetime.now(timezone.utc)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # 실행기와 시험 요청(별도 프로세스)이 같은 파일에 쓰므로 파일 잠금까지 건다.
        with _LOCK, path.open("a", newline="", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            w = csv.writer(f)
            if f.tell() == 0:
                w.writerow(FIELDS)
            w.writerow((now.isoformat(timespec="seconds"), kind, model, result, f"{seconds:.1f}"))
    except Exception:  # noqa: BLE001
        pass


def read(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def by_hour(rows: Iterable[dict[str, str]]) -> dict[int, dict[str, Any]]:
    """한국 시간 시(0~23)별 {ok, busy, other, seconds(성공 평균)}."""
    out: dict[int, dict[str, Any]] = defaultdict(lambda: {"ok": 0, "busy": 0, "other": 0, "_secs": []})
    for r in rows:
        try:
            hour = datetime.fromisoformat(r["time_utc"]).astimezone(KST).hour
            secs = float(r["seconds"])
            result = r["result"]
        except (KeyError, ValueError, TypeError):   # 잘린·깨진 줄은 건너뜀
            continue
        h = out[hour]
        if result == "ok":
            h["ok"] += 1
            h["_secs"].append(secs)
        elif result in ("503", "429", "timeout", "500", "502", "504"):
            h["busy"] += 1
        else:
            h["other"] += 1
    for h in out.values():
        secs = h.pop("_secs")
        h["seconds"] = sum(secs) / len(secs) if secs else None
    return dict(sorted(out.items()))
