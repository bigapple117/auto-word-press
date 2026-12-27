from datetime import datetime, timezone

import pytest

from src import db, digest, news_gate, self_fix
from src.ai_generator import FactReport, GenerationResult, ModelBusyError
from src.content_schema import MasterContent
from src.daily_guard import KST, DailyGuard, auto_hold
from src.news_gate import Checker, Verdict
from src.orchestrator import BUSY_WAIT_SECONDS, FIX_HELD_SECONDS
from src.source_fetcher import Source
from src.telegram_notifier import Decision as TgDecision
from tests.test_content import good_data
from tests.test_news_gate import checker, cp as news_cp, origin
from tests.test_orchestrator import env  # noqa: F401 - 실행기 가짜 환경 재사용


def _two_host_sources():
    return [
        Source("S1", "https://www.molit.go.kr/a", "안내", "자료1 " * 50),
        Source("S2", "https://www.bokjiro.go.kr/b", "신청", "자료2 " * 50),
    ]


def _digest_items(svc):
    return digest._load(svc.settings.data_dir).get("items") or []


# ---------- news_gate codes / self_fix.decide 단위 ----------

def test_news_gate_codes_and_update_note(tmp_path):
    conn = db.connect(tmp_path / "g.db")
    now = datetime(2026, 12, 27, 3, 0, tzinfo=timezone.utc)

    g1 = news_gate.evaluate(conn, "주제", news_cp(
        sources=[{"url": "https://www.molit.go.kr/a", "via": "direct"}],
        warnings=["자료에서 못 찾은 숫자: 30만 원"],
        field="주거",
    ), checker()[0], now)
    assert g1["ok"] is False and set(g1["codes"]) == {"hosts", "figures", "field"}

    g2 = news_gate.evaluate(conn, "주제", news_cp(), checker(codex_fail=True, gemini_fail=True)[0], now)
    assert g2["codes"] == ["ai_failed"]

    g3 = news_gate.evaluate(conn, "주제", news_cp(),
                            checker(Verdict(exists=False, open_now=False, needs_update=False, reason="민간"))[0], now)
    assert g3["codes"] == ["not_exists"]

    g4 = news_gate.evaluate(conn, "주제", news_cp(),
                            checker(Verdict(exists=True, open_now=False, needs_update=False, reason="마감"))[0], now)
    assert g4["codes"] == ["not_open"]

    g5 = news_gate.evaluate(conn, "주제", news_cp(),
                            checker(Verdict(exists=True, open_now=True, needs_update=True,
                                            update_note="2026년 30만 원(https://www.molit.go.kr/new)", reason="운영 중"))[0], now)
    assert g5["codes"] == ["needs_update"] and g5["update_note"] == "2026년 30만 원(https://www.molit.go.kr/new)"


def test_decide_ignores_old_news_gate_without_codes():
    cp = {**news_cp(), "news_gate": {"ok": False, "reasons": ["옛 기록"]}}
    called = []
    dec = self_fix.decide(cp, lambda: called.append(1) or [])
    assert dec.action == "pass" and called == []


def test_decide_urls_keep_both_new_and_existing_when_hosts():
    cp = {
        **news_cp(sources=[{"id": "S1", "url": "https://www.molit.go.kr/a", "via": "direct"}]),
        "news_gate": {
            "ok": False,
            "codes": ["hosts", "needs_update"],
            "hosts": ["molit.go.kr"],
            "update_note": "새 안내 https://www.gov.kr/guide1 및 https://www.gov.kr/guide2",
        },
        "self_fix": {"count": 0, "urls": ["https://www.korea.kr/old"]},
    }
    dec = self_fix.decide(cp, lambda: ["https://www.bokjiro.go.kr/p1", "https://www.nhis.or.kr/p2"])
    assert dec.action == "fix" and len(dec.urls) == 4
    assert "https://www.bokjiro.go.kr/p1" in dec.urls
    assert "https://www.molit.go.kr/a" in dec.urls
    assert any("새 안내" in c for c in dec.checks)


