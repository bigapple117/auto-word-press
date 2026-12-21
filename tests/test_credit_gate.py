"""무료 크레딧 바닥이면 멈추고 묻기(credit_gate, 2026-12-07)."""
from datetime import datetime, timedelta, timezone

from src import credit_gate as cg
from src import db
from src.telegram_notifier import CreditAction, TelegramNotifier
from tests.test_orchestrator import env  # noqa: F401 - pytest 준비물

T0 = datetime(2026, 12, 20, 3, 0, tzinfo=timezone.utc)
DEC = datetime(2026, 12, 5, tzinfo=timezone.utc)


def bal(remaining: float, batch: str = "dec", started: datetime = DEC, daily: float | None = 450.0,
        data_until: datetime = T0 - timedelta(hours=5)) -> cg.Balance:
    return cg.Balance(batch=batch, started=started, total=13_436.0, used=13_436.0 - remaining,
                      data_until=data_until, daily=daily)


class FakeTG:
    def __init__(self, fail_texts: int = 0, fail_questions: int = 0):
        self.texts, self.questions = [], []
        self.fail_texts = fail_texts
        self.fail_questions = fail_questions

    def send_text(self, text):
        if self.fail_texts:
            self.fail_texts -= 1
            raise RuntimeError("telegram down")
        self.texts.append(text)
        return 1

    def send_credit_question(self, text, nonce):
        if self.fail_questions:
            self.fail_questions -= 1
            raise RuntimeError("telegram down")
        self.questions.append((text, nonce))
        return 1


def deps(gate, balances, probes=None):
    seq = iter(balances)

    def fetch(_usd):
        b = next(seq)
        if isinstance(b, Exception):
            raise b
        return b
    return cg.Deps(gate, 10.0, FakeTG(), awaiting=lambda: 6,
                   probe=(lambda: probes.append(1)) if probes is not None else None, fetch=fetch)


def test_daily_average_skips_today_and_idle_days():
    rows = [("2026-12-20", 900.0), ("2026-12-19", 500.0), ("2026-12-18", 20.0), ("2026-12-17", 300.0)]
    assert cg.daily_average(rows, "2026-12-20") == 400.0
    assert cg.daily_average([("2026-12-20", 900.0)], "2026-12-20") is None


def test_ok_until_reserve_then_exhausted_once(tmp_path):
    gate = cg.CreditGate(tmp_path)
    assert not gate.allows()                                       # 한 번도 확인 못 함 → 멈춤
    assert gate.update(bal(5_000), T0) is None and gate.allows()
    assert gate.update(bal(cg.RESERVE_WON + 50), T0) == "exhausted"   # 기록 뒤 5시간 × 하루 450원을 빼면 800 미만
    assert not gate.allows()
    assert gate.update(bal(100), T0 + timedelta(hours=1)) is None  # 이미 바닥: 다시 알리지 않음
    assert gate.load()["remaining"] == 100


def test_disabled_gate_always_allows(tmp_path):
    gate = cg.CreditGate(tmp_path, enabled=False)
    gate.update(bal(0), T0)
    assert gate.allows()
    d = deps(gate, [bal(0)])
    assert cg.check(d, T0) is None and not d.telegram.questions


def test_question_sent_then_reminded_until_answered(tmp_path):
    gate = cg.CreditGate(tmp_path)
    d = deps(gate, [bal(300)] * 5)
    cg.check(d, T0)
    assert len(d.telegram.questions) == 1
    text, nonce = d.telegram.questions[0]
    assert "남은 돈 약 206원" in text and "승인 대기 글: 6편" in text and "01월 04일" in text
    assert "450원 × 15일" in text                                  # 12-20 → 01-04
    cg.check(d, T0 + timedelta(hours=1))
    assert len(d.telegram.questions) == 1                          # 한 시간 뒤엔 다시 묻지 않음
    cg.check(d, T0 + timedelta(hours=cg.REMIND_HOURS + 1))
    assert len(d.telegram.questions) == 2 and d.telegram.questions[1][1] == nonce   # 같은 질문 번호
    assert "유료로 계속" in gate.choose(nonce, "paid") and gate.allows()
    cg.check(d, T0 + timedelta(hours=3 * cg.REMIND_HOURS))
    assert len(d.telegram.questions) == 2                          # 답한 뒤엔 묻지 않음


def test_choose_can_switch_and_rejects_old_nonce(tmp_path):
    gate = cg.CreditGate(tmp_path)
    gate.update(bal(0), T0)
    nonce = gate.load()["nonce"]
    assert "지난 질문" in gate.choose("deadbeef", "paid") and not gate.allows()
    gate.choose(nonce, "paid")
    assert gate.allows()
    gate.choose(nonce, "wait")                                     # 마음 바꿈
    assert not gate.allows()
    assert gate.choose(nonce, "other") == "알 수 없는 선택입니다"


