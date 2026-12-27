import subprocess
import sys
import types
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from src.clip_upload import (
    ClipConnectError,
    ClipError,
    ClipLoginRequired,
    ClipSettings,
    ClipUploader,
    is_login_page,
    pick_next,
)


def _install_fake_playwright(monkeypatch, *, page=None, connect_error=None):
    class FakeContext:
        def __init__(self):
            self.pages = []

        def new_page(self):
            p = page
            self.pages.append(p)
            return p

    ctx = FakeContext()

    class FakeBrowser:
        contexts = [ctx]

    class FakeChromium:
        def connect_over_cdp(self, url, timeout=60_000):
            if connect_error:
                raise connect_error
            return FakeBrowser()

    class FakePW:
        chromium = FakeChromium()

    @contextmanager
    def sync_playwright():
        yield FakePW()

    pw_pkg = types.ModuleType("playwright")
    pw_sync = types.ModuleType("playwright.sync_api")
    pw_sync.sync_playwright = sync_playwright
    pw_pkg.sync_api = pw_sync
    monkeypatch.setitem(sys.modules, "playwright", pw_pkg)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", pw_sync)
    return ctx


class _FakeLocator:
    def __init__(self, body="", on_set=None):
        self._body = body
        self._on_set = on_set

    @property
    def first(self):
        return self

    def inner_text(self, timeout=5000):
        return self._body

    def wait_for(self, state=None, timeout=0):
        pass

    def set_input_files(self, path, timeout=0):
        if self._on_set:
            self._on_set()


class _FakePage:
    def __init__(self, url, body="", wait_url_exc=None, redirect_on_wait=None):
        self.url = url
        self._body = body
        self._wait_url_exc = wait_url_exc
        self._redirect_on_wait = redirect_on_wait
        self.closed = False
        self.gotos = []

    def goto(self, url, **kw):
        self.gotos.append(url)

    def wait_for_timeout(self, ms):
        pass

    def locator(self, sel):
        return _FakeLocator(self._body)

    def wait_for_url(self, pattern, timeout=0):
        if self._redirect_on_wait:
            self.url = self._redirect_on_wait
        if self._wait_url_exc:
            raise self._wait_url_exc

    def close(self):
        self.closed = True


class _FakeTunnel:
    def __init__(self):
        self.terminated = False

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=10):
        return 0

    def kill(self):
        pass


def _setup_check(monkeypatch, *, service_active: bool, page=None, connect_error=None):
    u = ClipUploader(ClipSettings())
    events = []
    tunnel = _FakeTunnel()
    _install_fake_playwright(monkeypatch, page=page, connect_error=connect_error)
    monkeypatch.setattr(
        u,
        "_ssh",
        lambda cmd, timeout=40: subprocess.CompletedProcess(
            ["ssh"],
            0 if service_active else 3,
            stdout="active\n" if service_active else "inactive\n",
            stderr="",
        ),
    )
    monkeypatch.setattr(u, "start_chrome", lambda: events.append("start"))
    monkeypatch.setattr(u, "stop_chrome", lambda: events.append("stop"))
    monkeypatch.setattr(u, "open_tunnel", lambda: tunnel)
    monkeypatch.setattr(u, "wait_cdp", lambda: None)
    return u, events, tunnel


def test_check_login_keeps_already_active_chrome_running(monkeypatch):
    # 이미 켜져 있는 chrome-clip -> start/stop 안 부르고 새로 연 탭만 닫음
    page_ok = _FakePage("https://clipcreators.naver.com/web/upload")
    u, events, tunnel = _setup_check(monkeypatch, service_active=True, page=page_ok)
    u.check_login()
    assert events == [] and page_ok.closed and tunnel.terminated

    # 이미 켜져 있는데 로그아웃 상태 -> ClipLoginRequired(sent=False), 크롬은 끄지 않음
    page_login = _FakePage("https://nid.naver.com/nidlogin.login")
    u, events, tunnel = _setup_check(monkeypatch, service_active=True, page=page_login)
    with pytest.raises(ClipLoginRequired) as exc:
        u.check_login()
    assert exc.value.sent is False and events == [] and page_login.closed and tunnel.terminated


def test_check_login_starts_and_stops_when_originally_inactive(monkeypatch):
    page_ok = _FakePage("https://clipcreators.naver.com/web/upload")
    u, events, tunnel = _setup_check(monkeypatch, service_active=False, page=page_ok)
    u.check_login()
    assert events == ["start", "stop"] and page_ok.closed and tunnel.terminated

    # 로그아웃 감지 시에도 원래 꺼져 있었으면 종료 정리
    page_captcha = _FakePage("https://clipcreators.naver.com/web/upload", body="자동입력 방지 문자를 입력해 주세요")
    u, events, tunnel = _setup_check(monkeypatch, service_active=False, page=page_captcha)
    with pytest.raises(ClipLoginRequired) as exc:
        u.check_login()
    assert exc.value.sent is False and events == ["start", "stop"] and page_captcha.closed and tunnel.terminated


