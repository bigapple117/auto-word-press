"""자료 캐시 비교 시험(2026-12-05): 같은 자료로 글 한 편을 캐시 없이 / 캐시로 한 번씩 만들어 품질·토큰·비용을 비교한다.

발행·장부 기록 없음. 자료는 한 번만 모아 두 방식에 똑같이 준다. 초안 → 검토 → 사실 확인까지 실제 작업과 같다.
Flex는 실제처럼 켜되 혼잡하면 기다리지 않고 바로 일반 요금으로 보낸다(시험 시간 단축).

    nice -n 15 .venv/bin/python scripts/cache_trial.py "주제" [--modes off,on]
결과: data/cache_trial/<시각>/<off|on>/content.json·blog.html, report.txt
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
from src.pipeline import Services, gather_sources, sources_from  # noqa: E402

# gemini-3.8-flash 2026-12 단가(달러/100만 토큰, 공식 요금표). Flex는 입력·출력·캐시 읽기 절반, 보관료는 같음.
PRICE = {"input": 0.75, "cache_read": 0.075, "output": 3.75, "storage_hour": 0.50}
KRW = 1470


def cost_usd(rows: list[dict], cache_tokens: int, cache_hours: float) -> float:
    total = 0.0
    for r in rows:
        half = 0.5 if r["flex"] else 1.0
        plain = r["prompt"] - r["cached"]
        total += half * (plain * PRICE["input"] + r["cached"] * PRICE["cache_read"]
                         + (r["output"] + r["thoughts"]) * PRICE["output"]) / 1e6
    return total + cache_tokens * PRICE["storage_hour"] * cache_hours / 1e6


def run(settings, topic, sources, news, recent, cache: bool, out: Path) -> str:
    gen = ContentGenerator.from_settings(settings, cache=cache, flex_waits=(), flex_log=None)  # 시험은 Flex 통계에 섞지 않음
    gen.usage = []
    created: list[int] = []
    create = gen.client.caches.create

    def counting_create(**kw):   # 캐시 크기(보관료 계산용)
        c = create(**kw)
        created.append(getattr(getattr(c, "usage_metadata", None), "total_token_count", 0) or 0)
        return c
    gen.client.caches.create = counting_create

    started = time.time()
    with gen.source_cache(sources):
        result = gen.generate(topic, sources, 30, news=news, recent_titles=recent)
        result = gen.review(topic, sources, 30, result)
        result, fact = gen.fact_check(topic, sources, 30, result)
    hours = (time.time() - started) / 3600
    usd = cost_usd(gen.usage, sum(created), hours)

    out.mkdir(parents=True, exist_ok=True)
    c = result.content
    (out / "content.json").write_text(c.model_dump_json(indent=2), encoding="utf-8")
    (out / "blog.html").write_text(f"<h1>{c.title}</h1>\n" + render_blog_html(c, sources), encoding="utf-8")
    (out / "usage.json").write_text(json.dumps(gen.usage, ensure_ascii=False, indent=1), encoding="utf-8")
    return "\n".join([
        f"[{'캐시' if cache else '캐시 없음'}] 모델 {result.model}, 작성 {result.attempts}회, {hours * 60:.0f}분",
        f"  요청 {len(gen.usage)}번, 입력 {sum(r['prompt'] for r in gen.usage):,}토큰"
        f"(캐시 읽기 {sum(r['cached'] for r in gen.usage):,}), 출력+생각 "
        f"{sum(r['output'] + r['thoughts'] for r in gen.usage):,}, 캐시 크기 {sum(created):,}",
        f"  추정 비용 ${usd:.4f} (약 {usd * KRW:.0f}원), Flex 요청 {sum(r['flex'] for r in gen.usage)}번",
        f"  제목: {c.title}",
        f"  사실 확인: {fact}",
        *[f"  경고: {w}" for w in result.warnings],
    ])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("topic")
    ap.add_argument("--modes", default="off,on")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    settings = load_settings()
    svc = Services.from_settings(settings)
    gathered = gather_sources(svc, args.topic)
    sources = sources_from(gathered["sources"])
    news = [(n["published"][5:16], n["title"]) for n in gathered["news"]]
    conn = sqlite3.connect(f"file:{settings.db_path}?mode=ro", uri=True) if settings.db_path.exists() else None
    recent = db.recent_titles(conn) if conn else []
    if not sources:
        print("자료 없음:", gathered["errors"])
        return 1
    out = settings.data_dir / "cache_trial" / datetime.now().strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    (out / "sources.json").write_text(json.dumps(gathered["sources"], ensure_ascii=False, indent=1), encoding="utf-8")
    lines = [f"주제: {args.topic}", f"자료 {len(sources)}개, {sum(len(s.text) for s in sources):,}자"]
    for mode in args.modes.split(","):
        lines.append(run(settings, args.topic, sources, news, recent, mode == "on", out / mode))
        (out / "report.txt").write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines))
    print("저장 위치:", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
