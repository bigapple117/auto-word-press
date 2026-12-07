from datetime import datetime, timedelta, timezone

from src import relay_watch

T0 = datetime(2026, 12, 8, 0, 0, tzinfo=timezone.utc)


class FakeTelegram:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    def send_text(self, text):
        if self.fail:
            raise RuntimeError("down")
        self.sent.append(text)
        return 1


def deps(tmp_path, results, tg=None):
    it = iter(results)
    return relay_watch.Deps(tg or FakeTelegram(), tmp_path, probe=lambda: next(it))


def test_up_sends_nothing(tmp_path):
    d = deps(tmp_path, [True, True])
    assert relay_watch.check(d, T0) is None
    assert relay_watch.check(d, T0 + timedelta(hours=5)) is None
    assert d.telegram.sent == []


def test_short_outage_is_quiet(tmp_path):
    d = deps(tmp_path, [False, False, True])
    relay_watch.check(d, T0)
    relay_watch.check(d, T0 + timedelta(minutes=50))
    assert relay_watch.check(d, T0 + timedelta(minutes=55)) is None
    assert d.telegram.sent == []
    assert relay_watch._load(tmp_path / relay_watch.STATE_FILE) == {}


def test_long_outage_alerts_once_then_recovery(tmp_path):
    d = deps(tmp_path, [False, False, False, False, True])
    relay_watch.check(d, T0)
    assert "끊겨" in relay_watch.check(d, T0 + timedelta(minutes=61))
    assert relay_watch.check(d, T0 + timedelta(hours=2)) is None
    assert relay_watch.check(d, T0 + timedelta(hours=9)) is None
    assert len(d.telegram.sent) == 1
    note = relay_watch.check(d, T0 + timedelta(hours=10, minutes=5))
    assert "다시 연결" in note and "10시간 5분" in note
    assert len(d.telegram.sent) == 2


def test_failed_alert_retries_next_time(tmp_path):
    tg = FakeTelegram(fail=True)
    d = deps(tmp_path, [False, False, False], tg)
    relay_watch.check(d, T0)
    assert relay_watch.check(d, T0 + timedelta(hours=1, minutes=1)) is None
    tg.fail = False
    assert relay_watch.check(d, T0 + timedelta(hours=1, minutes=11))
    assert len(tg.sent) == 1


def test_broken_state_file_is_reset(tmp_path):
    (tmp_path / relay_watch.STATE_FILE).write_text("{bad", encoding="utf-8")
    d = deps(tmp_path, [False])
    assert relay_watch.check(d, T0) is None
    assert relay_watch._load(tmp_path / relay_watch.STATE_FILE)["down_since"]
