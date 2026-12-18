"""Gemini 계정 오류 일시정지·재시작·오래 멈춘 글 확인(api_pause, 2026-12-05)."""
from datetime import datetime, timedelta, timezone

import pytest
from google.genai import errors as genai_errors

from src import api_pause, db
from src import orchestrator as orch_mod
from src.pipeline import PipelineError
from src.telegram_notifier import StaleAction, TelegramNotifier
from tests.test_orchestrator import env  # noqa: F401 - pytest 준비물


def spend_cap():
    return genai_errors.ClientError(403, {"error": {"code": 403, "status": "PERMISSION_DENIED",
                                                    "message": "Spend cap breached"}})


def test_is_account_block_kinds():
    assert api_pause.is_account_block(spend_cap())
    assert api_pause.is_account_block(genai_errors.ClientError(401, {"error": {"message": "unauth"}}))
    assert api_pause.is_account_block(genai_errors.ClientError(400, {"error": {"message": "API key not valid"}}))
    assert not api_pause.is_account_block(genai_errors.ClientError(400, {"error": {"message": "bad request"}}))
    assert not api_pause.is_account_block(genai_errors.ServerError(503, {"error": {"message": "busy"}}))
    assert api_pause.is_account_block(PipelineError("공식 자료 없음: Gemini 대신 읽기 사용 불가(403)"))
    try:
        try:
            raise spend_cap()
        except Exception as e:
            raise RuntimeError("감싼 오류") from e
    except RuntimeError as wrapped:
        assert api_pause.is_account_block(wrapped)
    assert not api_pause.is_account_block(RuntimeError("보통 실패"))


def test_stale_and_found_changes():
    now = datetime(2026, 12, 10, tzinfo=timezone.utc)
    assert api_pause.stale((now - timedelta(days=8)).isoformat(), now)
    assert not api_pause.stale((now - timedelta(days=2)).isoformat(), now)
    assert not api_pause.stale(None, now)
    lines, failed = api_pause.found_changes({"recent_changes": {"confirmed": [{"change": "지급액 인상", "date": "2026-12-01"}],
                                                                "pending": [{"change": "내년 기준 변경 예고"}]},
                                             "errors": []})
    assert len(lines) == 2 and not failed
    assert api_pause.found_changes({"errors": ["최근 변경 판정 실패: X"]}) == ([], True)


def test_pause_state_reminders(tmp_path):
    st = api_pause.PauseState(tmp_path)
    t0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert st.start("403", 5, t0) is True
    assert st.start("403", 6, t0) is False                       # 두 번째부터 알림 없음
    assert st.due_reminder(t0 + timedelta(hours=1)) is None
    assert st.due_reminder(t0 + timedelta(hours=api_pause.REMIND_HOURS + 1))
    assert st.due_reminder(t0 + timedelta(hours=api_pause.REMIND_HOURS + 2)) is None
    assert st.mark_resumed() is True and st.mark_resumed() is False
    st.clear()
    assert st.load() is None


def test_stale_callback_roundtrip():
    tg = TelegramNotifier("123:SECRET", 1, session=object())
    data = tg.stale_callback("k", 12, "0a1b2c3d")
    assert tg.parse_stale_callback(data) == (12, "keep", "0a1b2c3d")
    assert tg.parse_stale_callback(data[:-1] + ("0" if data[-1] != "0" else "1")) is None
    assert TelegramNotifier("999:OTHER", 1, session=object()).parse_stale_callback(data) is None


def _block_generate(svc, state):
    real = svc.generator.generate

    def generate(*a, **kw):
        if state["blocked"]:
            raise spend_cap()
        return real(*a, **kw)
    svc.generator.generate = generate
    svc.generator.probe = lambda: (_ for _ in ()).throw(spend_cap()) if state["blocked"] else None


def test_account_error_pauses_then_resumes_oldest_first(env):  # noqa: F811
    orch, svc, conn, _ = env
    now = [1000.0]
    orch.clock = lambda: now[0]
    state = {"blocked": True}
    _block_generate(svc, state)
    a, b = db.create_job(conn, "A"), db.create_job(conn, "B")
    assert orch.run_once() == a
    job = db.get_job(conn, a)
    assert job["status"] == "queued" and job["checkpoint"]["paused_at"] and "일시정지" in job["error"]
    assert sum("[일시정지]" in t for t in svc.telegram.texts) == 1
    assert orch.run_once() is None and db.get_job(conn, b)["status"] == "queued"     # 다음 글도 건드리지 않음
    now[0] += api_pause.PAUSE_CHECK_SECONDS + 1
    assert orch.run_once() is None                                                   # 확인 요청도 막힘
    assert not any("] 실패:" in t for t in svc.telegram.texts)
    state["blocked"] = False
    now[0] += api_pause.PAUSE_CHECK_SECONDS + 1
    assert orch.run_once() == a                                                      # 먼저 멈춘 글부터
    assert db.get_job(conn, a)["status"] == "awaiting_approval"
    assert sum("[다시 시작]" in t for t in svc.telegram.texts) == 1
    assert orch.pause.load() is None
    assert orch.run_once() == b