def test_new_batch_resumes_and_notifies(tmp_path):
    gate = cg.CreditGate(tmp_path)
    jan = datetime(2027, 1, 4, 23, tzinfo=timezone.utc)
    d = deps(gate, [bal(0), bal(0), bal(13_300, batch="jan", started=jan)])
    cg.check(d, T0)
    nonce = gate.load()["nonce"]
    gate.choose(nonce, "paid")
    cg.check(d, T0 + timedelta(hours=1))
    assert not d.telegram.texts
    cg.check(d, jan + timedelta(hours=6))
    assert gate.allows() and gate.load()["status"] == "ok"
    assert len(d.telegram.texts) == 1 and "[새 크레딧 들어옴]" in d.telegram.texts[0]
    assert "유료로 쓰던 기간은 끝났습니다" in d.telegram.texts[0]
    assert "지난 질문" in gate.choose(nonce, "wait")               # 끝난 질문 버튼은 무시


def test_new_batch_already_low_asks_again(tmp_path):
    gate = cg.CreditGate(tmp_path)
    gate.update(bal(0), T0)
    old = gate.load()["nonce"]
    gate.choose(old, "paid")
    later = T0 + timedelta(days=16)
    assert gate.update(bal(100, batch="jan", data_until=later), later) == "exhausted"
    st = gate.load()
    assert not gate.allows() and st["batch"] == "jan" and st["nonce"] != old and st["last_choice"] == "paid"
    assert "지난 질문" in gate.choose(old, "paid") and not gate.allows()   # 지난 묶음의 '유료' 버튼은 무효


def test_fetch_balance_converts_each_row_rate(monkeypatch):
    rows = iter([[("CREDIT_TYPE_MONTHLY-x", "2026-12-05T00:00:00Z", 9.5, 1500.0)],
                 [("2026-12-20T00:00:00Z",)], [("2026-12-19", 900.0)]])
    monkeypatch.setattr(cg.billing, "query", lambda _s, _sql, **_k: next(rows))
    b = cg.fetch_balance(10.0, s=object())
    assert b.total == 15_000 and b.used == 14_250 and b.remaining == 750   # 남은 0.5달러 × 최근 환율


def test_fetch_failure_estimates_then_resumes_when_record_shows_money(tmp_path):
    gate = cg.CreditGate(tmp_path)
    gate.update(bal(3_000, daily=900, data_until=T0), T0)
    err = RuntimeError("bq down")
    d = deps(gate, [err, err])
    cg.check(d, T0 + timedelta(hours=40))                           # 3000 − 900×40/24 = 1500: 아직 씀
    assert gate.allows()
    cg.check(d, T0 + timedelta(hours=60))                           # 3000 − 2250 = 750: 추정으로 바닥
    assert not gate.allows() and gate.load()["estimated"] and len(d.telegram.questions) == 1
    assert "추정" in d.telegram.questions[0][0]
    t = T0 + timedelta(hours=61)
    d2 = deps(gate, [bal(5_000, data_until=t - timedelta(hours=4))])
    cg.check(d2, t)
    assert gate.allows() and "[다시 시작]" in d2.telegram.texts[0]


def test_notices_retry_when_telegram_fails(tmp_path):
    gate = cg.CreditGate(tmp_path)
    jan = datetime(2027, 1, 4, 23, tzinfo=timezone.utc)
    gate.update(bal(0), T0)
    d = deps(gate, [bal(13_300, batch="jan", started=jan, data_until=jan)] * 2)
    d.telegram.fail_texts = 1
    cg.check(d, jan)
    assert gate.allows() and not d.telegram.texts                   # 다시 시작은 하되 알림 실패
    cg.check(d, jan + timedelta(hours=1))
    assert len(d.telegram.texts) == 1 and "[새 크레딧 들어옴]" in d.telegram.texts[0]
    assert "notice" not in gate.load()


def test_fail_notice_retried_until_sent(tmp_path):
    gate = cg.CreditGate(tmp_path)
    gate.update(bal(0), T0)
    d = deps(gate, [RuntimeError("bq")] * 4)
    d.telegram.fail_texts = 1
    cg.check(d, T0)
    cg.check(d, T0 + timedelta(hours=cg.FAIL_NOTIFY_HOURS + 1))   # 보내기 실패
    cg.check(d, T0 + timedelta(hours=cg.FAIL_NOTIFY_HOURS + 2))   # 다시 보냄
    cg.check(d, T0 + timedelta(hours=cg.FAIL_NOTIFY_HOURS + 3))
    assert sum("[크레딧 확인 실패]" in t for t in d.telegram.texts) == 1


