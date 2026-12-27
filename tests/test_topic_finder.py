from datetime import date

import pytest

from src.source_finder import SearchError, SearchHit
from src.topic_finder import (ANCHOR_QUERY, Candidate, Discovered, DiscoveredList, PhrasedList, Seed,
                              TopicWriter, Written, fallback_topic, find_candidates, is_local_news,
                              load_seeds, measure_interest, pick, valid_topic, validate_discovered,
                              written_from_jobs)

TODAY = date(2026, 11, 6)
NEWS_DATE = "Wed, 04 Nov 2026 09:00:00 +0900"


def seed(name, query=None, months=(), cat="지원금", aliases=(), **kw):
    return Seed(name, query or name, tuple(months), cat, tuple(aliases), **kw)


class FakeSearch:
    """질의 → 결과. 정해 두지 않은 질의는 빈 결과."""

    def __init__(self, web=None, news=None, trend=None, fail=()):
        self.web_map, self.news_map, self.trend_map = web or {}, news or {}, trend or {}
        self.fail = set(fail)
        self.calls = []

    def web(self, q, display=20):
        self.calls.append(("web", q))
        if q in self.fail:
            raise SearchError("boom")
        return self.web_map.get(q, [])

    def news(self, q, display=10):
        self.calls.append(("news", q))
        return self.news_map.get(q, [])

    def trend(self, keywords, start, end, time_unit="month"):
        self.calls.append(("trend", tuple(keywords)))
        return {k: self.trend_map[k] for k in keywords if k in self.trend_map}


def gov(title, url="https://www.mohw.go.kr/a", desc=""):
    return SearchHit(title, url, desc)


def news(title, published=NEWS_DATE):
    return SearchHit(title, "https://news.example/1", "", published)


def series(values):
    """13개월 이전부터 이번 달 직전까지(2025-10 ~ 2026-10) 값."""
    months = [f"2025-{m:02d}-01" for m in (10, 11, 12)] + [f"2026-{m:02d}-01" for m in range(1, 11)]
    return list(zip(months, values))


def test_load_seeds_reads_project_file_and_rejects_bad_lines(tmp_path):
    seeds = load_seeds()
    names = {s.name for s in seeds}
    assert {"기초연금", "고향사랑기부제", "K-패스"} <= names
    assert all(s.category in ("지원금", "세금", "절약") for s in seeds)
    bad = tmp_path / "s.txt"
    bad.write_text("기초연금 | 기초연금 | 13 | 지원금 |\n", encoding="utf-8")
    with pytest.raises(ValueError, match="1~12"):
        load_seeds(bad)
    bad.write_text("기초연금 | 기초연금 | | 보험 |\n", encoding="utf-8")
    with pytest.raises(ValueError, match="형식"):
        load_seeds(bad)


def test_written_from_jobs_matches_aliases_and_years_and_skips_canceled():
    seeds = [seed("연금저축·IRP 세액공제", aliases=("연금저축", "IRP")), seed("자녀장려금"), seed("기초연금")]
    jobs = [
        {"id": 1, "topic": "2025년 자녀장려금 신청 자격", "status": "published", "post_id": 35,
         "created_at": "2026-11-04T04:17:07+00:00"},
        {"id": 8, "topic": "연금저축·IRP 연말 세액공제 한도", "status": "awaiting_approval", "post_id": 76,
         "created_at": "2026-11-04T09:45:39+00:00"},
        {"id": 9, "topic": "기초연금 받는 법", "status": "canceled", "post_id": None,
         "created_at": "2026-11-04T09:45:39+00:00"},
    ]
    got = written_from_jobs(jobs, seeds)
    assert [(w.name, w.year, w.job_id) for w in got] == [("자녀장려금", 2025, 1), ("연금저축·IRP 세액공제", 2026, 8)]
    assert got[1].written_on == date(2026, 11, 4)


def test_measure_interest_scales_by_anchor_period_mean_and_flags_season():
    s = FakeSearch(trend={
        ANCHOR_QUERY: series([50] * 13),
        "연말정산": series([10, 80, 90] + [10] * 10),          # 작년 11·12월 급증
        "기초연금": series([25] * 13),
    })
    out = measure_interest(s, ["연말정산", "기초연금"], TODAY)
    assert out["기초연금"] == (50.0, False)              # 25 / 평균 50 × 100
    assert out["연말정산"][1] is True
    assert s.calls[0] == ("trend", (ANCHOR_QUERY, "연말정산", "기초연금"))


def test_measure_interest_splits_into_groups_of_four_and_skips_zero_anchor():
    qs = [f"q{i}" for i in range(6)]
    s = FakeSearch(trend={ANCHOR_QUERY: series([0] * 13), **{q: series([5] * 13) for q in qs}})
    out = measure_interest(s, qs, TODAY)
    trend_calls = [c for c in s.calls if c[0] == "trend"]
    assert [len(c[1]) for c in trend_calls] == [5, 3]
    assert out == {}                                     # 기준어가 0이면 비교 불가


def test_valid_topic_rejects_invented_numbers_and_missing_name():
    c = Candidate(seed("기초연금"), "new", 2026)
    assert valid_topic("2026년 기초연금 신청 자격과 받는 금액", c)
    assert valid_topic("기초연금 신청 자격과 받는 금액 계산법", c)
    assert not valid_topic("기초연금 월 34만 원 받는 조건 정리", c)     # 지어낸 금액
    assert not valid_topic("노인 연금 신청 자격과 받는 금액", c)        # 제도명 없음
    assert not valid_topic("기초연금", c)                               # 너무 짧음
    assert fallback_topic(c) == "기초연금 신청 자격과 받는 방법"
    assert fallback_topic(Candidate(seed("연말정산", cat="세금"), "new_year", 2027)).startswith("2027년 연말정산")


def dsc(ids, name, query=None, scope="전국", region="", **kw):
    base = dict(category="지원금", field="기본", agency="보건복지부", public=True, group=name,
                duplicate_of="", similar_existing="")
    base.update(kw)
    return Discovered(ids=ids, name=name, query=query or name, scope=scope, region=region, **base)


def test_validate_discovered_keeps_only_names_in_titles_and_new():
    titles = ["스포츠강좌이용권 신청 접수 시작", "평창군 청소년 지원", "기초연금 인상"]
    items = [
        dsc([0], "스포츠강좌이용권"),
        dsc([1], "평창 청소년 바우처", "평창 바우처"),                  # 제목에 없는 이름
        dsc([2], "기초연금"),                                           # 기본 목록에 있음
        dsc([9], "없는제도"),
    ]
    out = validate_discovered(items, titles, [seed("기초연금")])
    assert [(s.name, s.discovered, s.news_titles) for s in out] == [
        ("스포츠강좌이용권", True, ("스포츠강좌이용권 신청 접수 시작",))]


