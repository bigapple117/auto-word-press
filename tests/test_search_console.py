import datetime as dt

from src.search_console import PageStat, SearchConsole, merge_stats, title_candidates


def test_merge_stats_matches_urls_and_keeps_zero_pages():
    posts = [{"url": "https://jalcheck.com/a/", "title": "가", "published": "2026-11-01"},
             {"url": "https://jalcheck.com/b/", "title": "나", "published": "2026-11-02"}]
    pages = [{"keys": ["https://jalcheck.com/a"], "clicks": 2, "impressions": 50, "position": 7.5},
             {"keys": ["https://jalcheck.com/other/"], "clicks": 1, "impressions": 9}]
    queries = [{"keys": ["https://jalcheck.com/a/", "q1"], "clicks": 0, "impressions": 5},
               {"keys": ["https://jalcheck.com/a/", "q2"], "clicks": 1, "impressions": 30}]
    stats = {s.url: s for s in merge_stats(posts, pages, queries)}
    assert len(stats) == 2  # 발행 글만, 노출 없는 글도 포함
    a = stats["https://jalcheck.com/a/"]
    assert (a.clicks, a.impressions, a.position) == (2, 50, 7.5)
    assert a.queries[0] == ("q2", 30, 1)
    assert stats["https://jalcheck.com/b/"].impressions == 0


def test_merge_stats_combines_section_links():
    """'#목차' 줄이 글 숫자를 덮어쓰거나 노출을 두 번 세지 않는다(2026-12-24)."""
    u = "https://jalcheck.com/a/"
    posts = [{"url": u}, {"url": "https://jalcheck.com/b/"}]
    pages = [{"keys": [u], "clicks": 4, "impressions": 30, "position": 12.0},
             {"keys": [u + "?m=1"], "clicks": 0, "impressions": 10, "position": 8.0},
             {"keys": [u + "#jc-sec-1"], "clicks": 1, "impressions": 23, "position": 7.0},
             {"keys": ["https://jalcheck.com/b/#jc-sec-1"], "clicks": 0, "impressions": 3, "position": 5.0},
             {"keys": ["https://jalcheck.com/b/#jc-sec-2"], "clicks": 1, "impressions": 6, "position": 6.0}]
    queries = [{"keys": [u, "q"], "clicks": 0, "impressions": 10, "position": 7},
               {"keys": [u + "#jc-sec-1", "q"], "clicks": 1, "impressions": 9, "position": 7}]
    a, b = merge_stats(posts, pages, queries)
    assert (a.clicks, a.impressions, a.position) == (5, 40, 11.0)
    assert a.queries == [("q", 10, 1)]
    assert (b.clicks, b.impressions, b.position) == (1, 6, 6.0)


def test_title_candidates_filters_new_and_unseen_pages():
    today = dt.date(2026, 12, 3)
    s = [PageStat("old-low", published="2026-11-01", impressions=100, clicks=0),
         PageStat("old-mid", published="2026-11-01", impressions=200, clicks=2),
         PageStat("old-good", published="2026-11-01", impressions=100, clicks=10),
         PageStat("too-new", published="2026-11-25", impressions=300, clicks=0),
         PageStat("unseen", published="2026-11-01", impressions=5, clicks=0)]
    picks = [p.url for p in title_candidates(s, today, limit=2)]
    assert picks == ["old-low", "old-mid"]


def test_query_pages_through_results():
    class Resp:
        def __init__(self, rows): self.rows = rows
        def raise_for_status(self): pass
        def json(self): return {"rows": self.rows}

    calls = []

    class Session:
        def post(self, url, json, timeout):
            calls.append(json["startRow"])
            return Resp([{}] * (2 if json["startRow"] == 0 else 1))

    gsc = SearchConsole(Session(), "https://jalcheck.com/")
    assert "https%3A%2F%2Fjalcheck.com%2F" in gsc.url
    rows = gsc.query(dt.date(2026, 11, 1), dt.date(2026, 12, 1), ["page"], row_limit=2)
    assert len(rows) == 3 and calls == [0, 2]
