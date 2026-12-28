import json
import logging
import threading
import time as time_mod
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from src import index_requests, orchestrator
from src.config import Settings

KST = ZoneInfo("Asia/Seoul")
BASE = "https://jalcheck.com"


def _kst(day: int, hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, second, tzinfo=KST)


def _post(
    post_id: int,
    *,
    published: datetime,
    title: str | None = None,
    slug: str | None = None,
) -> dict:
    gmt = published.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    return {
        "id": post_id,
        "link": f"{BASE}/{slug or f'post-{post_id}'}/",
        "title": title if title is not None else f"글 제목 {post_id}",
        "date_gmt": gmt,
        "modified_gmt": gmt,
    }


def _status(
    verdict: str = "NEUTRAL",
    *,
    robots: str = "ALLOWED",
    indexing: str = "INDEXING_ALLOWED",
) -> dict:
    return {
        "inspectionResult": {
            "indexStatusResult": {
                "verdict": verdict,
                "robotsTxtState": robots,
                "indexingState": indexing,
            }
        }
    }


class FakeResp:
    def __init__(self, data: dict, status_code: int = 200):
        self._data = data
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> dict:
        return self._data


class FakeSession:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[tuple[str, dict, float]] = []
        self._lock = threading.Lock()
        self.closed = False

    def post(self, url: str, json: dict, timeout: float):
        with self._lock:
            self.calls.append((url, json, timeout))
        return self._handler(json["inspectionUrl"])

    def close(self) -> None:
        self.closed = True


class FakeWP:
    def __init__(self, posts: list[dict]):
        self.posts = posts
        self.calls = 0

    def list_published_posts(self) -> list[dict]:
        self.calls += 1
        return list(self.posts)


class FakeTelegram:
    def __init__(self, fail: bool = False):
        self.texts: list[str] = []
        self.fail = fail

    def send_text(self, text: str) -> int:
        if self.fail:
            raise RuntimeError("텔레그램 전송 실패")
        self.texts.append(text)
        return len(self.texts)


def _deps(tmp_path: Path, posts: list[dict], handler, *, telegram: FakeTelegram | None = None):
    settings = Settings(wp_base_url=BASE, data_dir=tmp_path, google_service_account_file="sa.json")
    wp = FakeWP(posts)
    tg = telegram or FakeTelegram()
    session = FakeSession(handler)
    deps = index_requests.Deps(wp=wp, telegram=tg, settings=settings, session=session, sleep=lambda _: None)
    return deps, wp, tg, session


def _read_state(tmp_path: Path) -> dict:
    return json.loads((tmp_path / index_requests.FILE).read_text(encoding="utf-8"))


# ---------- 시간·조건 시험 ----------

def test_before_9am_kst_does_nothing(tmp_path):
    now = _kst(28, 8, 59, 59)
    posts = [_post(1, published=now - timedelta(days=10))]
    deps, wp, tg, session = _deps(tmp_path, posts, lambda url: FakeResp(_status("NEUTRAL")))

    assert index_requests.run_if_due(deps, now=now) is None
    assert wp.calls == 0
    assert session.calls == []
    assert tg.texts == []
    assert not (tmp_path / index_requests.FILE).exists()


def test_excludes_posts_younger_than_72_hours(tmp_path):
    now = _kst(28, 9, 0)
    posts = [
        _post(1, published=now - timedelta(hours=71, minutes=59), title="아직 3일 미만"),
        _post(2, published=now - timedelta(hours=72), title="딱 3일 지난 글"),
    ]
    deps, _, tg, session = _deps(tmp_path, posts, lambda url: FakeResp(_status("NEUTRAL")))

    note = index_requests.run_if_due(deps, now=now)
    assert note and "1편 전송" in note
    assert len(tg.texts) == 1
    assert "딱 3일 지난 글" in tg.texts[0]
    assert "아직 3일 미만" not in tg.texts[0]
    assert {c[1]["inspectionUrl"] for c in session.calls} == {f"{BASE}/post-1/", f"{BASE}/post-2/"}