def test_validate_discovered_filters_ads_fields_duplicates_and_fake_regions():
    titles = ["서울시 청년월세 지원 신청", "KB 청년 적금 출시", "주택연금 가입 요건 완화",
              "실손보험 청구 간소화", "에너지캐시백 신청", "부산 청년 교통비 지원"]
    items = [
        dsc([0], "청년월세 지원", scope="광역", region="서울시", field="주거", agency="서울시"),
        dsc([1], "청년 적금", public=False),                              # 은행 상품
        dsc([2], "주택연금", field="연금", agency="한국주택금융공사"),
        dsc([3], "실손보험 청구 간소화", field="건강·의료"),               # 아직 범위 밖(2단계)
        dsc([4], "에너지캐시백", duplicate_of="2026년 에너지캐시백 신청 방법"),   # 이미 쓴 제도
        dsc([5], "청년 교통비 지원", scope="광역", region="대구시"),        # 제목에 없는 지역
    ]
    out = validate_discovered(items, titles, [])
    assert [(s.name, s.scope, s.region, s.field) for s in out] == [
        ("주택연금", "전국", "", "연금"), ("청년월세 지원", "광역", "서울시", "주거")]
    assert out[1].is_regional and not out[1].compare_with


def test_validate_discovered_groups_same_kind_regions_into_compare_candidate():
    titles = ["서울시 청년 교통비 지원", "부산시 청년 교통비 지원 시작", "인천 출산축하금 확대"]
    items = [
        dsc([0], "서울시 청년 교통비 지원", "서울 청년 교통비", scope="광역", region="서울시",
            group="청년 교통비 지원", agency="서울시"),
        dsc([1], "부산시 청년 교통비 지원", "부산 청년 교통비", scope="광역", region="부산시",
            group="청년 교통비 지원", agency="부산시"),
        dsc([2], "출산축하금", scope="광역", region="인천", group="출산축하금",
            similar_existing="경기도 출산축하금 신청 방법"),
    ]
    out = validate_discovered(items, titles, [])
    by = {s.name: s for s in out}
    cmp = by["청년 교통비 지원 지역별 비교"]
    assert cmp.compare_with == ("서울시", "부산시") and cmp.region == "서울시, 부산시"
    assert cmp.matches("부산시 청년 교통비 지원 정리")                  # 원래 이름도 같은 제도로 봄
    inc = by["출산축하금 지역별 비교"]
    assert inc.compare_with == ("인천", "경기도 출산축하금 신청 방법")


def test_regional_topic_needs_region_and_ended_discovered_is_dropped():
    c = Candidate(seed("청년월세 지원", scope="광역", region="서울시", discovered=True), "new", 2026)
    assert not valid_topic("청년월세 지원 신청 자격과 받는 방법", c)
    assert valid_topic("서울시 청년월세 지원 신청 자격과 받는 방법", c)
    assert fallback_topic(c).startswith("서울시 청년월세 지원")
    s = FakeSearch(
        web={"2026년 문화패스": [gov("문화패스")], "2026년 체육바우처": [gov("체육바우처")]},
        news={"문화패스": [news("문화패스 신청 조기 마감")], "체육바우처": [news("체육바우처 마감 임박")]},
    )
    seeds = [seed("문화패스", discovered=True), seed("체육바우처", discovered=True)]
    result = find_candidates(s, None, seeds, [], today=TODAY)
    assert [c.seed.name for c in result.candidates] == ["체육바우처"]


def test_pick_respects_limit_category_cap_and_update_cap():
    def cand(name, cat, sc, kind="new"):
        c = Candidate(seed(name, cat=cat), kind, 2026)
        c.score = sc
        return c
    cands = [cand(f"세금{i}", "세금", 10 - i) for i in range(8)] + [cand("지원", "지원금", 1)]
    got = pick(cands, limit=10, cap=7)
    assert sum(c.seed.category == "세금" for c in got) == 7 and got[-1].seed.name == "지원"
    ups = [cand(f"u{i}", "지원금", 5, kind="update") for i in range(5)]
    assert sum(c.kind == "update" for c in pick(ups, limit=10, max_updates=3)) == 3


@pytest.mark.parametrize("title, local", [
    ("부산시, 소상공인 에너지바우처 사용처 확대", True),
    ("[수원시] 청년 지원", True),
    ("서울 청년월세 확대", True),
    ("정부, 에너지바우처 지원 확대", False),
    ("에너지바우처 단가 인상", False),
])
def test_is_local_news(title, local):
    assert is_local_news(title) is local


def written(name, year=2026, post_id=70, on=date(2026, 11, 1)):
    return Written(name, year, 6, post_id, on)


def test_classification_new_update_and_skip():
    seeds = [seed("기초연금"), seed("에너지바우처"), seed("연말정산", cat="세금"), seed("부모급여")]
    s = FakeSearch(
        web={"2026년 기초연금": [gov("기초연금 안내"), SearchHit("블로그", "https://blog.naver.com/x", "")]},
        news={
            "에너지바우처": [news("에너지바우처 지원 단가 인상"), news("에너지바우처 지원 대상 확대"),
                         news("부산시, 소상공인 에너지바우처 확대")],
            "연말정산": [news("연말정산 공제 확대 검토"), news("연말정산 달라진 점", "Mon, 26 Oct 2026 09:00:00 +0900")],
        },
    )
    result = find_candidates(s, None, seeds, [written("에너지바우처"), written("연말정산")], today=TODAY)
    by_name = {c.seed.name: c for c in result.candidates}
    assert by_name["기초연금"].kind == "new" and by_name["기초연금"].official_hosts == ["mohw.go.kr"]
    assert by_name["에너지바우처"].kind == "update"
    assert by_name["에너지바우처"].news_titles == ["에너지바우처 지원 단가 인상", "에너지바우처 지원 대상 확대"]
    assert by_name["에너지바우처"].topic == "2026년 에너지바우처 글 내용 확인"
    assert "연말정산" not in by_name        # 검토 기사·글 쓰기 전 기사뿐
    assert "부모급여" not in by_name        # 공식 자료 없음
    assert any("2개뿐" in n for n in result.notes)


def test_new_year_only_after_year_turns_and_with_year_in_official_title():
    seeds = [seed("고향사랑기부제", cat="세금")]
    hits = {"2027년 고향사랑기부제": [gov("2027년 고향사랑기부제 세액공제 안내", "https://www.mois.go.kr/a")]}
    old = [Written("고향사랑기부제", 2026, 3, 57, date(2026, 11, 4))]
    # 2026년 11월: 아직 해가 안 바뀜 → 새 연도 글 아님(검색도 안 함)
    s = FakeSearch(web=hits)
    assert find_candidates(s, None, seeds, old, today=TODAY).candidates == []
    assert ("web", "2027년 고향사랑기부제") not in s.calls
    # 2027년 1월: 공식 자료 제목에 2027년 → 새 연도 글
    got = find_candidates(FakeSearch(web=hits), None, seeds, old, today=date(2027, 1, 10)).candidates
    assert [(c.kind, c.year, c.written.post_id) for c in got] == [("new_year", 2027, 57)]
    # 제목에 연도가 없으면 인정 안 함
    weak = {"2027년 고향사랑기부제": [gov("고향사랑기부제 안내", desc="2027년 계획")]}
    assert find_candidates(FakeSearch(web=weak), None, seeds, old, today=date(2027, 1, 10)).candidates == []