def test_pause_survives_restart(env):  # noqa: F811
    orch, svc, conn, _ = env
    state = {"blocked": True}
    _block_generate(svc, state)
    db.create_job(conn, "A")
    orch.run_once()
    fresh = orch_mod.Orchestrator(conn, svc)
    fresh.clock = lambda: 0.0
    fresh._next_probe = 0.0
    assert fresh.run_once() is None                                                  # 새 실행기도 멈춤 유지


def test_probe_ok_but_writing_blocked_stays_paused_quietly(env):  # noqa: F811
    orch, svc, conn, _ = env
    now = [1000.0]
    orch.clock = lambda: now[0]
    state = {"blocked": True}
    _block_generate(svc, state)
    svc.generator.probe = lambda: None                                               # 확인 요청은 통과
    a = db.create_job(conn, "A")
    orch.run_once()
    for _ in range(3):
        now[0] += api_pause.PAUSE_CHECK_SECONDS + 1
        assert orch.run_once() == a and db.get_job(conn, a)["status"] == "queued"
    assert sum("[다시 시작]" in t for t in svc.telegram.texts) == 1
    assert sum("[일시정지]" in t for t in svc.telegram.texts) == 1


def _stale_job(conn, topic, days=8):
    job_id = db.create_job(conn, topic)
    paused = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    db.save_checkpoint(conn, job_id, "paused_at", paused)
    return job_id


def _with_changes(monkeypatch, recent, errors=()):
    real = orch_mod.gather_sources

    def gather(svc, topic, must_read=(), given=()):
        g = real(svc, topic, must_read, given)
        return {**g, "recent_changes": recent, "errors": list(g["errors"]) + list(errors)}
    monkeypatch.setattr(orch_mod, "gather_sources", gather)


def _add_question(svc):
    svc.telegram.questions = []

    def send_stale_question(job_id, topic, days, changes, failed):
        nonce = f"{len(svc.telegram.questions) + 1:08x}"
        svc.telegram.questions.append((job_id, days, list(changes), failed, nonce))
        return nonce
    svc.telegram.send_stale_question = send_stale_question


def test_stale_without_changes_continues_silently(env, monkeypatch):  # noqa: F811
    orch, svc, conn, _ = env
    _add_question(svc)
    _with_changes(monkeypatch, {"confirmed": [], "pending": []})
    job_id = _stale_job(conn, "A")
    orch.run_once()
    assert db.get_job(conn, job_id)["status"] == "awaiting_approval" and not svc.telegram.questions


def test_recent_job_skips_check(env, monkeypatch):  # noqa: F811
    orch, svc, conn, _ = env
    _add_question(svc)
    _with_changes(monkeypatch, {"confirmed": [{"change": "인상"}]})
    job_id = _stale_job(conn, "A", days=2)
    orch.run_once()
    assert db.get_job(conn, job_id)["status"] == "awaiting_approval" and not svc.telegram.questions


@pytest.mark.parametrize("choice,status", [("keep", "awaiting_approval"), ("later", "failed"), ("cancel", "canceled")])
def test_stale_with_changes_asks_and_buttons(env, monkeypatch, choice, status):  # noqa: F811
    orch, svc, conn, _ = env
    _add_question(svc)
    _with_changes(monkeypatch, {"confirmed": [{"change": "지급액 인상", "date": "2026-12-01"}]})
    a = _stale_job(conn, "A")
    b = db.create_job(conn, "B")
    assert orch.run_once() == a
    job = db.get_job(conn, a)
    assert job["status"] == "queued" and job["checkpoint"]["stale_hold"]["nonce"] == "00000001"
    assert svc.telegram.questions[0][2] and "지급액 인상" in svc.telegram.questions[0][2][0]
    assert orch.run_once() == b                                                      # 묻는 동안 다음 글은 진행
    assert db.get_job(conn, b)["status"] == "awaiting_approval"
    assert orch.run_once() is None                                                   # 답 기다리는 글은 안 가져감
    assert "지난 질문" in orch.handle_stale(StaleAction(a, choice, "deadbeef", "cb", 7))
    assert orch.handle_stale(StaleAction(a, choice, "00000001", "cb", 7))
    assert svc.telegram.done[-1][0] == 7
    if choice == "keep":
        assert orch.run_once() == a and len(svc.telegram.questions) == 1          # 다시 묻지 않음
    assert db.get_job(conn, a)["status"] == status