def test_excludes_pass_verdict_and_checks_api_payload(tmp_path):
    now = _kst(28, 9, 5)
    posts = [
        _post(1, published=now - timedelta(days=10), title="이미 색인된 글"),
        _post(2, published=now - timedelta(days=9), title="아직 미색인 글"),
        _post(3, published=now - timedelta(days=8), title="실패 판정 글"),
    ]
    verdicts = {
        f"{BASE}/post-1/": _status("PASS"),
        f"{BASE}/post-2/": _status("NEUTRAL"),
        f"{BASE}/post-3/": _status("FAIL"),
    }
    deps, _, tg, session = _deps(tmp_path, posts, lambda url: FakeResp(verdicts[url]))

    index_requests.run_if_due(deps, now=now)
    assert len(tg.texts) == 1
    msg = tg.texts[0]
    assert msg.startswith("[구글 색인 요청할 글] 2편\n")
    assert "이미 색인된 글" not in msg
    assert "아직 미색인 글" in msg and "실패 판정 글" in msg

    assert len(session.calls) == 3
    for url, payload, timeout in session.calls:
        assert url == index_requests.API_URL
        assert payload["siteUrl"] == BASE + "/"
        assert payload["languageCode"] == "ko"
        assert timeout == 60


def test_excludes_recently_listed_within_14_days_and_prunes_30_days(tmp_path):
    now = _kst(28, 9, 0)
    # 13일 전(12-15)은 제외, 14일 전(12-14)은 다시 포함, 31일 전(11-27)은 정리
    (tmp_path / index_requests.FILE).write_text(json.dumps({
        "done": "2026-12-27",
        "tries": {},
        "listed": {
            "1": "2026-12-15",      # 13일 전 -> 제외
            "2": "2026-12-14",      # 14일 전 -> 다시 포함
            "99": "2026-11-27",     # 31일 전 -> 삭제 대상
            "98": "2026-11-28",     # 30일 전 -> 유지
        },
    }), encoding="utf-8")
    posts = [
        _post(1, published=now - timedelta(days=40), title="13일 전 보낸 글"),
        _post(2, published=now - timedelta(days=39), title="14일 전 보낸 글"),
    ]
    deps, _, tg, session = _deps(tmp_path, posts, lambda url: FakeResp(_status("NEUTRAL")))

    index_requests.run_if_due(deps, now=now)
    assert {c[1]["inspectionUrl"] for c in session.calls} == {f"{BASE}/post-1/", f"{BASE}/post-2/"}
    assert len(tg.texts) == 1
    assert "14일 전 보낸 글" in tg.texts[0]
    assert "13일 전 보낸 글" not in tg.texts[0]

    state = _read_state(tmp_path)
    assert state["done"] == "2026-12-28"
    assert state["listed"]["1"] == "2026-12-15"
    assert state["listed"]["2"] == "2026-12-28"
    assert state["listed"]["98"] == "2026-11-28"
    assert "99" not in state["listed"]


def test_limits_to_10_sorted_oldest_first_and_message_format(tmp_path):
    now = _kst(28, 9, 0)
    # 발행일을 섞어 넣어도 가장 오래된 글부터 10편만
    posts = [_post(i, published=now - timedelta(days=3 + i), title=f"후보 글 {i}") for i in range(1, 16)]
    deps, _, tg, session = _deps(tmp_path, posts, lambda url: FakeResp(_status("NEUTRAL")))

    index_requests.run_if_due(deps, now=now)
    assert len(session.calls) == 15
    assert len(tg.texts) == 1
    msg = tg.texts[0]
    lines = msg.splitlines()
    assert lines[0] == "[구글 색인 요청할 글] 10편"
    assert "색인 생성 요청" in msg and "하루 약 10편" in msg
    assert lines[-1] == "여기 나온 글은 2주 동안 다시 보내지 않습니다."
    assert len(msg) < 4096

    # 가장 오래된 15번(18일 전)부터 6번(9일 전)까지 순서대로 10편
    expected_ids = list(range(15, 5, -1))
    for idx, pid in enumerate(expected_ids, 1):
        assert f"{idx}. 후보 글 {pid}\n{BASE}/post-{pid}/" in msg
    for pid in range(1, 6):
        assert f"{BASE}/post-{pid}/" not in msg
        assert f"후보 글 {pid}\n" not in msg

    state = _read_state(tmp_path)
    assert set(state["listed"].keys()) == {str(pid) for pid in expected_ids}


