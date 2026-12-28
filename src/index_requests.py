"""구글에 아직 색인되지 않은 발행 글을 찾아 하루 한 번 텔레그램으로 보낸다.

구글 URL 검사 API(조회 전용)로 발행 글을 확인하고, 색인 요청이 의미 있는 글만 골라
오래된 글부터 최대 10편을 안내한다. 색인 요청 자체는 공식 API가 없어 사람이 서치 콘솔에서 누른다.

상태는 data/index_requests.json에 원자 저장한다.
"""
from __future__ import annotations

import html
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Sequence
from zoneinfo import ZoneInfo

from src.search_console import SearchConsole

log = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")
API_URL = "https://searchconsole.googleapis.com/v1/urlInspection/index:inspect"
FILE = "index_requests.json"

CHECK_SECONDS = 600                     # 실행기가 10분마다 확인
RUN_HOUR = 9                            # 매일 한국 시간 09:00 이후 하루 한 번
MIN_AGE = timedelta(hours=72)           # 발행 후 3일(72시간) 이상 지난 글만
COOLDOWN_DAYS = 14                      # 최근 14일 안에 목록에 넣은 글 제외
LISTED_KEEP_DAYS = 30                   # 30일 지난 listed 기록은 정리
MAX_CANDIDATES = 10                     # 하루 최대 10편
MAX_WORKERS = 5                         # 동시 URL 검사 수
REQUEST_TIMEOUT = 60                    # 요청당 타임아웃(초)
MAX_POST_RETRIES = 2                    # 글마다 실패 시 최대 2번 재시도(총 3번 시도)
RETRY_BACKOFF = (1.0, 2.0)              # 글별 재시도 사이 대기(초)
RETRY_INTERVAL = timedelta(hours=1)     # 절반 초과 실패 시 1시간 뒤 다시 시도
MAX_TRIES_PER_DAY = 3                   # 하루 최대 3번 시도
MAX_MESSAGE = 3900                      # 텔레그램 한 메시지(4096자, send_text 4000자) 안
TITLE_MAX = 120                         # 글 제목 표시 상한

GUIDE = (
    "서치 콘솔 맨 위 검색창에 주소를 붙여넣고 '색인 생성 요청'을 누르면 됩니다(하루 약 10편 한도).\n"
    "바쁘면 안 해도 구글이 스스로 찾을 수 있습니다."
)
FOOTER = "여기 나온 글은 2주 동안 다시 보내지 않습니다."


@dataclass
class Deps:
    wp: Any                                       # list_published_posts()
    telegram: Any                                 # send_text(text)
    settings: Any                                 # wp_base_url, data_dir, google_service_account_file
    session: Any | None = None                    # 시험용 주입(없으면 SearchConsole.from_settings(settings).session)
    sleep: Callable[[float], None] = time.sleep   # 재시도 대기(시험용 주입)


# ---------- 상태 파일 ----------

def _load(data_dir: Path) -> dict[str, Any]:
    path = Path(data_dir) / FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data_dir: Path, state: dict[str, Any]) -> None:
    path = Path(data_dir) / FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _clean_state(raw: dict[str, Any]) -> dict[str, Any]:
    done = raw.get("done") if isinstance(raw.get("done"), str) else ""
    tries = raw.get("tries") if isinstance(raw.get("tries"), dict) else {}
    raw_listed = raw.get("listed") if isinstance(raw.get("listed"), dict) else {}
    listed = {str(k): v for k, v in raw_listed.items() if isinstance(v, str)}
    return {"done": done, "tries": tries, "listed": listed}


# ---------- 날짜·문자 도우미 ----------

def _to_kst(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc).astimezone(KST)
    if now.tzinfo is None:
        return now.replace(tzinfo=KST)
    return now.astimezone(KST)


