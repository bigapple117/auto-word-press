"""네이버 클립(clipcreators.naver.com)에 쇼츠를 올린다. 공식 API가 없어 에이서의 실제 크롬을 원격으로 움직인다.

연결 구조(오라클2 → 오라클1 → 에이서):
- 에이서: 사용자 서비스 chrome-clip(크롬, 프로필 ~/.config/chrome-clip, 네이버 로그인 유지,
  원격 조종 포트 127.0.0.1:9224, 9223은 젬 웹 크롬 chrome-gemini가 씀). 필요할 때만 켜고 끝나면 끈다(메모리 약 0.5GB 절약).
- 오라클2: socat이 127.0.0.1:19224를 열고, 접속마다 `ssh oracle-projects ssh -W 127.0.0.1:9224 acer`로 잇는다.
  오라클2 열쇠는 에이서에 없고 오라클1 열쇠를 쓴다.
- Playwright connect_over_cdp로 붙는다. 파일 선택(set_input_files)도 원격으로 전송된다.

안전 원칙(사용자 결정 2026-12-09, 주 계정이라 계정 제한 위험을 줄임):
- 하루 최대 CLIP_DAILY_MAX편, CLIP_MIN_GAP_HOURS시간 간격(orchestrator가 지킴).
- 로그아웃·자동입력 방지 화면이면 멈추고 '원격 화면에서 로그인 필요' 알림(ClipLoginRequired).
- 에이서 연결 실패(네이버 화면을 열기 전, ClipConnectError)만 대기열에 남겨 자동 재시도하고,
  그 밖의 실패는 자동 재시도 없이 직접 올리기 안내(중복 방지, 장부는 orchestrator).
- CLIP_MODE=semi(기본): 설명·카테고리·AI 표시까지 채운 초안만 만들고 [등록] 직전에 멈춰 화면을 보낸다.
  full: [등록]까지 누른다. 처음 몇 편을 semi로 확인한 뒤에만 full로 바꾼다.
"""
from __future__ import annotations

import json
import logging
import math
import random
import re
import shlex
import socket
import subprocess
import time
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

BASE = "https://clipcreators.naver.com"
UPLOAD_URL = BASE + "/web/upload"
MAX_DESCRIPTION = 3000            # 클립 설명 글자 수 한도
CHROME_WAIT = 60                  # 크롬이 켜져 조종 포트가 열릴 때까지
DRAFT_WAIT = 180                  # 파일 전송 뒤 초안 주소로 바뀔 때까지(쇼츠 10~30MB, 두 번 거치는 ssh)
READY_WAIT = 600                  # 인코딩이 끝나 [등록]을 누를 수 있을 때까지
SUBMIT_WAIT = 90                  # [등록] 뒤 초안 화면을 벗어날 때까지


class ClipError(Exception):
    """업로드 실패(직접 올리기 안내로 넘어감)."""


class ClipConnectError(ClipError):
    """에이서 연결 실패(네이버 화면을 열기 전): 실패로 끝내지 않고 대기열에 남겨 자동 재시도."""


class ClipLoginRequired(ClipError):
    """로그아웃·자동입력 방지 화면: 사람이 원격 화면에서 로그인해야 함.
    sent=False는 파일 전송 전 확인, sent=True는 파일을 보낸 뒤 확인."""

    def __init__(self, message: str = "", *, sent: bool = False) -> None:
        super().__init__(message)
        self.sent = sent


@dataclass(frozen=True)
class ClipSettings:
    mode: str = "semi"                      # semi: 등록 직전에 멈춤, full: 등록까지
    category: tuple[str, str] = ("경제", "경제")
    ai_label: bool = True                   # 'AI 활용 설정' 켬(사용자 규칙 11-22)
    local_port: int = 19224
    remote_port: int = 9224             # 12-11: 9223은 chrome-gemini와 겹쳐 바꿈
    jump_host: str = "oracle-projects"      # 오라클1
    target_host: str = "acer"               # 오라클1의 ssh 설정 이름
    service: str = "chrome-clip"


@dataclass
class ClipResult:
    state: str                    # drafted(semi: 초안만) 또는 done(full: 등록함)
    draft_url: str
    screenshot: Path | None


