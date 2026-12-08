"""유튜브 자동 업로드 준비(처음 한 번 + 점검용).

  .venv/bin/python scripts/youtube_auth.py url              # 로그인 링크 만들기
  .venv/bin/python scripts/youtube_auth.py finish "<주소>"    # 허용 뒤 나온 http://localhost/?... 주소로 허락 저장
  .venv/bin/python scripts/youtube_auth.py inspect          # 이미 올린 영상 설정(카테고리·AI 표시) 보기
  .venv/bin/python scripts/youtube_auth.py test <영상>       # 비공개로 시험 업로드(심사 전에도 가능)

필요 파일: secrets/youtube_client.json(구글 클라우드 → OAuth 클라이언트 '데스크톱 앱' JSON).
로그인 링크는 서버가 아니라 휴대폰·PC 브라우저에서 연다. 허용 뒤 'localhost에 연결할 수 없음' 화면이
나오는 것이 정상이며, 그 주소창 주소를 finish에 넘긴다(주소 속 코드는 한 번만 쓰이고 몇 분 뒤 만료).
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.youtube_upload import (CLIENT_FILE, SCOPES, TOKEN_FILE, UploadSettings, YouTubeUploader,  # noqa: E402
                                save_token, shorts_url)

PENDING = TOKEN_FILE.with_name("youtube_auth_pending.json")
REDIRECT = "http://localhost"


def _flow(**kw):
    from google_auth_oauthlib.flow import Flow
    if not CLIENT_FILE.exists():
        sys.exit(f"{CLIENT_FILE} 가 없습니다(구글 클라우드에서 받은 OAuth 클라이언트 JSON).")
    return Flow.from_client_secrets_file(str(CLIENT_FILE), SCOPES, redirect_uri=REDIRECT, **kw)


def cmd_url() -> None:
    flow = _flow()
    url, state = flow.authorization_url(access_type="offline", prompt="consent", include_granted_scopes="true")
    fd = os.open(PENDING, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"state": state, "code_verifier": flow.code_verifier}, f)
    print(url)


def cmd_finish(pasted: str) -> None:
    if not PENDING.exists():
        sys.exit("먼저 url 명령으로 링크를 만드세요.")
    pending = json.loads(PENDING.read_text())
    q = parse_qs(urlparse(pasted.strip()).query)
    if q.get("error"):
        sys.exit(f"허용되지 않음: {q['error'][0]}")
    if q.get("state", [""])[0] != pending["state"]:
        sys.exit("링크가 맞지 않습니다(가장 최근에 만든 링크로 다시 로그인해 주세요).")
    flow = _flow(state=pending["state"], code_verifier=pending["code_verifier"])
    flow.fetch_token(code=q["code"][0])
    creds = flow.credentials
    if not creds.refresh_token:
        sys.exit("오래 쓸 수 있는 허락을 받지 못했습니다. 다시 url부터 해 주세요.")
    missing = set(SCOPES) - set(creds.granted_scopes or SCOPES)
    if missing:
        sys.exit(f"일부 권한이 허용되지 않았습니다: {', '.join(sorted(missing))}")
    save_token(creds)
    PENDING.unlink()
    print("허락 저장 완료")
    cmd_inspect()


def cmd_inspect() -> None:
    vids = YouTubeUploader(UploadSettings("", False)).recent_videos()
    if not vids:
        print("채널에 올린 영상이 없습니다.")
    for v in vids:
        print(json.dumps(v, ensure_ascii=False))


def cmd_test(video: str) -> None:
    up = YouTubeUploader(UploadSettings(os.environ.get("YOUTUBE_CATEGORY_ID", "27"), False, privacy="private"))
    vid = up.upload(Path(video), "업로드 시험(비공개, 지워도 됨)", "자동 업로드 연결 시험입니다.", ["#잘체크"])
    print("비공개 시험 업로드:", shorts_url(vid))


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in {"url", "finish", "inspect", "test"}:
        sys.exit(__doc__)
    {"url": lambda: cmd_url(), "finish": lambda: cmd_finish(sys.argv[2]),
     "inspect": cmd_inspect, "test": lambda: cmd_test(sys.argv[2])}[sys.argv[1]]()
