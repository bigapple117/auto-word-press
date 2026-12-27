"""잘체크 유튜브 채널에 쇼츠를 올린다(YouTube Data API, 무료 한도 안).

- 로그인 열쇠: secrets/youtube_client.json(구글 클라우드 jalcheck 프로젝트의 OAuth 데스크톱 앱),
  허락 결과: secrets/youtube_token.json(권한 600). 둘 다 Git 제외(secrets/).
  처음 허락은 scripts/youtube_auth.py로 한다.
- 권한은 '업로드'와 '읽기'만 받는다(영상 삭제·수정·댓글 권한 없음 → 열쇠가 새어도 피해를 줄임).
- 2026-11-02부터 미심사 프로젝트도 공개 업로드 가능. .env YOUTUBE_AUTO_UPLOAD=1로 켠다.
- 같은 영상이 두 번 올라가지 않게 하는 장부 기록은 orchestrator가 한다(올리기 직전 'uploading' 저장).
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from src.config import ROOT

log = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube.readonly"]
CLIENT_FILE = ROOT / "secrets" / "youtube_client.json"
TOKEN_FILE = ROOT / "secrets" / "youtube_token.json"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
API_URL = "https://www.googleapis.com/youtube/v3"
TIMEOUT = (15, 300)      # 연결 15초, 영상 전송 최대 5분(쇼츠는 보통 10MB 안팎)
MAX_TAGS_CHARS = 450     # 유튜브 태그 합계 한도 500자보다 조금 적게


class YouTubeError(Exception):
    """업로드 실패(올라갔는지 불확실하거나 조회 오류)."""


class YouTubeLoginRequired(YouTubeError):
    """유튜브 로그인이 없거나 풀림(토큰 없음·invalid_grant) — 사람이 다시 로그인해야 함."""


class YouTubeNotSentError(YouTubeError):
    """영상 본문 전송(PUT)을 시작하기 전에 난 실패 — 유튜브에 올라가지 않은 것이 확실함."""

    def __init__(self, message: str = "", *, login_required: bool = False) -> None:
        super().__init__(message)
        self.login_required = login_required


def is_login_required(exc: BaseException) -> bool:
    """YouTubeLoginRequired 직접 발생 또는 YouTubeNotSentError로 감싼 로그인 오류인지."""
    return (isinstance(exc, YouTubeLoginRequired)
            or isinstance(exc.__cause__, YouTubeLoginRequired)
            or bool(getattr(exc, "login_required", False)))


@dataclass(frozen=True)
class UploadSettings:
    category_id: str            # 예: 27(교육). 이미 올린 영상 설정을 보고 정함(scripts/youtube_auth.py inspect)
    ai_label: bool              # '변경되거나 합성된 콘텐츠' 표시
    privacy: str = "public"


# 다시 로그인하거나 설정을 고쳐야만 풀리는 오류(잠시 뒤 재시도로는 안 풀림)
_LOGIN_ERROR = re.compile(r"\b(invalid_grant|invalid_client|deleted_client|disabled_client|unauthorized_client|invalid_scope)\b")


@contextmanager
def _token_lock(path: Path) -> Iterator[None]:
    """토큰 갱신과 재로그인 저장이 겹쳐 새 토큰을 지우거나 덮어쓰지 않게 파일로 잠근다(다른 프로세스 포함)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def save_token(creds: Any, path: Path = TOKEN_FILE) -> None:
    """허락 결과를 권한 600 파일로 저장한다(다른 계정이 못 읽게, 만들 때부터 600)."""
    with _token_lock(path):
        _write_token(creds, path)


def _write_token(creds: Any, path: Path) -> None:
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(creds.to_json())
    os.replace(tmp, path)


def load_credentials(path: Path = TOKEN_FILE) -> Any:
    """저장된 허락을 읽고, 만료됐으면 새로 받아 저장한다. 토큰 없음·허락 취소·설정 오류면 YouTubeLoginRequired.
    구글 오류 원문에는 응답 내용이 섞일 수 있어 기록·알림에는 오류 코드만 남긴다(from None)."""
    with _token_lock(path):
        return _load_credentials(path)


def _load_credentials(path: Path) -> Any:
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    if not path.exists():
        raise YouTubeLoginRequired("유튜브 로그인이 아직 안 됨(scripts/youtube_auth.py)")
    creds = Credentials.from_authorized_user_file(str(path), SCOPES)
    if not creds.valid:
        try:
            creds.refresh(Request())
        except RefreshError as exc:   # 허락 취소·비밀번호 변경 등 → 다시 로그인 필요
            found = _LOGIN_ERROR.search(str(exc))
            code = found.group(1) if found else ""
            if code == "invalid_grant":
                # 허락이 취소된 권한 정보는 바로 지운다(개인정보처리방침 7항: 철회 후 7일 안 삭제 약속)
                path.unlink(missing_ok=True)
                raise YouTubeLoginRequired("유튜브 로그인이 풀림(다시 허락 필요)") from None
            if code:
                raise YouTubeLoginRequired(f"유튜브 로그인 설정 오류({code})") from None
            raise YouTubeError("유튜브 토큰 갱신 실패(구글 서버 오류)") from None
        except Exception as exc:  # noqa: BLE001 - 네트워크 등 일시 오류
            raise YouTubeError(f"유튜브 토큰 갱신 연결 오류: {exc.__class__.__name__}") from None
        _write_token(creds, path)
    return creds