def test_skip_keys_and_end_warning_and_search_failure():
    seeds = [seed("기초연금"), seed("부모급여")]
    s = FakeSearch(web={"2026년 기초연금": [gov("기초연금")], "2026년 부모급여": [gov("부모급여")]},
                   news={"부모급여": [news("부모급여 신청 마감 임박")]}, fail={"2026년 기초연금"})
    got = find_candidates(s, None, seeds, [], today=TODAY).candidates
    assert [c.seed.name for c in got] == ["부모급여"]           # 검색 실패한 기초연금은 제외
    assert any("종료·마감" in w for w in got[0].warnings)
    s2 = FakeSearch(web={"2026년 부모급여": [gov("부모급여")]})
    assert find_candidates(s2, None, seeds, [], today=TODAY, skip_keys=["부모급여:2026:new"]).candidates == []


def test_budget_stops_and_reports_unchecked():
    seeds = [seed(f"제도{i}") for i in range(5)]
    s = FakeSearch(web={f"2026년 제도{i}": [gov(f"제도{i}")] for i in range(5)})
    result = find_candidates(s, None, seeds, [], today=TODAY, max_calls=4)
    assert len(result.candidates) == 2
    assert any("3개 제도는 확인 못 함" in n for n in result.notes)
    assert result.api_calls == 4


class FakeGen:
    def __init__(self, replies, fail=False):
        self.replies, self.fail, self.prompts = list(replies), fail, []
        self.flex_calls = []

    def _call_with_retry(self, prompt, schema=None, system=None, flex=None):
        self.prompts.append((schema, prompt))
        self.flex_calls.append((schema, flex))
        if self.fail:
            raise RuntimeError("busy")
        return self.replies.pop(0), "m"


def test_writer_discovers_and_phrases_with_validation_and_fallback():
    seeds = [seed("기초연금")]
    disc = DiscoveredList(items=[dsc([0], "스포츠강좌이용권")]).model_dump_json()
    phrased = PhrasedList(items=[
        {"key": "기초연금:2026:new", "topic": "기초연금 월 34만 원 받는 법"},          # 숫자 지어냄 → 틀 문장
        {"key": "스포츠강좌이용권:2026:new", "topic": "스포츠강좌이용권 지원 대상과 신청 방법"},
    ]).model_dump_json()
    gen = FakeGen([disc, phrased])
    s = FakeSearch(
        web={"2026년 기초연금": [gov("기초연금")], "2026년 스포츠강좌이용권": [gov("스포츠강좌이용권")]},
        news={"지원금 신청 시작": [news("스포츠강좌이용권 신청 접수 시작")]},
    )
    result = find_candidates(s, TopicWriter(gen), seeds, [], today=TODAY)
    assert gen.flex_calls == [(DiscoveredList, False), (PhrasedList, False)]
    topics = {c.seed.name: c.topic for c in result.candidates}
    assert topics == {"기초연금": "기초연금 신청 자격과 받는 방법",
                      "스포츠강좌이용권": "스포츠강좌이용권 지원 대상과 신청 방법"}
    assert result.candidates[0].seed.discovered            # 새 제도 가점으로 앞에 옴
    assert "뉴스에서 새 제도 1개 발견" in result.notes


def test_writer_failure_falls_back_to_seeds_and_template():
    s = FakeSearch(web={"2026년 기초연금": [gov("기초연금")]},
                   news={"지원금 신청 시작": [news("스포츠강좌이용권 신청 접수 시작")]})
    result = find_candidates(s, TopicWriter(FakeGen([], fail=True)), [seed("기초연금")], [], today=TODAY)
    assert [c.topic for c in result.candidates] == ["기초연금 신청 자격과 받는 방법"]
    assert any("기본 목록만" in n for n in result.notes) and any("틀 문장" in n for n in result.notes)


def test_reform_news_warns_and_lowers_score_and_year_is_dropped_in_november():
    seeds = [seed("국가장학금"), seed("기초연금")]
    s = FakeSearch(
        web={"2026년 국가장학금": [gov("국가장학금 안내", "https://www.kosaf.go.kr/a")],
             "2026년 기초연금": [gov("기초연금")]},
        news={"국가장학금": [SearchHit("국가장학금 2차 신청 마감 임박", "https://n/1",
                                     "2027년 1학기부터 학자금 지원구간이 5구간으로 개편될 예정", NEWS_DATE)]})
    gen = FakeGen([PhrasedList(items=[
        {"key": "국가장학금:2026:new", "topic": "2026년 국가장학금 신청 대상과 지원 금액"},
        {"key": "기초연금:2026:new", "topic": "2026년 기초연금 신청 자격과 받는 금액"}]).model_dump_json()])
    writer = TopicWriter(gen)
    writer.discover = lambda titles, seeds: []
    got = {c.seed.name: c for c in find_candidates(s, writer, seeds, [], today=TODAY).candidates}
    assert got["국가장학금"].reform_soon and any("개편 예정" in w for w in got["국가장학금"].warnings)
    assert got["국가장학금"].score < got["기초연금"].score
    assert got["국가장학금"].topic == "국가장학금 신청 대상과 지원 금액"          # 11월: 연도 뺌
    later = find_candidates(FakeSearch(web={"2026년 기초연금": [gov("기초연금")]}),
                            TopicWriter(FakeGen([PhrasedList(items=[
                                {"key": "기초연금:2026:new", "topic": "2026년 기초연금 신청 자격과 받는 금액"}
                            ]).model_dump_json()])), [seed("기초연금")], [], today=date(2026, 6, 1))
    assert later.candidates[0].topic == "2026년 기초연금 신청 자격과 받는 금액"   # 6월: 그대로


@pytest.mark.parametrize("text, reform", [
    ("2027년 1학기부터 학자금 지원구간이 5구간으로 개편될 예정", True),
    ("내년부터 지급 기준이 바뀐다", True),
    ("국가장학금 이번 달부터 개편된다", False),        # 다음 해 아님
    ("2027년 예산 확정", False),                         # 개편 아님
])
def test_is_reform_news(text, reform):
    from src.topic_finder import is_reform_news
    assert is_reform_news(text, 2026) is reform


def test_discovery_query_rotation_is_deterministic_and_covers_all_within_two_days():
    from src.topic_finder import (DISCOVERY_QUERIES, OFFICIAL_DISCOVERY_QUERIES, OFFICIAL_QUERIES_PER_TURN,
                                  ROTATING_NEWS_QUERY_GROUPS, news_discovery_queries, official_discovery_queries)
    d0 = date(2026, 12, 26)
    # 같은 날짜·회차는 결정적으로 동일, 오전(0)과 오후(1)는 회전
    assert news_discovery_queries(d0, 0) == news_discovery_queries(d0, 0)
    assert news_discovery_queries(d0, 0) != news_discovery_queries(d0, 1)
    assert official_discovery_queries(d0, 0) == official_discovery_queries(d0, 0)
    assert official_discovery_queries(d0, 0) != official_discovery_queries(d0, 1)
    # 기본 7개 유지 + 분야별 10개 추가, 공식 6개
    q0 = news_discovery_queries(d0, 0)
    assert tuple(q0[:len(DISCOVERY_QUERIES)]) == DISCOVERY_QUERIES
    assert len(q0) == len(DISCOVERY_QUERIES) + len(ROTATING_NEWS_QUERY_GROUPS)
    assert len(official_discovery_queries(d0, 0)) == OFFICIAL_QUERIES_PER_TURN
    # 2일(4회차)이면 뉴스 순환 전체·공식 질의 전체를 한 바퀴 돈다
    seen_news, seen_off = set(), set()
    for day_offset in range(2):
        d = date(2026, 12, 26 + day_offset)
        for slot in (0, 1):
            seen_news.update(news_discovery_queries(d, slot))
            seen_off.update(official_discovery_queries(d, slot))
    all_rotating = {q for group in ROTATING_NEWS_QUERY_GROUPS for q in group}
    assert all_rotating <= seen_news
    assert set(OFFICIAL_DISCOVERY_QUERIES) <= seen_off
    # 건강·의료·정책금융(대출·적금) 금지
    banned = ("건강", "의료", "병원", "검진", "간병", "대출", "적금", "융자")
    for q in (*all_rotating, *OFFICIAL_DISCOVERY_QUERIES):
        assert not any(b in q for b in banned), f"범위 밖 검색어: {q}"