# ---------- 글쓰기 중 스스로 고치기 ----------

def test_fact_hold_rewrites_once_and_passes_before_tts_video(env):  # noqa: F811
    orch, svc, conn, calls = env
    seen_checks = []
    real_gen = svc.generator.generate

    def generate(topic, sources, seconds, news=(), checks=(), recent_titles=(), keep_title=None):
        seen_checks.append(list(checks))
        return real_gen(topic, sources, seconds, news=news, checks=checks,
                        recent_titles=recent_titles, keep_title=keep_title)

    def fact_check(topic, sources, seconds, result):
        hold = svc.generator.calls == 1
        return (result, FactReport(hold=hold, remaining=["근거 없는 지원금 50만 원"] if hold else []))

    svc.generator.generate = generate
    svc.generator.fact_check = fact_check
    job_id = db.create_job(conn, "근로장려금 신청 자격")
    assert orch.run_once() == job_id

    job = db.get_job(conn, job_id)
    assert job["status"] == "awaiting_approval"
    assert svc.generator.calls == 2
    assert calls["tts"] == 1 and calls["render"] == 1        # 통과 뒤 1번만 제작
    assert seen_checks[0] == []
    assert any("근거 없는 지원금 50만 원" in c for c in seen_checks[1])
    assert any(f"작업 {job_id}번" in m and "스스로 고친 뒤 통과" in m for m in _digest_items(svc))


def test_two_fix_failures_shelve_quietly_after_three_writes(env):  # noqa: F811
    orch, svc, conn, calls = env
    svc.generator.hold_topics = {"불통과 주제"}
    job_id = db.create_job(conn, "불통과 주제")
    assert orch.run_once() == job_id

    job = db.get_job(conn, job_id)
    assert job["status"] == "failed" and job["checkpoint"].get("shelved")
    assert svc.generator.calls == 3                           # 초안 1 + 재작성 2
    assert calls["tts"] == 0 and calls["render"] == 0         # 제작 비용 0
    assert svc.telegram.requests == []                        # 승인 요청 없음
    assert not any("] 실패:" in t for t in svc.telegram.texts)  # 실패 알림 없음
    assert any(f"작업 {job_id}번" in m and "보관했습니다" in m for m in _digest_items(svc))


def test_not_open_shelves_immediately_without_rewrite(env):  # noqa: F811
    orch, svc, conn, calls = env
    svc.fetch = lambda urls, max_sources=4, fallback=None: (_two_host_sources(), [])
    orch.news_checker = checker(Verdict(exists=True, open_now=False, needs_update=False, reason="10월 마감"))[0]
    job_id = db.create_job(conn, "청년 이사비 지원", checkpoint={"topic_origin": origin()})
    orch.run_once()

    job = db.get_job(conn, job_id)
    assert job["status"] == "failed" and job["checkpoint"].get("shelved")
    assert svc.generator.calls == 1 and calls["tts"] == 0 and svc.telegram.requests == []
    assert "10월 마감" in job["error"]


def test_hosts_shortage_fetches_new_url_and_passes(env):  # noqa: F811
    orch, svc, conn, calls = env
    queries = []

    def find_urls(search, q):
        queries.append(q)
        if "국토교통부" in q:
            return ["https://www.bokjiro.go.kr/", "https://www.bokjiro.go.kr/guide/1"]
        return ["https://www.nts.go.kr/a"]

    def fetch(urls, max_sources=4, fallback=None):
        out = [Source(f"S{i}", u, f"제목 {i}", "자료 " * 50) for i, u in enumerate(urls[:max_sources], 1)]
        return out, []

    svc.find_urls = find_urls
    svc.fetch = fetch
    orch.news_checker = checker()[0]
    job_id = db.create_job(conn, "청년 이사비 지원 신청", checkpoint={"topic_origin": origin()})
    orch.run_once()

    job = db.get_job(conn, job_id)
    assert job["status"] == "awaiting_approval" and job["checkpoint"]["news_gate"]["ok"] is True
    assert svc.generator.calls == 2 and calls["tts"] == 1
    assert any("청년 이사비 지원 국토교통부" == q for q in queries)