def parse_category(text: str) -> tuple[str, str]:
    parts = [p.strip() for p in (text or "").split("/") if p.strip()]
    if len(parts) != 2:
        raise ValueError(f"CLIP_CATEGORY는 '1차/2차' 형식이어야 합니다: {text!r}")
    return parts[0], parts[1]


def is_login_page(url: str, body_text: str = "") -> bool:
    """네이버 로그인·자동입력 방지(캡차) 화면인지."""
    u = (url or "").lower()
    if "nid.naver.com" in u or "captcha" in u:
        return True
    t = body_text or ""
    return any(w in t for w in ("자동입력 방지", "자동 입력 방지", "보안문자", "새로운 환경에서 로그인"))


class ClipUploader:
    def __init__(self, settings: ClipSettings) -> None:
        self.settings = settings

    @classmethod
    def from_settings(cls, settings: Any) -> "ClipUploader | None":
        """CLIP_AUTO_UPLOAD가 켜져 있을 때만 만든다(아니면 None → 지금처럼 직접 올리기 안내)."""
        if not getattr(settings, "clip_auto_upload", False):
            return None
        try:
            category = parse_category(settings.clip_category)
        except ValueError as exc:
            log.warning("네이버 클립 자동 업로드를 끔: %s", exc)
            return None
        mode = settings.clip_mode if settings.clip_mode in ("semi", "full") else "semi"
        return cls(ClipSettings(mode=mode, category=category))

    # ----- 연결 -----
    def _ssh(self, command: str, timeout: int = 40) -> subprocess.CompletedProcess:
        s = self.settings
        return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", s.jump_host,
                               f"ssh -o BatchMode=yes -o ConnectTimeout=15 {shlex.quote(s.target_host)} "
                               + shlex.quote(command)],
                              capture_output=True, text=True, timeout=timeout)

    def _chrome_active(self) -> bool:
        """에이서 클립 크롬 서비스가 이미 켜져 있는지 확인한다."""
        try:
            r = self._ssh(f"systemctl --user is-active {self.settings.service}")
        except subprocess.TimeoutExpired as exc:
            raise ClipConnectError(f"에이서 SSH 연결 시간 초과({exc.timeout}초)") from exc
        if r.returncode == 255:
            detail = (r.stderr or r.stdout or "").strip()[:200]
            raise ClipConnectError(f"에이서 SSH 연결 실패: {detail or '종료 코드 255'}")
        return r.returncode == 0 and (r.stdout or "").strip() == "active"

    def start_chrome(self) -> None:
        s = self.settings
        # 클립 크롬이 꺼져 있는데 조종 포트를 다른 크롬이 쓰고 있으면, 그 크롬에 붙어 '로그인 필요'로 오판한다(12-11).
        try:
            r = self._ssh(f"if ! systemctl --user is-active -q {s.service} && ss -Hltn 'sport = :{s.remote_port}' | grep -q .; "
                          f"then echo PORT_BUSY; exit 3; fi; systemctl --user start {s.service}")
        except subprocess.TimeoutExpired as exc:
            raise ClipConnectError(f"에이서 SSH 연결 시간 초과({exc.timeout}초)") from exc
        stdout = r.stdout or ""
        stderr = r.stderr or ""
        if "PORT_BUSY" in stdout:
            raise ClipError(f"에이서 {s.remote_port} 포트를 다른 프로그램(다른 크롬)이 쓰고 있어 클립 크롬에 붙을 수 없습니다.")
        if r.returncode == 255:
            detail = (stderr or stdout).strip()[:200]
            raise ClipConnectError(f"에이서 SSH 연결 실패: {detail or '종료 코드 255'}")
        if r.returncode != 0:
            raise ClipError(f"에이서 크롬을 켜지 못했습니다: {(stderr or stdout).strip()[:200]}")

    def stop_chrome(self) -> None:
        try:
            self._ssh(f"systemctl --user stop {self.settings.service}")
        except Exception as exc:  # noqa: BLE001 - 끄지 못해도 업로드 결과와는 무관
            log.warning("에이서 클립 크롬 끄기 실패: %s", exc)

    def _port_free(self) -> bool:
        with socket.socket() as sock:
            return sock.connect_ex(("127.0.0.1", self.settings.local_port)) != 0

    def open_tunnel(self) -> subprocess.Popen:
        s = self.settings
        if not self._port_free():
            raise ClipError(f"오라클2 {s.local_port} 포트가 이미 쓰이고 있습니다(이전 연결이 남았을 수 있음).")
        hop = f"ssh -o BatchMode=yes {s.jump_host} ssh -W 127.0.0.1\\:{s.remote_port} {s.target_host}"
        proc = subprocess.Popen(["socat", f"TCP-LISTEN:{s.local_port},bind=127.0.0.1,reuseaddr,fork",
                                 f"EXEC:{hop}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1)
        if proc.poll() is not None:
            raise ClipError("에이서로 가는 연결(socat)을 열지 못했습니다.")
        return proc

    def wait_cdp(self) -> None:
        url = f"http://127.0.0.1:{self.settings.local_port}/json/version"
        deadline = time.time() + CHROME_WAIT
        last = ""
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(url, timeout=10) as resp:
                    json.loads(resp.read())
                    return
            except Exception as exc:  # noqa: BLE001 - 크롬이 아직 뜨는 중
                last = str(exc)
                time.sleep(3)
        raise ClipConnectError(f"에이서 크롬 조종 포트에 붙지 못했습니다({last[:120]}).")

    # ----- 올리기 -----
    def upload(self, video: Path, description: str, shot_path: Path) -> ClipResult:
        """영상을 올리고 설명·카테고리·AI 표시를 채운다. semi면 등록 직전, full이면 등록까지.
        초안 주소가 생긴 뒤 실패하면 ClipError 메시지에 초안 주소를 담는다(사람이 이어서 처리)."""
        if not video.exists():
            raise ClipError(f"영상 파일이 없습니다: {video.name}")
        was_active = self._chrome_active()   # 사용자가 로그인하려고 켜 둔 크롬이면 끝나고 끄지 않는다
        tunnel = None
        try:
            self.start_chrome()
            tunnel = self.open_tunnel()
            self.wait_cdp()
            from playwright.sync_api import sync_playwright
            with sync_playwright() as pw:
                try:
                    browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{self.settings.local_port}", timeout=60_000)
                except Exception as exc:  # noqa: BLE001 - 네이버 화면을 열기 전 연결 실패
                    raise ClipConnectError(f"에이서 크롬 조종 연결 실패: {str(exc)[:200]}") from exc
                ctx = browser.contexts[0] if browser.contexts else browser.new_context()
                page = ctx.new_page()
                try:
                    return self._fill(page, video, description[:MAX_DESCRIPTION], shot_path)
                except ClipConnectError as exc:  # noqa: BLE001 - 화면을 연 뒤에는 연결 오류로 재시도하지 않음
                    raise ClipError(str(exc)) from exc
                finally:
                    try:
                        page.close()
                    except Exception:  # noqa: BLE001
                        pass
        finally:
            if tunnel is not None:
                try:
                    tunnel.terminate()
                    try:
                        tunnel.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        tunnel.kill()
                except Exception as exc:  # noqa: BLE001 - 정리 실패가 원래 오류를 덮지 않게
                    log.warning("에이서 클립 터널 종료 실패: %s", exc)
            if not was_active:
                try:
                    self.stop_chrome()
                except Exception as exc:  # noqa: BLE001 - 정리 실패가 원래 오류를 덮지 않게
                    log.warning("에이서 클립 크롬 끄기 실패: %s", exc)

    def check_login(self) -> None:
        """에이서 클립 크롬으로 업로드 화면만 열어 로그인 여부를 확인하고 새로 연 탭만 닫는다.
        확인 시작 때 서비스가 이미 켜져 있었으면(사용자가 직접 로그인 중일 수 있음) 끝나고 끄지 않는다."""
        was_active = self._chrome_active()
        started_by_us = False
        tunnel = None
        try:
            if not was_active:
                self.start_chrome()
                started_by_us = True
            tunnel = self.open_tunnel()
            self.wait_cdp()
            from playwright.sync_api import sync_playwright
            with sync_playwright() as pw:
                try:
                    browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{self.settings.local_port}", timeout=60_000)
                except Exception as exc:  # noqa: BLE001
                    raise ClipConnectError(f"에이서 크롬 조종 연결 실패: {str(exc)[:200]}") from exc
                ctx = browser.contexts[0] if browser.contexts else browser.new_context()
                page = ctx.new_page()
                try:
                    page.goto(UPLOAD_URL, wait_until="domcontentloaded", timeout=60_000)
                    page.wait_for_timeout(3000)
                    self._check_login(page, sent=False)
                    if "/web/upload" not in page.url:
                        raise ClipError(f"업로드 화면이 열리지 않았습니다({page.url[:80]}).")
                finally:
                    try:
                        page.close()
                    except Exception:  # noqa: BLE001
                        pass
        finally:
            if tunnel is not None:
                try:
                    tunnel.terminate()
                    try:
                        tunnel.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        tunnel.kill()
                except Exception as exc:  # noqa: BLE001 - 정리 실패가 원래 오류를 덮지 않게
                    log.warning("에이서 클립 터널 종료 실패: %s", exc)
            if started_by_us:
                try:
                    self.stop_chrome()
                except Exception as exc:  # noqa: BLE001 - 정리 실패가 원래 오류를 덮지 않게
                    log.warning("에이서 클립 크롬 끄기 실패: %s", exc)

    def _check_login(self, page: Any, *, sent: bool = False) -> None:
        try:
            body = page.locator("body").inner_text(timeout=5000)
        except Exception:  # noqa: BLE001
            body = ""
        if is_login_page(page.url, body):
            raise ClipLoginRequired("네이버 로그인이 풀렸거나 자동입력 방지 화면이 떴습니다.", sent=sent)

    def _fill(self, page: Any, video: Path, description: str, shot_path: Path) -> ClipResult:
        page.goto(UPLOAD_URL, wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_timeout(3000)
        self._check_login(page, sent=False)
        if "/web/upload" not in page.url:
            raise ClipError(f"업로드 화면이 열리지 않았습니다({page.url[:80]}).")
        picker = page.locator("input[type=file]").first
        try:
            picker.wait_for(state="attached", timeout=60_000)
        except Exception as exc:  # noqa: BLE001 - 늦게 로그인 화면으로 넘어간 경우(아직 아무것도 안 보냄)
            self._check_login(page, sent=False)
            raise ClipError("업로드 화면에서 파일 선택 칸을 찾지 못했습니다.") from exc
        self._check_login(page, sent=False)
        picker.set_input_files(str(video), timeout=DRAFT_WAIT * 1000)
        try:
            page.wait_for_url("**/web/draft/**", timeout=DRAFT_WAIT * 1000)
        except Exception as exc:  # noqa: BLE001
            self._check_login(page, sent=True)
            raise ClipError("영상을 보냈지만 초안 화면으로 넘어가지 않았습니다. 클립 크리에이터스 초안 목록을 확인해 주세요.") from exc
        draft = page.url
        try:
            self._fill_form(page, description)
            submit = page.locator("button[type=submit][class*=ClipDetailForm_submitBtn]").first
            deadline = time.time() + READY_WAIT
            while not submit.is_enabled():
                if time.time() > deadline:
                    raise ClipError("영상 처리(인코딩)가 10분 안에 끝나지 않았습니다.")
                page.wait_for_timeout(5000)
            page.wait_for_timeout(2000)
            self._verify_form(page, description)
            if self.settings.mode != "full":
                # 화면에 채운 값은 [임시저장]을 눌러야 초안에 남는다(누르지 않으면 설명·카테고리가 빈 초안, 12-09 확인)
                page.locator("button[class*=ClipDetailForm_saveDraftBtn]").first.click()
                try:
                    page.get_by_text("임시 저장 되었습니다").first.wait_for(state="visible", timeout=20_000)
                except Exception as exc:  # noqa: BLE001
                    raise ClipError("[임시저장]을 눌렀지만 저장됐다는 표시가 없었습니다.") from exc
                page.screenshot(path=str(shot_path), full_page=True)
                return ClipResult("drafted", draft, shot_path)
            page.screenshot(path=str(shot_path), full_page=True)
            submit.click()
            try:
                page.wait_for_url(lambda u: "/web/draft/" not in u, timeout=SUBMIT_WAIT * 1000)
            except Exception as exc:  # noqa: BLE001
                page.screenshot(path=str(shot_path), full_page=True)
                raise ClipError("[등록]을 눌렀지만 등록이 끝났는지 확인하지 못했습니다.") from exc
            page.wait_for_timeout(2000)
            if not page.url.startswith(BASE + "/web/") or is_login_page(page.url):
                raise ClipError(f"[등록] 뒤 예상과 다른 화면으로 갔습니다({page.url[:80]}). 등록됐는지 확인해 주세요.")
            return ClipResult("done", draft, shot_path)
        except ClipError as exc:
            raise ClipError(f"{exc} 초안: {draft}") from exc
        except Exception as exc:  # noqa: BLE001
            raise ClipError(f"클립 입력 중 오류({exc.__class__.__name__}: {str(exc)[:120]}). 초안: {draft}") from exc

    def _fill_form(self, page: Any, description: str) -> None:
        box = page.locator("textarea[class*=ClipDetailForm_textarea]").first
        box.wait_for(state="visible", timeout=60_000)
        box.fill(description)
        first, second = self.settings.category
        drops = page.locator("button[class*=ClipDetailForm_dropdown]")
        for i, name in ((0, first), (1, second)):
            self._choose(page, drops.nth(i), name)
        if self.settings.ai_label:
            switch = page.locator('button[role=switch][aria-label="AI 활용 설정"]').first
            if switch.get_attribute("aria-checked") != "true":
                switch.click()
                page.wait_for_timeout(500)

    def _choose(self, page: Any, drop: Any, name: str) -> None:
        """드롭다운을 열고, 화면에 보이는 항목 중 글자가 정확히 name인 것을 누른다.
        항목이 고정 머리글·다른 목록에 가려 일반 클릭이 막힐 때가 있어(12-09 확인) 요소에 직접 클릭을 보낸다."""
        for _ in range(3):
            if drop.inner_text().strip() == name:
                return
            drop.scroll_into_view_if_needed()
            drop.click()
            page.wait_for_timeout(800)
            picked = page.evaluate(
                """name => {
                    const opts = [...document.querySelectorAll('button[class*=ClipDetailForm_dropdownOption]')]
                        .filter(b => b.getClientRects().length && b.innerText.trim() === name);
                    if (!opts.length) return false;
                    opts[opts.length - 1].click();
                    return true;
                }""", name)
            page.wait_for_timeout(800)
            if not picked:
                page.keyboard.press("Escape")
        if drop.inner_text().strip() != name:
            raise ClipError(f"카테고리 '{name}'를 고르지 못했습니다.")

    def _verify_form(self, page: Any, description: str) -> None:
        """채운 값이 그대로인지 확인(화면이 바뀌어 다른 칸에 들어갔으면 멈춤)."""
        box = page.locator("textarea[class*=ClipDetailForm_textarea]").first
        if box.input_value().strip() != description.strip():
            raise ClipError("설명이 제대로 들어가지 않았습니다.")
        drops = page.locator("button[class*=ClipDetailForm_dropdown]")
        for i, name in enumerate(self.settings.category):
            if name not in drops.nth(i).inner_text():
                raise ClipError(f"카테고리 '{name}'가 선택되지 않았습니다.")
        if self.settings.ai_label:
            switch = page.locator('button[role=switch][aria-label="AI 활용 설정"]').first
            if switch.get_attribute("aria-checked") != "true":
                raise ClipError("AI 활용 설정을 켜지 못했습니다.")


# ----- 순서·간격 (orchestrator의 클립·유튜브 스레드가 씀) -----
STARTED_STATES = ("uploading", "drafted", "done", "failed")   # 실제로 올리기를 시작한 것(하루 횟수에 셈, skipped 제외)
ACTIVE_HOURS = (9, 22)          # 한국 시간 9시~22시 사이에만 올린다(새벽 업로드는 기계처럼 보임)
_NOT_BEFORE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def daily_slots(day: date, count: int, min_gap_seconds: float, tz, salt: str = "") -> list[datetime]:
    """날짜별로 재현 가능한 업로드 시각을 정하고 마감 전 30분은 비워 둔다(9시~21시 30분).
    salt가 비어 있으면 날짜 문자열만 시드로 써 기존 클립 시각을 그대로 유지한다."""
    if count <= 0:
        return []
    opening, closing = ACTIVE_HOURS
    start = datetime(day.year, day.month, day.day, opening, tzinfo=tz)
    span = max(0, (closing - opening) * 60 - 30)
    gap = max(0, math.ceil(min_gap_seconds / 60))
    # 필요한 간격을 먼저 빼고 남은 분을 뽑아 정렬하면 재추첨할 필요가 없다.
    spare = span - gap * (count - 1)
    if spare < 0:
        return [start + timedelta(minutes=span * i / (count - 1)) for i in range(count)]
    seed = f"{day.isoformat()}:{salt}" if salt else day.isoformat()
    rng = random.Random(seed)
    offsets = sorted(rng.randint(0, spare) for _ in range(count))
    return [start + timedelta(minutes=offset + i * gap) for i, offset in enumerate(offsets)]


def pick_queued(states: dict[int, dict[str, Any]], now: float, tz: Any = None) -> int | None:
    """대기 중(queued)인 작업 중 지금 올릴 수 있는 가장 앞선 작업 번호(not_before·retry_after·check_retry_after·at 순)."""
    from zoneinfo import ZoneInfo
    tz = tz or ZoneInfo("Asia/Seoul")
    here = datetime.fromtimestamp(now, tz)
    queued_states = [(job_id, s) for job_id, s in states.items() if isinstance(s, dict) and s.get("state") == "queued"]
    if any(s.get("retry_after") is not None and float(s["retry_after"]) > now for _, s in queued_states):
        return None
    eligible: list[tuple[float, int]] = []
    for job_id, s in queued_states:
        cra = s.get("check_retry_after")
        if cra is not None:
            try:
                if float(cra) > now:
                    continue
            except (TypeError, ValueError):
                log.warning("작업 %s번 check_retry_after 형식 오류로 무시: %r", job_id, cra)
        nb = s.get("not_before")
        if nb is not None:
            if not isinstance(nb, str) or not _NOT_BEFORE_RE.match(nb):
                log.warning("작업 %s번 not_before 형식 오류로 건너뜀: %r", job_id, nb)
                continue
            try:
                nb_date = date.fromisoformat(nb)
            except ValueError:
                log.warning("작업 %s번 not_before 날짜 오류로 건너뜀: %r", job_id, nb)
                continue
            if here.date() < nb_date:
                continue
        at_val = float(s["at"]) if s.get("at") is not None else 0.0
        eligible.append((at_val, job_id))
    return min(eligible)[1] if eligible else None


def pick_next(states: dict[int, dict[str, Any]], now: float, daily_max: int, min_gap_seconds: float,
              tz: Any = None, salt: str = "", latest: tuple[int, int] | None = None) -> int | None:
    """올릴 차례인 작업 번호(가장 오래 기다린 것, 같으면 작업 번호). 시간대·하루 횟수·간격·대기에 걸리면 None.
    states: 작업 번호 → checkpoint['clip'] 또는 checkpoint['youtube'].
    latest: 선택 마감 시각 (시, 분). 주면 그 시각을 지난 뒤에는 새로 고르지 않는다."""
    from zoneinfo import ZoneInfo
    tz = tz or ZoneInfo("Asia/Seoul")
    here = datetime.fromtimestamp(now, tz)
    if not ACTIVE_HOURS[0] <= here.hour < ACTIVE_HOURS[1]:
        return None
    if latest is not None and here > datetime(here.year, here.month, here.day, latest[0], latest[1], tzinfo=tz):
        return None
    started = [float(s["started_at"]) for s in states.values()
               if isinstance(s, dict) and s.get("state") in STARTED_STATES and s.get("started_at") not in (None, "")]
    today = [t for t in started if datetime.fromtimestamp(t, tz).date() == here.date()]
    if len(today) >= daily_max:
        return None
    if started and now - max(started) < min_gap_seconds:
        return None
    slots = daily_slots(here.date(), daily_max, min_gap_seconds, tz, salt=salt)
    if here < slots[len(today)]:
        return None
    return pick_queued(states, now, tz)
