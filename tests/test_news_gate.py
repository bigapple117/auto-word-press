from datetime import datetime, timezone

import pytest

from src import db, news_gate
from src.daily_guard import KST, DailyGuard, auto_hold
from src.news_gate import Checker, Verdict
from src.topic_finder import load_seeds
from tests.test_orchestrator import env  # noqa: F401 - 실행기 가짜 환경 재사용

NOW = datetime(2026, 11, 23, 3, 0, tzinfo=timezone.utc)


def origin(**kw):
    return {"news": True, "name": "청년 이사비 지원", "query": "청년 이사비 지원 신청", "category": "지원금",
            "scope": "전국", "region": "", "field": "기본", "agency": "국토교통부", "group": "",
            "compare_with": [], "news_titles": ["청년 이사비 지원 신청 시작"], **kw}


def cp(sources=None, warnings=(), **o):
    sources = sources if sources is not None else [
        {"id": "S1", "url": "https://www.molit.go.kr/a", "title": "안내", "text": "본문", "via": "direct"},
        {"id": "S2", "url": "https://www.bokjiro.go.kr/b", "title": "신청", "text": "본문", "via": "gemini"}]
    return {"topic_origin": origin(**o),
            "content": {"content": {"title": "제목"}, "sources": sources, "warnings": list(warnings)}}


def checker(verdict=Verdict(exists=True, open_now=True, needs_update=False, reason="공식 공고 확인"), allowed=True, codex_fail=False,
            gemini_fail=False):
    calls = []

    def codex(prompt):
        calls.append("codex")
        if codex_fail:
            raise RuntimeError("codex 오류")
        return verdict

    def gemini(prompt):
        calls.append("gemini")
        if gemini_fail:
            raise RuntimeError("agy 오류")
        return verdict

    return Checker(lambda: allowed, codex, gemini), calls


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "jobs.db")


def test_origin_and_region_tags():
    assert news_gate.origin({"checkpoint": {}}) is None
    assert news_gate.origin({"topic_origin": {"news": False}}) is None
    assert news_gate.origin(cp())["name"] == "청년 이사비 지원"
    assert news_gate.region_tags(cp()) == []
    assert news_gate.region_tags(cp(scope="광역", region="서울, 경기")) == ["서울", "경기"]


def test_official_hosts_counts_distinct_official_direct_sources_only():
    sources = [{"url": "https://www.molit.go.kr/a", "via": "direct"},
               {"url": "https://molit.go.kr/b", "via": "direct"},          # 같은 사이트
               {"url": "https://news.example.com/x", "via": "direct"},     # 공식 아님
               {"url": "https://www.bokjiro.go.kr/n", "via": "news"},      # 뉴스 인용은 안 셈
               {"url": "https://www.law.go.kr/l", "via": "law"}]           # 법령 조문은 안 셈
    assert news_gate.official_hosts(sources) == ["molit.go.kr"]


def test_passes_when_all_conditions_met(conn):
    ch, calls = checker()
    gate = news_gate.evaluate(conn, "주제", cp(), ch, NOW)
    assert gate["ok"] is True and gate["checked_by"] == "Codex" and calls == ["codex"]
    assert news_gate.approval_line(gate).startswith(news_gate.READY)


@pytest.mark.parametrize("kw, reason", [
    ({"sources": [{"url": "https://www.molit.go.kr/a", "via": "direct"}]}, "공식 사이트 자료 1곳"),
    ({"warnings": ["자료에서 못 찾은 숫자: 30만 원, 1,500만 원"]}, "못 찾은 숫자 2개"),
])
def test_static_failures_skip_ai(conn, kw, reason):
    ch, calls = checker()
    gate = news_gate.evaluate(conn, "주제", cp(**kw), ch, NOW)
    assert gate["ok"] is False and calls == []
    line = news_gate.approval_line(gate)
    assert line.startswith(news_gate.MANUAL) and reason in line and "AI 확인은 생략" in line


def test_new_field_first_article_uses_same_conditions(conn):
    ch, calls = checker()
    gate = news_gate.evaluate(conn, "주제", cp(field="주거"), ch, NOW)   # 새 분야 첫 글도 같은 조건으로 자동 발행
    assert gate["ok"] is True and calls == ["codex"]


def test_codex_blocked_uses_gemini(conn):
    ch, calls = checker(allowed=False)
    gate = news_gate.evaluate(conn, "주제", cp(), ch, NOW)
    assert gate["ok"] is True and gate["checked_by"] == "Gemini" and calls == ["gemini"]


def test_codex_error_falls_back_to_gemini(conn):
    ch, calls = checker(codex_fail=True)
    gate = news_gate.evaluate(conn, "주제", cp(), ch, NOW)
    assert gate["checked_by"] == "Gemini" and calls == ["codex", "gemini"] and gate["ok"] is True


