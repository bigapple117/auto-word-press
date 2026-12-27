import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from src import digest, login_watch
from src.clip_upload import ClipConnectError, ClipLoginRequired
from src.youtube_upload import YouTubeError, YouTubeLoginRequired, YouTubeNotSentError

KST = ZoneInfo("Asia/Seoul")


def _dt(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=KST)


def test_daily_check_once_after_8am_kst_silent_on_ok(tmp_path):
    probes, sent = [], []

    def probe():
        probes.append(1)

    # KST 8시 이전에는 확인하지 않음
    assert login_watch.check_if_due(tmp_path, "youtube", probe, sent.append, 3, now=_dt(27, 7, 59)) is True
    assert probes == [] and sent == []

    # KST 8시 이후 첫 확인 때 1회만 확인, 성공이면 알림 없음
    assert login_watch.check_if_due(tmp_path, "youtube", probe, sent.append, 3, now=_dt(27, 8, 0)) is True
    assert len(probes) == 1 and sent == []

    # 같은 날 다시 불러도 재확인 안 함
    assert login_watch.check_if_due(tmp_path, "youtube", probe, sent.append, 3, now=_dt(27, 15, 0)) is True
    assert len(probes) == 1

    # 다음 날 KST 8시 이후 다시 1회 확인
    assert login_watch.check_if_due(tmp_path, "youtube", probe, sent.append, 3, now=_dt(28, 8, 5)) is True
    assert len(probes) == 2 and sent == []


def test_youtube_expired_alert_retry_10m_daily_digest_and_recovery(tmp_path):
    sent = []
    state = {"expired": True}
    calls = []

    def probe():
        calls.append(1)
        if state["expired"]:
            raise YouTubeLoginRequired("유튜브 로그인이 풀림")

    # 1) 풀림 감지 -> False 반환 + 1회 알림
    assert login_watch.check_if_due(tmp_path, "youtube", probe, sent.append, 4, now=_dt(27, 8, 10)) is False
    assert len(calls) == 1 and len(sent) == 1
    assert "Claude에게 '유튜브 다시 로그인'이라고 말해 주세요" in sent[0]
    assert "자동으로 이어서 올립니다" in sent[0]

    # 2) 9분 뒤 -> 재확인 안 함, 추가 알림 없음
    assert login_watch.check_if_due(tmp_path, "youtube", probe, sent.append, 4, now=_dt(27, 8, 19)) is False
    assert len(calls) == 1 and len(sent) == 1

    # 3) 10분 뒤 -> 재확인, 여전히 풀려 있음, 같은 날이라 요약·알림 추가 없음
    assert login_watch.check_if_due(tmp_path, "youtube", probe, sent.append, 4, now=_dt(27, 8, 20)) is False
    assert len(calls) == 2 and len(sent) == 1
    assert not (tmp_path / digest.FILE).exists()

    # 4) 다음 날 확인 -> 하루 요약에 1줄만 추가
    assert login_watch.check_if_due(tmp_path, "youtube", probe, sent.append, 5, now=_dt(28, 0, 5)) is False
    assert login_watch.check_if_due(tmp_path, "youtube", probe, sent.append, 5, now=_dt(28, 0, 20)) is False
    items = json.loads((tmp_path / digest.FILE).read_text(encoding="utf-8"))["items"]
    assert len(items) == 1 and "아직 로그인이 풀려 있어 영상 5편이 밀려 있습니다" in items[0]
    assert len(sent) == 1

    # 5) 다시 로그인 성공 -> 정상 전환 + 복구 알림 1회
    state["expired"] = False
    assert login_watch.check_if_due(tmp_path, "youtube", probe, sent.append, 5, now=_dt(28, 0, 35)) is True
    assert len(sent) == 2
    assert "다시 로그인된 것을 확인했습니다" in sent[1] and "밀린 영상 5편" in sent[1]
    assert login_watch.is_ok(tmp_path, "youtube") is True


def test_clip_expired_alert_and_recheck_window_8_to_22_every_60m(tmp_path):
    sent = []
    calls = []

    def probe():
        calls.append(1)
        raise ClipLoginRequired("로그인 풀림", sent=False)

    assert login_watch.check_if_due(tmp_path, "clip", probe, sent.append, 2, now=_dt(27, 21, 10)) is False
    assert len(calls) == 1 and len(sent) == 1
    assert "에이서 원격 화면의 클립용 크롬에서 네이버에 다시 로그인해 주세요" in sent[0]
    assert "자동으로 이어서 올립니다" in sent[0]

    # 22시 이후에는 60분이 지나도 클립 재확인 안 함
    assert login_watch.check_if_due(tmp_path, "clip", probe, sent.append, 2, now=_dt(27, 22, 15)) is False
    assert login_watch.check_if_due(tmp_path, "clip", probe, sent.append, 2, now=_dt(28, 7, 55)) is False
    assert len(calls) == 1

    # 다음 날 KST 8시 -> 재확인 + 하루 요약 1줄
    assert login_watch.check_if_due(tmp_path, "clip", probe, sent.append, 2, now=_dt(28, 8, 0)) is False
    assert len(calls) == 2
    items = json.loads((tmp_path / digest.FILE).read_text(encoding="utf-8"))["items"]
    assert len(items) == 1 and "네이버 클립" in items[0] and "영상 2편이 밀려 있습니다" in items[0]

    # 59분 뒤 미호출, 60분 뒤 호출
    assert login_watch.check_if_due(tmp_path, "clip", probe, sent.append, 2, now=_dt(28, 8, 59)) is False
    assert len(calls) == 2
    assert login_watch.check_if_due(tmp_path, "clip", probe, sent.append, 2, now=_dt(28, 9, 0)) is False
    assert len(calls) == 3


