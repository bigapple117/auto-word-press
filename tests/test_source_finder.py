import pytest

from src.source_finder import (NaverSearch, SearchError, SearchHit, is_official,
                               find_official_urls, is_local, official_candidates, _off_topic)


@pytest.mark.parametrize("url, ok", [
    ("https://www.nts.go.kr/nts/a", True),
    ("https://www.gov.kr/mw/x", True),
    ("https://www.nhis.or.kr/x", True),
    ("https://www.mnuri.kr/", True),
    ("https://www.energyv.or.kr/", True),
    ("https://mnuri.kr.evil.com/", False),
    ("https://blog.naver.com/abc", False),
    ("https://fake-nts.go.kr.evil.com/", False),
    ("https://cafe.daum.net/x", False),
])
def test_is_official(url, ok):
    assert is_official(url) is ok


def test_candidates_keep_order_skip_unofficial_unreadable_and_duplicates():
    hits = [SearchHit("a", u, "") for u in [
        "https://blog.naver.com/x",
        "https://www.nts.go.kr/1",
        "https://hometax.go.kr/websquare/websquare.html?w2xPath=/ui/pp/index_pp.xml",
        "https://www.nts.go.kr/1",
        "https://www.gov.kr/2",
    ]]
    assert official_candidates(hits) == ["https://www.nts.go.kr/1", "https://www.gov.kr/2"]
    assert official_candidates(hits, limit=1) == ["https://www.nts.go.kr/1"]


class FakeResp:
    def __init__(self, status, data=None, text=""):
        self.status_code = status
        self._data = data
        self.text = text

    def json(self):
        if self._data is None:
            raise ValueError
        return self._data


class FakeSession:
    def __init__(self, resp):
        self.resp = resp
        self.calls = []

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        return self.resp


def test_web_search_sends_hub_headers_and_cleans_text():
    session = FakeSession(FakeResp(200, {"items": [
        {"title": "국세청&gt;<b>근로장려금</b>", "link": "https://www.nts.go.kr/a", "description": "<b>신청</b>자격"}]}))
    hits = NaverSearch("ID", "SECRET", session=session).web("근로장려금", display=5)
    method, url, kw = session.calls[0]
    assert method == "GET" and url == "https://naverapihub.apigw.ntruss.com/search/v1/webkr"
    assert kw["headers"] == {"X-NCP-APIGW-API-KEY-ID": "ID", "X-NCP-APIGW-API-KEY": "SECRET"}
    assert kw["params"]["query"] == "근로장려금" and kw["params"]["display"] == 5
    assert hits == [SearchHit("국세청>근로장려금", "https://www.nts.go.kr/a", "신청자격", "")]


def test_news_prefers_original_link_and_sorts_by_date():
    session = FakeSession(FakeResp(200, {"items": [
        {"title": "t", "originallink": "https://news.example/1", "link": "https://n.news.naver.com/1",
         "description": "", "pubDate": "Mon, 02 Nov 2026 07:50:00 +0900"}]}))
    hits = NaverSearch("i", "s", session=session).news("근로장려금")
    assert hits[0].url == "https://news.example/1" and hits[0].published.startswith("Mon")
    assert session.calls[0][2]["params"]["sort"] == "date"


def test_trend_parses_results():
    from datetime import date
    session = FakeSession(FakeResp(200, {"results": [
        {"title": "근로장려금", "data": [{"period": "2026-08-01", "ratio": 100}]}]}))
    out = NaverSearch("i", "s", session=session).trend(["근로장려금"], date(2026, 8, 1), date(2026, 10, 31))
    assert out == {"근로장려금": [("2026-08-01", 100)]}
    assert session.calls[0][0] == "POST"


@pytest.mark.parametrize("resp, msg", [
    (FakeResp(401), "인증 실패"),
    (FakeResp(429), "한도 초과"),
    (FakeResp(500, text="boom"), "오류 500"),
    (FakeResp(200), "JSON"),
])
def test_errors(resp, msg):
    with pytest.raises(SearchError, match=msg):
        NaverSearch("i", "s", session=FakeSession(resp)).web("x")


def test_local_government_pages_go_last_unless_title_names_the_program():
    class S:
        def web(self, q, display=30):
            return [SearchHit(t, u, "") for t, u in [
                ("사업개요 | The 경기패스", "https://www.gg.go.kr/a"),
                ("대중교통비 환급지원(K-패스)", "https://www.busan.go.kr/b"),
                ("모두의카드 - 국토교통부", "https://www.molit.go.kr/c"),
                ("기후동행카드 안내", "https://news.seoul.go.kr/d")]]
    assert is_local("https://www.incheon.go.kr/x") and not is_local("https://www.smartcity.go.kr/x")
    assert find_official_urls(S(), "K-패스 환급 대상", limit=3) == [
        "https://www.busan.go.kr/b", "https://www.molit.go.kr/c", "https://www.gg.go.kr/a"]
    assert find_official_urls(S(), "기후동행카드 신청 방법", limit=2) == [
        "https://news.seoul.go.kr/d", "https://www.molit.go.kr/c"]   # 제목에 이름이 있는 서울시 페이지가 앞으로


