"""판별 모델 함께 돌려 보기(data/decision_shadow.csv) 1주 집계.

사용: .venv/bin/python scripts/decision_shadow_report.py [--since YYYY-MM-DD] [--in-price 0.5 --out-price 3.0]
  --in-price/--out-price: 지금 판정기 모델의 100만 토큰당 달러(입력 / 출력+생각). 공식 가격표로 확인해 넣는다.
  판별 모델은 무료 키(DECISION_API_KEY)로 불러 실제 비용 0. 유료로 바꿀 때 예상 비용은 입력 100만 토큰당 0.10달러,
  출력 0(2026-12-10 공식 문서)으로 계산한다.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DECISION_USD_PER_M = 0.10


def link(name: str) -> str:
    """미리보기 파일 이름(w<Pixabay 번호>.jpg) → Pixabay 사진 주소(미리보기 파일은 보관함 정리로 지워질 수 있음)."""
    stem = Path(name).stem.lstrip("wi")
    return f"https://pixabay.com/photos/id-{stem}/" if stem.isdigit() else name


def num(v: str) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default=str(ROOT / "data" / "decision_shadow.csv"))
    ap.add_argument("--since", default="")
    ap.add_argument("--in-price", type=float, default=None)
    ap.add_argument("--out-price", type=float, default=None)
    ap.add_argument("--usd-krw", type=float, default=1400.0)
    a = ap.parse_args()
    path = Path(a.file)
    if not path.exists():
        print("기록 없음:", path)
        return 1
    rows = [r for r in csv.DictReader(path.open(encoding="utf-8")) if r["time_kst"] >= a.since]
    if not rows:
        print("기간 안 기록 없음")
        return 1
    status: dict[str, int] = {}
    for r in rows:
        status[r["decision_status"]] = status.get(r["decision_status"], 0) + 1
    comparable = [r for r in rows if r["differ"] in ("0", "1")]
    differ = [r for r in comparable if r["differ"] == "1"]
    print(f"기간: {rows[0]['time_kst']} ~ {rows[-1]['time_kst']}, 판정 묶음 {len(rows)}개")
    print("판별 모델 상태:", ", ".join(f"{k} {v}" for k, v in sorted(status.items())))
    if comparable:
        print(f"일치율: {len(comparable) - len(differ)}/{len(comparable)} "
              f"({(len(comparable) - len(differ)) / len(comparable):.0%})")
    p_in = sum(num(r["primary_prompt_tokens"]) for r in rows)
    p_out = sum(num(r["primary_output_tokens"]) + num(r["primary_thought_tokens"]) for r in rows)
    d_in = sum(num(r["decision_tokens"]) for r in rows)
    p_ms = [num(r["primary_ms"]) for r in rows]
    d_ms = [num(r["decision_ms"]) for r in rows if r["decision_status"] == "ok"]
    print(f"지금 판정기({rows[-1]['primary_model']}): 입력 {p_in:,} / 출력+생각 {p_out:,} 토큰, "
          f"평균 {sum(p_ms) / len(p_ms) / 1000:.1f}초")
    print(f"판별 모델: 입력 {d_in:,} 토큰, 평균 {(sum(d_ms) / len(d_ms) / 1000) if d_ms else 0:.1f}초, "
          f"유료였다면 ${d_in * DECISION_USD_PER_M / 1e6:.4f} (약 {d_in * DECISION_USD_PER_M / 1e6 * a.usd_krw:.0f}원, 실제는 무료 키라 0)")
    if a.in_price is not None and a.out_price is not None:
        usd = (p_in * a.in_price + p_out * a.out_price) / 1e6
        print(f"지금 판정기 비용: ${usd:.4f} (약 {usd * a.usd_krw:.0f}원)")
    print("\n고른 사진이 다른 묶음(지금 → 판별, 점수는 [금지요소, 주제적합]):")
    for r in differ:
        files = r["files"].split()
        print(f"- {r['time_kst']} {r['topic']} / {r['query']}: {r['primary_pick'] or '없음'} → "
              f"{r['decision_pick'] or '없음'}  사진 {[link(f) for f in files]}  점수 {json.loads(r['decision_scores'])}")
    banned = [r for r in comparable if r["primary_pick"] != ""
              and (json.loads(r["decision_scores"])[int(r["primary_pick"])] or [0])[0] >= 0.5]
    print(f"\n지금 판정기가 고른 사진을 판별 모델이 금지요소로 본 경우: {len(banned)}건")
    for r in banned:
        f = r["files"].split()[int(r["primary_pick"])]
        print(f"- {r['time_kst']} {r['topic']}: {link(f)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
