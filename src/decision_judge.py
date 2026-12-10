"""대표 사진 판정에 판별 전용 모델(gemini-decision-1)을 '함께 돌려 보기'로 붙인다(2026-12-10 지휘자 승인, 1주 시험).

실제로 고르는 사진은 지금 판정기(GeminiImageJudge, gemini_model)의 결과 그대로다. 판별 모델은 같은 사진 묶음을 따로
판정해 data/decision_shadow.csv에 결과·확률·토큰·시간만 남긴다. 1주 뒤 일치율·걸러낸 사례·비용을 보고 교체 여부를
지휘자가 정한다(교체 전까지 선택 방식은 바꾸지 않음).

판별 모델 방식(공식 문서 https://aistudio.google.com/docs/decisions-api)
- REST POST v1beta/decisions, 사진 한 장마다 한 번 호출, 예/아니오(noul) 질문 2개.
  · banned: 얼굴을 알아볼 수 있는 사람·상표·로고·크게 읽히는 외국어 글자가 있다 → 0.5 이상이면 탈락
  · fit: 글 주제와 어울리는 장면이다 → 남은 사진 중 가장 높은 사진을 고름. 모두 탈락이면 고르지 않음(None)
  질문을 한 문장에 묶으면 애매한 사진에서 0.50으로 흔들려 둘로 나눴다(지휘자 플레이그라운드 시험).
- google-genai SDK(지금 2.34.0)는 이 API를 지원하지 않고(3.2 이상 필요), 올리면 글 작성 코드에 영향이 갈 수 있어
  requests로 직접 부른다.
- 키: 결제 연결이 없는 별도 프로젝트의 무료 키(.env DECISION_API_KEY). 공개 사진·발행 글 제목만 보내므로 무료 등급의
  학습 사용을 허용한다(지휘자 결정 2026-12-10). 글 작성용 GEMINI_API_KEY(크레딧·유료)로는 절대 대신 부르지 않는다.
  무료 키라 크레딧 잔액(credit_gate)과 무관하다.
- 키가 없으면 no_key, 무료 한도(429)면 http_429로 기록하고 판별만 건너뛴다. 어떤 오류(400 안전 차단·시간 초과 등)도
  기록만 하고 발행 흐름은 막지 않는다.
- 끄기: .env DECISION_SHADOW=0 후 실행기 재시작.
"""
from __future__ import annotations

import base64
import csv
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

import requests

log = logging.getLogger(__name__)

MODEL = "gemini-decision-1"
URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
TIMEOUT = 30            # 초. 시험에선 0.7~2.2초
WORKERS = 4             # 후보(최대 4장)를 한꺼번에 물어 기다리는 시간을 줄인다
BANNED_CUT = 0.5
LOG_FILE = "decision_shadow.csv"
KST = timezone(timedelta(hours=9))

BANNED_Q = {
    "type": "noul",
    "instructions": ("사진에 얼굴을 알아볼 수 있는 사람, 상표·로고·브랜드 이름, 또는 크게 읽히는 외국어 글자"
                     "(영어 문서 제목·외국 영수증·영어 간판 등)가 눈에 띄게 있다."),
    "criteria": {
        "true_description": ("얼굴을 알아볼 수 있는 사람이 보이거나, 상표·로고·브랜드 이름이 눈에 띄거나, "
                             "외국어 글자가 크게 읽힌다. 빈곤·빚·질병·장애·복지처럼 어려운 처지를 다루는 글이면 "
                             "얼굴이 조금만 알아볼 수 있어도 해당한다."),
        "false_description": ("사람이 없거나 손·뒷모습·멀리 있는 작은 사람뿐이고, 로고·외국어 글자가 없거나 "
                              "작아서 거의 안 보인다."),
    },
}