def test_hosts_shortage_without_extra_url_shelves(env):  # noqa: F811
    orch, svc, conn, calls = env
    # 기본 env.find_urls는 nts.go.kr만 돌려주므로 새 호스트가 없다
    job_id = db.create_job(conn, "청년 이사비 지원 신청", checkpoint={"topic_origin": origin()})
    orch.run_once()

    job = db.get_job(conn, job_id)
    assert job["status"] == "failed" and job["checkpoint"].get("shelved")
    assert "공식 자료를 더 찾지 못함" in job["error"]
    assert svc.generator.calls == 1 and calls["tts"] == 0 and svc.telegram.requests == []


def test_field_only_and_ai_failed_go_to_approval_without_fix(env):  # noqa: F811
    orch, svc, conn, _ = env
    svc.fetch = lambda urls, max_sources=4, fallback=None: (_two_host_sources(), [])
    # 1) field만 걸림
    j_field = db.create_job(conn, "주거 지원", checkpoint={"topic_origin": origin(field="주거")})
    orch.run_once()
    assert db.get_job(conn, j_field)["status"] == "awaiting_approval"
    assert db.get_job(conn, j_field)["checkpoint"]["news_gate"]["codes"] == ["field"]
    assert svc.generator.calls == 1

    # 2) ai_failed만 걸림
    orch.news_checker = checker(codex_fail=True, gemini_fail=True)[0]
    j_ai = db.create_job(conn, "기본 분야 지원", checkpoint={"topic_origin": origin()})
    orch.run_once()
    assert db.get_job(conn, j_ai)["status"] == "awaiting_approval"
    assert db.get_job(conn, j_ai)["checkpoint"]["news_gate"]["codes"] == ["ai_failed"]
    assert svc.generator.calls == 2


def test_skips_manual_given_and_refresh_jobs(env):  # noqa: F811
    orch, svc, conn, _ = env
    svc.generator.hold_topics = {"수동", "직접자료", "갱신"}
    j_manual = db.create_job(conn, "수동", checkpoint={"manual_publish": True})
    j_given = db.create_job(conn, "직접자료", checkpoint={
        "given_sources": [{"url": "https://example.com/a", "title": "t", "text": "본문"}]
    })
    j_refresh = db.create_job(conn, "갱신", mode="blog", source_ref="refresh:80:2026-12-27T00:00:00",
                              checkpoint={"target": {"post_id": 80, "link": "https://jalcheck.com/80/", "title": "원래 제목"}})
    for _ in range(3):
        orch.run_once()
    for jid in (j_manual, j_given, j_refresh):
        job = db.get_job(conn, jid)
        assert job["status"] == "awaiting_approval" and "self_fix" not in job["checkpoint"]
    assert svc.generator.calls == 3


def test_model_busy_during_rewrite_requeues_as_before(env):  # noqa: F811
    orch, svc, conn, _ = env
    now = [1000.0]
    orch.clock = lambda: now[0]
    svc.generator.hold_topics = {"바쁜 주제"}
    real_gen = svc.generator.generate
    state = {"calls": 0}

    def generate(*a, **kw):
        state["calls"] += 1
        if state["calls"] == 2:
            raise ModelBusyError("503")
        return real_gen(*a, **kw)

    svc.generator.generate = generate
    job_id = db.create_job(conn, "바쁜 주제")
    orch.run_once()
    job = db.get_job(conn, job_id)
    assert job["status"] == "queued" and "자동 재시도" in job["error"]
    assert job["checkpoint"]["self_fix"]["count"] == 1
    assert "shelved" not in job["checkpoint"]
    # 쉬는 시간 뒤 다시 시도하면 이어서 진행
    svc.generator.hold_topics = set()
    now[0] += BUSY_WAIT_SECONDS + 1
    orch.run_once()
    assert db.get_job(conn, job_id)["status"] == "awaiting_approval"


