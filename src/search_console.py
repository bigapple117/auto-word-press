"""구글 서치 콘솔에서 글마다 노출·클릭 수를 읽어 온다(보기 전용 서비스 계정).

키 파일 위치는 .env GOOGLE_SERVICE_ACCOUNT_FILE. 서치 콘솔에는 이 서비스 계정이
'제한됨'(보기 전용) 사용자로 추가돼 있다(2026-12-03).
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from urllib.parse import quote

SCOPE = "https://www.googleapis.com/auth/webmasters.readonly"
API = "https://searchconsole.googleapis.com/webmasters/v3/sites/{site}/searchAnalytics/query"


@dataclass
class PageStat:
    url: str
    title: str = ""
    published: str = ""          # YYYY-MM-DD
    clicks: int = 0
    impressions: int = 0
    position: float = 0.0       # 평균 순위(노출 0이면 0)
    queries: list[tuple[str, int, int]] = field(default_factory=list)  # (검색어, 노출, 클릭)

    @property
    def ctr(self) -> float:
        return self.clicks / self.impressions if self.impressions else 0.0


class SearchConsole:
    def __init__(self, session, site_url: str):
        self.session = session
        self.url = API.format(site=quote(site_url, safe=""))

    @classmethod
    def from_settings(cls, settings) -> "SearchConsole":
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account

        path = settings.google_service_account_file
        if not path:
            raise RuntimeError(".env GOOGLE_SERVICE_ACCOUNT_FILE이 비어 있습니다")
        creds = service_account.Credentials.from_service_account_file(path, scopes=[SCOPE])
        return cls(AuthorizedSession(creds), settings.wp_base_url.rstrip("/") + "/")

    def query(self, start: dt.date, end: dt.date, dimensions: list[str],
              row_limit: int = 25000) -> list[dict]:
        rows, offset = [], 0
        while True:
            r = self.session.post(self.url, json={
                "startDate": str(start), "endDate": str(end), "dimensions": dimensions,
                "rowLimit": row_limit, "startRow": offset}, timeout=60)
            r.raise_for_status()
            page = r.json().get("rows", [])
            rows += page
            if len(page) < row_limit:
                return rows
            offset += row_limit


def _combine(rows: list[dict]) -> tuple[int, int, float]:
    """같은 글의 여러 주소 줄을 (클릭, 노출, 평균 순위) 하나로 합친다.

    '#목차' 주소의 노출은 글 주소와 같은 검색 결과에 함께 뜬 것이라 더하면 두 번 센다.
    클릭은 한 주소에만 적히므로 모두 더한다. '#' 줄만 있으면 노출이 가장 많은 줄을 쓴다.
    """
    clicks = sum(int(r["clicks"]) for r in rows)
    main = ([r for r in rows if "#" not in r["keys"][0]]
            or [max(rows, key=lambda r: r["impressions"])])
    impressions = sum(int(r["impressions"]) for r in main)
    weighted = sum(r["impressions"] * float(r.get("position", 0)) for r in main)
    return clicks, impressions, weighted / impressions if impressions else 0.0


def merge_stats(posts: list[dict], page_rows: list[dict], query_rows: list[dict],
                top_queries: int = 3) -> list[PageStat]:
    """발행 글 목록(url·title·published)에 서치 콘솔 숫자를 붙인다. 노출 없는 글도 0으로 남긴다."""
    norm = lambda u: u.split("#")[0].split("?")[0].rstrip("/") + "/"  # noqa: E731
    stats = {norm(p["url"]): PageStat(norm(p["url"]), p.get("title", ""), p.get("published", ""))
             for p in posts}
    pages: dict[str, list[dict]] = {}
    for row in page_rows:
        pages.setdefault(norm(row["keys"][0]), []).append(row)
    by_query: dict[str, dict[str, list[dict]]] = {}
    for row in query_rows:
        page, q = row["keys"]
        by_query.setdefault(norm(page), {}).setdefault(q, []).append(row)
    for url, s in stats.items():
        if url in pages:
            s.clicks, s.impressions, s.position = _combine(pages[url])
        merged = [(q, _combine(rows)) for q, rows in by_query.get(url, {}).items()]
        s.queries = sorted(((q, i, c) for q, (c, i, _) in merged),
                           key=lambda x: (-x[1], -x[2]))[:top_queries]
    return list(stats.values())


def title_candidates(stats: list[PageStat], today: dt.date, limit: int = 10,
                     min_age_days: int = 14, min_impressions: int = 20) -> list[PageStat]:
    """제목을 바꿔 볼 후보: 발행 후 충분히 지났고, 검색에 보이는데 클릭이 적은 글.

    노출이 거의 없는 글은 제목을 바꿔도 전후 비교가 안 되므로 뺀다(시험 목적).
    클릭률이 낮은 순, 같으면 노출 많은 순(바꿨을 때 얻을 게 큰 글부터).
    """
    cutoff = today - dt.timedelta(days=min_age_days)
    ok = [s for s in stats
          if s.impressions >= min_impressions and s.published
          and dt.date.fromisoformat(s.published[:10]) <= cutoff]
    return sorted(ok, key=lambda s: (s.ctr, -s.impressions))[:limit]
