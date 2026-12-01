"""매시간 아주 짧은 Flex 요청 하나로 혼잡 여부를 기록한다(jalcheck-flex-probe.timer).

  .venv/bin/python scripts/flex_probe.py            # 시험 요청 1번 → data/flex_log.csv
  .venv/bin/python scripts/flex_probe.py --report   # 한국 시간대별 성공·혼잡 표

요청은 "1+1" 수준(입력·출력 수십 토큰)이라 하루 24번이어도 비용은 무시할 만하다.
일반 요금으로 다시 보내지 않는다(혼잡 여부만 재는 것이 목적).
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import flex_stats  # noqa: E402
from src.config import load_settings  # noqa: E402

PROBE_TIMEOUT_MS = 900_000


def probe() -> str:
    from google import genai
    from google.genai import types

    settings = load_settings()
    settings.require("gemini_api_key", "gemini_model")
    client = genai.Client(api_key=settings.gemini_api_key)
    start = time.time()
    try:
        client.models.generate_content(
            model=settings.gemini_model, contents="1+1=? 숫자만",
            config=types.GenerateContentConfig(
                service_tier=types.ServiceTier.FLEX, max_output_tokens=20,
                http_options=types.HttpOptions(timeout=PROBE_TIMEOUT_MS)))
        result = "ok"
    except Exception as exc:  # noqa: BLE001 - 결과 종류만 기록
        result = flex_stats.outcome(exc)
    seconds = time.time() - start
    flex_stats.record(flex_stats.log_path(settings), "probe", settings.gemini_model, result, seconds)
    return f"{result} {seconds:.1f}초"


def report() -> str:
    rows = flex_stats.read(flex_stats.log_path(load_settings()))
    if not rows:
        return "기록 없음"
    lines = [f"기록 {len(rows)}건 ({rows[0].get('time_utc')} ~ {rows[-1].get('time_utc')} UTC)",
             "한국시각  성공  혼잡  기타  성공 시 평균 대기"]
    for hour, h in flex_stats.by_hour(rows).items():
        secs = f"{h['seconds']:.0f}초" if h["seconds"] is not None else "-"
        lines.append(f"{hour:02d}시     {h['ok']:4d}  {h['busy']:4d}  {h['other']:4d}  {secs}")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--report", action="store_true", help="시간대별 표만 출력")
    args = ap.parse_args()
    print(report() if args.report else probe())


if __name__ == "__main__":
    main()