def test_non_busy_error_during_rewrite_shelves_quietly(env):  # noqa: F811
    orch, svc, conn, _ = env
    svc.generator.hold_topics = {"오류 주제"}
    real_gen = svc.generator.generate
    state = {"calls": 0}

    def generate(*a, **kw):
        state["calls"] += 1
        if state["calls"] == 2:
            raise RuntimeError("자료 파싱 실패")
        return real_gen(*a, **kw)

    svc.generator.generate = generate
    job_id = db.create_job(conn, "오류 주제")
    orch.run_once()
    job = db.get_job(conn, job_id)
    assert job["status"] == "failed" and job["checkpoint"].get("shelved")
    assert "다시 쓰지 못함" in job["error"]
    assert not any("] 실패:" in t for t in svc.telegram.texts)


# ---------- 승인 대기 보류 글 처리 (fix_held) ----------

def test_fix_held_requeues_invalidates_old_button_and_clears_media(env):  # noqa: F811
    orch, svc, conn, _ = env
    now = [1000.0]
    orch.clock = lambda: now[0]

    job_id = db.create_job(conn, "대기 보류 글")
    orch.run_once()
    job = db.get_job(conn, job_id)
    old_nonce = job["checkpoint"]["approval"]["nonce"]
    assert job["checkpoint"]["draft"].get("print")

    # 승인 대기 상태가 된 뒤 사실 확인 보류가 생겼다고 가정
    content = job["checkpoint"]["content"]
    content["fact_check"] = {"hold": True, "remaining": ["확인 안 된 문장"], "fixed": 0, "failed": False}
    db.save_checkpoint(conn, job_id, "content", content)

    # 대기열이 비어 run_once가 fix_held를 실행 → 대기열로 이동, 옛 버튼 무효
    assert orch.run_once() is None
    queued = db.get_job(conn, job_id)
    assert queued["status"] == "queued"
    assert queued["checkpoint"]["self_fix"]["clear_media"] is True
    assert queued["checkpoint"]["self_fix"]["held_day"] == datetime.now(KST).date().isoformat()
    assert "지난 승인 요청" in orch.handle_decision(TgDecision(job_id, "publish", old_nonce, "cb", 1))
    assert any("스스로 고치는 중" in note for _, note in svc.telegram.done)

    # 다시 쓰기 실행 시 새 임시 글 직전에 예전 사진 삭제 후 clear_media=False
    assert orch.run_once() == job_id
    done = db.get_job(conn, job_id)
    assert done["status"] == "awaiting_approval"
    assert svc.wp.deleted_media == [job_id]
    assert done["checkpoint"]["self_fix"]["clear_media"] is False


def test_fix_held_does_not_overwrite_human_edited_draft(env):  # noqa: F811
    orch, svc, conn, _ = env
    now = [1000.0]
    orch.clock = lambda: now[0]

    job_id = db.create_job(conn, "사람이 고친 글")
    orch.run_once()
    job = db.get_job(conn, job_id)
    content = job["checkpoint"]["content"]
    content["fact_check"] = {"hold": True, "remaining": ["문장"], "fixed": 0, "failed": False}
    db.save_checkpoint(conn, job_id, "content", content)
    svc.wp.edited = {job["post_id"]: "<p>사람이 직접 고친 본문</p>"}

    assert orch.fix_held() is None
    after = db.get_job(conn, job_id)
    assert after["status"] == "awaiting_approval"
    assert after["checkpoint"]["self_fix"]["edited"] is True
    assert not self_fix.applies(after)


