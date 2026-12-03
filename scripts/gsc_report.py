"""서치 콘솔 숫자로 글마다 노출·클릭을 보여 주고, 제목을 바꿔 볼 후보를 고른다(읽기만 함).

사용: .venv/bin/python scripts/gsc_report.py [--days 90] [--limit 10]
결과: 화면 출력 + data/gsc/<날짜>.json(제목 변경 전후 비교용 기록)
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import sys
from dataclasses import asdict
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.ai_generator import title_problems  # noqa: E402
from src.config import load_settings  # noqa: E402
from src.search_console import SearchConsole, merge_stats, title_candidates  # noqa: E402


def published_posts(base_url: str) -> list[dict]:
    posts, page = [], 1
    while True:
        r = requests.get(f"{base_url}/wp-json/wp/v2/posts", timeout=30, params={
            "per_page": 100, "page": page, "_fields": "link,title,date"})
        if r.status_code == 400:  # 마지막 쪽을 넘김
            break
        r.raise_for_status()
        batch = r.json()
        posts += [{"url": p["link"], "title": html.unescape(p["title"]["rendered"]),
                   "published": p["date"][:10]} for p in batch]
        if len(batch) < 100:
            break
        page += 1
    return posts


def line(s) -> str:
    q = ", ".join(f"{k}({i})" for k, i, _ in s.queries) or "-"
    flag = " [목차식]" if title_problems(s.title) else ""
    return (f"  노출 {s.impressions:>4} 클릭 {s.clicks:>3} 클릭률 {s.ctr:5.1%} 순위 {s.position:4.1f}"
            f" | {s.published} {s.title}{flag}\n      검색어: {q}\n      {s.url}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--min-impressions", type=int, default=20)
    args = ap.parse_args()

    settings = load_settings()
    today = dt.date.today()
    start = today - dt.timedelta(days=args.days)
    gsc = SearchConsole.from_settings(settings)
    posts = published_posts(settings.wp_base_url)
    stats = merge_stats(posts, gsc.query(start, today, ["page"]),
                        gsc.query(start, today, ["page", "query"]))

    total_i, total_c = sum(s.impressions for s in stats), sum(s.clicks for s in stats)
    print(f"기간 {start}~{today}, 발행 글 {len(stats)}편, 노출 있는 글 "
          f"{sum(1 for s in stats if s.impressions)}편, 전체 노출 {total_i} 클릭 {total_c}"
          f" (클릭률 {total_c / total_i if total_i else 0:.1%})")
    picks = title_candidates(stats, today, args.limit, min_impressions=args.min_impressions)
    print(f"\n[제목 변경 후보 {len(picks)}편] 발행 14일 이상·노출 {args.min_impressions} 이상 중 클릭률 낮은 순")
    print("\n".join(line(s) for s in picks))
    print("\n[전체 - 노출 많은 순]")
    print("\n".join(line(s) for s in sorted(stats, key=lambda s: (-s.impressions, -s.clicks))))

    out = settings.data_dir / "gsc"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{today}.json").write_text(json.dumps({
        "start": str(start), "end": str(today), "candidates": [s.url for s in picks],
        "pages": [asdict(s) for s in stats]}, ensure_ascii=False, indent=1), encoding="utf-8")
    print("\n기록:", out / f"{today}.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