def test_zero_candidates_does_not_send_and_marks_done(tmp_path):
    now = _kst(28, 9, 0)
    posts = [_post(1, published=now - timedelta(days=10))]
    deps, wp, tg, _ = _deps(tmp_path, posts, lambda url: FakeResp(_status("PASS")))

    note = index_requests.run_if_due(deps, now=now)
    assert note and "후보 0편" in note
    assert tg.texts == []
    assert _read_state(tmp_path)["done"] == "2026-12-28"

    # 같은 날 다시 불러도 재실행 안 함
    assert index_requests.run_if_due(deps, now=_kst(28, 15, 0)) is None
    assert wp.calls == 1


def test_excludes_failed_lookups_and_retries_up_to_2_times(tmp_path):
    now = _kst(28, 9, 0)
    posts = [
        _post(1, published=now - timedelta(days=10), title="계속 실패 글"),
        _post(2, published=now - timedelta(days=9), title="재시도 성공 글"),
        _post(3, published=now - timedelta(days=8), title="바로 성공 글"),
    ]
    attempts: dict[str, int] = {}
    lock = threading.Lock()

    def handler(url: str):
        with lock:
            attempts[url] = attempts.get(url, 0) + 1
            n = attempts[url]
        if url.endswith("/post-1/"):
            raise RuntimeError("타임아웃")
        if url.endswith("/post-2/") and n < 3:
            return FakeResp({}, status_code=500)
        return FakeResp(_status("NEUTRAL"))

    deps, _, tg, _ = _deps(tmp_path, posts, handler)
    index_requests.run_if_due(deps, now=now)

    assert attempts[f"{BASE}/post-1/"] == 3   # 첫 시도 + 최대 2번 재시도
    assert attempts[f"{BASE}/post-2/"] == 3   # 3번째 시도에 성공
    assert attempts[f"{BASE}/post-3/"] == 1
    assert len(tg.texts) == 1
    assert "계속 실패 글" not in tg.texts[0]
    assert "재시도 성공 글" in tg.texts[0] and "바로 성공 글" in tg.texts[0]

    # 2/4(정확히 절반) 실패는 절반 '초과'가 아니므로 성공한 글만 보낸다
    tmp2 = tmp_path / "half"
    posts_half = [_post(i, published=now - timedelta(days=10 + i)) for i in range(1, 5)]

    def fail_two(url: str):
        if url.endswith(("/post-1/", "/post-2/")):
            raise RuntimeError("일부 실패")
        return FakeResp(_status("NEUTRAL"))

    deps_h, _, tg_h, _ = _deps(tmp2, posts_half, fail_two)
    note_h = index_requests.run_if_due(deps_h, now=now)
    assert note_h and "2편 전송" in note_h
    assert len(tg_h.texts) == 1
    assert f"{BASE}/post-3/" in tg_h.texts[0] and f"{BASE}/post-4/" in tg_h.texts[0]
    assert f"{BASE}/post-1/" not in tg_h.texts[0] and f"{BASE}/post-2/" not in tg_h.texts[0]