def test_both_ai_fail_goes_manual(conn):
    ch, calls = checker(codex_fail=True, gemini_fail=True)
    gate = news_gate.evaluate(conn, "주제", cp(), ch, NOW)
    assert gate["ok"] is False and "다른 회사 AI 확인 실패" in news_gate.approval_line(gate)


@pytest.mark.parametrize("verdict, reason", [
    (Verdict(exists=False, open_now=False, needs_update=False, reason="민간 상품"), "실제 운영 제도인지"),
    (Verdict(exists=True, open_now=False, needs_update=False, reason="10월 마감"), "지금 신청 가능한지"),
    (Verdict(exists=True, open_now=True, needs_update=True, update_note="1월 1일부터 금액 변경", reason="운영 중"),
     "글 내용 갱신 필요 - 1월 1일부터 금액 변경"),
])
def test_ai_says_no(conn, verdict, reason):
    gate = news_gate.evaluate(conn, "주제", cp(), checker(verdict)[0], NOW)
    line = news_gate.approval_line(gate)
    assert gate["ok"] is False and reason in line and verdict.reason in line


def test_update_note_keeps_source_url_at_the_end(conn):
    url = "https://nhuf.molit.go.kr/FP/FP08/FP0804/FP080402.jsp?article=1"
    v = Verdict(exists=True, open_now=True, needs_update=True, update_note="가" * 400 + f"([공지]({url}))", reason="운영 중")
    assert url in news_gate.evaluate(conn, "주제", cp(), checker(v)[0], NOW)["update_note"]


def test_parse_finds_json_in_text():
    v = news_gate._parse('설명\n{"exists": true, "open_now": false, "needs_update": false, "reason": "마감"}\n끝')
    assert v.exists and not v.open_now
    with pytest.raises(ValueError):                 # 갱신 여부를 답하지 않으면 통과시키지 않는다
        news_gate._parse('{"exists": true, "open_now": true, "reason": "운영 중"}')
    with pytest.raises(ValueError):
        news_gate._parse("JSON 없음")


def test_codex_gate_reads_usage_tool():
    class R:
        def __init__(self, out, code=0):
            self.stdout, self.returncode = out, code
    assert news_gate.codex_allowed(lambda *a, **k: R("허용 10% (상한 50%)")) is True
    assert news_gate.codex_allowed(lambda *a, **k: R("막음 60% (상한 50%)")) is False

    def boom(*a, **k):
        raise OSError("ssh 없음")
    assert news_gate.codex_allowed(boom) is False


def test_hold_and_stale():
    today = {"ok": True, "at": NOW.isoformat()}
    assert news_gate.hold({"checkpoint": {}}) is False                               # 뉴스 주제 아님
    assert news_gate.hold({"checkpoint": cp()}, NOW) is True                         # 판정 기록 없음
    assert news_gate.hold({"checkpoint": {**cp(), "news_gate": {**today, "ok": False}}}, NOW) is True
    assert news_gate.hold({"checkpoint": {**cp(), "news_gate": today}}, NOW) is False
    tomorrow = datetime(2026, 11, 23, 16, 0, tzinfo=timezone.utc)                    # 한국 24일 01시
    assert news_gate.stale(today, tomorrow) is True                                  # 어제 판정은 무효
    assert news_gate.hold({"checkpoint": {**cp(), "news_gate": today}}, tomorrow) is True
    assert news_gate.stale({"at": "깨짐"}) is True
    assert auto_hold({"checkpoint": cp()}) is True


def test_prompt_is_capped_for_command_line():
    long = [{"id": f"S{i}", "url": "https://www.molit.go.kr/" + "a" * 5000, "title": "제" * 20000, "text": "본문"}
            for i in range(5)]
    prompt = news_gate.build_prompt("주제", origin(), {"title": "제목"}, long, "2026-11-23")
    assert len(prompt) <= news_gate.MAX_PROMPT_CHARS and prompt.startswith("너는")


def test_remember_published(tmp_path):
    path = tmp_path / "topic_seeds_news.txt"
    job = {"checkpoint": cp(scope="광역", region="서울", field="주거")}
    assert news_gate.remember_published(path, job) is True
    assert path.read_text().startswith("#")
    seeds = load_seeds(extra=path)
    s = next(s for s in seeds if s.name == "청년 이사비 지원")
    assert (s.scope, s.region, s.field) == ("광역", "서울", "주거")
    assert news_gate.remember_published(path, job) is False                         # 이미 있음
    assert news_gate.remember_published(path, {"checkpoint": cp(name="A 지역별 비교", compare_with=["서울"])}) is False
    assert news_gate.remember_published(path, {"checkpoint": {}}) is False
    assert s.remembered is True                                                     # 다시 고르면 뉴스 주제 조건 적용


