import csv
import json
from types import SimpleNamespace

import pytest
import requests

from src import decision_judge as dj
from src.image_judge import JudgeError


def previews(tmp_path, n=3):
    out = []
    for i in range(n):
        p = tmp_path / f"w{i}.jpg"
        p.write_bytes(bytes([i]) * 10)
        out.append(p)
    return out


class Resp:
    def __init__(self, data, status=200):
        self.data, self.status_code = data, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)

    def json(self):
        return self.data


def fake_post(scores, status=None):
    """scores: 사진 첫 바이트(순번) → (banned, fit). status: 순번 → HTTP 오류 코드 또는 예외."""
    calls = []

    def post(url, json=None, timeout=None, headers=None):
        calls.append({"url": url, "json": json, "headers": headers})
        import base64
        i = base64.b64decode(json["input"][1]["data"])[0]
        err = (status or {}).get(i)
        if isinstance(err, Exception):
            raise err
        if err:
            return Resp({"error": {"code": "safety"}}, err)
        b, f = scores[i]
        return Resp({"answers": {"banned": {"type": "noul", "noul": b, "confidence": 0.9},
                                 "fit": {"type": "noul", "noul": f, "confidence": 0.9}},
                     "usage": {"total_input_tokens": 1300, "total_output_tokens": 0}})
    return post, calls


def test_pick_rules():
    assert dj.pick([[0.1, 0.3], [0.2, 0.8], [0.9, 0.99]]) == 1     # 금지요소 0.9는 주제 확률이 높아도 탈락
    assert dj.pick([[0.6, 0.8], [0.5, 0.9]]) is None                 # 0.5 이상은 탈락
    assert dj.pick([[0.1, 0.5], [0.1, 0.5]]) == 0                    # 같으면 앞 사진
    assert dj.pick([[0.4996, 0.8001], [0.1, 0.8004]]) == 1           # 반올림 없이 원래 확률로


def test_request_shape_and_result(tmp_path):
    post, calls = fake_post({0: (0.1, 0.2), 1: (0.87, 0.9), 2: (0.1, 0.84)})
    out = dj.DecisionJudge("KEY", post).judge("위험성평가 과태료", "factory safety", previews(tmp_path))
    assert out == {"pick": 2, "scores": [[0.1, 0.2], [0.87, 0.9], [0.1, 0.84]], "tokens": 3900, "status": "ok"}
    body = calls[0]["json"]
    assert calls[0]["url"].endswith("/v1beta/decisions") and calls[0]["headers"]["x-goog-api-key"] == "KEY"
    assert body["model"] == "gemini-decision-1"
    assert body["input"][1]["type"] == "image" and body["input"][1]["mime_type"] == "image/jpeg"
    assert set(body["questions"]) == {"banned", "fit"}
    assert all(q["type"] == "noul" for q in body["questions"].values())
    assert "위험성평가 과태료" in body["questions"]["fit"]["instructions"]


@pytest.mark.parametrize("err,status", [(400, "http_400"), (429, "http_429"),
                                        (requests.Timeout(), "timeout")])
def test_errors_recorded_not_raised(tmp_path, err, status):
    post, _ = fake_post({0: (0.1, 0.9), 1: (0.1, 0.5), 2: (0.1, 0.5)}, {1: err})
    out = dj.DecisionJudge("K", post).judge("t", "q", previews(tmp_path))
    assert out["status"] == status and out["pick"] is None and out["scores"][1] is None


class Primary:
    model = "gemini-x"

    def __init__(self, result):
        self.result = result
        self.last_usage = None

    def __call__(self, topic, query, previews):
        self.last_usage = {"prompt": 2000, "output": 20, "thoughts": 300}
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def rows(tmp_path):
    with (tmp_path / dj.LOG_FILE).open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def test_shadow_returns_primary_and_logs_difference(tmp_path):
    post, _ = fake_post({0: (0.1, 0.2), 1: (0.9, 0.9), 2: (0.1, 0.8)})
    shadow = dj.ShadowJudge(Primary(1), dj.DecisionJudge("K", post), tmp_path)
    assert shadow("주제", "q", previews(tmp_path)) == 1
    assert shadow("주제", "q", previews(tmp_path)) == 1
    r = rows(tmp_path)
    assert len(r) == 2                                   # 머리줄은 한 번만
    assert r[0]["primary_pick"] == "1" and r[0]["decision_pick"] == "2" and r[0]["differ"] == "1"
    assert r[0]["primary_prompt_tokens"] == "2000" and r[0]["primary_thought_tokens"] == "300"
    assert r[0]["decision_tokens"] == "3900" and json.loads(r[0]["decision_scores"])[1] == [0.9, 0.9]