def test_more_than_half_failed_retries_after_1h_up_to_3_times_across_restarts(tmp_path):
    posts = [_post(i, published=_kst(28, 9, 0) - timedelta(days=10 + i)) for i in range(1, 5)]

    def always_fail_three(url: str):
        if not url.endswith("/post-4/"):
            raise RuntimeError("API 장애")
        return FakeResp(_status("NEUTRAL"))

    # 1회차(09:00): 3/4 실패(> 절반) -> 미전송, tries 기록
    deps1, _, tg1, _ = _deps(tmp_path, posts, always_fail_three)
    assert index_requests.run_if_due(deps1, now=_kst(28, 9, 0)) is None
    assert tg1.texts == []
    state = _read_state(tmp_path)
    assert state["done"] == ""
    assert state["tries"]["count"] == 1

    # 59분 뒤(재시작 시뮬레이션: 새 Deps) -> 아무것도 안 함
    deps2, wp2, tg2, _ = _deps(tmp_path, posts, always_fail_three)
    assert index_requests.run_if_due(deps2, now=_kst(28, 9, 59)) is None
    assert wp2.calls == 0

    # 2회차(10:00, 재시작 후 이어짐) -> 다시 3/4 실패
    assert index_requests.run_if_due(deps2, now=_kst(28, 10, 0)) is None
    assert wp2.calls == 1
    assert _read_state(tmp_path)["tries"]["count"] == 2

    # 3회차(11:00) -> 마지막 시도 실패
    deps3, wp3, _, _ = _deps(tmp_path, posts, always_fail_three)
    assert index_requests.run_if_due(deps3, now=_kst(28, 11, 0)) is None
    assert wp3.calls == 1
    assert _read_state(tmp_path)["tries"]["count"] == 3

    # 4회차(12:00) -> 하루 최대 3번 도달, 더 이상 시도 안 함
    deps4, wp4, tg4, _ = _deps(tmp_path, posts, lambda url: FakeResp(_status("NEUTRAL")))
    assert index_requests.run_if_due(deps4, now=_kst(28, 12, 0)) is None
    assert wp4.calls == 0 and tg4.texts == []

    # 다음 날(12-29 09:00) -> 새 날이므로 정상 실행
    note = index_requests.run_if_due(deps4, now=_kst(29, 9, 0))
    assert note and "4편 전송" in note
    assert len(tg4.texts) == 1


def test_send_failure_does_not_record_listed_or_done(tmp_path):
    now = _kst(28, 9, 0)
    posts = [_post(1, published=now - timedelta(days=10))]
    tg = FakeTelegram(fail=True)
    deps, _, _, _ = _deps(tmp_path, posts, lambda url: FakeResp(_status("NEUTRAL")), telegram=tg)

    with pytest.raises(RuntimeError, match="텔레그램 전송 실패"):
        index_requests.run_if_due(deps, now=now)

    state = _read_state(tmp_path)
    assert state["done"] != "2026-12-28"
    assert state["listed"] == {}
    assert state["tries"]["count"] == 1

    # 1시간 뒤 전송이 복구되면 정상 전송 후 기록
    tg.fail = False
    note = index_requests.run_if_due(deps, now=_kst(28, 10, 0))
    assert note and "1편 전송" in note
    assert len(tg.texts) == 1
    state2 = _read_state(tmp_path)
    assert state2["done"] == "2026-12-28"
    assert state2["listed"] == {"1": "2026-12-28"}


def test_corrupted_state_file_treated_as_empty(tmp_path):
    (tmp_path / index_requests.FILE).write_text("{깨진 json", encoding="utf-8")
    now = _kst(28, 9, 0)
    posts = [_post(1, published=now - timedelta(days=10))]
    deps, _, tg, _ = _deps(tmp_path, posts, lambda url: FakeResp(_status("NEUTRAL")))

    note = index_requests.run_if_due(deps, now=now)
    assert note and "1편 전송" in note
    assert len(tg.texts) == 1
    assert _read_state(tmp_path)["done"] == "2026-12-28"