def test_check_failure_also_asks_and_reminds(env, monkeypatch):  # noqa: F811
    orch, svc, conn, _ = env
    _add_question(svc)
    _with_changes(monkeypatch, {}, errors=["최근 변경 판정 실패: ModelBusyError"])
    a = _stale_job(conn, "A")
    orch.run_once()
    assert svc.telegram.questions[0][3] is True
    hold = db.get_job(conn, a)["checkpoint"]["stale_hold"]
    old = (datetime.now(timezone.utc) - timedelta(hours=api_pause.REMIND_HOURS + 1)).isoformat()
    db.save_checkpoint(conn, a, "stale_hold", {**hold, "asked": old})
    orch._next_hold_check = 0.0
    orch.run_once()
    assert len(svc.telegram.questions) == 2
    assert db.get_job(conn, a)["checkpoint"]["stale_hold"]["nonce"] == "00000002"   # 예전 버튼은 무효


def test_stale_question_send_failure_does_not_fail_job(env, monkeypatch):  # noqa: F811
    orch, svc, conn, _ = env
    _with_changes(monkeypatch, {"confirmed": [{"change": "인상"}]})
    svc.telegram.send_stale_question = lambda *a: (_ for _ in ()).throw(RuntimeError("텔레그램 끊김"))
    a = _stale_job(conn, "A")
    orch.run_once()
    assert db.get_job(conn, a)["status"] == "queued"
    _add_question(svc)
    orch.run_once()
    assert svc.telegram.questions and svc.telegram.questions[0][0] == a


def test_jobs_waiting_during_pause_also_get_checked(env, monkeypatch):  # noqa: F811
    # 리뷰 지적: 멈춘 동안 대기열에서 기다리기만 한 글(B)도 오래 멈췄으면 확인해야 한다
    orch, svc, conn, _ = env
    _add_question(svc)
    state = {"blocked": True}
    _block_generate(svc, state)
    a, b = db.create_job(conn, "A"), db.create_job(conn, "B")
    orch.run_once()
    old = (datetime.now(timezone.utc) - timedelta(days=9)).isoformat(timespec="seconds")
    orch.pause._save({**orch.pause.load(), "since": old})
    db.save_checkpoint(conn, a, "paused_at", old)
    db.clear_checkpoint(conn, a, ("gathered",))      # 실제로는 9일 전 자료라 기한(24시간)이 지나 새로 모음
    conn.execute("UPDATE jobs SET created_at = ? WHERE id IN (?, ?)", (old, a, b))
    state["blocked"] = False
    _with_changes(monkeypatch, {"confirmed": [{"change": "인상"}]})
    orch._next_probe = 0.0
    assert orch.run_once() == a and orch.run_once() == b
    assert [q[0] for q in svc.telegram.questions] == [a, b]


def test_probe_network_error_keeps_pause(env):  # noqa: F811
    orch, svc, conn, _ = env
    now = [1000.0]
    orch.clock = lambda: now[0]
    state = {"blocked": True}
    _block_generate(svc, state)
    a = db.create_job(conn, "A")
    orch.run_once()
    svc.generator.probe = lambda: (_ for _ in ()).throw(ConnectionError("네트워크 끊김"))
    now[0] += api_pause.PAUSE_CHECK_SECONDS + 1
    assert orch.run_once() is None and orch.pause.load() and db.get_job(conn, a)["status"] == "queued"
    now[0] += orch_mod.PROBE_RETRY_SECONDS + 1
    state["blocked"] = False
    svc.generator.probe = lambda: None
    assert orch.run_once() == a and db.get_job(conn, a)["status"] == "awaiting_approval"


def test_reminder_does_not_overwrite_answer(env, monkeypatch):  # noqa: F811
    orch, svc, conn, _ = env
    _add_question(svc)
    _with_changes(monkeypatch, {"confirmed": [{"change": "인상"}]})
    a = _stale_job(conn, "A")
    orch.run_once()
    hold = db.get_job(conn, a)["checkpoint"]["stale_hold"]
    old = (datetime.now(timezone.utc) - timedelta(hours=api_pause.REMIND_HOURS + 1)).isoformat()
    db.save_checkpoint(conn, a, "stale_hold", {**hold, "asked": old})
    real = svc.telegram.send_stale_question

    def send_and_answer(*args):            # 다시 묻는 사이 예전 버튼으로 '그대로 쓰기'
        assert db.resolve_hold(conn, a, hold["nonce"], "keep")
        return real(*args)
    svc.telegram.send_stale_question = send_and_answer
    orch._next_hold_check = 0.0
    orch._remind_holds()
    assert "stale_hold" not in db.get_job(conn, a)["checkpoint"]


def test_second_pause_rechecks_after_stale_ok():
    import tempfile
    from pathlib import Path
    conn = db.connect(Path(tempfile.mkdtemp()) / "j.sqlite3")
    a = db.create_job(conn, "A")
    db.claim_next(conn)
    db.save_checkpoint(conn, a, "paused_at", "2026-11-01T00:00:00+00:00")
    db.save_checkpoint(conn, a, "stale_ok", {"at": "x", "by": "auto"})
    assert db.requeue_paused(conn, a, "멈춤", "2026-12-05T00:00:00+00:00")
    cp = db.get_job(conn, a)["checkpoint"]
    assert "stale_ok" not in cp and cp["paused_at"] == "2026-12-05T00:00:00+00:00"