FIT_INSTRUCTION = "이 사진은 '{topic}' 제도를 다루는 한국 생활 정보 블로그 글의 대표 사진으로, 글의 내용과 어울리는 장면이다."
FIT_CRITERIA = {
    "true_description": ("서류·계산·집·가족·일상처럼 글 내용과 이어지는 장면이다. 계산기·서류 같은 일반적인 사진도 "
                         "엉뚱하지 않으면 어울리는 쪽이다."),
    "false_description": ("식당 영수증, 웹사이트 통계 화면, 공장 배관처럼 글 주제와 엉뚱하거나 독자에게 오해를 부를 "
                          "장면이다."),
}

FIELDS = ["time_kst", "topic", "query", "count", "files",
          "primary_pick", "primary_status", "primary_ms", "primary_model",
          "primary_prompt_tokens", "primary_output_tokens", "primary_thought_tokens",
          "decision_pick", "decision_status", "decision_ms", "decision_tokens", "decision_scores", "differ"]

_LOCK = threading.Lock()


def _mime(path: Path) -> str:
    suffix = Path(path).suffix.lower()
    return {".png": "image/png", ".webp": "image/webp"}.get(suffix, "image/jpeg")


def _error_status(exc: Exception) -> str:
    if isinstance(exc, requests.Timeout):
        return "timeout"
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return f"http_{exc.response.status_code}"
    return f"error:{exc.__class__.__name__}"


class DecisionJudge:
    """판별 모델로 사진 묶음을 판정한다. 오류는 예외로 올린다(부르는 쪽이 기록)."""

    def __init__(self, api_key: str, post: Callable = requests.post, model: str = MODEL) -> None:
        self.api_key = api_key
        self.post = post
        self.model = model

    def ask(self, topic: str, query: str, image: bytes, mime: str) -> tuple[float, float, int]:
        """(금지요소 확률, 주제 적합 확률, 입력 토큰)."""
        body = {
            "model": self.model,
            "input": [
                {"type": "text", "text": f"블로그 '잘체크' 글 제목: {topic}\n사진 검색어: {query}\n"},
                {"type": "image", "data": base64.b64encode(image).decode("ascii"), "mime_type": mime},
            ],
            "questions": {
                "banned": BANNED_Q,
                "fit": {"type": "noul", "instructions": FIT_INSTRUCTION.format(topic=topic), "criteria": FIT_CRITERIA},
            },
        }
        resp = self.post(URL, json=body, timeout=TIMEOUT,
                         headers={"x-goog-api-key": self.api_key, "Content-Type": "application/json"})
        resp.raise_for_status()
        data = resp.json()
        answers = data["answers"]
        tokens = int((data.get("usage") or {}).get("total_input_tokens") or 0)
        return float(answers["banned"]["noul"]), float(answers["fit"]["noul"]), tokens

    def judge(self, topic: str, query: str, previews: Sequence[Path]) -> dict[str, Any]:
        """{'pick': 순번|None, 'scores': [[banned, fit]|None...], 'tokens': 합, 'status': 'ok'|첫 오류}."""
        images = [(Path(p).read_bytes(), _mime(p)) for p in previews]
        results: list[Any] = [None] * len(images)

        def one(i: int) -> None:
            try:
                results[i] = self.ask(topic, query, *images[i])
            except Exception as exc:  # noqa: BLE001 - 기록만 한다
                results[i] = exc

        with ThreadPoolExecutor(max_workers=min(WORKERS, max(1, len(images)))) as pool:
            list(pool.map(one, range(len(images))))
        errors = [r for r in results if isinstance(r, Exception)]
        scores = [None if isinstance(r, Exception) else [r[0], r[1]] for r in results]   # 반올림하면 0.4996이 0.5로 바뀌어 판정이 달라짐
        tokens = sum(r[2] for r in results if not isinstance(r, Exception))
        if errors:
            # 한 장이라도 못 물었으면 고른 사진을 비교할 수 없다
            return {"pick": None, "scores": scores, "tokens": tokens, "status": _error_status(errors[0])}
        return {"pick": pick(scores), "scores": scores, "tokens": tokens, "status": "ok"}