def test_excludes_robots_and_noindex_with_warning(tmp_path, caplog):
    now = _kst(28, 9, 0)
    posts = [
        _post(1, published=now - timedelta(days=12), title="robots 차단 글"),
        _post(2, published=now - timedelta(days=11), title="noindex 메타 차단 글"),
        _post(3, published=now - timedelta(days=10), title="noindex 헤더 차단 글"),
        _post(4, published=now - timedelta(days=9), title="정상 후보 글"),
    ]
    responses = {
        f"{BASE}/post-1/": _status("FAIL", robots="DISALLOWED", indexing="INDEXING_ALLOWED"),
        f"{BASE}/post-2/": _status("FAIL", robots="ALLOWED", indexing="BLOCKED_BY_META_TAG"),
        f"{BASE}/post-3/": _status("FAIL", robots="ALLOWED", indexing="BLOCKED_BY_HTTP_HEADER"),
        f"{BASE}/post-4/": _status("NEUTRAL", robots="ALLOWED", indexing="INDEXING_ALLOWED"),
    }
    deps, _, tg, _ = _deps(tmp_path, posts, lambda url: FakeResp(responses[url]))

    with caplog.at_level(logging.WARNING, logger="src.index_requests"):
        index_requests.run_if_due(deps, now=now)

    assert len(tg.texts) == 1
    assert "정상 후보 글" in tg.texts[0]
    for blocked in ("robots 차단 글", "noindex 메타 차단 글", "noindex 헤더 차단 글"):
        assert blocked not in tg.texts[0]
    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 3
    assert any("글 1번" in w and "DISALLOWED" in w for w in warnings)
    assert any("글 2번" in w and "BLOCKED_BY_META_TAG" in w for w in warnings)
    assert any("글 3번" in w and "BLOCKED_BY_HTTP_HEADER" in w for w in warnings)


def test_no_duplicate_send_same_day_after_restart(tmp_path):
    now = _kst(28, 9, 10)
    posts = [_post(1, published=now - timedelta(days=10))]
    deps1, _, tg1, _ = _deps(tmp_path, posts, lambda url: FakeResp(_status("NEUTRAL")))
    assert index_requests.run_if_due(deps1, now=now) is not None
    assert len(tg1.texts) == 1

    # 재시작 뒤 같은 날 다른 시각(새 Deps) -> 중복 발송 없음
    deps2, wp2, tg2, session2 = _deps(tmp_path, posts, lambda url: FakeResp(_status("NEUTRAL")))
    assert index_requests.run_if_due(deps2, now=_kst(28, 18, 30)) is None
    assert wp2.calls == 0 and session2.calls == [] and tg2.texts == []


def test_title_html_entities_and_long_message_fit_limit(tmp_path):
    now = _kst(28, 9, 0)
    posts = [
        _post(1, published=now - timedelta(days=15), title="2026년 &#8211; 청년 &amp; 신혼 <지원금> 안내"),
    ]
    deps, _, tg, _ = _deps(tmp_path, posts, lambda url: FakeResp(_status("NEUTRAL")))
    index_requests.run_if_due(deps, now=now)
    assert "2026년 – 청년 & 신혼 <지원금> 안내" in tg.texts[0]
    assert "&#8211;" not in tg.texts[0] and "&amp;" not in tg.texts[0]

    # URL이 매우 긴 글 10편도 4096자 안에 맞게 잘리고 실제 보낸 글만 listed에 기록
    tmp2 = tmp_path / "long"
    long_posts = [
        _post(i, published=now - timedelta(days=20 - i), title=f"긴 주소 글 {i}", slug="a" * 600 + f"-{i}")
        for i in range(1, 11)
    ]
    deps_long, _, tg_long, _ = _deps(tmp2, long_posts, lambda url: FakeResp(_status("NEUTRAL")))
    index_requests.run_if_due(deps_long, now=now)
    assert len(tg_long.texts) == 1
    assert len(tg_long.texts[0]) <= 4000
    assert tg_long.texts[0].endswith(index_requests.FOOTER)
    listed = _read_state(tmp2)["listed"]
    assert 1 <= len(listed) < 10
    assert tg_long.texts[0].startswith(f"[구글 색인 요청할 글] {len(listed)}편\n")