def test_round_robin_gives_later_queries_fair_share_within_caps():
    from src.topic_finder import (MAX_NEWS_TITLES, MAX_OFFICIAL_TITLES, _Budget, news_discovery_queries,
                                  official_discovery_queries, recent_headlines, recent_official_titles)
    nqs = news_discovery_queries(TODAY, 0)
    oqs = official_discovery_queries(TODAY, 0)
    s = FakeSearch(
        news={q: [news(f"N{qi}-{j}") for j in range(20)] for qi, q in enumerate(nqs)},
        web={q: [gov(f"O{qi}-{j}", f"https://www.gov.kr/{qi}/{j}") for j in range(10)] for qi, q in enumerate(oqs)},
    )
    budget = _Budget(200, 60, lambda: 0.0)
    n_titles = recent_headlines(s, TODAY, budget, slot=0)
    o_titles = recent_official_titles(s, TODAY, budget, slot=0)
    assert len(n_titles) == MAX_NEWS_TITLES
    assert len(o_titles) == MAX_OFFICIAL_TITLES
    # 맨 뒤 질의 결과도 빠짐없이 들어감
    assert any(t.startswith(f"N{len(nqs) - 1}-") for t in n_titles)
    assert any(t.startswith(f"O{len(oqs) - 1}-") for t in o_titles)


@pytest.mark.parametrize("title, past", [
    ("2025년 청년월세 한시 특별지원 안내", True),
    ("2024~2025년 에너지바우처 공고", True),
    ("2025.04.01 지원사업 안내", True),
    ("2025 개인사업자 지원 사업 안내", True),
    ("2025 명절 민생지원금 안내", True),
    ("2025 원서 접수 안내", True),
    ("2008년 기초노령연금 공고", True),
    ("1999년 구제도 안내", True),
    ("2045년 장기계획 안내", False),
    ("2025~2026년 청년 지원 안내", False),
    ("2026년 청년월세 지원 안내", False),
    ("2027년 출산지원금 안내", False),
    ("청년월세 지원 신청 안내", False),
    ("선착순 2020명 교통비 지원", False),
    ("선착순 2020 명 교통비 지원", False),
    ("2000만원 상당 혜택 안내", False),
    ("2000 만원 상당 혜택 안내", False),
    ("2020 개 사업장 지원", False),
])
def test_is_past_year_only(title, past):
    from src.topic_finder import is_past_year_only
    assert is_past_year_only(title, 2026) is past


def test_validate_discovered_requires_region_in_same_title_and_keeps_only_matched_evidence():
    news_titles = ["서울시 다른사업 신청 시작", "무관한 기사 제목"]
    official_titles = ["2026년 부산시 청년이사비 지원 공고", "2026년 전국청년패스 신청 안내"]
    drops: dict[str, list[str]] = {}
    items = [
        # 서울시 뉴스 + 부산시 공식 공고 섞어 인용 → 같은 제목에 지역·제도명이 함께 없으므로 탈락
        dsc([0, 2], "청년이사비 지원", scope="광역", region="서울시", field="주거"),
        # 무관한 뉴스(1) + 공식 공고(3) 인용 → 통과하되 실제 일치한 공식 제목만 근거로 저장
        dsc([1, 3], "전국청년패스"),
    ]
    out = validate_discovered(items, news_titles, [], official_titles=official_titles, drops=drops)
    assert drops == {"지역없음": ["청년이사비 지원"]}
    assert len(out) == 1
    assert out[0].name == "전국청년패스"
    assert out[0].discovered_from == "official"
    assert out[0].news_titles == ("2026년 전국청년패스 신청 안내",)


def test_find_stats_log_line_includes_all_dropped_names_without_truncation():
    from src.topic_finder import FindStats
    names = [f"탈락제도{i}" for i in range(12)]
    st = FindStats(news_titles=20, official_titles=10, ai_picked=12, validate_drops={"중복": names})
    line = st.log_line(0)
    assert "외 " not in line
    for name in names:
        assert name in line


def test_official_discovery_excludes_past_year_and_marks_official_reason():
    from src.topic_finder import official_discovery_queries
    oq0 = official_discovery_queries(TODAY, 0)[0]
    s = FakeSearch(
        web={
            oq0: [
                SearchHit("블로그 글", "https://blog.naver.com/x", ""),
                gov("2025년 옛날지원금 공고", "https://www.bokjiro.go.kr/old"),
                gov("2026년 청년이사지원 신청 안내", "https://www.bokjiro.go.kr/new"),
            ],
            "2026년 청년이사지원": [gov("2026년 청년이사지원 신청 안내", "https://www.bokjiro.go.kr/new")],
        },
        news={},
    )
    disc = DiscoveredList(items=[dsc([0], "청년이사지원", field="주거", agency="국토교통부")]).model_dump_json()
    phrased = PhrasedList(items=[
        {"key": "청년이사지원:2026:new", "topic": "청년이사지원 신청 대상과 지원 방법"},
    ]).model_dump_json()
    gen = FakeGen([disc, phrased])
    result = find_candidates(s, TopicWriter(gen), [], [], today=TODAY, slot=0)
    # 프롬프트에 공식 제목 구분·지난 연도 제외 지시 있고, 지난 연도 공고는 코드에서 이미 빠짐
    discover_prompt = gen.prompts[0][1]
    assert "공식 사이트 제목:" in discover_prompt and "지난 연도" in discover_prompt
    assert "옛날지원금" not in discover_prompt and "2026년 청년이사지원 신청 안내" in discover_prompt
    assert len(gen.prompts) == 2                             # Gemini 호출은 discover 1 + phrase 1 유지
    assert len(result.candidates) == 1
    c = result.candidates[0]
    assert c.seed.discovered and c.seed.discovered_from == "official"
    assert any("공식 사이트에서 찾은 제도" in r for r in c.reasons)
    assert not any("최근 뉴스" in r for r in c.reasons)
    assert "공식 사이트에서 새 제도 1개 발견" in result.notes