def test_failed_alert_send_is_retried_on_next_check(tmp_path):
    sent = []
    fail_send = {"on": True}

    def send(text):
        if fail_send["on"]:
            raise RuntimeError("텔레그램 전송 실패")
        sent.append(text)

    def probe():
        raise YouTubeNotSentError("풀림", login_required=True)

    # 첫 알림 실패 -> notified_at 비어 있음
    assert login_watch.check_if_due(tmp_path, "youtube", probe, send, 1, now=_dt(27, 8, 10)) is False
    assert sent == []
    saved = json.loads((tmp_path / login_watch.FILE).read_text(encoding="utf-8"))
    assert saved["youtube"]["ok"] is False and saved["youtube"]["notified_at"] is None

    # 다음 확인 때 전송 성공 -> 이후 재전송 안 함
    fail_send["on"] = False
    assert login_watch.check_if_due(tmp_path, "youtube", probe, send, 1, now=_dt(27, 8, 11)) is False
    assert len(sent) == 1
    assert login_watch.check_if_due(tmp_path, "youtube", probe, send, 1, now=_dt(27, 8, 12)) is False
    assert len(sent) == 1


def test_connection_errors_do_not_mark_expired_or_block_upload(tmp_path):
    sent = []
    calls = []

    def clip_conn_err():
        calls.append(1)
        raise ClipConnectError("에이서 꺼짐")

    # 정상 상태에서 연결 오류 -> True(업로드 안 막음), 알림 없음, 1시간 뒤 재확인
    assert login_watch.check_if_due(tmp_path, "clip", clip_conn_err, sent.append, 2, now=_dt(27, 8, 0)) is True
    assert login_watch.is_ok(tmp_path, "clip") is True and sent == [] and len(calls) == 1
    assert login_watch.check_if_due(tmp_path, "clip", clip_conn_err, sent.append, 2, now=_dt(27, 8, 59)) is True
    assert len(calls) == 1
    assert login_watch.check_if_due(tmp_path, "clip", clip_conn_err, sent.append, 2, now=_dt(27, 9, 0)) is True
    assert len(calls) == 2 and sent == []

    # 유튜브 비-로그인 오류도 정상 유지
    yt_calls = []

    def yt_temp_err():
        yt_calls.append(1)
        raise YouTubeError("일시적 서버 오류")

    assert login_watch.check_if_due(tmp_path, "youtube", yt_temp_err, sent.append, 1, now=_dt(27, 8, 0)) is True
    assert login_watch.is_ok(tmp_path, "youtube") is True and sent == []

    # 풀린 상태에서 연결 오류 -> ok=False 유지, 1시간 뒤 재확인
    login_watch.mark_expired(tmp_path, "youtube", sent.append, now=_dt(27, 10, 0))
    yt_calls.clear()
    t1 = _dt(27, 10, 15)
    assert login_watch.check_if_due(tmp_path, "youtube", yt_temp_err, sent.append, 1, now=t1) is False
    assert len(yt_calls) == 1 and login_watch.is_ok(tmp_path, "youtube") is False
    assert login_watch.check_if_due(tmp_path, "youtube", yt_temp_err, sent.append, 1, now=t1 + timedelta(minutes=30)) is False
    assert len(yt_calls) == 1
    assert login_watch.check_if_due(tmp_path, "youtube", yt_temp_err, sent.append, 1, now=t1 + timedelta(hours=1)) is False
    assert len(yt_calls) == 2


def test_corrupt_state_file_resets_to_ok(tmp_path):
    (tmp_path / login_watch.FILE).write_text("{broken json", encoding="utf-8")
    assert login_watch.is_ok(tmp_path, "youtube") is True
    called = []
    assert login_watch.check_if_due(tmp_path, "youtube", lambda: called.append(1), lambda _: None, 0, now=_dt(27, 9, 0)) is True
    assert len(called) == 1
    saved = json.loads((tmp_path / login_watch.FILE).read_text(encoding="utf-8"))
    assert saved["youtube"]["ok"] is True


def test_concurrent_service_updates_do_not_clobber_each_other(tmp_path):
    def worker(svc: str):
        for i in range(10):
            login_watch.check_if_due(tmp_path, svc, lambda: None, lambda _: None, 0, now=_dt(27, 8, i))

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(worker, "youtube")
        f2 = pool.submit(worker, "clip")
        f1.result()
        f2.result()

    saved = json.loads((tmp_path / login_watch.FILE).read_text(encoding="utf-8"))
    assert saved["youtube"]["ok"] is True and saved["clip"]["ok"] is True