def test_missing_or_empty_verdict_retried_and_excluded(tmp_path):
    now = _kst(28, 9, 0)
    posts = [
        _post(1, published=now - timedelta(days=12), title="빈 응답 글"),
        _post(2, published=now - timedelta(days=11), title="정상 미색인 글"),
        _post(3, published=now - timedelta(days=10), title="정상 색인 글"),
    ]
    attempts: dict[str, int] = {}
    lock = threading.Lock()

    def handler(url: str):
        with lock:
            attempts[url] = attempts.get(url, 0) + 1
        if url.endswith("/post-1/"):
            return FakeResp({"inspectionResult": {"indexStatusResult": {}}})
        if url.endswith("/post-3/"):
            return FakeResp(_status("PASS"))
        return FakeResp(_status("NEUTRAL"))

    deps, _, tg, _ = _deps(tmp_path, posts, handler)
    index_requests.run_if_due(deps, now=now)
    assert attempts[f"{BASE}/post-1/"] == 3
    assert len(tg.texts) == 1
    assert "정상 미색인 글" in tg.texts[0]
    assert "빈 응답 글" not in tg.texts[0]


def test_tries_saved_before_inspection_survives_mid_run_crash(tmp_path):
    now = _kst(28, 9, 0)
    posts = [_post(1, published=now - timedelta(days=10))]
    seen_during_inspect: list[dict] = []

    def crash_mid_inspect(url: str):
        seen_during_inspect.append(_read_state(tmp_path))
        raise BaseException("강제 종료 시뮬레이션")

    deps, _, _, _ = _deps(tmp_path, posts, crash_mid_inspect)
    with pytest.raises(BaseException, match="강제 종료"):
        index_requests.run_if_due(deps, now=now)

    assert len(seen_during_inspect) == 1
    assert seen_during_inspect[0]["tries"]["count"] == 1
    assert seen_during_inspect[0]["done"] == ""

    # 재시작 직후(30분 뒤)는 1시간 대기 때문에 재시도하지 않음
    deps2, wp2, tg2, _ = _deps(tmp_path, posts, lambda url: FakeResp(_status("NEUTRAL")))
    assert index_requests.run_if_due(deps2, now=_kst(28, 9, 30)) is None
    assert wp2.calls == 0 and tg2.texts == []


def test_oversized_single_url_skipped_with_warning_not_truncated(tmp_path, caplog):
    now = _kst(28, 9, 0)
    posts = [
        _post(1, published=now - timedelta(days=15), title="너무 긴 주소 글", slug="x" * 4000),
        _post(2, published=now - timedelta(days=10), title="정상 길이 글", slug="normal-post"),
    ]
    deps, _, tg, _ = _deps(tmp_path, posts, lambda url: FakeResp(_status("NEUTRAL")))

    with caplog.at_level(logging.WARNING, logger="src.index_requests"):
        note = index_requests.run_if_due(deps, now=now)

    assert note and "1편 전송" in note
    assert len(tg.texts) == 1
    assert tg.texts[0].startswith("[구글 색인 요청할 글] 1편\n")
    assert f"{BASE}/normal-post/" in tg.texts[0]
    assert "너무 긴 주소 글" not in tg.texts[0]
    assert _read_state(tmp_path)["listed"] == {"2": "2026-12-28"}
    assert any("글 1번" in r.message and "건너뜀" in r.message for r in caplog.records)

    # 모든 후보가 단독으로 길이 제한을 넘으면 보내지 않고 listed도 비워 둔 채 done만 기록
    tmp2 = tmp_path / "all_too_long"
    only_long = [_post(1, published=now - timedelta(days=15), title="단독 초과", slug="y" * 4000)]
    deps2, _, tg2, _ = _deps(tmp2, only_long, lambda url: FakeResp(_status("NEUTRAL")))
    note2 = index_requests.run_if_due(deps2, now=now)
    assert note2 and "후보 0편" in note2
    assert tg2.texts == []
    state2 = _read_state(tmp2)
    assert state2["done"] == "2026-12-28" and state2["listed"] == {}


