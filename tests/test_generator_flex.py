from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from google.genai import errors as genai_errors, types

from src import flex_stats
from src.ai_generator import ContentGenerator, FLEX_PAUSE_S, FLEX_TIMEOUT_MS


@pytest.fixture(autouse=True)
def reset_flex_pause():
    ContentGenerator._flex_pause_until.clear()
    yield
    ContentGenerator._flex_pause_until.clear()


def api_error(code):
    return genai_errors.APIError(code, {"error": {"code": code, "message": "error", "status": "X"}})


def make_generator(*, flex=False, side_effect=None, flex_waits=(), sleep=None, flex_log=None, clock=None):
    generate = Mock(side_effect=side_effect, return_value=SimpleNamespace(text="response"))
    client = SimpleNamespace(models=SimpleNamespace(generate_content=generate))
    kwargs = {"clock": clock} if clock else {}
    gen = ContentGenerator(client, "test-model", flex=flex, flex_waits=flex_waits,
                           sleep=sleep or Mock(), flex_log=flex_log, **kwargs)
    return gen, generate


def test_flex_request_uses_flex_tier_and_timeout():
    gen, generate = make_generator(flex=True)
    assert gen._call("test-model", "prompt") == "response"
    config = generate.call_args.kwargs["config"]
    assert config.service_tier == types.ServiceTier.FLEX
    assert config.http_options.timeout == FLEX_TIMEOUT_MS
    assert generate.call_count == 1


@pytest.mark.parametrize("error", [api_error(503), api_error(429), TimeoutError("timeout")])
def test_flex_transient_error_retries_same_model_without_tier(error):
    gen, generate = make_generator(flex=True, side_effect=[error, SimpleNamespace(text="fallback")])
    assert gen._call("test-model", "prompt") == "fallback"
    assert generate.call_count == 2
    first, second = (call.kwargs for call in generate.call_args_list)
    assert first["model"] == second["model"] == "test-model"
    assert first["contents"] == second["contents"] == "prompt"
    assert first["config"].service_tier == types.ServiceTier.FLEX
    assert second["config"].service_tier is None


def test_flex_nontransient_error_is_propagated_without_retry():
    error = api_error(403)
    gen, generate = make_generator(flex=True, side_effect=error)
    with pytest.raises(genai_errors.APIError) as exc:
        gen._call("test-model", "prompt")
    assert exc.value is error
    assert generate.call_count == 1
    assert generate.call_args.kwargs["config"].service_tier == types.ServiceTier.FLEX


def test_default_request_has_no_service_tier():
    gen, generate = make_generator()
    assert gen._call("test-model", "prompt") == "response"
    assert generate.call_count == 1
    assert generate.call_args.kwargs["config"].service_tier is None


def test_call_can_disable_generator_flex():
    gen, generate = make_generator(flex=True)
    assert gen._call("test-model", "prompt", flex=False) == "response"
    assert generate.call_count == 1
    assert generate.call_args.kwargs["config"].service_tier is None


def test_flex_busy_waits_then_succeeds_on_flex(tmp_path):
    log = tmp_path / "flex.csv"
    sleep = Mock()
    gen, generate = make_generator(flex=True, flex_waits=(300, 600), sleep=sleep, flex_log=log,
                                   side_effect=[api_error(503), SimpleNamespace(text="flex-ok")])
    assert gen._call("test-model", "prompt") == "flex-ok"
    assert [c.args[0] for c in sleep.call_args_list] == [300]
    assert all(c.kwargs["config"].service_tier == types.ServiceTier.FLEX for c in generate.call_args_list)
    assert [r["result"] for r in flex_stats.read(log)] == ["503", "ok"]
    assert ContentGenerator._flex_pause_until == {}


def test_flex_busy_after_all_waits_falls_back_and_pauses():
    now = [1000.0]
    sleep = Mock(side_effect=lambda s: now.__setitem__(0, now[0] + s))
    gen, generate = make_generator(flex=True, flex_waits=(300, 600), sleep=sleep, clock=lambda: now[0],
                                   side_effect=[api_error(503), api_error(502), TimeoutError("t"),
                                                SimpleNamespace(text="std"), SimpleNamespace(text="std2")])
    assert gen._call("test-model", "prompt") == "std"
    tiers = [c.kwargs["config"].service_tier for c in generate.call_args_list]
    assert tiers == [types.ServiceTier.FLEX] * 3 + [None]
    assert ContentGenerator._flex_pause_until == {"test-model": now[0] + FLEX_PAUSE_S}
    # 쉬는 동안 다음 요청은 Flex 없이 바로 일반 요금
    assert gen._call("test-model", "prompt") == "std2"
    assert generate.call_args.kwargs["config"].service_tier is None
    assert sleep.call_count == 2


