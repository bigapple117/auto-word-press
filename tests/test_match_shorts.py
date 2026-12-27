from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.ai_generator import GenerationResult, ModelBusyError
from src.pipeline import make_content
from tests.test_content import SOURCES, api_error, good_data, make_gen, model


def result_with(narration=""):
    data = good_data()
    data["meta_description"] += " 8765년"
    data["shorts"]["scenes"][0]["narration"] += narration
    return GenerationResult(model(data), "main-model", 1, ["기존 경고"], ["기존 수정"])


def reply(result):
    return result.content.shorts.model_dump_json(), result.model


@pytest.fixture
def generator():
    gen, _ = make_gen([])
    gen._call_with_retry = Mock()
    return gen


def test_ignores_blog_only_mismatch(generator):
    original = result_with()
    assert generator.match_shorts(original, SOURCES, 45) is original
    generator._call_with_retry.assert_not_called()


def test_matches_single_digit_and_preserves_blog(generator):
    original = result_with("9개월")
    before = original.content.model_dump(exclude={"shorts"})
    corrected = result_with("12월")
    generator._call_with_retry.return_value = reply(corrected)
    result = generator.match_shorts(original, SOURCES, 45)
    generator._call_with_retry.assert_called_once()
    prompt = generator._call_with_retry.call_args.args[0]
    assert "장면 1: 9" in prompt and "유튜브 설명:" not in prompt
    assert result.content.shorts == corrected.content.shorts
    assert result.content.model_dump(exclude={"shorts"}) == before
    assert result.warnings == ["기존 경고"]
    assert result.fixes == ["기존 수정", "쇼츠 대본의 숫자를 글에 맞춤: 장면 1: 9"]


def test_rejects_short_script(generator):
    original = result_with("987일")
    short = result_with()
    for scene in short.content.shorts.scenes:
        scene.narration = "짧음"
    generator._call_with_retry.return_value = reply(short)
    assert generator.match_shorts(original, SOURCES, 45) is original
    assert generator._call_with_retry.call_count == 2


def test_keeps_best_when_still_missing(generator):
    original = result_with("987일 654명")
    better = result_with("654명")
    generator._call_with_retry.side_effect = [reply(better), reply(result_with("777명"))]
    result = generator.match_shorts(original, SOURCES, 45)
    assert generator._call_with_retry.call_count == 2
    assert result.content.shorts == better.content.shorts
    assert "987" in result.fixes[-1] and "654" not in result.fixes[-1]


def test_account_error_propagates_but_busy_keeps_article(generator):
    generator._call_with_retry.side_effect = error = api_error(403)
    with pytest.raises(type(error)):
        generator.match_shorts(result_with("987일"), SOURCES, 45)
    original = result_with("987일")
    generator._call_with_retry.side_effect = ModelBusyError("busy")      # 글쓰기부터 다시 하지 않게
    assert generator.match_shorts(original, SOURCES, 45) is original


def test_rejects_number_with_unit_not_in_article(generator):
    original = result_with("987개월")
    generator._call_with_retry.return_value = reply(result_with("12개월"))   # 글에는 '12월'만 있음
    assert generator.match_shorts(original, SOURCES, 45) is original


def test_other_error_returns_original(generator):
    original = result_with("987일")
    generator._call_with_retry.side_effect = RuntimeError("failed")
    assert generator.match_shorts(original, SOURCES, 45) is original


@pytest.mark.parametrize("with_shorts", [True, False])
def test_make_content_matches_after_title_only_for_shorts(with_shorts):
    draft, checked, polished, matched = (result_with(x) for x in ("", "987일", "654명", "12월"))
    gen = SimpleNamespace(generate=Mock(return_value=draft), review=Mock(return_value=draft),
                          fact_check=Mock(return_value=(checked, Mock(hold=False))),
                          polish_shorts_title=Mock(return_value=polished),
                          match_shorts=Mock(return_value=matched))
    svc = SimpleNamespace(generator=gen, settings=SimpleNamespace(gemini_model=draft.model))
    gathered = dict(sources=[], errors=[], news=[], change_notes=[], recent_changes=[])
    output = make_content(svc, "주제", 45, gathered=gathered, with_shorts=with_shorts)
    if with_shorts:
        gen.polish_shorts_title.assert_called_once_with(checked)
        gen.match_shorts.assert_called_once_with(polished, [], 45)
        assert output["content"]["shorts"] == matched.content.shorts.model_dump(mode="json")
    else:
        gen.match_shorts.assert_not_called()