def test_default_session_uses_search_console_and_closes(tmp_path, monkeypatch):
    now = _kst(28, 9, 0)
    posts = [_post(i, published=now - timedelta(days=10 + i)) for i in range(1, 4)]
    created: list[FakeSession] = []

    def fake_from_settings(settings):
        s = FakeSession(lambda url: FakeResp(_status("NEUTRAL")))
        created.append(s)
        return SimpleNamespace(session=s)

    monkeypatch.setattr(index_requests.SearchConsole, "from_settings", staticmethod(fake_from_settings))
    settings = Settings(wp_base_url=BASE, data_dir=tmp_path, google_service_account_file="sa.json")
    tg = FakeTelegram()
    deps = index_requests.Deps(wp=FakeWP(posts), telegram=tg, settings=settings, sleep=lambda _: None)

    note = index_requests.run_if_due(deps, now=now)
    assert note and "3편 전송" in note
    assert len(created) >= 1
    assert all(s.closed for s in created)


# ---------- orchestrator 연결 시험 ----------

def _minimal_services(tmp_path: Path, sa_file: str):
    settings = Settings(
        wp_base_url=BASE,
        data_dir=tmp_path,
        google_service_account_file=sa_file,
        credit_gate=False,
    )
    tg = SimpleNamespace(
        send_text=lambda text: 1,
        poll_decisions=lambda offset, wait_seconds=25: ([], offset),
        bottom_lacks_next=lambda *a, **kw: False,
    )
    return SimpleNamespace(
        settings=settings,
        wp=FakeWP([]),
        telegram=tg,
        generator=SimpleNamespace(),
        search=SimpleNamespace(),
        youtube=None,
        clip=None,
    )


def test_orchestrator_skips_thread_without_service_account(tmp_path, monkeypatch):
    svc = _minimal_services(tmp_path, sa_file="")
    called = []
    monkeypatch.setattr(index_requests, "CHECK_SECONDS", 0.01)
    monkeypatch.setattr(index_requests, "run_if_due", lambda deps: called.append(1))
    monkeypatch.setattr(orchestrator, "IDLE_SECONDS", 0.02)
    monkeypatch.setattr(orchestrator, "BOTTOM_CHECK_SECONDS", 60)
    monkeypatch.setattr(orchestrator.topic_service, "CHECK_SECONDS", 60)
    monkeypatch.setattr(orchestrator.daily_guard, "CHECK_SECONDS", 60)
    monkeypatch.setattr(orchestrator.freshness, "CHECK_SECONDS", 60)
    monkeypatch.setattr(orchestrator.source_watch, "CHECK_SECONDS", 60)
    monkeypatch.setattr(orchestrator.relay_watch, "CHECK_SECONDS", 60)
    monkeypatch.setattr(orchestrator.DailyGuard, "run_if_due", lambda self: None)
    monkeypatch.setattr(orchestrator.DailyGuard, "apply_refreshes", lambda self: None)
    monkeypatch.setattr(orchestrator.digest, "send_if_due", lambda *a, **kw: False)

    stop = threading.Event()
    svc.telegram.poll_decisions = lambda offset, wait_seconds=25: (stop.wait(0.05), ([], offset))[1]
    worker = threading.Thread(target=orchestrator.run_forever, args=(svc, stop))
    worker.start()
    try:
        time_mod.sleep(0.1)
        names = [t.name for t in threading.enumerate()]
    finally:
        stop.set()
        worker.join(timeout=5)

    assert "index-requests" not in names
    assert called == []