def test_flex_pause_expires():
    now = [0.0]
    ContentGenerator._flex_pause_until["test-model"] = 100.0
    gen, generate = make_generator(flex=True, clock=lambda: now[0])
    gen._call("test-model", "prompt")
    assert generate.call_args.kwargs["config"].service_tier is None
    now[0] = 101.0
    gen._call("test-model", "prompt")
    assert generate.call_args.kwargs["config"].service_tier == types.ServiceTier.FLEX


def test_flex_stats_by_hour_uses_kst():
    rows = [{"time_utc": "2026-12-01T09:00:00+00:00", "result": "503", "seconds": "1"},
            {"time_utc": "2026-12-01T09:30:00+00:00", "result": "ok", "seconds": "40"},
            {"time_utc": "2026-12-01T15:10:00+00:00", "result": "403", "seconds": "1"}]
    hours = flex_stats.by_hour(rows)
    assert hours[18] == {"ok": 1, "busy": 1, "other": 0, "seconds": 40.0}
    assert hours[0]["other"] == 1


def test_flex_stats_record_never_raises(tmp_path):
    flex_stats.record(tmp_path / "dir-as-file", "job", "m", "ok", 1)  # 정상 기록
    blocked = tmp_path / "blocked"
    blocked.write_text("x")
    flex_stats.record(blocked / "sub.csv", "job", "m", "ok", 1)  # 상위가 파일이라 실패해도 조용히


def test_flex_429_falls_back_at_once_without_wait_or_pause(tmp_path):
    sleep = Mock()
    gen, generate = make_generator(flex=True, flex_waits=(300,), sleep=sleep, flex_log=tmp_path / "f.csv",
                                   side_effect=[api_error(429), SimpleNamespace(text="std")])
    assert gen._call("test-model", "prompt") == "std"
    assert sleep.call_count == 0
    assert generate.call_args.kwargs["config"].service_tier is None
    assert ContentGenerator._flex_pause_until == {}


def test_flex_403_is_logged_and_does_not_pause(tmp_path):
    log = tmp_path / "f.csv"
    gen, _ = make_generator(flex=True, flex_waits=(300,), flex_log=log, side_effect=api_error(403))
    with pytest.raises(genai_errors.APIError):
        gen._call("test-model", "prompt")
    assert [r["result"] for r in flex_stats.read(log)] == ["403"]
    assert ContentGenerator._flex_pause_until == {}


def test_pause_is_per_model():
    ContentGenerator._flex_pause_until["other-model"] = float("inf")
    gen, generate = make_generator(flex=True)
    gen._call("test-model", "prompt")
    assert generate.call_args.kwargs["config"].service_tier == types.ServiceTier.FLEX


def test_pause_set_during_wait_stops_flex_retries():
    sleep = Mock(side_effect=lambda s: ContentGenerator._flex_pause_until.__setitem__("test-model", float("inf")))
    gen, generate = make_generator(flex=True, flex_waits=(300, 600), sleep=sleep,
                                   side_effect=[api_error(503), SimpleNamespace(text="std")])
    assert gen._call("test-model", "prompt") == "std"
    assert [c.kwargs["config"].service_tier for c in generate.call_args_list] == [types.ServiceTier.FLEX, None]


def test_outcome_names():
    assert flex_stats.outcome(api_error(503)) == "503"
    assert flex_stats.outcome(TimeoutError("x")) == "timeout"
    assert flex_stats.outcome(ValueError("x")) == "error"


def test_by_hour_skips_broken_rows(tmp_path):
    log = tmp_path / "f.csv"
    log.write_text("time_utc,kind,model,result,seconds\n2026-12-01T00:00:00+00:00,job\n"
                   "2026-12-01T00:10:00+00:00,job,m,ok,5\n", encoding="utf-8")
    flex_stats.record(log, "probe", "m", "503", 1)
    rows = flex_stats.read(log)
    assert len(rows) == 3
    assert flex_stats.by_hour(rows)[9]["ok"] == 1
