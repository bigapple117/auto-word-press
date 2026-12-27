import json
from types import SimpleNamespace

import pytest

from src.config import Settings
from src.youtube_upload import (UploadSettings, YouTubeError, YouTubeLoginRequired, YouTubeNotSentError,
                                YouTubeUploader, _tags, is_login_required, save_token, shorts_url, video_body)


class Resp:
    def __init__(self, status, body=None, headers=None):
        self.status_code, self._body, self.headers = status, body or {}, headers or {}
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


class Sess:
    def __init__(self, start=None, done=None, get_resp=None):
        self.start, self.done, self.get_resp = start, done, get_resp
        self.posts, self.puts, self.gets = [], [], []

    def post(self, url, **kw):
        self.posts.append((url, kw))
        return self.start

    def put(self, url, **kw):
        self.puts.append((url, kw))
        if isinstance(self.done, Exception):
            raise self.done
        return self.done

    def get(self, url, **kw):
        self.gets.append((url, kw))
        if isinstance(self.get_resp, Exception):
            raise self.get_resp
        return self.get_resp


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
    with pytest.raises(yu.YouTubeLoginRequired):
        yu.load_credentials(tok)
    assert not tok.exists()


def test_missing_token_raises_login_required(tmp_path):
    from src import youtube_upload as yu
    with pytest.raises(yu.YouTubeLoginRequired):
        yu.load_credentials(tmp_path / "missing.json")


def test_transient_refresh_and_network_errors_keep_token_and_are_not_login_required(tmp_path, monkeypatch):
    from google.auth.exceptions import RefreshError
    from google.oauth2.credentials import Credentials
    from src import youtube_upload as yu
    tok = tmp_path / "t.json"
    tok.write_text('{"refresh_token":"r","client_id":"c","client_secret":"s","token":"x","expiry":"2000-01-01T00:00:00Z"}')
    monkeypatch.setattr(Credentials, "refresh", lambda self, req: (_ for _ in ()).throw(RefreshError("server_error")))
    with pytest.raises(yu.YouTubeError) as exc1:
        yu.load_credentials(tok)
    assert not isinstance(exc1.value, yu.YouTubeLoginRequired) and tok.exists()

    monkeypatch.setattr(Credentials, "refresh", lambda self, req: (_ for _ in ()).throw(ConnectionError("offline")))
    with pytest.raises(yu.YouTubeError) as exc2:
        yu.load_credentials(tok)
    assert not isinstance(exc2.value, yu.YouTubeLoginRequired) and tok.exists()


def test_check_login_and_upload_login_error_distinction(tmp_path, monkeypatch):
    from src import youtube_upload as yu
    called = []
    monkeypatch.setattr(yu, "load_credentials", lambda: called.append(1))
    YouTubeUploader(S).check_login()
    assert called == [1]

    class LoginFailUploader(YouTubeUploader):
        def session(self):
            raise YouTubeLoginRequired("토큰 없음")

    v = tmp_path / "short.mp4"
    v.write_bytes(b"mp4")
    with pytest.raises(YouTubeNotSentError) as exc:
        LoginFailUploader(S).upload(v, "t", "d", [])
    assert is_login_required(exc.value) is True
    assert isinstance(exc.value.__cause__, YouTubeLoginRequired)
    assert is_login_required(YouTubeNotSentError("일반 오류")) is False


def test_privacy_status_reads_status_and_missing():
    sess = Sess(get_resp=Resp(200, {"items": [{"id": "VID1", "status": {"privacyStatus": "public"}}]}))
    assert YouTubeUploader(S, session=sess).privacy_status("VID1") == "public"
    assert sess.gets[0][0].endswith("/videos") and sess.gets[0][1]["params"] == {"part": "status", "id": "VID1"}

    priv = Sess(get_resp=Resp(200, {"items": [{"id": "VID2", "status": {"privacyStatus": "private"}}]}))
    assert YouTubeUploader(S, session=priv).privacy_status("VID2") == "private"

    missing = Sess(get_resp=Resp(200, {"items": []}))
    assert YouTubeUploader(S, session=missing).privacy_status("GONE") is None


@pytest.mark.parametrize("resp,msg", [
    (Resp(403, {"error": {"errors": [{"reason": "quotaExceeded"}]}}), "quotaExceeded"),
    (ConnectionError("끊김"), "연결 오류"),
])
def test_privacy_status_errors(resp, msg):
    with pytest.raises(YouTubeError, match=msg):
        YouTubeUploader(S, session=Sess(get_resp=resp)).privacy_status("VID1")


def test_recent_videos_includes_published_at_and_raises_on_error():
    class SeqSess:
        def __init__(self, resps):
            self.resps = list(resps)

        def get(self, url, **kw):
            r = self.resps.pop(0)
            if isinstance(r, Exception):
                raise r
            return r

    ch = Resp(200, {"items": [{"snippet": {"title": "잘체크"},
                               "contentDetails": {"relatedPlaylists": {"uploads": "UU1"}}}]})
    pl = Resp(200, {"items": [{"contentDetails": {"videoId": "VID1"}}]})
    vids = Resp(200, {"items": [{
        "id": "VID1",
        "snippet": {"title": "쇼츠1", "publishedAt": "2026-12-26T09:15:30Z", "categoryId": "27"},
        "status": {"privacyStatus": "private", "selfDeclaredMadeForKids": False, "containsSyntheticMedia": True},
    }]})
    out = YouTubeUploader(S, session=SeqSess([ch, pl, vids])).recent_videos()
    assert len(out) == 1
    assert out[0]["id"] == "VID1" and out[0]["publishedAt"] == "2026-12-26T09:15:30Z"
    assert out[0]["privacyStatus"] == "private"

    # playlistItems·videos 조회 오류는 빈 목록 대신 YouTubeError
    with pytest.raises(YouTubeError, match="quotaExceeded"):
        YouTubeUploader(S, session=SeqSess([ch, Resp(403, {"error": {"errors": [{"reason": "quotaExceeded"}]}})])).recent_videos()
    with pytest.raises(YouTubeError, match="연결 오류"):
        YouTubeUploader(S, session=SeqSess([ch, pl, ConnectionError("끊김")])).recent_videos()


