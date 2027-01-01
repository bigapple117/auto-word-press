"""모델 비교 시험(2026-12-07): 같은 자료로 글 한 편(초안 → 검토 → 사실 확인)을 모델별로 만들어 품질·토큰·비용을 비교한다.

발행·장부 기록 없음. 예비 모델(차선·lite)로 넘어가지 않게 모델 하나만 쓴다. Flex는 한 번 시도하고 혼잡하면 바로 일반 요금.
자료 캐시는 지원하는 모델(--cache-models)에만 켠다(Gemini 4는 createCachedContent 미지원).

    nice -n 15 .venv/bin/python scripts/model_trial.py "주제" --models gemini-4-hydrogen [--sources-from 경로/sources.json] [--thinking low]
--thinking은 시험하는 모델의 생각 정도(없으면 모델 기본값). 생각 토큰도 출력 요금이라 비용 차이가 크다.
--sources-from이 없으면 실제 작업처럼 자료를 새로 모은다(이때 법령 고르기 등에 기본 모델 호출이 생김).
결과: data/model_trial/<시각>/<모델>/content.json·blog.html·usage.json, report.txt
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from google.genai import types  # noqa: E402

from src import db  # noqa: E402
from src.ai_generator import ContentGenerator  # noqa: E402
from src.blog_html import render_blog_html  # noqa: E402
from src.config import load_settings  # noqa: E402
from src.pipeline import Services, gather_sources, sources_from  # noqa: E402

# 달러/100만 토큰, 일반 요금(공식 가격표 2026-12-07 확인). Flex는 절반. storage_hour는 명시적 캐시 보관료.
PRICES = {
    "gemini-3.8-flash": {"input": 0.75, "cache_read": 0.075, "output": 3.75, "storage_hour": 0.50},
    "gemini-3.8-flash@2027": {"input": 1.50, "cache_read": 0.15, "output": 7.50, "storage_hour": 1.00},
    "gemini-4-hydrogen": {"input": 1.50, "cache_read": 0.075, "output": 7.50, "storage_hour": 0.0},
    "gemini-helium": {"input": 1.50, "cache_read": 0.075, "output": 7.50, "storage_hour": 0.0},  # 2027-01-01 확인
    "gemini-4-neon": {"input": 3.00, "cache_read": 0.15, "output": 15.00, "storage_hour": 0.0},
}
KRW = 1470


def cost_usd(price: dict, rows: list[dict], cache_tokens: int, cache_hours: float) -> float:
    total = 0.0
    for r in rows:
        half = 0.5 if r["flex"] else 1.0
        plain = r["prompt"] - r["cached"]
        total += half * (plain * price["input"] + r["cached"] * price["cache_read"]
                         + (r["output"] + r["thoughts"]) * price["output"]) / 1e6
    return total + cache_tokens * price["storage_hour"] * cache_hours / 1e6


def set_thinking(client, level: str) -> None:
    """이 클라이언트의 모든 글쓰기 요청에 생각 정도를 넣는다(운영 코드 ai_generator는 그대로 둔다)."""
    send = client.models.generate_content

    def with_level(*, config, **kw):
        config = config.model_copy(update={"thinking_config": types.ThinkingConfig(thinking_level=level)})
        return send(config=config, **kw)
    client.models.generate_content = with_level


def run(settings, model: str, cache: bool, topic, sources, news, recent, out: Path, thinking: str | None = None) -> str:
    s = dataclasses.replace(settings, gemini_model=model)
    gen = ContentGenerator.from_settings(s, second_model=None, fallback_model=None, cache=cache,
                                         flex_waits=(), flex_log=None)  # 시험은 Flex 통계에 섞지 않음
    gen.usage = []
    if thinking:
        set_thinking(gen.client, thinking)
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

    out.mkdir(parents=True, exist_ok=True)
    c = result.content
    (out / "content.json").write_text(c.model_dump_json(indent=2), encoding="utf-8")
    (out / "blog.html").write_text(f"<h1>{c.title}</h1>\n" + render_blog_html(c, sources), encoding="utf-8")
    (out / "usage.json").write_text(json.dumps(gen.usage, ensure_ascii=False, indent=1), encoding="utf-8")
    costs = [f"${cost_usd(PRICES[k], gen.usage, sum(created), hours):.4f}"
             f"(약 {cost_usd(PRICES[k], gen.usage, sum(created), hours) * KRW:.0f}원, {k})"
             for k in (model, f"{model}@2027") if k in PRICES]
    return "\n".join([
        f"[{model}{', 캐시' if cache else ''}{f', 생각 {thinking}' if thinking else ''}] 실제 모델 {result.model}, 작성 {result.attempts}회, {hours * 60:.0f}분",
        f"  요청 {len(gen.usage)}번, 입력 {sum(r['prompt'] for r in gen.usage):,}토큰"
        f"(캐시 읽기 {sum(r['cached'] for r in gen.usage):,}), 출력 {sum(r['output'] for r in gen.usage):,}"
        f" + 생각 {sum(r['thoughts'] for r in gen.usage):,}, 캐시 크기 {sum(created):,}",
        f"  추정 비용 {' / '.join(costs) or '단가 미등록'}, Flex 요청 {sum(r['flex'] for r in gen.usage)}번",
        f"  제목: {c.title}",
        f"  사실 확인: {fact}",
        *[f"  경고: {w}" for w in result.warnings],
    ])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("topic")
    ap.add_argument("--models", default="gemini-4-hydrogen")
    ap.add_argument("--cache-models", default="gemini-3.8-flash,gemini-3.6-flash")
    ap.add_argument("--sources-from", type=Path, help="예전 시험의 sources.json(같은 자료로 비교)")
    ap.add_argument("--thinking", choices=("low", "medium", "high"), help="생각 정도(기본: 모델 기본값)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    settings = load_settings()
    news: list = []
    if args.sources_from:
        raw = json.loads(args.sources_from.read_text(encoding="utf-8"))
    else:
        gathered = gather_sources(Services.from_settings(settings), args.topic)
        raw = gathered["sources"]
        news = [(n["published"][5:16], n["title"]) for n in gathered["news"]]
    sources = sources_from(raw)
    if not sources:
        print("자료 없음")
        return 1
    conn = sqlite3.connect(f"file:{settings.db_path}?mode=ro", uri=True) if settings.db_path.exists() else None
    recent = db.recent_titles(conn) if conn else []
    out = settings.data_dir / "model_trial" / datetime.now().strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    (out / "sources.json").write_text(json.dumps(raw, ensure_ascii=False, indent=1), encoding="utf-8")
    lines = [f"주제: {args.topic}", f"자료 {len(sources)}개, {sum(len(s.text) for s in sources):,}자"
             + (f" (재사용: {args.sources_from})" if args.sources_from else "")]
    cache_models = set(args.cache_models.split(","))
    for model in args.models.split(","):
        try:
            lines.append(run(settings, model, model in cache_models, args.topic, sources, news, recent, out / model,
                             args.thinking))
        except Exception as e:   # 한 모델 실패가 다른 모델 시험을 막지 않게
            lines.append(f"[{model}] 실패: {type(e).__name__}: {e}")
        (out / "report.txt").write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines))
    print("저장 위치:", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
