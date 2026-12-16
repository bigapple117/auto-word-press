"""네이버 클립에 이미 만들어 둔 초안(장부 state=drafted)을 [등록]한다. 반자동(semi) 때 남은 초안 정리용.

  .venv/bin/python scripts/clip_register_draft.py register 번호   # 에이서 크롬으로 초안을 열어 확인 뒤 [등록]
  .venv/bin/python scripts/clip_register_draft.py mark 번호       # 이미 공개된 것: 장부만 done으로(브라우저 안 씀)

안전장치: 한국 시간 9~22시에만, 다른 클립 업로드(uploading)가 없을 때만, 설명 속 글 주소·카테고리·AI 활용 표시가
맞을 때만 누른다. 등록 결과 화면은 텔레그램으로 보낸다. 2026-12-16 지휘자 결정: 남은 초안은 하루 1편씩.
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import db  # noqa: E402
from src.clip_upload import ACTIVE_HOURS, BASE, SUBMIT_WAIT, ClipError, ClipSettings, ClipUploader, is_login_page  # noqa: E402
from src.config import load_settings  # noqa: E402


def _state(conn, job_id: int) -> dict:
    job = db.get_job(conn, job_id) or {}
    return (job.get("checkpoint") or {}).get("clip") or {}


def _mark_done(conn, job_id: int, state: dict, how: str) -> None:
    db.save_checkpoint(conn, job_id, "clip", {**state, "state": "done", "registered": how, "at": int(time.time())})


def register(conn, settings, job_id: int, state: dict) -> Path:
    here = datetime.now(ZoneInfo("Asia/Seoul"))
    if not ACTIVE_HOURS[0] <= here.hour < ACTIVE_HOURS[1]:
        raise ClipError(f"한국 시간 {ACTIVE_HOURS[0]}~{ACTIVE_HOURS[1]}시에만 등록합니다.")
    busy = [j for j, s in db.clip_states(conn).items() if s.get("state") == "uploading"]
    if busy:
        raise ClipError(f"다른 클립 업로드가 진행 중입니다({busy}).")
    draft = state.get("draft_url") or ""
    if "/web/draft/" not in draft:
        raise ClipError("장부에 초안 주소가 없습니다.")
    cs = ClipSettings(mode="full")
    up = ClipUploader(cs)
    shot = settings.data_dir / "jobs" / str(job_id) / "clip_registered.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    tunnel = None
    try:
        up.start_chrome()
        tunnel = up.open_tunnel()
        up.wait_cdp()
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{cs.local_port}", timeout=60_000)
            page = browser.contexts[0].new_page()
            try:
                page.goto(draft, wait_until="domcontentloaded", timeout=60_000)
                page.wait_for_timeout(5000)
                up._check_login(page)
                if "/web/draft/" not in page.url:
                    raise ClipError(f"초안 화면이 열리지 않았습니다({page.url[:80]}).")
                desc = page.locator("textarea[class*=ClipDetailForm_textarea]").first.input_value(timeout=30_000)
                post_url = state.get("post_url") or ""
                if not post_url or post_url not in desc:
                    raise ClipError("초안 설명에 글 주소가 없어 다른 초안일 수 있습니다.")
                drops = page.locator("button[class*=ClipDetailForm_dropdown]")
                for i, name in enumerate(cs.category):
                    if name not in drops.nth(i).inner_text():
                        raise ClipError(f"카테고리 {name}가 선택돼 있지 않습니다.")
                switch = page.locator('button[role=switch][aria-label="AI 활용 설정"]').first
                if switch.get_attribute("aria-checked") != "true":
                    raise ClipError("AI 활용 설정이 꺼져 있습니다.")
                submit = page.locator("button[type=submit][class*=ClipDetailForm_submitBtn]").first
                for _ in range(24):
                    if submit.is_enabled():
                        break
                    page.wait_for_timeout(5000)
                else:
                    raise ClipError("[등록] 버튼이 2분 동안 눌리지 않는 상태입니다.")
                submit.click()
                try:
                    page.wait_for_url(lambda u: "/web/draft/" not in u, timeout=SUBMIT_WAIT * 1000)
                except Exception as exc:  # noqa: BLE001
                    page.screenshot(path=str(shot), full_page=True)
                    raise ClipError("[등록]을 눌렀지만 등록이 끝났는지 확인하지 못했습니다. 콘텐츠 목록을 확인해 주세요.") from exc
                page.wait_for_timeout(3000)
                if not page.url.startswith(BASE + "/web/") or is_login_page(page.url):
                    raise ClipError(f"[등록] 뒤 예상과 다른 화면입니다({page.url[:80]}).")
                page.goto(BASE + "/web/contents", wait_until="domcontentloaded", timeout=60_000)
                page.wait_for_timeout(5000)
                page.screenshot(path=str(shot))
            finally:
                page.close()
    finally:
        if tunnel is not None:
            tunnel.terminate()
            try:
                tunnel.wait(timeout=10)
            except Exception:  # noqa: BLE001
                tunnel.kill()
        up.stop_chrome()
    return shot


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["register", "mark"])
    ap.add_argument("job_id", type=int)
    args = ap.parse_args()
    settings = load_settings()
    conn = db.connect(settings.db_path)
    state = _state(conn, args.job_id)
    if state.get("state") != "drafted":
        print(f"작업 {args.job_id}번 클립 상태가 drafted가 아닙니다: {state.get('state')}")
        return 1
    if args.cmd == "mark":
        _mark_done(conn, args.job_id, state, "manual-before")
        print(f"작업 {args.job_id}번: 장부를 done으로 바꿈")
        return 0
    from src.telegram_notifier import TelegramNotifier
    tg = TelegramNotifier.from_settings(settings)
    try:
        shot = register(conn, settings, args.job_id, state)
    except Exception as exc:  # noqa: BLE001
        msg = f"[작업 {args.job_id}] 남은 클립 초안 등록 실패: {str(exc)[:300]} 초안: {state.get('draft_url')}"
        print(msg)
        try:
            tg.send_text(msg)
        except Exception:  # noqa: BLE001
            pass
        return 2
    _mark_done(conn, args.job_id, state, "draft-register")
    msg = f"[작업 {args.job_id}] 남아 있던 네이버 클립 초안을 등록했습니다(하루 1편씩 정리). 콘텐츠 목록 화면입니다."
    print(msg)
    try:
        tg.send_document(shot, msg)
    except Exception:  # noqa: BLE001
        tg.send_text(msg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