def test_upload_distinguishes_not_sent_before_put_and_uncertain_after_put(tmp_path):
    v = tmp_path / "short.mp4"
    v.write_bytes(b"mp4data")

    # 1) PUT 시작 전 실패 -> YouTubeNotSentError (YouTubeError의 하위 클래스)
    assert issubclass(YouTubeNotSentError, YouTubeError)

    # session() 실패(로그인 오류)
    class BadSessionUploader(YouTubeUploader):
        def session(self):
            raise YouTubeError("유튜브 로그인이 풀림")

    with pytest.raises(YouTubeNotSentError, match="로그인이 풀림"):
        BadSessionUploader(S).upload(v, "t", "d", [])

    # 파일 읽기 실패
    with pytest.raises(YouTubeNotSentError, match="파일 읽기"):
        YouTubeUploader(S, session=Sess(Resp(200, headers={"Location": "u"}), Resp(200, {"id": "a"}))).upload(
            tmp_path / "missing.mp4", "t", "d", []
        )

    # 시작 요청(POST) 연결 오류·비정상 응답·Location 없음
    class PostErrSess(Sess):
        def post(self, url, **kw):
            raise ConnectionError("시작 연결 끊김")

    with pytest.raises(YouTubeNotSentError, match="업로드 시작 연결 오류"):
        YouTubeUploader(S, session=PostErrSess()).upload(v, "t", "d", [])
    with pytest.raises(YouTubeNotSentError, match="quotaExceeded"):
        YouTubeUploader(S, session=Sess(Resp(403, {"error": {"errors": [{"reason": "quotaExceeded"}]}}))).upload(v, "t", "d", [])
    with pytest.raises(YouTubeNotSentError, match="업로드 시작 실패"):
        YouTubeUploader(S, session=Sess(Resp(200, headers={}))).upload(v, "t", "d", [])

    # 2) PUT 시작 뒤 실패 -> 그냥 YouTubeError (YouTubeNotSentError 아님)
    class BadJsonResp(Resp):
        def json(self):
            raise ValueError("broken json")

    for done_resp in (
        ConnectionError("전송 중 끊김"),
        Resp(500, {"error": {"message": "backendError"}}),
        BadJsonResp(200),
        Resp(200, {}),
    ):
        with pytest.raises(YouTubeError) as exc_info:
            YouTubeUploader(S, session=Sess(Resp(200, headers={"Location": "u"}), done_resp)).upload(v, "t", "d", [])
        assert not isinstance(exc_info.value, YouTubeNotSentError)


def test_recent_videos_warns_when_videos_response_misses_playlist_ids(caplog):
    class SeqSess:
        def __init__(self, resps):
            self.resps = list(resps)

        def get(self, url, **kw):
            return self.resps.pop(0)

    ch = Resp(200, {"items": [{"snippet": {"title": "잘체크"},
                               "contentDetails": {"relatedPlaylists": {"uploads": "UU1"}}}]})
    pl = Resp(200, {"items": [{"contentDetails": {"videoId": "VID1"}},
                              {"contentDetails": {"videoId": "VID_MISSING"}}]})
    vids = Resp(200, {"items": [{
        "id": "VID1",
        "snippet": {"title": "쇼츠1", "publishedAt": "2026-12-26T09:15:30Z"},
        "status": {"privacyStatus": "public"},
    }]})
    with caplog.at_level("WARNING"):
        out = YouTubeUploader(S, session=SeqSess([ch, pl, vids])).recent_videos()
    assert [v["id"] for v in out] == ["VID1"]
    assert any("일부 영상이 빠짐" in rec.message and "VID_MISSING" in rec.message for rec in caplog.records)


@pytest.mark.parametrize("code,login,kept", [("invalid_grant", True, False), ("invalid_client", True, True), ("server_error", False, True)])
def test_refresh_error_hides_response_and_locks(monkeypatch, tmp_path, code, login, kept):
    import json as _json
    from google.auth.exceptions import RefreshError
    from google.oauth2.credentials import Credentials
    from src import youtube_upload as yu
    path = tmp_path / "t.json"
    path.write_text(_json.dumps({"token": "a", "refresh_token": "r", "client_id": "c", "client_secret": "s",
                                 "expiry": "2020-01-01T00:00:00Z"}))
    def refresh(self, req):
        import fcntl, os
        fd = os.open(path.with_suffix(".lock"), os.O_RDWR)
        with pytest.raises(BlockingIOError):   # 갱신 중에는 재로그인 저장이 기다린다
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.close(fd)
        raise RefreshError(f"{code}: x", {"token": "SECRET123"})
    monkeypatch.setattr(Credentials, "refresh", refresh)
    with pytest.raises(yu.YouTubeError) as info:
        yu.load_credentials(path)
    assert "SECRET123" not in str(info.value) and info.value.__cause__ is None
    assert yu.is_login_required(info.value) is login and path.exists() is kept