def _parse_gmt(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _parse_date(raw: Any) -> date | None:
    if not isinstance(raw, str) or len(raw) < 10:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def _parse_dt(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(KST) if dt.tzinfo is not None else dt.replace(tzinfo=KST)


def _as_int(val: Any) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return 0


def _recently_listed(listed: dict[str, str], post_id: str, today: date) -> bool:
    listed_day = _parse_date(listed.get(post_id))
    return listed_day is not None and (today - listed_day).days < COOLDOWN_DAYS


def _prune_listed(listed: dict[str, str], today: date) -> dict[str, str]:
    """30일 지난 listed 항목과 날짜 형식이 깨진 항목을 지운다."""
    kept: dict[str, str] = {}
    for pid, day_str in listed.items():
        d = _parse_date(day_str)
        if d is not None and (today - d).days <= LISTED_KEEP_DAYS:
            kept[pid] = d.isoformat()
    return kept


def _clean_title(raw: Any) -> str:
    """send_text는 HTML 파싱 없이 평문으로 보내므로 워드프레스 제목의 HTML 엔티티(&#8211; 등)를 풀어 준다."""
    text = " ".join(html.unescape(str(raw or "")).split())
    if not text:
        return "(제목 없음)"
    return text if len(text) <= TITLE_MAX else text[:TITLE_MAX - 1] + "…"


# ---------- URL 검사 ----------

def _inspect_one(
    get_session: Callable[[], Any],
    url: str,
    site_url: str,
    sleep: Callable[[float], None],
) -> dict[str, Any]:
    payload = {"inspectionUrl": url, "siteUrl": site_url, "languageCode": "ko"}
    last_exc: Exception | None = None
    for attempt in range(MAX_POST_RETRIES + 1):
        try:
            resp = get_session().post(API_URL, json=payload, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            data = resp.json()
            result = data.get("inspectionResult") if isinstance(data, dict) else None
            status = result.get("indexStatusResult") if isinstance(result, dict) else None
            if not isinstance(status, dict):
                raise ValueError("URL 검사 응답에 indexStatusResult가 없습니다")
            verdict = status.get("verdict")
            if not isinstance(verdict, str) or not verdict.strip():
                raise ValueError("URL 검사 응답에 verdict가 없습니다")
            return status
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt < MAX_POST_RETRIES:
                delay = RETRY_BACKOFF[min(attempt, len(RETRY_BACKOFF) - 1)]
                if delay > 0:
                    sleep(delay)
    assert last_exc is not None
    raise last_exc


def _inspect_posts(
    deps: Deps,
    posts: Sequence[dict[str, Any]],
    site_url: str,
) -> tuple[dict[str, dict[str, Any]], int]:
    """글 목록을 동시 MAX_WORKERS개로 조회해 (글 id → indexStatusResult, 실패 수)를 돌려준다.

    AuthorizedSession(requests.Session 하위 클래스)은 스레드끼리 공유하면 연결 풀·토큰 갱신이
    충돌할 수 있으므로 작업 스레드마다 SearchConsole.from_settings(settings).session을 하나씩 두고 끝날 때 닫는다.
    시험에서 deps.session을 주입한 경우에는 그 객체를 그대로 쓴다.
    """
    if not posts:
        return {}, 0

    created: list[Any] = []
    if deps.session is not None:
        def get_session() -> Any:
            return deps.session
    else:
        # 스레드 시작 전에 한 번 만들어 인증 파일 누락·형식 오류를 바로 잡는다
        first = SearchConsole.from_settings(deps.settings).session
        created.append(first)
        unused = [first]
        local = threading.local()
        lock = threading.Lock()

        def get_session() -> Any:
            sess = getattr(local, "session", None)
            if sess is None:
                with lock:
                    if unused:
                        sess = unused.pop()
                    else:
                        sess = SearchConsole.from_settings(deps.settings).session
                        created.append(sess)
                local.session = sess
            return sess

    statuses: dict[str, dict[str, Any]] = {}
    failed = 0
    try:
        workers = min(MAX_WORKERS, len(posts))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(_inspect_one, get_session, str(p["link"]), site_url, deps.sleep): p
                for p in posts
            }
            for fut in as_completed(futures):
                post = futures[fut]
                pid = str(post["id"])
                try:
                    statuses[pid] = fut.result()
                except Exception as exc:  # noqa: BLE001 - 실패한 글은 후보에서 뺀다
                    failed += 1
                    log.warning("글 %s번(%s) URL 검사 실패(재시도 후 포기): %s", pid, post["link"], exc)
    finally:
        for sess in created:
            close = getattr(sess, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass
    return statuses, failed


# ---------- 메시지 ----------

def _render(items: Sequence[dict[str, Any]]) -> str:
    blocks = [f"[구글 색인 요청할 글] {len(items)}편\n{GUIDE}"]
    for idx, post in enumerate(items, 1):
        blocks.append(f"{idx}. {_clean_title(post.get('title'))}\n{post['link']}")
    blocks.append(FOOTER)
    return "\n\n".join(blocks)


def build_message(candidates: Sequence[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """한 메시지(MAX_MESSAGE자 안)에 온전히 들어가는 글만 담아 (메시지, 실제 담은 글 목록)을 돌려준다(최대 MAX_CANDIDATES편).

    단독으로도 길이 제한을 넘는 글(비정상적으로 긴 주소 등)은 주소를 자르지 않고 경고 후 건너뛴다.
    """
    chosen: list[dict[str, Any]] = []
    for post in candidates:
        if len(chosen) >= MAX_CANDIDATES:
            break
        trial = chosen + [post]
        if len(_render(trial)) <= MAX_MESSAGE:
            chosen = trial
            continue
        if len(_render([post])) > MAX_MESSAGE:
            log.warning("글 %s번 주소가 너무 길어 한 메시지에 담지 못해 건너뜀(길이 %d)",
                        post.get("id"), len(str(post.get("link") or "")))
            continue
        break
    if not chosen:
        return "", []
    return _render(chosen), chosen


# ---------- 하루 한 번 실행 ----------

def run_if_due(deps: Deps, now: datetime | None = None) -> str | None:
    """실행기가 주기적으로 부른다. 09:00(KST) 전이거나 오늘 끝냈거나 재시도 대기 중이면 None."""
    local = _to_kst(now)
    if local.hour < RUN_HOUR:
        return None

    data_dir = Path(deps.settings.data_dir)
    state = _clean_state(_load(data_dir))
    today_date = local.date()
    today = today_date.isoformat()

    if state["done"] == today:
        return None

    tries = state["tries"]
    if tries.get("day") == today:
        try_count = _as_int(tries.get("count"))
        last_at = _parse_dt(tries.get("last_at"))
    else:
        try_count = 0
        last_at = None

    if try_count >= MAX_TRIES_PER_DAY:
        return None
    if try_count > 0 and last_at is not None and (local - last_at) < RETRY_INTERVAL:
        return None

    listed = state["listed"]
    now_utc = local.astimezone(timezone.utc)
    local_iso = local.isoformat(timespec="seconds")

    # 조회 시작 전에 시도 횟수·시각을 먼저 저장해 도중 재시작해도 1시간 간격·하루 3회 제한을 지킨다
    tries_now = {"day": today, "count": try_count + 1, "last_at": local_iso}
    _save(data_dir, {"done": state["done"], "tries": tries_now, "listed": listed})

    started = time.monotonic()
    posts = deps.wp.list_published_posts()
    inspectable: list[dict[str, Any]] = []
    for post in posts:
        link = str(post.get("link") or "").strip()
        if not link:
            log.warning("글 %s번 주소가 비어 있어 색인 검사에서 제외", post.get("id"))
            continue
        inspectable.append(post)

    site_url = deps.settings.wp_base_url.rstrip("/") + "/"
    statuses, failed = _inspect_posts(deps, inspectable, site_url)

    total = len(inspectable)
    if total > 0 and failed * 2 > total:
        # 조회가 오래 걸려도 '끝난 때'부터 1시간을 센다
        ended = local + timedelta(seconds=time.monotonic() - started)
        _save(data_dir, {"done": state["done"], "listed": listed,
                         "tries": {**tries_now, "last_at": ended.isoformat(timespec="seconds")}})
        log.warning("구글 URL 검사 실패가 절반을 넘음(%d/%d, 오늘 %d/%d회 시도): 1시간 뒤 다시 시도",
                    failed, total, try_count + 1, MAX_TRIES_PER_DAY)
        return None

    candidates: list[tuple[datetime, int, dict[str, Any]]] = []
    for post in inspectable:
        pid = str(post["id"])
        status = statuses.get(pid)
        if status is None:
            continue        # 조회 실패한 글은 등록 안 됐다고 단정하지 않고 제외
        robots = str(status.get("robotsTxtState") or "")
        indexing = str(status.get("indexingState") or "")
        if robots == "DISALLOWED" or indexing.startswith("BLOCKED_"):
            log.warning("글 %s번(%s) 차단 상태라 색인 요청 후보에서 제외(robotsTxtState=%s, indexingState=%s)",
                        pid, post["link"], robots, indexing)
            continue
        if str(status.get("verdict") or "") == "PASS":
            continue
        published_utc = _parse_gmt(post.get("date_gmt"))
        if published_utc is None:
            log.warning("글 %s번 발행 시각(%r)을 읽지 못해 색인 요청 후보에서 제외", pid, post.get("date_gmt"))
            continue
        if (now_utc - published_utc) < MIN_AGE:
            continue
        if _recently_listed(listed, pid, today_date):
            continue
        candidates.append((published_utc, _as_int(post.get("id")), post))

    candidates.sort(key=lambda item: (item[0], item[1]))
    picked = [item[2] for item in candidates]

    pruned = _prune_listed(listed, today_date)

    if not picked:
        _save(data_dir, {"done": today, "tries": tries_now, "listed": pruned})
        return f"후보 0편(조회 {total}편, 실패 {failed}편)"

    message, shown = build_message(picked)
    if not shown:
        _save(data_dir, {"done": today, "tries": tries_now, "listed": pruned})
        return f"후보 0편(조회 {total}편, 실패 {failed}편)"

    deps.telegram.send_text(message)

    for post in shown:
        pruned[str(post["id"])] = today
    _save(data_dir, {"done": today, "tries": tries_now, "listed": pruned})
    return f"{len(shown)}편 전송(조회 {total}편, 실패 {failed}편)"