def test_seed_line_removes_line_breaking_characters(tmp_path):
    path = tmp_path / "topic_seeds_news.txt"
    job = {"checkpoint": cp(name="이상한\r이름\u2028지원", query="검색|어\x85신청")}
    assert news_gate.remember_published(path, job) is True
    assert any(s.name == "이상한 이름 지원" and s.query == "검색 어 신청" for s in load_seeds(extra=path))


def test_remembered_seed_candidate_keeps_news_origin():
    from src.topic_finder import Seed
    from src.topic_store import origin_of
    sd = Seed("청년 이사비 지원", "청년 이사비 지원 신청", remembered=True, scope="광역", region="서울", field="주거")
    o = origin_of(type("C", (), {"seed": sd})())
    assert o["news"] is True and o["field"] == "주거" and o["region"] == "서울"


def test_official_discovered_origin_goes_through_news_gate_with_official_prompt(conn):
    from src.topic_finder import Seed
    from src.topic_store import origin_of
    sd = Seed("청년이사지원", "청년이사지원", discovered=True, discovered_from="official",
              scope="광역", region="서울시", field="기본", agency="서울시",
              news_titles=("2026년 서울시 청년이사지원 안내",))
    o = origin_of(type("C", (), {"seed": sd})())
    assert o["news"] is True and o["source"] == "official"
    assert news_gate.origin({"checkpoint": {"topic_origin": {"source": "official", "name": "청년이사지원"}}}) is not None
    job_cp = {**cp(), "topic_origin": o}
    assert news_gate.hold({"checkpoint": job_cp}, NOW) is True
    seen_prompts = []
    ch = Checker(lambda: True, lambda p: (seen_prompts.append(p), Verdict(exists=True, open_now=True, needs_update=False, reason="확인"))[1],
                 lambda p: Verdict(exists=True, open_now=True, needs_update=False, reason="확인"))
    gate = news_gate.evaluate(conn, "서울시 청년이사지원 신청 방법", job_cp, ch, NOW)
    assert gate["ok"] is True
    assert "공식 사이트에서 찾은 제도" in seen_prompts[0]
    assert "근거 공식 사이트 제목: 2026년 서울시 청년이사지원 안내" in seen_prompts[0]
    assert "근거 뉴스 제목" not in seen_prompts[0]


# ---------- 실행기·아침 자동 발행 연결 ----------

def test_orchestrator_holds_news_job_and_shows_reason(env, tmp_path):  # noqa: F811
    orch, svc, conn, _ = env
    ch, calls = checker()
    orch.news_checker = ch
    plain = db.create_job(conn, "일반 주제")
    news = db.create_job(conn, "청년 이사비 지원 신청", checkpoint={"topic_origin": origin(), "self_fix": {"edited": True}})
    orch.run_once()
    orch.run_once()
    job = db.get_job(conn, news)
    gate = job["checkpoint"]["news_gate"]
    # 가짜 자료는 nts.go.kr 한 곳뿐 → 공식 자료 부족으로 버튼 승인, AI는 부르지 않음
    assert job["status"] == "awaiting_approval" and gate["ok"] is False and calls == []
    warnings = next(r[2] for r in svc.telegram.requests if r[0] == news)
    assert warnings[0].startswith(news_gate.MANUAL) and "공식 사이트 자료 1곳" in warnings[0]
    plain_warnings = next(r[2] for r in svc.telegram.requests if r[0] == plain)
    assert not any(news_gate.MANUAL in w or news_gate.READY in w for w in plain_warnings)

    g = DailyGuard(orch, tmp_path / "daily_guard.json")
    assert g.run_if_due(datetime(2026, 11, 24, 8, 0, tzinfo=KST)) == f"자동 발행: 작업 {plain}번"
    assert db.get_job(conn, news)["status"] == "awaiting_approval"