def test_fix_held_respects_daily_limit_and_interval(env):  # noqa: F811
    orch, svc, conn, _ = env
    now = [1000.0]
    orch.clock = lambda: now[0]

    ids = [db.create_job(conn, f"글 {i}") for i in range(3)]
    for _ in ids:
        orch.run_once()
    for jid in ids:
        content = db.get_job(conn, jid)["checkpoint"]["content"]
        content["fact_check"] = {"hold": True, "remaining": ["문장"], "fixed": 0, "failed": False}
        db.save_checkpoint(conn, jid, "content", content)

    # 첫 호출: 가장 오래된 1편만
    assert orch.fix_held() == ids[0]
    assert db.get_job(conn, ids[0])["status"] == "queued"
    assert db.get_job(conn, ids[1])["status"] == "awaiting_approval"

    # 10분 안에는 다시 안 돌림
    now[0] += FIX_HELD_SECONDS - 1
    assert orch.fix_held() is None

    # 10분 뒤 두 번째 편 처리 (HELD_PER_DAY=2 도달)
    now[0] += 2
    assert orch.fix_held() == ids[1]
    assert db.get_job(conn, ids[1])["status"] == "queued"

    # 또 10분 뒤에는 하루 한도 때문에 세 번째 편은 건드리지 않음
    now[0] += FIX_HELD_SECONDS + 1
    assert orch.fix_held() is None
    assert db.get_job(conn, ids[2])["status"] == "awaiting_approval"


# ---------- db 원자성 ----------

def test_restart_content_and_shelve_check_status_and_nonce(env):  # noqa: F811
    orch, svc, conn, _ = env
    job_id = db.create_job(conn, "주제")
    orch.run_once()
    before = db.get_job(conn, job_id)
    nonce = before["checkpoint"]["approval"]["nonce"]

    # 상태·승인 번호 불일치 시 아무것도 안 바꿈
    assert db.restart_content(conn, job_id, {"count": 1}, "generating") is False
    assert db.restart_content(conn, job_id, {"count": 1}, "awaiting_approval", nonce="wrong") is False
    assert db.shelve(conn, job_id, "note", {"from": "awaiting_approval"}, "generating") is False
    assert db.shelve(conn, job_id, "note", {"from": "awaiting_approval"}, "awaiting_approval", nonce="wrong") is False
    assert db.get_job(conn, job_id) == before

    # 조건이 맞으면 shelve 성공, 다른 체크포인트 유지
    assert db.shelve(conn, job_id, "보관함: 이유", {"from": "awaiting_approval"}, "awaiting_approval", nonce=nonce) is True
    shelved = db.get_job(conn, job_id)
    assert shelved["status"] == "failed" and shelved["checkpoint"]["shelved"]["from"] == "awaiting_approval"
    assert "content" in shelved["checkpoint"] and "draft" in shelved["checkpoint"]


# ---------- 보관 글 retry & 자동 발행 제외 ----------

def test_shelved_job_retry_goes_to_approval_and_skips_auto_publish(env, tmp_path):  # noqa: F811
    orch, svc, conn, _ = env
    svc.generator.hold_topics = {"보관 후 복구"}
    job_id = db.create_job(conn, "보관 후 복구")
    orch.run_once()
    assert db.get_job(conn, job_id)["status"] == "failed"
    assert db.get_job(conn, job_id)["checkpoint"].get("shelved")

    # retry(status -> queued): shelved가 남아 있으므로 self_fix 건너뛰고 승인 대기까지 진행
    db.set_status(conn, job_id, "queued")
    orch.run_once()
    job = db.get_job(conn, job_id)
    assert job["status"] == "awaiting_approval" and job["checkpoint"].get("shelved")
    assert auto_hold(job) is True

    # 아침 자동 발행에서 빠짐
    g = DailyGuard(orch, tmp_path / "daily_guard.json")
    assert g.run_if_due(datetime(2026, 12, 28, 8, 0, tzinfo=KST)) == "사실 확인 보류 글만 있음"
    assert svc.wp.published == []
    # 사람이 직접 누르면 발행 가능
    nonce = job["checkpoint"]["approval"]["nonce"]
    assert orch.handle_decision(TgDecision(job_id, "publish", nonce, "cb", 1)) == "발행했습니다"