def test_check_login_connection_and_unexpected_page_errors(monkeypatch):
    # SSH 255 -> ClipConnectError
    u = ClipUploader(ClipSettings())
    monkeypatch.setattr(
        u, "_ssh",
        lambda cmd, timeout=40: subprocess.CompletedProcess(["ssh"], 255, stdout="", stderr="No route to host"),
    )
    with pytest.raises(ClipConnectError):
        u.check_login()

    # CDP 연결 실패 -> ClipConnectError, 원래 꺼져 있었으면 크롬 끔
    u, events, tunnel = _setup_check(monkeypatch, service_active=False, connect_error=RuntimeError("refused"))
    with pytest.raises(ClipConnectError):
        u.check_login()
    assert events == ["start", "stop"] and tunnel.terminated

    # 업로드 화면이 아닌 일반 페이지 -> ClipError (ClipLoginRequired 아님)
    page_other = _FakePage("https://clipcreators.naver.com/web/error")
    u, events, tunnel = _setup_check(monkeypatch, service_active=True, page=page_other)
    with pytest.raises(ClipError) as exc:
        u.check_login()
    assert not isinstance(exc.value, ClipLoginRequired) and events == [] and page_other.closed


def test_fill_marks_login_required_sent_before_and_after_file_send(tmp_path):
    u = ClipUploader(ClipSettings())
    video = tmp_path / "short.mp4"
    video.write_bytes(b"mp4")

    # 파일 전송 전 로그인 화면 -> sent=False
    p_before = _FakePage("https://nid.naver.com/nidlogin.login")
    with pytest.raises(ClipLoginRequired) as e1:
        u._fill(p_before, video, "설명", tmp_path / "shot.png")
    assert e1.value.sent is False

    # 파일 전송 뒤 초안 이동 실패 + 로그인 화면 -> sent=True
    p_after = _FakePage(
        "https://clipcreators.naver.com/web/upload",
        wait_url_exc=TimeoutError("timeout"),
        redirect_on_wait="https://nid.naver.com/nidlogin.login",
    )
    with pytest.raises(ClipLoginRequired) as e2:
        u._fill(p_after, video, "설명", tmp_path / "shot.png")
    assert e2.value.sent is True


def test_is_login_page_and_requeued_without_started_at_not_counted():
    assert is_login_page("https://nid.naver.com/nidlogin.login") is True
    assert is_login_page("https://clipcreators.naver.com/web/upload", "보안문자 입력") is True
    assert is_login_page("https://clipcreators.naver.com/web/upload", "업로드") is False

    kst = ZoneInfo("Asia/Seoul")
    now = datetime(2026, 12, 27, 21, 30, tzinfo=kst).timestamp()
    states = {
        1: {"state": "queued", "at": 100},
        2: {"state": "queued", "at": 200},
    }
    assert pick_next(states, now, daily_max=1, min_gap_seconds=4 * 3600, tz=kst) == 1


@pytest.mark.parametrize("active,expected", [(True, ["start"]), (False, ["start", "stop"])])
def test_upload_keeps_chrome_user_opened(monkeypatch, tmp_path, active, expected):
    page = _FakePage("https://clipcreators.naver.com/web/upload")
    u, events, _ = _setup_check(monkeypatch, service_active=active, page=page)
    monkeypatch.setattr(u, "_fill", lambda *a: "ok")
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    assert u.upload(video, "설명", tmp_path / "s.png") == "ok"
    assert events == expected


def test_late_redirect_before_picker_is_not_sent(monkeypatch, tmp_path):
    """로그인 확인을 지난 뒤 로그인 화면으로 넘어가면 아직 안 보낸 것으로 본다."""
    from unittest.mock import MagicMock
    from src.clip_upload import UPLOAD_URL
    page = MagicMock(url=UPLOAD_URL)
    page.locator.return_value.inner_text.return_value = ""
    def gone(**kw):
        page.url = "https://nid.naver.com/nidlogin.login"
        raise TimeoutError("no picker")
    page.locator.return_value.first.wait_for.side_effect = gone
    with pytest.raises(ClipLoginRequired) as info:
        ClipUploader(ClipSettings())._fill(page, tmp_path / "v.mp4", "설명", tmp_path / "s.png")
    assert info.value.sent is False
    page.locator.return_value.first.set_input_files.assert_not_called()
