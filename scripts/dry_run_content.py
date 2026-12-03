"""주제와 참고 주소로 블로그 글 + 쇼츠 대본을 만들어 파일로만 저장한다(발행 안 함).

사용: .venv/bin/python scripts/dry_run_content.py "주제" [주소1 주소2 ...] [--seconds 30]
주소를 안 주면 네이버 검색으로 공식 자료(.go.kr 등)를 찾는다.
결과: data/dryrun/<시각>/content.json, blog.html, report.txt
"""
from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import db  # noqa: E402
from src.ai_generator import ContentGenerator  # noqa: E402
from src.blog_html import render_blog_html  # noqa: E402
from src.config import load_settings  # noqa: E402
from src.source_fetcher import fetch_sources  # noqa: E402
from src.remote_reader import GeminiPageReader  # noqa: E402
from src.source_finder import NaverSearch, find_official_urls  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("topic")
    ap.add_argument("urls", nargs="*")
    ap.add_argument("--max-sources", type=int, default=4)
    ap.add_argument("--seconds", type=int, default=30)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    settings = load_settings()
    urls, news = list(args.urls), []
    if not urls:
        search = NaverSearch.from_settings(settings)
        urls = find_official_urls(search, args.topic)
        news = search.news(args.topic, display=5)
        print("찾은 공식 주소:", *urls, sep="\n  ")
    reader = GeminiPageReader.from_settings(settings)
    sources, errors = fetch_sources(urls, max_sources=args.max_sources, fallback=reader)
    for e in errors:
        print("자료 실패:", e)
    if not sources:
        print("읽은 자료가 없어 중단합니다.")
        return 1

    started = time.time()
    news_signals = [(n.published[5:16], n.title) for n in news]
    # 실제 작업처럼 최근 글 제목을 함께 보낸다(같은 제목 틀 피하기). 장부는 읽기만 한다.
    conn = sqlite3.connect(f"file:{settings.db_path}?mode=ro", uri=True) if settings.db_path.exists() else None
    recent = db.recent_titles(conn) if conn else []
    result = ContentGenerator.from_settings(settings).generate(
        args.topic, sources, args.seconds, news=news_signals, recent_titles=recent)
    elapsed = time.time() - started

    out = settings.data_dir / "dryrun" / datetime.now().strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    c = result.content
    (out / "content.json").write_text(c.model_dump_json(indent=2), encoding="utf-8")
    (out / "sources.json").write_text(json.dumps(
        [{"id": s.id, "url": s.url, "title": s.title, "via": s.via, "text": s.text} for s in sources],
        ensure_ascii=False, indent=2), encoding="utf-8")
    html = f"<h1>{c.title}</h1>\n" + render_blog_html(c, sources)
    (out / "blog.html").write_text(html, encoding="utf-8")
    narration = sum(len(s.narration) for s in c.shorts.scenes)
    report = [
        f"모델: {result.model}, 작성 횟수: {result.attempts}, 걸린 시간: {elapsed:.0f}초",
        "자료: " + ", ".join(f"{s.id} {s.title}{' (AI 대신 읽음)' if s.via != 'direct' else ''}"
                             for s in sources),
        f"제목: {c.title}",
        f"쇼츠 내레이션: {narration}자, 장면 {len(c.shorts.scenes)}개",
        *[f"경고: {w}" for w in result.warnings],
        *[f"최근 뉴스(참고): {n.published[:16]} {n.title} {n.url}" for n in news],
    ]
    (out / "report.txt").write_text("\n".join(report), encoding="utf-8")
    print("\n".join(report))
    print("저장 위치:", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