def test_recheck_news_gate_skips_hold_notice_when_self_fix_applies(env):  # noqa: F811
    orch, svc, conn, _ = env
    svc.fetch = lambda urls, max_sources=4, fallback=None: (_two_host_sources(), [])
    orch.news_checker = checker()[0]
    job_id = db.create_job(conn, "청년 이사비 지원", checkpoint={"topic_origin": origin()})
    orch.run_once()
    db.save_checkpoint(conn, job_id, "news_gate", {"ok": True, "codes": [], "at": "2026-11-20T00:00:00+00:00"})
    orch.news_checker = checker(Verdict(exists=True, open_now=True, needs_update=True,
                                        update_note="금액 변경", reason="운영 중"))[0]
    svc.telegram.texts.clear()
    orch.recheck_news_gate(db.get_job(conn, job_id))
    assert not any("[자동 발행 보류]" in t for t in svc.telegram.texts)
    assert db.get_job(conn, job_id)["checkpoint"]["news_gate"]["codes"] == ["needs_update"]


def test_fix_held_shelves_not_open_and_marks_message(env):  # noqa: F811
    orch, svc, conn, _ = env
    now = [1000.0]
    orch.clock = lambda: now[0]
    svc.fetch = lambda urls, max_sources=4, fallback=None: (_two_host_sources(), [])
    orch.news_checker = checker()[0]
    job_id = db.create_job(conn, "청년 이사비 지원", checkpoint={"topic_origin": origin()})
    orch.run_once()
    db.save_checkpoint(conn, job_id, "news_gate", {
        "ok": False, "codes": ["not_open"], "reasons": ["Codex: 지금 신청 가능한지 확인 안 됨"], "verdict": "마감",
        "at": datetime.now(timezone.utc).isoformat(),
    })
    assert orch.fix_held() == job_id
    job = db.get_job(conn, job_id)
    assert job["status"] == "failed" and job["checkpoint"].get("shelved")
    assert any("보관함" in note for _, note in svc.telegram.done)



def test_rewrite_never_overwrites_draft_edited_while_rewriting(env):  # noqa: F811
    orch, svc, conn, _ = env
    orch.clock = lambda: 1000.0
    job_id = db.create_job(conn, "고치는 사이 수정된 글")
    orch.run_once()
    job = db.get_job(conn, job_id)
    content = job["checkpoint"]["content"]
    content["fact_check"] = {"hold": True, "remaining": ["문장"], "fixed": 0, "failed": False}
    db.save_checkpoint(conn, job_id, "content", content)
    assert orch.fix_held() == job_id
    svc.wp.edited = {job["post_id"]: "<p>고치는 사이 직접 수정</p>"}
    before = dict(svc.wp.drafts)
    orch.run_once()
    after = db.get_job(conn, job_id)
    assert after["status"] == "failed" and after["checkpoint"]["shelved"]
    assert svc.wp.drafts == before and svc.wp.deleted_media == []


def test_photo_delete_failure_stops_and_is_retried(env, monkeypatch):  # noqa: F811
    orch, svc, conn, _ = env
    orch.clock = lambda: 1000.0
    job_id = db.create_job(conn, "사진 삭제 실패 글")
    orch.run_once()
    content = db.get_job(conn, job_id)["checkpoint"]["content"]
    content["fact_check"] = {"hold": True, "remaining": ["문장"], "fixed": 0, "failed": False}
    db.save_checkpoint(conn, job_id, "content", content)
    assert orch.fix_held() == job_id

    def broken(*a, **kw):
        raise RuntimeError("삭제 실패")
    monkeypatch.setattr(svc.wp, "delete_job_media", broken)
    orch.run_once()
    after = db.get_job(conn, job_id)
    assert after["checkpoint"]["self_fix"]["clear_media"] is True and "draft" not in after["checkpoint"]


def test_manual_publish_set_meanwhile_blocks_restart(env):  # noqa: F811
    orch, _, conn, _ = env
    job_id = db.create_job(conn, "직접 발행할 글")
    orch.run_once()
    db.save_checkpoint(conn, job_id, "manual_publish", True)
    assert not db.restart_content(conn, job_id, {"count": 1}, "awaiting_approval")
    assert db.get_job(conn, job_id)["checkpoint"].get("content")