def _tags(hashtags: list[str]) -> list[str]:
    out, total = [], 0
    for tag in (t.lstrip("#") for t in hashtags):
        if tag and total + len(tag) + 1 <= MAX_TAGS_CHARS:
            out.append(tag)
            total += len(tag) + 1
    return out


def video_body(title: str, description: str, hashtags: list[str], s: UploadSettings) -> dict[str, Any]:
    # 유튜브는 제목·설명의 꺾쇠(< >)를 거부하므로 비슷한 모양의 전각 문자로 바꾼다
    clean = lambda t: t.replace("<", "〈").replace(">", "〉")
    return {
        "snippet": {
            "title": clean(title)[:100],
            "description": clean(description)[:5000],
            "tags": _tags(hashtags),
            "categoryId": s.category_id,
            "defaultLanguage": "ko",
            "defaultAudioLanguage": "ko",
        },
        "status": {
            "privacyStatus": s.privacy,
            "selfDeclaredMadeForKids": False,
            "containsSyntheticMedia": s.ai_label,
        },
    }


class YouTubeUploader:
    def __init__(self, settings: UploadSettings, session: Any = None) -> None:
        self.settings = settings
        self._session = session          # 테스트에서 바꿔 끼움

    @classmethod
    def from_settings(cls, settings: Any) -> "YouTubeUploader | None":
        """자동 업로드가 켜져 있고 설정이 다 있을 때만 만든다(아니면 None → 지금처럼 직접 올리기 안내)."""
        if not getattr(settings, "youtube_auto_upload", False):
            return None
        if not settings.youtube_category_id:
            log.warning("YOUTUBE_AUTO_UPLOAD=1이지만 YOUTUBE_CATEGORY_ID가 없어 자동 업로드를 끔")
            return None
        return cls(UploadSettings(settings.youtube_category_id, settings.youtube_ai_label))

    def session(self) -> Any:
        if self._session is None:
            from google.auth.transport.requests import AuthorizedSession
            return AuthorizedSession(load_credentials())
        return self._session

    def check_login(self) -> None:
        """자격 증명 읽기·갱신만 확인한다(업로드 없음). 토큰 없음·invalid_grant면 YouTubeLoginRequired."""
        if self._session is None:
            load_credentials()

    def upload(self, video: Path, title: str, description: str, hashtags: list[str]) -> str:
        """영상을 올리고 영상 ID를 돌려준다.
        PUT 시작 전 실패(로그인·파일 읽기·시작 요청·Location 없음)는 YouTubeNotSentError,
        PUT 시작 뒤 실패(연결 오류·상태 코드·응답 해석·ID 없음)는 YouTubeError."""
        try:
            sess = self.session()
        except YouTubeNotSentError:
            raise
        except YouTubeLoginRequired as exc:
            raise YouTubeNotSentError(str(exc), login_required=True) from exc
        except YouTubeError as exc:
            raise YouTubeNotSentError(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - 인증·세션 준비 실패
            raise YouTubeNotSentError(f"유튜브 연결 준비 실패: {exc.__class__.__name__}") from exc
        body = video_body(title, description, hashtags, self.settings)
        # 쇼츠는 10MB 안팎이라 PUT 전에 미리 읽는다(파일 읽기 실패도 전송 전 실패로 구분)
        try:
            payload = video.read_bytes()
        except Exception as exc:  # noqa: BLE001
            raise YouTubeNotSentError(f"영상 파일 읽기 실패: {exc.__class__.__name__}") from exc
        try:
            start = sess.post(UPLOAD_URL, params={"uploadType": "resumable", "part": "snippet,status"},
                              data=json.dumps(body), timeout=TIMEOUT,
                              headers={"Content-Type": "application/json; charset=UTF-8",
                                       "X-Upload-Content-Type": "video/mp4",
                                       "X-Upload-Content-Length": str(len(payload))})
        except YouTubeNotSentError:
            raise
        except Exception as exc:  # noqa: BLE001 - 시작 요청 전/중 연결 오류(본문 미전송)
            raise YouTubeNotSentError(f"업로드 시작 연결 오류: {exc.__class__.__name__}") from exc
        location = start.headers.get("Location")
        if start.status_code != 200 or not location:
            raise YouTubeNotSentError(f"업로드 시작 실패 {start.status_code}: {_reason(start)}")
        try:
            done = sess.put(location, data=payload, timeout=TIMEOUT,
                            headers={"Content-Type": "video/mp4"})
        except Exception as exc:  # noqa: BLE001 - PUT을 시작한 뒤 오류: 올라갔는지 불확실
            raise YouTubeError(f"업로드 중 연결 오류: {exc.__class__.__name__}") from exc
        if done.status_code not in (200, 201):
            raise YouTubeError(f"업로드 실패 {done.status_code}: {_reason(done)}")
        try:
            done_data = done.json() or {}
        except Exception as exc:  # noqa: BLE001
            raise YouTubeError(f"업로드 응답 해석 실패: {exc.__class__.__name__}") from exc
        if not isinstance(done_data, dict):
            raise YouTubeError("업로드 응답 형식이 올바르지 않음")
        video_id = done_data.get("id")
        if not video_id:
            raise YouTubeError("업로드 응답에 영상 ID가 없음")
        return video_id

    def _get_json(self, sess: Any, path: str, params: dict[str, Any], label: str) -> dict[str, Any]:
        try:
            resp = sess.get(f"{API_URL}/{path}", params=params, timeout=TIMEOUT)
        except Exception as exc:  # noqa: BLE001 - 네트워크 오류 등
            raise YouTubeError(f"{label} 연결 오류: {exc.__class__.__name__}") from exc
        if resp.status_code != 200:
            raise YouTubeError(f"{label} 실패 {resp.status_code}: {_reason(resp)}")
        try:
            data = resp.json() or {}
        except Exception as exc:  # noqa: BLE001
            raise YouTubeError(f"{label} 응답 해석 실패: {exc.__class__.__name__}") from exc
        if not isinstance(data, dict):
            raise YouTubeError(f"{label} 응답 형식이 올바르지 않음")
        return data

    def privacy_status(self, video_id: str) -> str | None:
        """영상의 공개 상태(public/private/unlisted). 영상이 없으면 None. 조회 오류면 YouTubeError."""
        sess = self.session()
        data = self._get_json(sess, "videos", {"part": "status", "id": video_id}, "영상 공개 상태 조회")
        items = data.get("items") or []
        if not items:
            return None
        return (items[0].get("status") or {}).get("privacyStatus")

    def recent_videos(self, limit: int = 10) -> list[dict[str, Any]]:
        """채널에 최근 올린 영상의 설정(카테고리·AI 표시·공개 상태·올린 시각). 설정 확인·공개 확인 잠금에 쓴다."""
        sess = self.session()
        ch = self._get_json(sess, "channels", {"part": "contentDetails,snippet", "mine": "true"}, "채널 조회")
        item = (ch.get("items") or [{}])[0]
        uploads = item.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads")
        if not uploads:
            raise YouTubeError("채널을 찾지 못함(잘체크 채널 계정으로 로그인했는지 확인)")
        pl = self._get_json(sess, "playlistItems",
                            {"part": "contentDetails", "playlistId": uploads, "maxResults": limit},
                            "최근 영상 목록 조회")
        ids = [i["contentDetails"]["videoId"] for i in pl.get("items", [])]
        if not ids:
            return []
        vids = self._get_json(sess, "videos", {"part": "snippet,status", "id": ",".join(ids)}, "최근 영상 상세 조회")
        items = vids.get("items", [])
        returned_ids = {v.get("id") for v in items if isinstance(v, dict)}
        missing_ids = [vid for vid in ids if vid not in returned_ids]
        if missing_ids:
            log.warning("최근 영상 상세 조회에서 일부 영상이 빠짐(%s/%s): %s",
                        len(missing_ids), len(ids), ", ".join(missing_ids[:10]))
        return [{"channel": item.get("snippet", {}).get("title"), "id": v["id"], "title": v["snippet"]["title"],
                 "publishedAt": v["snippet"].get("publishedAt"),
                 "categoryId": v["snippet"].get("categoryId"),
                 "defaultLanguage": v["snippet"].get("defaultLanguage"),
                 "defaultAudioLanguage": v["snippet"].get("defaultAudioLanguage"),
                 "privacyStatus": v["status"].get("privacyStatus"),
                 "madeForKids": v["status"].get("selfDeclaredMadeForKids", v["status"].get("madeForKids")),
                 "containsSyntheticMedia": v["status"].get("containsSyntheticMedia")}
                for v in items]


def shorts_url(video_id: str) -> str:
    return f"https://youtube.com/shorts/{video_id}"


def _reason(resp: Any) -> str:
    try:
        err = resp.json().get("error", {})
        reasons = [e.get("reason") for e in err.get("errors", []) if e.get("reason")]
        return ", ".join(reasons) or str(err.get("message", ""))[:200]
    except Exception:  # noqa: BLE001
        return str(getattr(resp, "text", ""))[:200]
