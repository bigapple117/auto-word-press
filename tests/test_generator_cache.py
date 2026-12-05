"""자료 캐시(2026-12-05): 글 한 편 동안 [자료]를 Gemini 캐시로 함께 읽고, 문제가 생기면 원래 방식으로 보낸다."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from google.genai import errors as genai_errors

from src.ai_generator import CACHE_TTL_S, ContentGenerator
from src.source_fetcher import Source
from templates.prompt_template import (CACHE_SYSTEM_INSTRUCTION, FACT_SYSTEM_INSTRUCTION, build_fact_prompt,
                                      build_prompt, build_review_prompt)

LONG = "가" * 13_000
SOURCES = [Source("S1", "https://example.go.kr/a", "제목", LONG)]


def api_error(code):
    return genai_errors.APIError(code, {"error": {"code": code, "message": "error", "status": "X"}})


def make(*, cache=True, generate_effect=None, create_effect=None, flex=False, flex_waits=()):
    generate = Mock(side_effect=generate_effect, return_value=SimpleNamespace(text="ok", usage_metadata=None))
    create = Mock(side_effect=create_effect, return_value=SimpleNamespace(name="cachedContents/abc"))
    delete = Mock()
    client = SimpleNamespace(models=SimpleNamespace(generate_content=generate),
                             caches=SimpleNamespace(create=create, delete=delete))
    gen = ContentGenerator(client, "test-model", sleep=Mock(), cache=cache, flex=flex, flex_waits=flex_waits)
    return gen, generate, create, delete


def fact_call(gen):
    prompt = build_fact_prompt("주제", SOURCES, ["문장"])
    cached = build_fact_prompt("주제", SOURCES, ["문장"], cached=True)
    return gen._call_with_retry(prompt, models=["test-model"], system=FACT_SYSTEM_INSTRUCTION,
                                cached=(SOURCES, cached))


def test_cached_prompts_leave_out_source_text():
    for build in (lambda c: build_prompt("주제", SOURCES, 60, cached=c),
                  lambda c: build_review_prompt("주제", SOURCES, "{}", [], cached=c),
                  lambda c: build_fact_prompt("주제", SOURCES, ["문장"], cached=c)):
        assert LONG in build(False)
        assert LONG not in build(True)


def test_cache_created_once_reused_and_deleted():
    gen, generate, create, delete = make()
    with gen.source_cache(SOURCES):
        fact_call(gen)
        fact_call(gen)
    assert create.call_count == 1
    kwargs = create.call_args.kwargs
    assert kwargs["model"] == "test-model"
    assert kwargs["config"].system_instruction == CACHE_SYSTEM_INSTRUCTION
    assert kwargs["config"].ttl == f"{CACHE_TTL_S}s"
    for call in generate.call_args_list:
        config = call.kwargs["config"]
        assert config.cached_content == "cachedContents/abc"
        assert config.system_instruction is None          # 캐시 요청에는 시스템 지시를 붙이면 400
        assert call.kwargs["contents"].startswith("[역할 지시]\n" + FACT_SYSTEM_INSTRUCTION.strip())
        assert LONG not in call.kwargs["contents"]
    delete.assert_called_once_with(name="cachedContents/abc")


def test_cache_off_or_outside_block_sends_sources_normally():
    for gen, generate, create, _ in (make(cache=False), make()):
        if gen.cache:
            fact_call(gen)                                # source_cache 밖
        else:
            with gen.source_cache(SOURCES):
                fact_call(gen)
        create.assert_not_called()
        config = generate.call_args.kwargs["config"]
        assert config.cached_content is None
        assert config.system_instruction == FACT_SYSTEM_INSTRUCTION
        assert LONG in generate.call_args.kwargs["contents"]


def test_short_or_different_sources_skip_cache():
    gen, generate, create, _ = make()
    with gen.source_cache([Source("S1", "u", "t", "짧은 자료")]):
        fact_call(gen)
    create.assert_not_called()
    other = [Source("S9", "u", "t", "나" * 13_000)]
    with gen.source_cache(other):
        fact_call(gen)                                    # 캐시와 다른 자료로 묻는 요청
    create.assert_not_called()
    assert LONG in generate.call_args.kwargs["contents"]


def test_cache_create_failure_falls_back_for_whole_article():
    gen, generate, create, delete = make(create_effect=api_error(400))
    with gen.source_cache(SOURCES):
        assert fact_call(gen) == ("ok", "test-model")
        fact_call(gen)
    assert create.call_count == 1                         # 한 번 실패하면 이번 글은 다시 만들지 않음
    assert all(c.kwargs["config"].cached_content is None for c in generate.call_args_list)
    assert LONG in generate.call_args.kwargs["contents"]
    delete.assert_not_called()


@pytest.mark.parametrize("error", [api_error(404), api_error(503), TimeoutError("timeout")])
def test_cached_request_error_retries_without_cache_for_rest_of_article(error):
    gen, generate, create, delete = make(generate_effect=[error, SimpleNamespace(text="plain", usage_metadata=None),
                                                         SimpleNamespace(text="plain2", usage_metadata=None)])
    with gen.source_cache(SOURCES):
        assert fact_call(gen) == ("plain", "test-model")
        assert fact_call(gen) == ("plain2", "test-model")
    first, second, third = (c.kwargs for c in generate.call_args_list)
    assert first["config"].cached_content == "cachedContents/abc"
    assert second["config"].cached_content is None and LONG in second["contents"]
    assert second["config"].system_instruction == FACT_SYSTEM_INSTRUCTION
    assert third["config"].cached_content is None        # 이후로도 캐시 없이
    gen.sleep.assert_not_called()                        # 기다리지 않고 바로 원래 방식으로
    delete.assert_called_once_with(name="cachedContents/abc")


def test_plain_retry_error_is_reported_not_cache_error():
    gen, generate, *_ = make(generate_effect=[api_error(404), api_error(403)])
    with gen.source_cache(SOURCES), pytest.raises(genai_errors.APIError) as exc:
        fact_call(gen)
    assert exc.value.code == 403


def test_cache_off_applies_to_fallback_model_too():
    gen, generate, create, delete = make(create_effect=api_error(400),
                                         generate_effect=[api_error(429), SimpleNamespace(text="ok", usage_metadata=None)])
    prompt = build_fact_prompt("주제", SOURCES, ["문장"])
    with gen.source_cache(SOURCES):
        assert gen._call_with_retry(prompt, models=["m1", "m2"], system=FACT_SYSTEM_INSTRUCTION,
                                    cached=(SOURCES, build_fact_prompt("주제", SOURCES, ["문장"], cached=True))) \
            == ("ok", "m2")
    assert create.call_count == 1                        # 예비 모델에서 캐시를 다시 만들지 않음
    assert generate.call_args.kwargs["config"].cached_content is None


def test_cache_deleted_even_when_article_fails():
    gen, *_, delete = make()
    with pytest.raises(RuntimeError), gen.source_cache(SOURCES):
        fact_call(gen)
        raise RuntimeError("글 처리 중 오류")
    delete.assert_called_once_with(name="cachedContents/abc")
    assert gen._cache is None


def test_delete_failure_is_ignored():
    gen, _, _, delete = make()
    delete.side_effect = RuntimeError("boom")
    with gen.source_cache(SOURCES):
        fact_call(gen)
    assert gen._cache is None


def test_usage_recorded():
    meta = SimpleNamespace(prompt_token_count=100, cached_content_token_count=80, candidates_token_count=10,
                           thoughts_token_count=5)
    gen, generate, *_ = make()
    generate.return_value = SimpleNamespace(text="ok", usage_metadata=meta)
    gen.usage = []
    with gen.source_cache(SOURCES):
        fact_call(gen)
    assert gen.usage == [{"model": "test-model", "flex": False, "cache": True, "prompt": 100, "cached": 80,
                          "output": 10, "thoughts": 5}]


def test_flex_busy_waits_and_keeps_cache():
    """Flex 혼잡은 캐시 문제가 아니므로 기다렸다 캐시 그대로 다시 보낸다(할인 유지)."""
    ContentGenerator._flex_pause_until.clear()
    gen, generate, create, _ = make(flex=True, flex_waits=(300,),
                                    generate_effect=[api_error(503), SimpleNamespace(text="ok", usage_metadata=None)])
    with gen.source_cache(SOURCES):
        assert fact_call(gen) == ("ok", "test-model")
        assert gen._cache.off is False
    assert all(c.kwargs["config"].cached_content == "cachedContents/abc" for c in generate.call_args_list)
    ContentGenerator._flex_pause_until.clear()


def test_flex_cache_error_falls_back_to_plain():
    """만료 등 캐시 오류(4xx)는 Flex 요청에서도 바로 원래 방식으로."""
    gen, generate, *_ = make(flex=True, flex_waits=(300,),
                             generate_effect=[api_error(404), SimpleNamespace(text="plain", usage_metadata=None)])
    with gen.source_cache(SOURCES):
        assert fact_call(gen) == ("plain", "test-model")
    second = generate.call_args_list[1].kwargs["config"]
    assert second.cached_content is None and second.system_instruction == FACT_SYSTEM_INSTRUCTION
    gen.sleep.assert_not_called()
