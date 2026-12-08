import json
from types import SimpleNamespace

import pytest

from src.config import Settings
from src.youtube_upload import (UploadSettings, YouTubeError, YouTubeUploader, _tags, save_token,
                                shorts_url, video_body)


class Resp:
    def __init__(self, status, body=None, headers=None):
        self.status_code, self._body, self.headers = status, body or {}, headers or {}
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


class Sess:
    def __init__(self, start, done):
        self.start, self.done, self.posts, self.puts = start, done, [], []

    def post(self, url, **kw):
        self.posts.append((url, kw))
        return self.start

    def put(self, url, **kw):
        self.puts.append((url, kw))
        if isinstance(self.done, Exception):
            raise self.done
        return self.done


S = UploadSettings("27", True)


def test_body_has_safe_defaults():
    b = video_body("<제목>", "설명 <a>", ["#근로장려금", "#잘체크"], S)
    assert b["snippet"]["title"] == "〈제목〉" and "<" not in b["snippet"]["description"]
    assert b["snippet"]["tags"] == ["근로장려금", "잘체크"] and b["snippet"]["categoryId"] == "27"
    assert b["status"] == {"privacyStatus": "public", "selfDeclaredMadeForKids": False, "containsSyntheticMedia": True}


def test_tags_stay_under_limit():
    assert sum(len(t) + 1 for t in _tags(["#" + "가" * 100] * 10)) <= 450


def test_upload_returns_id(tmp_path):
    v = tmp_path / "short.mp4"
    v.write_bytes(b"mp4data")
    sess = Sess(Resp(200, headers={"Location": "https://up/1"}), Resp(200, {"id": "abc"}))
    assert YouTubeUploader(S, session=sess).upload(v, "제목", "설명", ["#잘체크"]) == "abc"
    assert sess.puts[0][0] == "https://up/1" and sess.puts[0][1]["data"] == b"mp4data"
    assert json.loads(sess.posts[0][1]["data"])["status"]["privacyStatus"] == "public"


@pytest.mark.parametrize("start,done,msg", [
    (Resp(403, {"error": {"errors": [{"reason": "quotaExceeded"}]}}), None, "quotaExceeded"),
    (Resp(200, headers={"Location": "u"}), Resp(400, {"error": {"errors": [{"reason": "invalidTitle"}]}}), "invalidTitle"),
    (Resp(200, headers={"Location": "u"}), ConnectionError("끊김"), "연결 오류"),
    (Resp(200, headers={"Location": "u"}), Resp(200, {}), "영상 ID"),
])
def test_upload_errors(tmp_path, start, done, msg):
    v = tmp_path / "short.mp4"
    v.write_bytes(b"x")
    with pytest.raises(YouTubeError, match=msg):
        YouTubeUploader(S, session=Sess(start, done)).upload(v, "t", "d", [])


def test_from_settings_off_by_default():
    assert YouTubeUploader.from_settings(Settings()) is None
    assert YouTubeUploader.from_settings(Settings(youtube_auto_upload=True)) is None   # 카테고리 없으면 끔
    up = YouTubeUploader.from_settings(Settings(youtube_auto_upload=True, youtube_category_id="27"))
    assert up.settings == UploadSettings("27", False)


def test_token_file_is_private(tmp_path):
    p = tmp_path / "t.json"
    save_token(SimpleNamespace(to_json=lambda: "{}"), p)
    assert oct(p.stat().st_mode & 0o777) == "0o600"


def test_shorts_url():
    assert shorts_url("abc") == "https://youtube.com/shorts/abc"


def test_revoked_token_is_deleted(tmp_path, monkeypatch):
    from google.auth.exceptions import RefreshError
    from google.oauth2.credentials import Credentials
    from src import youtube_upload as yu
    tok = tmp_path / "t.json"
    tok.write_text('{"refresh_token":"r","client_id":"c","client_secret":"s","token":"x","expiry":"2000-01-01T00:00:00Z"}')
    monkeypatch.setattr(Credentials, "refresh", lambda self, req: (_ for _ in ()).throw(
        RefreshError("invalid_grant: Token has been expired or revoked.")))
    with pytest.raises(yu.YouTubeError):
        yu.load_credentials(tok)
    assert not tok.exists()


def test_transient_refresh_error_keeps_token(tmp_path, monkeypatch):
    from google.auth.exceptions import RefreshError
    from google.oauth2.credentials import Credentials
    from src import youtube_upload as yu
    tok = tmp_path / "t.json"
    tok.write_text('{"refresh_token":"r","client_id":"c","client_secret":"s","token":"x","expiry":"2000-01-01T00:00:00Z"}')
    monkeypatch.setattr(Credentials, "refresh", lambda self, req: (_ for _ in ()).throw(RefreshError("server_error")))
    with pytest.raises(yu.YouTubeError):
        yu.load_credentials(tok)
    assert tok.exists()