def test_shadow_none_vs_none_is_same(tmp_path):
    post, _ = fake_post({0: (0.9, 0.2), 1: (0.9, 0.9)})
    shadow = dj.ShadowJudge(Primary(None), dj.DecisionJudge("K", post), tmp_path)
    assert shadow("t", "q", previews(tmp_path, 2)) is None
    assert rows(tmp_path)[0]["differ"] == "0"


def test_shadow_decision_error_does_not_block(tmp_path):
    def boom(*a, **k):
        raise requests.Timeout()
    shadow = dj.ShadowJudge(Primary(0), dj.DecisionJudge("K", boom), tmp_path)
    assert shadow("t", "q", previews(tmp_path)) == 0
    r = rows(tmp_path)[0]
    assert r["decision_status"] == "timeout" and r["differ"] == ""


def test_shadow_broken_logging_does_not_block(tmp_path):
    decision = SimpleNamespace(judge=lambda *a: 1 / 0)
    shadow = dj.ShadowJudge(Primary(2), decision, tmp_path)
    assert shadow("t", "q", previews(tmp_path)) == 2


def test_shadow_primary_error_still_raised_and_logged(tmp_path):
    post, _ = fake_post({0: (0.1, 0.9), 1: (0.1, 0.2), 2: (0.1, 0.2)})
    shadow = dj.ShadowJudge(Primary(JudgeError("x")), dj.DecisionJudge("K", post), tmp_path)
    with pytest.raises(JudgeError):
        shadow("t", "q", previews(tmp_path))
    r = rows(tmp_path)[0]
    assert r["primary_status"].startswith("error") and r["decision_pick"] == "0" and r["differ"] == ""


def test_no_key_skips_decision_call(tmp_path):
    shadow = dj.ShadowJudge(Primary(0), None, tmp_path)
    assert shadow("t", "q", previews(tmp_path)) == 0
    r = rows(tmp_path)[0]
    assert r["decision_status"] == "no_key" and r["differ"] == "" and r["primary_pick"] == "0"


def test_wrap_uses_only_free_key(tmp_path):
    primary = Primary(0)
    off = SimpleNamespace(decision_shadow=False, decision_api_key="FREE", gemini_api_key="PAID", data_dir=tmp_path)
    assert dj.wrap(primary, off) is primary
    on = SimpleNamespace(decision_shadow=True, decision_api_key="FREE", gemini_api_key="PAID", data_dir=tmp_path)
    wrapped = dj.wrap(primary, on)
    assert isinstance(wrapped, dj.ShadowJudge) and wrapped.decision.api_key == "FREE"
    nokey = SimpleNamespace(decision_shadow=True, decision_api_key="", gemini_api_key="PAID", data_dir=tmp_path)
    assert dj.wrap(primary, nokey).decision is None          # 유료 글 작성 키로 대신 부르지 않는다


def test_free_limit_429_recorded(tmp_path):
    post, _ = fake_post({0: (0.1, 0.9), 1: (0.1, 0.5)}, {0: 429, 1: 429})
    shadow = dj.ShadowJudge(Primary(1), dj.DecisionJudge("FREE", post), tmp_path)
    assert shadow("t", "q", previews(tmp_path, 2)) == 1
    assert rows(tmp_path)[0]["decision_status"] == "http_429"


def test_env_switch(monkeypatch, tmp_path):
    from src.config import load_settings
    env = tmp_path / ".env"
    env.write_text("")
    monkeypatch.setenv("DECISION_SHADOW", "0")
    assert load_settings(env).decision_shadow is False
    monkeypatch.delenv("DECISION_SHADOW")
    assert load_settings(env).decision_shadow is True
    monkeypatch.setenv("DECISION_API_KEY", "FREEKEY")
    settings = load_settings(env)
    assert settings.decision_api_key == "FREEKEY" and "FREEKEY" not in repr(settings)