def pick(scores: Sequence[Sequence[float]]) -> int | None:
    """금지요소 0.5 이상은 탈락, 남은 것 중 주제 확률 최고. 모두 탈락이면 None."""
    allowed = [(s[1], -i, i) for i, s in enumerate(scores) if s[0] < BANNED_CUT]
    return max(allowed)[2] if allowed else None


class ShadowJudge:
    """지금 판정기와 같은 모양(topic, query, previews) → 순번|None. 결과는 언제나 지금 판정기 것이다."""

    def __init__(self, primary: Any, decision: DecisionJudge | None, data_dir: Path) -> None:
        self.primary = primary
        self.decision = decision          # None이면 무료 키가 없어 판별을 건너뛴다(no_key 기록)
        self.path = Path(data_dir) / LOG_FILE

    def __call__(self, topic: str, query: str, previews: Sequence[Path]) -> int | None:
        started = time.monotonic()
        primary_exc: Exception | None = None
        best = None
        try:
            best = self.primary(topic, query, previews)
        except Exception as exc:  # noqa: BLE001 - 기록 뒤 그대로 다시 올린다
            primary_exc = exc
        primary_ms = int((time.monotonic() - started) * 1000)
        try:
            self._shadow(topic, query, previews, best, primary_exc, primary_ms)
        except Exception as exc:  # noqa: BLE001 - 시험 기록 때문에 발행이 막히면 안 된다
            log.warning("판별 모델 함께 돌려 보기 기록 실패: %s", exc)
        if primary_exc is not None:
            raise primary_exc
        return best

    def _shadow(self, topic: str, query: str, previews: Sequence[Path], best: int | None,
                primary_exc: Exception | None, primary_ms: int) -> None:
        if not previews:
            return
        started = time.monotonic()
        if self.decision is None:
            result = {"pick": None, "scores": [], "tokens": 0, "status": "no_key"}
        else:
            result = self.decision.judge(topic, query, previews)
        decision_ms = int((time.monotonic() - started) * 1000)
        usage = getattr(self.primary, "last_usage", None) or {}
        comparable = primary_exc is None and result["status"] == "ok"
        row = {
            "time_kst": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"),
            "topic": topic, "query": query, "count": len(previews),
            "files": " ".join(Path(p).name for p in previews),
            "primary_pick": "" if best is None else best,
            "primary_status": "ok" if primary_exc is None else f"error:{primary_exc}",
            "primary_ms": primary_ms,
            "primary_model": getattr(self.primary, "model", ""),
            "primary_prompt_tokens": usage.get("prompt", ""),
            "primary_output_tokens": usage.get("output", ""),
            "primary_thought_tokens": usage.get("thoughts", ""),
            "decision_pick": "" if result["pick"] is None else result["pick"],
            "decision_status": result["status"],
            "decision_ms": decision_ms,
            "decision_tokens": result["tokens"],
            "decision_scores": json.dumps(result["scores"]),
            "differ": ("1" if best != result["pick"] else "0") if comparable else "",
        }
        log.info("판별 모델 함께 판정(%s): 지금 %s / 판별 %s (%s, %s토큰, %sms)", topic, row["primary_pick"],
                 row["decision_pick"], result["status"], result["tokens"], decision_ms)
        with _LOCK:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            new = not self.path.exists()
            with self.path.open("a", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=FIELDS)
                if new:
                    w.writeheader()
                w.writerow(row)


def wrap(primary: Any, settings: Any) -> Any:
    """설정이 켜져 있으면 지금 판정기를 함께 돌려 보기로 감싼다. 꺼져 있으면 그대로."""
    if not getattr(settings, "decision_shadow", False):
        return primary
    key = getattr(settings, "decision_api_key", "")      # 무료 키만. GEMINI_API_KEY로 대신하지 않는다
    return ShadowJudge(primary, DecisionJudge(key) if key else None, settings.data_dir)


__all__ = ["DecisionJudge", "ShadowJudge", "pick", "wrap"]