def test_orchestrator_passing_news_job_is_auto_published_and_remembered(env, tmp_path):  # noqa: F811
    orch, svc, conn, _ = env
    ch, calls = checker()
    orch.news_checker = ch
    news = db.create_job(conn, "청년 이사비 지원 신청", checkpoint={"topic_origin": origin(), "self_fix": {"edited": True}})
    orch.run_once()
    job = db.get_job(conn, news)
    assert job["checkpoint"]["news_gate"]["ok"] is False and calls == []      # 가짜 자료는 한 사이트
    content = job["checkpoint"]["content"]                                    # 공식 사이트 두 곳 자료로 바꿈
    content["sources"] = cp()["content"]["sources"]
    db.save_checkpoint(conn, news, "content", content)
    db.save_checkpoint(conn, news, "news_gate", {**job["checkpoint"]["news_gate"], "at": "2026-11-20T00:00:00+00:00"})
    g = DailyGuard(orch, tmp_path / "daily_guard.json")
    # 어제 판정은 무효 → 아침 자동 발행 직전 다시 확인(다른 회사 AI 호출) → 통과 → 발행
    assert g.run_if_due(datetime(2026, 11, 24, 8, 0, tzinfo=KST)) == f"자동 발행: 작업 {news}번"
    assert calls == ["codex"]
    job = db.get_job(conn, news)
    assert job["status"] == "published" and job["checkpoint"]["news_gate"]["ok"] is True
    path = orch.svc.settings.data_dir / "topic_seeds_news.txt"
    assert "청년 이사비 지원" in path.read_text()


def test_late_recheck_is_dropped_when_job_redrafted(env):  # noqa: F811
    orch, svc, conn, _ = env
    news = db.create_job(conn, "청년 이사비 지원 신청", checkpoint={"topic_origin": origin(), "self_fix": {"edited": True}})
    orch.run_once()
    db.save_checkpoint(conn, news, "news_gate", {"ok": False, "at": "2026-11-20T00:00:00+00:00"})

    def codex(prompt):                              # AI 확인 도중 사람이 다시 만들기(승인 요청이 지워짐)
        db.clear_checkpoint(conn, news, ("draft", "approval", "news_gate"))
        return Verdict(exists=True, open_now=True, needs_update=False, reason="확인")
    orch.news_checker = Checker(lambda: True, codex, codex)
    job = db.get_job(conn, news)
    content = job["checkpoint"]["content"]
    content["sources"] = cp()["content"]["sources"]
    db.save_checkpoint(conn, news, "content", content)
    orch.recheck_news_gate(db.get_job(conn, news))
    assert "news_gate" not in db.get_job(conn, news)["checkpoint"]


def test_morning_rechecks_at_most_two_news_jobs(env, tmp_path, monkeypatch):  # noqa: F811
    orch, svc, conn, _ = env
    ids = [db.create_job(conn, f"뉴스 {i}", checkpoint={"topic_origin": origin(name=f"제도 {i}"), "self_fix": {"edited": True}}) for i in range(3)]
    for i in ids:
        orch.run_once()
        db.save_checkpoint(conn, i, "news_gate", {"ok": True, "at": "2026-11-20T00:00:00+00:00"})   # 어제 이전 판정
    seen = []
    monkeypatch.setattr(orch, "recheck_news_gate", lambda j: seen.append(j["id"]) or j)
    g = DailyGuard(orch, tmp_path / "daily_guard.json")
    assert g.run_if_due(datetime(2026, 11, 24, 8, 0, tzinfo=KST)) == "사실 확인 보류 글만 있음"
    assert seen == ids[:2]
    assert all(db.get_job(conn, i)["status"] == "awaiting_approval" for i in ids)


def test_morning_checks_passed_job_before_blocked_ones_and_notifies_new_block(env, tmp_path):  # noqa: F811
    orch, svc, conn, _ = env
    ids = [db.create_job(conn, f"뉴스 {i}", checkpoint={"topic_origin": origin(name=f"제도 {i}"), "self_fix": {"edited": True}}) for i in range(4)]
    for i, ok in zip(ids, (False, False, True, True)):
        orch.run_once()
        content = db.get_job(conn, i)["checkpoint"]["content"]
        content["sources"] = cp()["content"]["sources"]
        db.save_checkpoint(conn, i, "content", content)
        db.save_checkpoint(conn, i, "news_gate", {"ok": ok, "at": "2026-11-20T00:00:00+00:00"})
    old = Verdict(exists=True, open_now=True, needs_update=True, update_note="금액 변경", reason="운영 중")
    good = Verdict(exists=True, open_now=True, needs_update=False, reason="운영 중")
    seen, texts = [], []

    def codex(prompt):
        seen.append(prompt)
        return old if len(seen) == 1 else good
    orch.news_checker = Checker(lambda: True, codex, codex)
    orch._notify = texts.append
    g = DailyGuard(orch, tmp_path / "daily_guard.json")
    # 막혀 있던 앞의 두 글이 아니라 통과했던 세 번째·네 번째 글을 확인한다
    assert g.run_if_due(datetime(2026, 11, 24, 8, 0, tzinfo=KST)) == f"자동 발행: 작업 {ids[3]}번"
    assert db.get_job(conn, ids[2])["status"] == "awaiting_approval" and len(seen) == 2
    held = [t for t in texts if "[자동 발행 보류]" in t]
    assert len(held) == 1 and f"작업 {ids[2]}번" in held[0] and "금액 변경" in held[0]