def test_missing_batch_counts_as_failure(tmp_path):
    gate = cg.CreditGate(tmp_path)
    d = deps(gate, [None])
    assert "실패" in cg.check(d, T0) and not gate.allows() and gate.load()["fail_since"]


def test_probe_only_near_next_batch_while_waiting(tmp_path):
    gate = cg.CreditGate(tmp_path)
    probes: list = []
    d = deps(gate, [bal(0)] * 10, probes)
    cg.check(d, T0)                                                 # 12-20: 아직 이름
    assert not probes
    near = DEC + timedelta(days=cg.PROBE_FROM_DAYS, hours=1)
    cg.check(d, near)
    cg.check(d, near + timedelta(hours=1))                          # 간격 안: 다시 안 보냄
    cg.check(d, near + timedelta(seconds=cg.PROBE_SECONDS + 1))
    assert len(probes) == 2
    gate.choose(gate.load()["nonce"], "paid")                       # 유료로 쓰는 중이면 확인 요청 불필요
    cg.check(d, near + timedelta(hours=10))
    assert len(probes) == 2


def test_probe_error_is_swallowed(tmp_path):
    gate = cg.CreditGate(tmp_path)

    def boom():
        raise RuntimeError("403 Spend cap")
    d = cg.Deps(gate, 10.0, FakeTG(), awaiting=lambda: 0, probe=boom, fetch=lambda _u: bal(0))
    assert cg.check(d, DEC + timedelta(days=28))


def test_question_failure_still_probes_and_retries(tmp_path):
    gate = cg.CreditGate(tmp_path)
    probes: list = []
    near = DEC + timedelta(days=cg.PROBE_FROM_DAYS, hours=1)
    d = deps(gate, [bal(0)] * 2, probes)
    d.telegram.fail_questions = 1
    assert cg.check(d, near)
    assert len(probes) == 1 and not d.telegram.questions and gate.load()["asked"] is None   # 실패해도 probe 실행·다시 묻기
    assert cg.check(d, near + timedelta(hours=1))
    assert len(d.telegram.questions) == 1 and gate.load()["asked"] is not None


def test_fetch_failure_keeps_state_and_notifies_once(tmp_path):
    gate = cg.CreditGate(tmp_path)
    gate.update(bal(0), T0)
    gate.choose(gate.load()["nonce"], "wait")
    err = RuntimeError("bq down")
    d = deps(gate, [err] * 4 + [bal(0)])
    cg.check(d, T0)
    cg.check(d, T0 + timedelta(hours=10))
    assert not d.telegram.texts and not gate.allows()               # 바닥 상태 유지
    cg.check(d, T0 + timedelta(hours=cg.FAIL_NOTIFY_HOURS + 1))
    cg.check(d, T0 + timedelta(hours=cg.FAIL_NOTIFY_HOURS + 2))
    assert sum("[크레딧 확인 실패]" in t for t in d.telegram.texts) == 1
    cg.check(d, T0 + timedelta(hours=cg.FAIL_NOTIFY_HOURS + 3))     # 성공하면 실패 기록 지움
    assert "fail_since" not in gate.load()


def test_credit_callback_roundtrip():
    tg = TelegramNotifier("123:SECRET", 1, session=object())
    data = tg.credit_callback("p", "0a1b2c3d")
    assert len(data) <= 64
    assert tg.parse_credit_callback(data) == ("paid", "0a1b2c3d")
    assert tg.parse_credit_callback(tg.credit_callback("w", "0a1b2c3d")) == ("wait", "0a1b2c3d")
    assert tg.parse_credit_callback(data[:-1] + ("0" if data[-1] != "0" else "1")) is None
    assert TelegramNotifier("999:OTHER", 1, session=object()).parse_credit_callback(data) is None
    assert tg.parse_stale_callback(data) is None and tg.parse_credit_callback(tg.stale_callback("k", 1, "0a1b2c3d")) is None


def test_orchestrator_waits_while_exhausted_then_continues(env):  # noqa: F811
    orch, svc, conn, _ = env
    orch.credit.enabled = True
    a = db.create_job(conn, "A")
    assert orch.run_once() is None                                  # 한 번도 확인 못 함: 멈춤
    orch.credit.update(bal(0), T0)
    assert orch.run_once() is None and db.get_job(conn, a)["status"] == "queued"
    nonce = orch.credit.load()["nonce"]
    note = orch.handle_credit(CreditAction("paid", nonce, "cb", None))
    assert "유료로 계속" in note
    assert orch.run_once() == a and db.get_job(conn, a)["status"] == "awaiting_approval"