def test_drop_reasons_are_logged_in_one_info_line_and_summarized(caplog):
    import logging
    from src.topic_finder import official_discovery_queries
    oq0 = official_discovery_queries(TODAY, 0)[0]
    s = FakeSearch(
        news={
            "지원금 신청 시작": [
                news("문화패스 신청 시작"),
                news("근거없는제도 신청 시작"),
                news("평창군 평창청년수당 신청 시작"),
                news("KB 청년 적금 출시"),
                news("실손보험 청구 간소화"),
            ],
            "문화패스": [news("문화패스 신청 조기 마감")],
        },
        web={
            oq0: [gov("2026년 공식바우처 신청 안내", "https://www.bokjiro.go.kr/b")],
            "2026년 평창청년수당": [gov("평창청년수당", "https://www.pc.go.kr/a")],
            "2026년 공식바우처": [gov("공식바우처", "https://www.bokjiro.go.kr/b")],
        },
        trend={ANCHOR_QUERY: series([100] * 13), "평창청년수당": series([1] * 13)},
    )
    disc = DiscoveredList(items=[
        dsc([0], "문화패스"),                                                    # 판정: 종료
        dsc([1], "근거없는제도"),                                                # 판정: 공식근거없음
        dsc([2], "평창청년수당", scope="시군구", region="평창군"),                # 판정: 관심도부족
        dsc([3], "청년 적금", public=False),                                     # 검사: 광고
        dsc([4], "실손보험 청구 간소화", field="건강·의료"),                      # 검사: 범위밖
        dsc([0], "지어낸제도"),                                                  # 검사: 제목없음
        dsc([5], "공식바우처"),                                                  # 통과
    ]).model_dump_json()
    phrased = PhrasedList(items=[
        {"key": "공식바우처:2026:new", "topic": "공식바우처 신청 대상과 받는 방법"},
    ]).model_dump_json()
    gen = FakeGen([disc, phrased])
    with caplog.at_level(logging.INFO, logger="src.topic_finder"):
        result = find_candidates(s, TopicWriter(gen), [], [], today=TODAY, slot=0)
    assert [c.seed.name for c in result.candidates] == ["공식바우처"]
    st = result.stats
    assert st.news_titles == 5 and st.official_titles == 1 and st.ai_picked == 7
    assert st.validate_drops == {"광고": ["청년 적금"], "범위밖": ["실손보험 청구 간소화"], "제목없음": ["지어낸제도"]}
    assert st.assess_drops == {"종료": ["문화패스"], "공식근거없음": ["근거없는제도"], "관심도부족": ["평창청년수당"]}
    assert "뉴스 5·공식 1" in result.summary and "AI 7" in result.summary
    assert "광고 1" in result.summary and "종료 1" in result.summary and "공식근거없음 1" in result.summary
    info_lines = [r.message for r in caplog.records if r.levelname == "INFO" and "주제 찾기 요약:" in r.message]
    assert len(info_lines) == 1
    line = info_lines[0]
    for token in ("뉴스 5건", "공식 1건", "AI선별 7개", "청년 적금", "실손보험 청구 간소화", "문화패스", "근거없는제도", "평창청년수당"):
        assert token in line


def test_budget_leaves_room_for_all_base_seeds_even_in_new_year():
    seeds = load_seeds()
    assert len(seeds) >= 90
    written_all = [Written(s.name, 2026, i + 1, 100 + i, date(2026, 11, 1)) for i, s in enumerate(seeds)]
    s = FakeSearch(news={"지원금 신청 시작": [news("새지원금 신청 시작", "Fri, 08 Jan 2027 09:00:00 +0900")]},
                   web={"2027년 새지원금": [gov("2027년 새지원금")]})
    disc = DiscoveredList(items=[dsc([0], "새지원금")]).model_dump_json()
    phrased = PhrasedList(items=[{"key": "새지원금:2027:new", "topic": "2027년 새지원금 신청 방법과 대상"}]).model_dump_json()
    gen = FakeGen([disc, phrased])
    result = find_candidates(s, TopicWriter(gen), seeds, written_all, today=date(2027, 1, 10), slot=0)
    assert result.stats.unchecked == 0
    assert result.api_calls < 400
    assert len(gen.prompts) == 2
    assert [c.seed.name for c in result.candidates] == ["새지원금"]


def test_ended_official_evidence_without_news_is_dropped_as_ended():
    from src.topic_finder import official_discovery_queries
    oq0 = official_discovery_queries(TODAY, 0)[0]
    s = FakeSearch(
        web={
            oq0: [
                gov("2026년 청년이사지원 신청 마감", "https://www.bokjiro.go.kr/closed"),
                gov("2026년 청년문화패스 마감 임박 안내", "https://www.bokjiro.go.kr/open"),
            ],
            "2026년 청년이사지원": [gov("2026년 청년이사지원 신청 마감", "https://www.bokjiro.go.kr/closed")],
            "2026년 청년문화패스": [gov("2026년 청년문화패스 안내", "https://www.bokjiro.go.kr/open")],
        },
        news={},
    )
    disc = DiscoveredList(items=[
        dsc([0], "청년이사지원", field="주거"),
        dsc([1], "청년문화패스"),
    ]).model_dump_json()
    phrased = PhrasedList(items=[
        {"key": "청년문화패스:2026:new", "topic": "청년문화패스 신청 자격과 받는 방법"},
    ]).model_dump_json()
    result = find_candidates(s, TopicWriter(FakeGen([disc, phrased])), [], [], today=TODAY, slot=0)
    assert [c.seed.name for c in result.candidates] == ["청년문화패스"]
    assert result.stats.validate_drops == {"종료": ["청년이사지원"]}
    # validate_discovered를 거치지 않고 assess에 직접 들어온 종료 공식 근거도 제외
    direct = find_candidates(
        s, None, [seed("청년이사지원", discovered=True, discovered_from="official",
                       news_titles=("2026년 청년이사지원 신청 마감",))], [], today=TODAY,
    )
    assert direct.candidates == [] and direct.stats.assess_drops == {"종료": ["청년이사지원"]}


def test_mixed_news_and_official_evidence_keeps_matching_source_titles_and_checks_all_for_end():
    news_titles = ["청년교통패스 신청 시작", "서울시 출산축하금 확대", "청년이사지원 신청 접수"]
    official_titles = [
        "2026년 청년교통패스 안내",
        "2026년 부산시 출산축하금 안내",
        "2026년 청년이사지원 신청 마감",
    ]
    drops: dict[str, list[str]] = {}
    items = [
        # 뉴스(0)+공식(3) 혼합 → 출처 news, 저장 제목은 뉴스만
        dsc([0, 3], "청년교통패스"),
        # 지역 비교: 서울(뉴스) + 부산(공식) → 출처 news, 저장 제목은 뉴스만
        dsc([1], "서울시 출산축하금", "서울 출산축하금", scope="광역", region="서울시", group="출산축하금"),
        dsc([4], "부산시 출산축하금", "부산 출산축하금", scope="광역", region="부산시", group="출산축하금"),
        # 뉴스(2) 진행 중 + 공식(5) 마감 → 전체 맞은 제목으로 종료 검사해 제외
        dsc([2, 5], "청년이사지원", field="주거"),
    ]
    out = validate_discovered(items, news_titles, [], official_titles=official_titles, drops=drops)
    by = {s.name: s for s in out}
    assert drops == {"종료": ["청년이사지원"]}
    assert by["청년교통패스"].discovered_from == "news"
    assert by["청년교통패스"].news_titles == ("청년교통패스 신청 시작",)
    cmp = by["출산축하금 지역별 비교"]
    assert cmp.discovered_from == "news"
    assert cmp.news_titles == ("서울시 출산축하금 확대",)