def test_relevant_pages_first_and_program_name_searched_too():
    """'교육급여' 글에 한부모·생계급여 페이지가 먼저 들어가던 문제(2026-12-05)."""
    class S:
        queries: list[str] = []

        def web(self, q, display=30):
            self.queries.append(q)
            if q == "교육급여":
                return [SearchHit("교육급여 안내 | 교육부", "https://www.moe.go.kr/edu", ""),
                        SearchHit("한부모가족 지원", "https://www.mogef.go.kr/a", "")]
            return [SearchHit("한부모가족 자녀양육 지원", "https://www.mogef.go.kr/a", ""),
                    SearchHit("생계급여 | 정부24", "https://www.gov.kr/b", ""),
                    SearchHit("기초생활보장 급여", "https://www.daegu.go.kr/c", "교육급여 지급 기준"),
                    SearchHit("블로그 글", "https://blog.naver.com/x", "교육급여")]
    s = S()
    assert find_official_urls(s, "교육급여 지원 대상과 신청 방법", limit=4) == [
        "https://www.moe.go.kr/edu", "https://www.daegu.go.kr/c",     # 제목에 이름 → 요약에 이름 순
        "https://www.mogef.go.kr/a", "https://www.gov.kr/b"]          # 없는 것은 빼지 않고 뒤로(검색 순서 유지)
    assert s.queries == ["교육급여 지원 대상과 신청 방법", "교육급여"]


def test_program_name_search_failure_keeps_first_results():
    class S:
        def web(self, q, display=30):
            if q == "교육급여":
                raise SearchError("한도 초과")
            return [SearchHit("교육급여", "https://www.moe.go.kr/edu", "")]
    assert find_official_urls(S(), "교육급여 지원 대상과 신청 방법") == ["https://www.moe.go.kr/edu"]


def test_no_second_search_when_topic_is_program_name():
    class S:
        calls = 0

        def web(self, q, display=30):
            S.calls += 1
            return []
    find_official_urls(S(), "교육급여")
    assert S.calls == 1


def test_bills_go_last_and_search_order_kept_among_relevant_pages():
    class S:
        def web(self, q, display=30):
            return [SearchHit("조세특례제한법 일부개정법률안", "https://likms.assembly.go.kr/a", "월세 공제 성실사업자"),
                    SearchHit("세금절약 가이드", "https://www.nts.go.kr/guide", "성실사업자 월세 세액공제 요건"),
                    SearchHit("연말정산 안내", "https://www.nts.go.kr/other", "의료비 교육비"),
                    SearchHit("성실사업자 월세 세액공제", "https://www.nts.go.kr/new", "")]
    assert find_official_urls(S(), "성실사업자 월세 공제 대상") == [
        "https://www.nts.go.kr/guide", "https://www.nts.go.kr/new",       # 관련 페이지는 검색 순서 그대로
        "https://www.nts.go.kr/other", "https://likms.assembly.go.kr/a"]  # 무관한 페이지, 법률안 순으로 뒤에


def test_review_cases_bill_pattern_merged_hits_and_field_boundaries():
    """Codex 리뷰(2026-12-05) 재현 사례."""
    class S:
        def web(self, q, display=30):
            if q == "교육급여":
                return [SearchHit("복지 안내", "https://www.moe.go.kr/b", "교육급여 지급 기준")]
            return [SearchHit("교육급여 관련 법률안내", "https://www.moe.go.kr/a", ""),   # '법률안'이 들어가도 법률안 아님
                    SearchHit("복지 안내", "https://www.moe.go.kr/b", ""),               # 두 번째 검색 요약에 이름 있음
                    SearchHit("장애수당 안내", "https://www.moe.go.kr/c", ""),
                    SearchHit("[2101856] 초·중등교육법 일부개정법률안", "https://likms.assembly.go.kr/d", "교육급여"),
                    SearchHit("교육급여 안내", "https://www.moe.go.kr/e", "")]
    assert find_official_urls(S(), "교육급여 지원 대상과 신청 방법") == [
        "https://www.moe.go.kr/a", "https://www.moe.go.kr/b", "https://www.moe.go.kr/e",
        "https://www.moe.go.kr/c", "https://likms.assembly.go.kr/d"]
    # 제목 끝 '교육'과 요약 앞 '급여' 사이에 '육급'을 만들지 않음: 이어 붙이면 3/5, 따로 보면 2/5(무관)
    assert _off_topic([SearchHit("자녀 교육", "https://x.go.kr", "급여 안내")], "교육급여지원")
