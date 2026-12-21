"""Gemini 무료 크레딧(Google Developer Program 월 10달러)을 먼저 쓰고, 바닥나면 멈춰서 사용자에게 묻는다.

2026-12-07 사용자 결정: "10달러 크레딧을 우선 쓰고, 추가 결제가 필요하면 결제하겠지만 나한테 확인하고 글을 쓴다."
배경(HANDOFF 2026-12-06): 크레딧은 달력 달이 아니라 5일 무렵 새로 들어오고, 한 달 사용량이 10달러를 조금 넘어
매달 1~4일 무렵 사용분이 실제 청구됐다(12월 2,893.7원).

동작
- 한 시간마다 결제 내보내기(BigQuery, 몇 시간 늦게 채워짐)에서 가장 최근 크레딧 묶음의 남은 금액을 계산한다.
  남은 달러 = 월 크레딧 − 그 묶음 id로 상쇄된 금액을 행마다 그 행의 환율로 달러로 바꾼 합. 원화 표시는 최근 환율.
  결제 기록이 채워진 시각 뒤로는 최근 하루 평균만큼 더 썼다고 보고 뺀다(기록 지연·조회 실패 대비).
  예전 묶음에 남은 돈이 있어도 세지 않는다(만료 여부를 몰라 보수적으로).
- 남은 금액이 RESERVE_WON 아래면 '바닥'으로 보고 Gemini를 쓰는 자동 작업(새 글 쓰기·주제 자동 찾기·발행 글 점검·
  근거 페이지 감시)을 멈추고 텔레그램으로 [유료로 계속 쓰기] / [크레딧 기다리기]를 묻는다. 쓰던 글은 마무리.
  사용자가 직접 누른 버튼·명령(주제 새 후보 등)과 승인·발행은 멈추지 않는다.
- 답이 없으면 REMIND_HOURS마다 다시 묻는다. 답은 다음 크레딧이 들어오기 전까지 언제든 버튼으로 바꿀 수 있다.
- 새 크레딧 묶음이 보이면(사용이 있어야 결제 기록에 나타나므로, 들어올 때쯤 PROBE_SECONDS마다 아주 짧은 요청을 보냄)
  저절로 다시 시작하고 알린다.
- 결제 기록 조회가 실패하면 마지막 잔액에서 지난 시간만큼 평균 사용액을 뺀 추정치로 판단하고, 하루 넘게 실패하면 알린다.
- 한 번도 확인하지 못한 상태(상태 파일 없음)에서는 멈춘다(확인 전 유료 사용 방지).
- 새 묶음이 보였는데 이미 거의 다 썼으면 다시 바닥으로 보고 새로 묻는다(지난 '유료' 답은 이어지지 않음).
상태는 data/credit_gate.json(재시작해도 유지). 끄려면 .env CREDIT_GATE=0.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import statistics
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from src import billing

log = logging.getLogger(__name__)

CHECK_SECONDS = 60 * 60           # 잔액 확인 간격
RESERVE_WON = 800                  # 이만큼 남으면 바닥으로 봄(결제 기록 지연 몇 시간 + 쓰던 글 1편 여유)
REMIND_HOURS = 20                  # 답 없는 질문을 다시 보내는 간격
FAIL_NOTIFY_HOURS = 24             # 잔액 확인이 이만큼 계속 실패하면 한 번 알림
PROBE_SECONDS = 3 * 60 * 60        # 바닥인 동안 새 크레딧을 확인하려고 짧은 요청을 보내는 간격
PROBE_FROM_DAYS = 27               # 묶음 첫 사용 뒤 이만큼 지나면 새 크레딧 확인 요청 시작(관찰: 약 30일 간격)
NEXT_BATCH_DAYS = 30               # 다음 크레딧 예상 시점(안내용)
STATE_FILE = "credit_gate.json"
KST = timezone(timedelta(hours=9))

_LOCK = threading.Lock()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse(value: Any) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class Balance:
    batch: str               # 크레딧 묶음 id
    started: datetime        # 그 묶음이 처음 쓰인 시각(≈ 들어온 시각)
    total: float             # 묶음 금액(원)
    used: float              # 쓴 금액(원, 양수)
    data_until: datetime     # 결제 기록이 채워진 마지막 시각
    daily: float | None      # 최근 하루 평균 Gemini 사용액(크레딧 빼기 전, 원)

    @property
    def remaining(self) -> float:
        return max(0.0, self.total - self.used)

    def projected(self, now: datetime) -> float:
        """결제 기록이 채워진 뒤 지난 시간만큼 하루 평균을 더 썼다고 본 남은 금액."""
        return _projected(self.remaining, self.daily, self.data_until, now)

    @property
    def next_expected(self) -> datetime:
        return self.started + timedelta(days=NEXT_BATCH_DAYS)


def _projected(remaining: float, daily: float | None, data_until: datetime | None, now: datetime) -> float:
    lag_days = max(0.0, (now - data_until).total_seconds() / 86400) if data_until else 0.0
    return max(0.0, remaining - (daily or 0.0) * lag_days)


def daily_average(rows: list[tuple[str, float]], today: str, min_won: float = 100.0, days: int = 7) -> float | None:
    """(KST 날짜, 사용액) 목록 → 오늘을 뺀 최근 사용일(min_won 이상) days일의 평균. 멈췄던 날은 평균을 낮추지 않게 뺀다."""
    used = [cost for d, cost in sorted(rows, reverse=True) if d < today and cost >= min_won][:days]
    return statistics.fmean(used) if used else None


def fetch_balance(monthly_usd: float, s=None) -> Balance | None:
    """가장 최근 월 크레딧 묶음의 잔액. 묶음 기록이 없으면 None. 조회 실패는 billing.BillingError."""
    s = s or billing.session()
    batches = billing.query(s, f"""
        SELECT c.id, FORMAT_TIMESTAMP('%FT%TZ', MIN(usage_start_time)),
               SUM(-c.amount / NULLIF(currency_conversion_rate, 0)),
               ARRAY_AGG(currency_conversion_rate ORDER BY usage_start_time DESC LIMIT 1)[OFFSET(0)]
        FROM {billing.TABLE}, UNNEST(credits) c
        WHERE c.type = 'PROMOTION' AND c.id LIKE '%CREDIT_TYPE_MONTHLY%'
          AND usage_start_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 75 DAY)
        GROUP BY 1 ORDER BY 2 DESC""")
    if not batches:
        return None
    batch, started, used_usd, rate = batches[0]
    rate = float(rate or 0)
    if rate <= 0:
        raise billing.BillingError(f"환율 값이 이상함: {rate}")
    (meta,) = billing.query(s, f"""
        SELECT FORMAT_TIMESTAMP('%FT%TZ', MAX(usage_end_time)) FROM {billing.TABLE}
        WHERE usage_start_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 10 DAY)""")
    days = billing.query(s, f"""
        SELECT CAST(DATE(usage_start_time, 'Asia/Seoul') AS STRING), SUM(cost) FROM {billing.TABLE}
        WHERE service.description = 'Gemini API'
          AND usage_start_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 15 DAY)
        GROUP BY 1""")
    today = datetime.now(KST).strftime("%Y-%m-%d")
    return Balance(batch=str(batch), started=_parse(started) or _now(), total=monthly_usd * rate,
                   used=float(used_usd or 0) * rate, data_until=_parse(meta[0]) or _now(),
                   daily=daily_average([(str(d), float(c or 0)) for d, c in days], today))


class CreditGate:
    """상태 파일. status: ok(정상) / exhausted(바닥, choice: None·paid·wait)."""

    def __init__(self, data_dir: Path, enabled: bool = True) -> None:
        self.path = Path(data_dir) / STATE_FILE
        self.enabled = enabled

    def load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def allows(self) -> bool:
        """Gemini를 쓰는 자동 작업을 해도 되는가. 꺼져 있으면 True, 한 번도 확인 못 했으면 False."""
        if not self.enabled:
            return True
        state = self.load()
        if state.get("status") == "ok":
            return True
        return state.get("status") == "exhausted" and state.get("choice") == "paid"

    def _patch(self, **values) -> None:
        with _LOCK:
            self._save({**self.load(), **values})

    def _exhaust(self, base: dict, now: datetime, **extra) -> str:
        self._save({k: v for k, v in base.items() if k not in ("probed", "chosen_at")}
                   | {"status": "exhausted", "since": _iso(now), "choice": None,
                      "nonce": secrets.token_hex(4), "asked": None} | extra)
        return "exhausted"

    def update(self, b: Balance, now: datetime | None = None) -> str | None:
        """새 잔액을 반영한다. 돌려준 값: 'exhausted'(이제 막 바닥 → 질문), 'renewed'(새 크레딧으로 다시 시작),
        'resumed'(추정으로 멈췄는데 실제로는 남아 다시 시작), None."""
        now = now or _now()
        with _LOCK:
            state = self.load()
            left = b.projected(now)
            base = {**state, "batch": b.batch, "remaining": round(b.remaining), "projected": round(left),
                    "total": round(b.total),
                    "started": _iso(b.started), "data_until": _iso(b.data_until), "daily": b.daily,
                    "checked": _iso(now)}
            base.pop("fail_since", None)
            base.pop("fail_notified", None)
            if state.get("status") == "exhausted":
                if b.batch != state.get("batch"):
                    if left >= RESERVE_WON:
                        self._save({k: v for k, v in base.items()
                                    if k not in ("nonce", "asked", "since", "choice", "probed", "chosen_at")}
                                   | {"status": "ok", "last_choice": state.get("choice"), "notice": "renewed"})
                        return "renewed"
                    # 새 묶음도 이미 거의 다 씀: 지난 답('유료' 포함)을 잇지 않고 새로 묻는다
                    return self._exhaust(base, now, last_choice=state.get("choice"))
                if state.get("estimated") and left >= RESERVE_WON:
                    # 조회 실패 중 추정으로 멈췄는데 실제 기록은 아직 남음: 다시 시작
                    self._save({k: v for k, v in base.items()
                                if k not in ("nonce", "asked", "since", "choice", "probed", "chosen_at", "estimated")}
                               | {"status": "ok", "notice": "resumed"})
                    return "resumed"
                base.pop("estimated", None)          # 실제 기록으로도 바닥 확인
                self._save(base)
                return None
            if left < RESERVE_WON:
                return self._exhaust(base, now)
            self._save({**base, "status": "ok"})
            return None

    def record_failure(self, error: str, now: datetime | None = None) -> tuple[str | None, bool]:
        """잔액 확인 실패를 기록하고 마지막 잔액에서 추정해 바닥인지 다시 본다.
        돌려준 값: (update와 같은 사건, 지금 실패를 알려야 하는지 — 하루 넘게 실패, 알림 성공 전까지 매번)."""
        now = now or _now()
        with _LOCK:
            state = self.load()
            since = _parse(state.get("fail_since")) or now
            state = {**state, "fail_since": _iso(since), "last_error": error[:300]}
            notify = not state.get("fail_notified") and now - since >= timedelta(hours=FAIL_NOTIFY_HOURS)
            if state.get("status") == "ok":
                left = _projected(float(state.get("remaining") or 0), state.get("daily"),
                                  _parse(state.get("data_until")), now)
                state["projected"] = round(left)
                if left < RESERVE_WON:
                    return self._exhaust(state, now, estimated=True), notify
            self._save(state)
            return None, notify

    def mark_fail_notified(self) -> None:
        self._patch(fail_notified=True)

    def clear_notice(self) -> None:
        with _LOCK:
            state = self.load()
            state.pop("notice", None)
            self._save(state)

    def question_due(self, now: datetime | None = None) -> dict | None:
        """바닥인데 답이 없고, 아직 안 물었거나 마지막 질문 뒤 REMIND_HOURS가 지났으면 상태를 돌려준다."""
        now = now or _now()
        state = self.load()
        if state.get("status") != "exhausted" or state.get("choice"):
            return None
        asked = _parse(state.get("asked"))
        if asked and now - asked < timedelta(hours=REMIND_HOURS):
            return None
        return state

    def mark_asked(self, nonce: str, now: datetime | None = None) -> None:
        with _LOCK:
            state = self.load()
            if state.get("nonce") == nonce:
                self._save({**state, "asked": _iso(now or _now())})

    def probe_due(self, now: datetime | None = None) -> bool:
        """바닥·기다리는 중이고 다음 크레딧이 들어올 때쯤이면 True(짧은 요청을 보내야 결제 기록에 새 묶음이 나타남).
        True를 돌려줄 때 확인 시각을 기록한다."""
        now = now or _now()
        with _LOCK:
            state = self.load()
            if state.get("status") != "exhausted" or state.get("choice") == "paid":
                return False
            started = _parse(state.get("started"))
            probed = _parse(state.get("probed"))
            if not started or now - started < timedelta(days=PROBE_FROM_DAYS):
                return False
            if probed and now - probed < timedelta(seconds=PROBE_SECONDS):
                return False
            self._save({**state, "probed": _iso(now)})
            return True

    def choose(self, nonce: str, choice: str) -> str:
        """텔레그램 버튼 답(paid / wait). 돌려준 값: 버튼 화면 안내 문구."""
        if choice not in ("paid", "wait"):
            return "알 수 없는 선택입니다"
        with _LOCK:
            state = self.load()
            if state.get("status") != "exhausted" or state.get("nonce") != nonce:
                return "지난 질문입니다. 지금은 무료 크레딧으로 쓰는 중이라 따로 하실 일이 없습니다"
            self._save({**state, "choice": choice, "chosen_at": _iso(_now())})
        if choice == "paid":
            return "유료로 계속 씁니다. 새 크레딧이 들어오면 알려 드리고 다시 무료로 씁니다"
        return "새 크레딧이 들어오면 저절로 다시 시작하고 알려 드립니다"


def _kst(t: datetime | None, fmt: str) -> str:
    return t.astimezone(KST).strftime(fmt) if t else "?"


def question_text(state: dict, awaiting: int, now: datetime | None = None) -> str:
    """바닥 질문 본문(HTML). 숫자만 넣으므로 따로 이스케이프할 것이 없다."""
    now = now or _now()
    started, until = _parse(state.get("started")), _parse(state.get("data_until"))
    nxt = started + timedelta(days=NEXT_BATCH_DAYS) if started else None
    days_left = max(1, -(-int((nxt - now).total_seconds()) // 86400)) if nxt else None
    total = float(state.get("total") or 0)
    left = float(state.get("projected", state.get("remaining")) or 0)
    basis = ("결제 기록 확인이 계속 실패해 마지막 기록에서 하루 평균 사용량을 빼서 추정"
             if state.get("estimated") else "결제 기록이 몇 시간 늦게 채워져 그 사이 사용은 하루 평균으로 추정")
    lines = ["<b>[무료 크레딧 거의 다 씀] 새 글 쓰기를 멈췄습니다</b>",
             f"이번 Gemini 무료 크레딧 {total:,.0f}원 중 남은 돈 약 {left:,.0f}원"
             f"(결제 기록 {_kst(until, '%m/%d %H:%M')}까지 반영, {basis}).",
             "멈춘 것: 새 글 쓰기, 주제 자동 찾기, 발행 글 점검. 쓰던 글은 마무리하고 승인·발행은 그대로 됩니다.",
             "",
             f"다음 크레딧: {_kst(nxt, '%m월 %d일')} 무렵" + (f"(약 {days_left}일 뒤)" if days_left else ""),
             f"승인 대기 글: {awaiting}편(하루 1편 발행이면 약 {awaiting}일 버팀)"]
    daily = state.get("daily")
    if daily and days_left:
        lines.append(f"유료로 계속 쓰면: 최근 하루 평균 약 {float(daily):,.0f}원 × {days_left}일 "
                     f"≈ {float(daily) * days_left:,.0f}원 청구 예상")
    lines += ["AI Studio 월 지출 한도에 걸리면 그 전에 멈춥니다(더 쓰려면 AI Studio에서 한도를 올려 주세요).",
              "",
              "유료로 계속 쓰기: 다음 크레딧이 들어올 때까지 지금처럼 씀",
              "크레딧 기다리기: 새 크레딧이 들어오면 저절로 다시 시작(알림 보냄)",
              "새 크레딧 전까지는 이 버튼으로 언제든 바꿀 수 있습니다."]
    return "\n".join(lines)


def resumed_text(state: dict) -> str:
    return (f"[다시 시작] 결제 기록을 다시 확인해 보니 무료 크레딧이 약 {float(state.get('projected') or 0):,.0f}원 "
            "남아 있습니다. 추정으로 멈췄던 새 글 쓰기·주제 찾기·발행 글 점검을 다시 시작합니다.")


def renewed_text(state: dict) -> str:
    total = float(state.get("total") or 0)
    tail = " 유료로 쓰던 기간은 끝났습니다." if state.get("last_choice") == "paid" else ""
    return (f"[새 크레딧 들어옴] Gemini 무료 크레딧(약 {total:,.0f}원)이 새로 들어왔습니다. "
            f"새 글 쓰기·주제 찾기·발행 글 점검을 다시 시작합니다.{tail}")


@dataclass
class Deps:
    gate: CreditGate
    monthly_usd: float
    telegram: Any                              # send_credit_question(text, nonce), send_text(text)
    awaiting: Callable[[], int]                # 승인 대기 글 수
    probe: Callable[[], None] | None = None    # 아주 짧은 Gemini 요청
    fetch: Callable[[float], Balance | None] = fetch_balance


def check(deps: Deps, now: datetime | None = None) -> str | None:
    """한 번 확인: 잔액 갱신 → 바뀐 상태 알림 → 필요하면 질문·새 크레딧 확인 요청. 돌려준 값: 로그용 한 줄."""
    gate = deps.gate
    if not gate.enabled:
        return None
    now = now or _now()
    note = None
    try:
        balance = deps.fetch(deps.monthly_usd)
        if balance is None:
            raise billing.BillingError("결제 기록에서 월 크레딧 묶음을 찾지 못함")
    except Exception as exc:  # noqa: BLE001 - 조회 실패는 마지막 잔액에서 추정
        log.warning("크레딧 잔액 확인 실패(마지막 잔액에서 추정): %s", exc)
        event, notify = gate.record_failure(f"{exc.__class__.__name__}: {exc}", now)
        note = f"크레딧 잔액 확인 실패({event or gate.load().get('status', '모름')})"
        if notify:
            try:
                deps.telegram.send_text(
                    f"[크레딧 확인 실패] Gemini 무료 크레딧 잔액을 {FAIL_NOTIFY_HOURS}시간 넘게 확인하지 못했습니다. "
                    "마지막 잔액에서 평균 사용량을 빼는 추정으로 운영합니다(추정으로 바닥이면 멈추고 묻습니다).\n"
                    f"오류: {str(exc)[:200]}")
                gate.mark_fail_notified()
            except Exception as send_exc:  # noqa: BLE001 - 다음 확인 때 다시 보냄
                log.warning("크레딧 확인 실패 알림 전송 실패: %s", send_exc)
    else:
        event = gate.update(balance, now)
        note = f"크레딧 잔액 {balance.projected(now):,.0f}/{balance.total:,.0f}원({event or gate.load().get('status')})"
    notice = gate.load().get("notice")
    if notice in ("renewed", "resumed"):           # 보내기 실패하면 다음 확인 때 다시 보냄
        try:
            state = gate.load()
            deps.telegram.send_text(renewed_text(state) if notice == "renewed" else resumed_text(state))
            gate.clear_notice()
        except Exception as exc:  # noqa: BLE001
            log.warning("새 크레딧 알림 전송 실패: %s", exc)
    state = gate.question_due(now)
    if state:
        try:
            deps.telegram.send_credit_question(question_text(state, deps.awaiting(), now), state["nonce"])
            gate.mark_asked(state["nonce"], now)
        except Exception as exc:  # noqa: BLE001 - 다음 확인 때 다시 보냄
            log.warning("크레딧 바닥 질문 전송 실패: %s", exc)
    if deps.probe and gate.probe_due(now):
        try:
            deps.probe()
        except Exception as exc:  # noqa: BLE001 - 지출 한도(403) 등: 다음 확인 때 다시
            log.info("새 크레딧 확인 요청 실패: %s", exc)
    return note