def test_discovery_time_cap_leaves_budget_for_base_seeds_and_logs_skipped(caplog):
    import logging
    now = [0.0]

    class SlowSearch(FakeSearch):
        def news(self, q, display=10):
            now[0] += 4.0                                    # 탐색 질의 3회면 12초 > 30/3(10초)
            return super().news(q, display=display)

        def web(self, q, display=20):
            now[0] += 1.0
            return super().web(q, display=display)

    s = SlowSearch(
        news={"지원금 신청 시작": [news("새지원금 신청 시작")]},
        web={"2026년 기초연금": [gov("기초연금 안내")]},
    )
    gen = FakeGen([
        DiscoveredList(items=[]).model_dump_json(),
        PhrasedList(items=[{"key": "기초연금:2026:new", "topic": "기초연금 신청 자격과 받는 방법"}]).model_dump_json(),
    ])
    with caplog.at_level(logging.INFO, logger="src.topic_finder"):
        result = find_candidates(s, TopicWriter(gen), [seed("기초연금")], [], today=TODAY,
                                 seconds=30.0, clock=lambda: now[0], slot=0)
    # 탐색(17+6=23개) 중 3개만 돌고 나머지 20개는 시간 1/3 상한으로 생략 → 기본 목록 '기초연금'은 정상 판정
    assert result.stats.discover_skipped == 20
    assert result.stats.unchecked == 0
    assert [c.seed.name for c in result.candidates] == ["기초연금"]
    info = [r.message for r in caplog.records if r.levelname == "INFO" and "주제 찾기 요약:" in r.message][0]
    assert "탐색생략 20건" in info
    assert "탐색생략 20" in result.summary


def test_discovered_national_scheme_default_and_gemini_schema_compat():
    from google.genai import _transformers, types
    from src.topic_finder import build_discover_prompt
    item = dsc([0], "농식품바우처")
    assert item.national_scheme is False
    cfg = types.GenerateContentConfig(response_mime_type="application/json", response_schema=DiscoveredList)
    schema = _transformers.t_schema(None, cfg.response_schema)
    assert "national_scheme" in schema.properties["items"].items.properties
    prompt = build_discover_prompt(["[양산시 소식] 농식품 바우처 지원"], ["기초연금"])
    assert "national_scheme=true" in prompt and "scope=전국" in prompt and "농식품바우처" in prompt


def test_validate_discovered_promotes_national_scheme_strips_prefix_and_keeps_compound():
    titles = [
        "[양산시 소식] 농식품 바우처 지원",
        "예산군, 2027년 농식품바우처 신청 접수",
        "[서울시] 서울사랑상품권 발행 안내",
        "[양산시] 양산시 지원 소식",
        "[수원시] 수원시 평생교육이용권 마감",
        "[부산시] 부산시 카드 홍보 상품",
        "[대전시] 대전시 의료비 지원",
        "[인천시] 인천시 에너지바우처 접수",
    ]
    drops: dict[str, list[str]] = {}
    items = [
        # 양산시·예산군 띄어쓰기만 다른 같은 전국 제도 → 첫 건만 전국으로 승격, 둘째는 중복
        dsc([0], "양산시 농식품 바우처", "양산시 농식품 바우처", scope="시군구", region="양산시",
            group="농식품 바우처", similar_existing="다른 지역 글", national_scheme=True),
        dsc([1], "예산군 농식품바우처", "예산군 농식품바우처", scope="시군구", region="예산군",
            group="농식품바우처", national_scheme=True),
        # '서울사랑상품권'처럼 지역명이 단어 일부인 이름은 떼지 않음
        dsc([2], "서울사랑상품권", "서울사랑상품권", scope="광역", region="서울시", national_scheme=True),
        # 지역명만 떼고 나면 이름이 비거나, 뗀 이름이 근거 제목에 없으면 탈락
        dsc([3], "양산시", "양산시", scope="시군구", region="양산시", national_scheme=True),
        dsc([0], "양산시 없는바우처", "양산시 없는바우처", scope="시군구", region="양산시", national_scheme=True),
        # 전국 승격이어도 종료·광고·범위밖·중복(duplicate_of) 기존 검사는 그대로 유지
        dsc([4], "수원시 평생교육이용권", "수원시 평생교육이용권", scope="시군구", region="수원시", national_scheme=True),
        dsc([5], "부산시 카드 홍보 상품", "부산시 카드", scope="광역", region="부산시", public=False, national_scheme=True),
        dsc([6], "대전시 의료비 지원", "대전시 의료비", scope="광역", region="대전시", field="건강·의료", national_scheme=True),
        dsc([7], "인천시 에너지바우처", "인천시 에너지바우처", scope="광역", region="인천시",
            duplicate_of="2026년 에너지바우처 신청 방법", national_scheme=True),
    ]
    out = validate_discovered(items, titles, [], drops=drops)
    by = {s.name: s for s in out}
    assert list(by) == ["농식품 바우처", "서울사랑상품권"]
    fv = by["농식품 바우처"]
    assert (fv.scope, fv.region, fv.group, fv.compare_with) == ("전국", "", "", ())
    assert fv.query == "농식품 바우처" and fv.national_from_local is True and fv.source_regions == ("양산시",)
    assert by["서울사랑상품권"].scope == "전국" and by["서울사랑상품권"].query == "서울사랑상품권"
    assert drops == {
        "중복": ["농식품바우처", "에너지바우처"],
        "형식": ["양산시"],
        "제목없음": ["없는바우처"],
        "종료": ["평생교육이용권"],
        "광고": ["카드 홍보 상품"],
        "범위밖": ["의료비 지원"],
    }
    # 기본 목록에 이미 있는 전국 제도와 겹치면 탈락(띄어쓰기 무시)
    base_drops: dict[str, list[str]] = {}
    assert validate_discovered([items[0]], titles, [seed("농식품바우처")], drops=base_drops) == []
    assert base_drops == {"중복": ["농식품 바우처"]}
    # region이 축약형('양산'·'서울')이고 name에 접미사('양산시'·'서울특별시')가 붙은 경우도 양방향 제거(결합명 보존)
    bi_titles = ["[양산시 소식] 농식품 바우처 지원", "[서울] 서울특별시 평생교육이용권 접수", "[서울] 서울시사랑상품권 발행"]
    bi_out = validate_discovered([
        dsc([0], "양산시 농식품 바우처", "양산시 농식품 바우처", scope="시군구", region="양산", national_scheme=True),
        dsc([1], "서울특별시 평생교육이용권", "서울시 평생교육이용권", scope="광역", region="서울", national_scheme=True),
        dsc([2], "서울시사랑상품권", "서울시사랑상품권", scope="광역", region="서울", national_scheme=True),
    ], bi_titles, [])
    assert [(s.name, s.query, s.scope) for s in bi_out] == [
        ("농식품 바우처", "농식품 바우처", "전국"),
        ("평생교육이용권", "평생교육이용권", "전국"),
        ("서울시사랑상품권", "서울시사랑상품권", "전국"),
    ]
    # region=""이지만 근거 제목에서 지역이 확인되는 경우(national_scheme=True / 지역 소식뿐인 scope=전국)
    er_titles = [
        "[양산시 소식] 농식품 바우처 지원",
        "예산군, 2027년 농식품바우처 신청 접수",
        "서울 평생교육이용권 신청 접수",
        "[서울시] 서울사랑상품권 발행 안내",
        "정부, 서울시 시범사업 평생교육바우처 전국 확대",
        "대구 청년도약바우처 신청 접수",
        "[대구] 대구사랑상품권 발행 안내",
        "[양산시 소식] 청년문화이용권 신청 시작",
        "정부, 청년문화이용권 전국 확대 안내",
    ]
    er_drops: dict[str, list[str]] = {}
    er_out = validate_discovered([
        # 양산·예산 두 건 모두 region="" → 근거 제목 지역명 제거 후 하나로 합쳐짐(source_regions 기록)
        dsc([0], "양산시 농식품 바우처", "양산시 농식품 바우처", scope="전국", region="", national_scheme=True),
        dsc([1], "예산군 농식품바우처", "예산군 농식품바우처", scope="전국", region="", national_scheme=True),
        # 처음부터 scope=전국(national_scheme=False) + 지역 소식 제목('서울 …') → 접두사 '서울시' 제거
        dsc([2], "서울시 평생교육이용권", "서울시 평생교육이용권", scope="전국", region="", national_scheme=False),
        # 결합명('서울사랑상품권')은 region=""이어도 유지
        dsc([3], "서울사랑상품권", "서울사랑상품권", scope="전국", region="", national_scheme=True),
        # 비지역 소식 제목 + scope=전국(national_scheme=False) → 접두사 제거 안 함(제목에 '서울시 평생교육바우처' 없어 탈락)
        dsc([4], "서울시 평생교육바우처", "서울시 평생교육바우처", scope="전국", region="", national_scheme=False),
        # '대구'의 마지막 '구'를 행정 접미사로 오인하지 않고 '대구시'·'대구광역시' 접두사 제거(결합명 보존)
        dsc([5], "대구시 청년도약바우처", "대구광역시 청년도약바우처", scope="전국", region="", national_scheme=True),
        dsc([6], "대구사랑상품권", "대구사랑상품권", scope="전국", region="", national_scheme=True),
        # 지역 소식 + 비지역 제목 혼합: national_scheme=False(scope=전국)는 미적용, national_scheme=True는 제거
        dsc([7, 8], "양산시 청년문화이용권", "양산시 청년문화이용권", scope="전국", region="", national_scheme=False),
        dsc([7, 8], "양산시 청년문화이용권", "양산시 청년문화이용권", scope="전국", region="", national_scheme=True),
    ], er_titles, [], drops=er_drops)
    assert [(s.name, s.query, s.scope, s.source_regions) for s in er_out] == [
        ("농식품 바우처", "농식품 바우처", "전국", ("양산시",)),
        ("평생교육이용권", "평생교육이용권", "전국", ("서울",)),
        ("서울사랑상품권", "서울사랑상품권", "전국", ()),
        ("청년도약바우처", "청년도약바우처", "전국", ("대구",)),
        ("대구사랑상품권", "대구사랑상품권", "전국", ()),
        ("청년문화이용권", "청년문화이용권", "전국", ("양산시",)),
    ]
    assert er_drops == {"중복": ["농식품바우처"], "제목없음": ["서울시 평생교육바우처", "양산시 청년문화이용권"]}