def test_orchestrator_runs_index_requests_thread_even_when_credit_blocked_and_swallows_errors(
    tmp_path, monkeypatch, caplog
):
    # credit_gate가 바닥(exhausted)이어도 Gemini를 안 쓰므로 index-requests 스레드는 정상 실행
    (tmp_path / "credit_gate.json").write_text(json.dumps({"status": "exhausted"}), encoding="utf-8")
    svc = _minimal_services(tmp_path, sa_file="sa.json")
    svc.settings = Settings(
        wp_base_url=BASE,
        data_dir=tmp_path,
        google_service_account_file="sa.json",
        credit_gate=True,
    )
    calls = []
    seen_thread: list[tuple[str, bool]] = []
    done_evt = threading.Event()

    def fake_run(deps):
        t = threading.current_thread()
        seen_thread.append((t.name, t.daemon))
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("일시 오류")
        done_evt.set()
        return "후보 0편"

    monkeypatch.setattr(index_requests, "CHECK_SECONDS", 0.01)
    monkeypatch.setattr(index_requests, "run_if_due", fake_run)
    monkeypatch.setattr(orchestrator, "IDLE_SECONDS", 0.02)
    monkeypatch.setattr(orchestrator, "BOTTOM_CHECK_SECONDS", 60)
    monkeypatch.setattr(orchestrator.credit_gate, "CHECK_SECONDS", 60)
    monkeypatch.setattr(orchestrator.credit_gate, "check", lambda deps: None)
    monkeypatch.setattr(orchestrator.topic_service, "CHECK_SECONDS", 60)
    monkeypatch.setattr(orchestrator.daily_guard, "CHECK_SECONDS", 60)
    monkeypatch.setattr(orchestrator.freshness, "CHECK_SECONDS", 60)
    monkeypatch.setattr(orchestrator.source_watch, "CHECK_SECONDS", 60)
    monkeypatch.setattr(orchestrator.relay_watch, "CHECK_SECONDS", 60)
    monkeypatch.setattr(orchestrator.DailyGuard, "run_if_due", lambda self: None)
    monkeypatch.setattr(orchestrator.DailyGuard, "apply_refreshes", lambda self: None)
    monkeypatch.setattr(orchestrator.digest, "send_if_due", lambda *a, **kw: False)

    stop = threading.Event()
    svc.telegram.poll_decisions = lambda offset, wait_seconds=25: (stop.wait(0.05), ([], offset))[1]
    worker = threading.Thread(target=orchestrator.run_forever, args=(svc, stop))
    with caplog.at_level(logging.ERROR, logger="src.orchestrator"):
        worker.start()
        try:
            assert done_evt.wait(timeout=3.0)
        finally:
            stop.set()
            worker.join(timeout=5)

    assert ("index-requests", True) in seen_thread
    assert len(calls) >= 2
    assert any("구글 색인 요청 오류" in r.message for r in caplog.records)
def test_retry_interval_counts_from_end_of_slow_inspection(tmp_path, monkeypatch):
    now = _kst(28, 9, 0)
    clock = iter([1000.0, 1000.0 + 50 * 60])
    monkeypatch.setattr(index_requests, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    posts = [_post(1, published=now - timedelta(days=10))]
    deps, _, tg, _ = _deps(tmp_path, posts, lambda url: FakeResp({}, 500))

    assert index_requests.run_if_due(deps, now=now) is None
    assert _read_state(tmp_path)["tries"] == {
        "day": "2026-12-28", "count": 1, "last_at": "2026-12-28T09:50:00+09:00"}
    assert tg.texts == []


def test_eleventh_post_sent_when_first_ten_are_too_long(tmp_path):
    now = _kst(28, 9, 0)
    posts = [_post(i, published=now - timedelta(days=40 - i), slug=f"{i}-" + "x" * 4000) for i in range(1, 11)]
    posts.append(_post(11, published=now - timedelta(days=5)))
    deps, _, tg, _ = _deps(tmp_path, posts, lambda url: FakeResp(_status("NEUTRAL")))

    index_requests.run_if_due(deps, now=now)
    assert len(tg.texts) == 1 and f"{BASE}/post-11/" in tg.texts[0]
    assert _read_state(tmp_path)["listed"] == {"11": "2026-12-28"}


def test_blocked_but_indexed_post_still_warns(tmp_path, caplog):
    now = _kst(28, 9, 0)
    posts = [_post(1, published=now - timedelta(days=10))]
    deps, _, tg, _ = _deps(tmp_path, posts, lambda url: FakeResp(_status("PASS", robots="DISALLOWED")))

    with caplog.at_level(logging.WARNING, logger="src.index_requests"):
        index_requests.run_if_due(deps, now=now)
    assert tg.texts == []
    assert any("차단" in r.getMessage() for r in caplog.records)