@pytest.mark.parametrize("url, expected", [
    ("https://www.foodvoucher.go.kr/info", True),
    ("https://www.mohw.go.kr/a", True),
    ("https://basicpension.mohw.go.kr/a", True),
    ("https://www.bokjiro.go.kr/a", True),
    ("https://www.gov.kr/portal/a", True),
    ("https://www.korea.kr/news/a", True),
    ("https://www.energyv.or.kr/a", True),
    ("https://www.seoul.go.kr/a", False),
    ("https://www.gg.go.kr/a", False),
    ("https://www.gyeongnam.go.kr/a", False),
    ("https://www.yangsan.go.kr/a", False),
    ("https://www.yesan.go.kr/a", False),
    ("https://www.pc.go.kr/a", False),
    ("https://blog.naver.com/a", False),
])
def test_is_national_official(url, expected):
    from src.topic_finder import is_national_official
    assert is_national_official(url) is expected


def test_promoted_and_local_news_national_require_central_official_site():
    s = FakeSearch(
        news={
            "지원금 신청 시작": [
                news("[양산시 소식] 농식품 바우처 지원"),
                news("예산군, 2027년 농식품바우처 신청 접수"),
                news("[서울시] 서울사랑상품권 발행 안내"),
                news("[양산시 소식] 양산복지쿠폰 신청 시작"),
                news("[화성시] 화성시 기본수당 신청 시작"),
            ],
        },
        web={
            "2026년 농식품 바우처": [
                gov("양산시 농식품 바우처", "https://www.yangsan.go.kr/fv"),
                gov("농식품 바우처 안내", "https://www.foodvoucher.go.kr/info"),
            ],
            "2026년 서울사랑상품권": [gov("서울사랑상품권 안내", "https://www.seoul.go.kr/pay")],
            "2026년 양산복지쿠폰": [gov("양산복지쿠폰", "https://www.yangsan.go.kr/coupon")],
            "2026년 기본수당": [gov("화성시 기본수당", "https://www.hscity.go.kr/basic")],
        },
    )
    disc = DiscoveredList(items=[
        dsc([0], "양산시 농식품 바우처", "양산시 농식품 바우처", scope="시군구", region="양산시", national_scheme=True),
        dsc([1], "예산군 농식품바우처", "예산군 농식품바우처", scope="시군구", region="예산군", national_scheme=True),
        dsc([2], "서울사랑상품권", "서울사랑상품권", scope="광역", region="서울시", national_scheme=True),
        # 처음부터 scope=전국(national_scheme=False)이지만 근거 제목이 모두 지역 소식 → 중앙 사이트 확인 적용
        dsc([3], "양산복지쿠폰", "양산복지쿠폰", scope="전국", region="", national_scheme=False),
        dsc([4], "화성시 기본수당", "화성시 기본수당", scope="시군구", region="화성시", national_scheme=True),
    ]).model_dump_json()
    phrased = PhrasedList(items=[
        # AI가 참고 뉴스의 지역명을 다시 넣으면 코드 검사로 걸려 기본 문장으로 대체
        {"key": "농식품바우처:2026:new", "topic": "양산시 농식품 바우처 신청 자격과 지원 대상"},
    ]).model_dump_json()
    gen = FakeGen([disc, phrased])
    result = find_candidates(s, TopicWriter(gen), [], [], today=TODAY, slot=0)
    assert [c.seed.name for c in result.candidates] == ["농식품 바우처"]
    c = result.candidates[0]
    assert c.seed.scope == "전국" and c.seed.region == ""
    assert c.official_hosts[0] == "foodvoucher.go.kr"
    assert c.topic == "농식품 바우처 신청 자격과 받는 방법"
    assert "양산" not in c.topic and "예산" not in c.topic
    assert result.stats.assess_drops["전국확인안됨"] == ["서울사랑상품권", "양산복지쿠폰", "기본수당"]
    assert "전국확인안됨 3" in result.summary
    # 이미 쓴 글(띄어쓰기만 다름)이면 기작성으로 빠짐
    already = find_candidates(
        s, TopicWriter(FakeGen([disc])), [], [written("농식품바우처")], today=TODAY, slot=0,
    )
    assert already.candidates == []
    assert "농식품 바우처" in already.stats.assess_drops.get("기작성", [])
    # 공식 결과가 아예 0건인 전국 승격 후보도 '전국확인안됨'으로 기록
    empty_s = FakeSearch(
        news={"지원금 신청 시작": [news("[양산시 소식] 빈결과바우처 신청 시작")]},
        web={"2026년 빈결과바우처": []},
    )
    empty_disc = DiscoveredList(items=[
        dsc([0], "양산시 빈결과바우처", "양산시 빈결과바우처", scope="시군구", region="양산시", national_scheme=True),
    ]).model_dump_json()
    empty_res = find_candidates(empty_s, TopicWriter(FakeGen([empty_disc])), [], [], today=TODAY, slot=0)
    assert empty_res.candidates == []
    assert empty_res.stats.assess_drops == {"전국확인안됨": ["빈결과바우처"]}
    # 해가 바뀐 new_year 분기에서도 전국 승격 후보는 지자체 사이트만 있으면 탈락, 중앙 사이트면 통과
    ny_local = FakeSearch(web={"2027년 농식품 바우처": [gov("2027년 농식품 바우처 안내", "https://www.yangsan.go.kr/a")]})
    ny_seed = Seed("농식품 바우처", "농식품 바우처", (), "지원금", discovered=True, scope="전국",
                   news_titles=("[양산시 소식] 농식품 바우처 지원",), national_from_local=True)
    ny_drop = find_candidates(ny_local, None, [ny_seed], [written("농식품바우처", year=2026)], today=date(2027, 1, 10))
    assert ny_drop.candidates == [] and ny_drop.stats.assess_drops == {"전국확인안됨": ["농식품 바우처"]}
    ny_central = FakeSearch(web={"2027년 농식품 바우처": [
        gov("2027년 농식품 바우처 안내", "https://www.yangsan.go.kr/a"),
        gov("2027년 농식품 바우처 안내", "https://www.foodvoucher.go.kr/a"),
    ]})
    ny_ok = find_candidates(ny_central, None, [ny_seed], [written("농식품바우처", year=2026)], today=date(2027, 1, 10))
    assert [(c.kind, c.year, c.official_hosts[0]) for c in ny_ok.candidates] == [("new_year", 2027, "foodvoucher.go.kr")]


def test_real_regional_schemes_and_compare_grouping_stay_intact():
    s = FakeSearch(
        news={
            "지원금 신청 시작": [
                news("경기도 어린이 청소년 교통비 지원 신청 시작"),
                news("서울시 청년 수당 모집 시작"),
                news("부산시 청년 수당 신청 접수"),
            ],
        },
        web={
            "2026년 경기도 어린이 청소년 교통비": [gov("경기도 어린이 청소년 교통비", "https://www.gg.go.kr/bus")],
            "2026년 청년 수당": [gov("청년 수당 안내", "https://www.seoul.go.kr/youth")],
        },
    )
    disc = DiscoveredList(items=[
        dsc([0], "경기도 어린이 청소년 교통비", "경기 청소년 교통비", scope="광역", region="경기도",
            group="어린이 청소년 교통비", agency="경기도", national_scheme=False),
        dsc([1], "서울시 청년 수당", "서울 청년 수당", scope="광역", region="서울시",
            group="청년 수당", agency="서울시", national_scheme=False),
        dsc([2], "부산시 청년 수당", "부산 청년 수당", scope="광역", region="부산시",
            group="청년 수당", agency="부산시", national_scheme=False),
    ]).model_dump_json()
    phrased = PhrasedList(items=[
        {"key": "경기도어린이청소년교통비:2026:new", "topic": "경기도 어린이 청소년 교통비 신청 대상과 방법"},
        {"key": "청년수당지역별비교:2026:new", "topic": "청년 수당 지역별 비교 대상과 지원 금액"},
    ]).model_dump_json()
    result = find_candidates(s, TopicWriter(FakeGen([disc, phrased])), [], [], today=TODAY, slot=0)
    by = {c.seed.name: c for c in result.candidates}
    assert set(by) == {"경기도 어린이 청소년 교통비", "청년 수당 지역별 비교"}
    gg = by["경기도 어린이 청소년 교통비"]
    assert gg.seed.scope == "광역" and gg.seed.region == "경기도" and not gg.seed.compare_with
    assert gg.topic == "경기도 어린이 청소년 교통비 신청 대상과 방법"
    cmp = by["청년 수당 지역별 비교"]
    assert cmp.seed.compare_with == ("서울시", "부산시")


def test_phrase_prompt_and_valid_topic_block_regions_for_promoted_national_only():
    from src.topic_finder import build_phrase_prompt
    promoted = Candidate(
        Seed("농식품 바우처", "농식품 바우처", (), "지원금", discovered=True, scope="전국",
             news_titles=("[양산시 소식] 농식품 바우처 지원",), national_from_local=True,
             source_regions=("양산시",)),
        "new", 2026, news_titles=["[양산시 소식] 농식품 바우처 지원"],
    )
    prompt = build_phrase_prompt([promoted])
    assert "범위=전국" in prompt and "지역명을 넣지 않는다" in prompt
    assert valid_topic("농식품 바우처 신청 자격과 지원 대상", promoted)
    assert valid_topic("저소득가구 농식품 바우처 신청 자격과 한도", promoted)
    assert valid_topic("농식품 바우처 신청 자격과 방법도 확인", promoted)
    assert valid_topic("농식품 바우처 신청시 확인 사항 정리", promoted)
    assert not valid_topic("양산시 농식품 바우처 신청 자격과 지원 대상", promoted)
    assert not valid_topic("2026년 양산시 농식품 바우처 신청 방법", promoted)
    assert not valid_topic("양산 농식품 바우처 신청 자격과 지원 방법", promoted)
    assert not valid_topic("경남 농식품 바우처 신청 자격과 지원 방법", promoted)
    assert not valid_topic("화성시 농식품 바우처 신청 자격과 지원 방법", promoted)
    assert not valid_topic("농식품 바우처 화성시 신청 대상과 방법", promoted)
    assert not valid_topic("농식품 바우처 화성시에서 신청 방법", promoted)
    # 기본 전국 제도(도시가스 등)에는 오탐 없음
    gas = Candidate(seed("도시가스 요금 경감", cat="절약"), "new", 2026)
    assert valid_topic("도시가스 요금 경감 신청 자격과 받는 방법", gas)
