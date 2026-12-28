"""전체 자동 실행기: 장부(db)의 작업을 한 건씩 처리하고, 텔레그램 버튼으로 발행·보류·취소한다.

흐름(블로그+쇼츠):
  queued → generating(자료·글) → tts(성우·자막) → media(사진·배경) → rendering(쇼츠 합성
  + 임시 글 + 승인 요청) → awaiting_approval → [발행] publishing → published
블로그만: generating → media(사진 + 임시 글 + 승인 요청) → awaiting_approval
단계 결과는 체크포인트에 저장되어, 다시 실행하면 끝난 단계는 건너뛴다.

안전장치:
- 실행기는 서버에서 하나만(파일 잠금). 시작할 때 멈춰 있던 작업을 recover_interrupted로 되돌림.
- 버튼은 장부에 저장한 '현재 승인 요청 번호(nonce)'와 같을 때만 처리(예전 메시지 버튼 무시).
- 더 오래된 승인 대기 글이 있는데 새 글의 [발행]을 누르면 바로 올리지 않고 한 번 더 묻는다
  ([옛 글 먼저 발행] / [그래도 발행]). 사실 확인 보류 글·갱신 작업은 순서 계산에서 뺀다(2026-11-21 사용자 결정).
- 발행은 begin_publishing으로 먼저 선점한 한 번만, 워드프레스 발행도 두 번 눌러도 안전.
- 텔레그램 offset은 결정을 처리한 뒤에 파일로 저장.
"""
from __future__ import annotations

import fcntl
import json
import logging
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from src import audio_check, db
from src.ai_generator import ModelBusyError
from src.content_schema import MasterContent
from src.pipeline import (PipelineError, Services, gather_sources, gathered_usable, job_dir, make_content,
                          make_draft, make_tts, make_video,
                          pick_media, request_approval, sources_from)
from src import api_pause, auto_refresh, credit_gate, daily_guard, deadline, digest, freshness, index_requests, login_watch, news_gate, refresh, relay_watch, self_fix, source_watch, topic_service
from src.daily_guard import DailyGuard
from src.telegram_notifier import CreditAction, Decision, NextAction, RefreshCommand, StaleAction, TelegramError, TopicAction
from src.wp_client import WPError
from src.clip_upload import (ClipConnectError, ClipLoginRequired,
                             pick_next as pick_next_upload, pick_queued as pick_queued_upload)
from src.youtube_upload import YouTubeNotSentError, is_login_required as is_youtube_login_error, shorts_url
from src.youtube_kit import MAX_REPORTED_NUMBERS, build_upload_kit, numbers_missing_from_post, post_text

log = logging.getLogger(__name__)

IDLE_SECONDS = 15
BUSY_WAIT_SECONDS = 15 * 60               # 글 쓰는 모델이 바쁠 때 대기열 전체를 쉬는 시간(풀리면 빨리 잡도록 짧게 고정)
BUSY_GIVE_UP_SECONDS = 12 * 60 * 60        # 한 작업이 처음 바빠진 뒤 이만큼 지나도 계속 바쁘면 실패로 알림
POLL_WAIT_SECONDS = 25
BOTTOM_CHECK_SECONDS = 5                   # 맨 아래 다음 글 버튼 확인 주기
NEXT_DEBOUNCE_SECONDS = 3.0                # [다음 글]을 이 안에 또 누르면 실수(두 번 눌림)로 보고 무시
PROBE_RETRY_SECONDS = 15 * 60              # 확인 요청 자체가 네트워크 등으로 실패했을 때 다시 볼 간격
HOLD_CHECK_SECONDS = 10 * 60               # 제도 변경 확인 질문에 답이 없는지 보는 간격
FIX_HELD_SECONDS = 10 * 60                 # 승인 대기 보류 글 스스로 고치기 최소 간격
NAMES = {"stale": "확인", "publish": "발행", "force": "발행", "hold": "보류", "cancel": "취소", "register": "주제 등록", "more": "새 후보",
         "next": "다음 글", "credit": "크레딧"}


class _HeldForCheck(Exception):
    """오래 멈췄던 글에 최근 제도 변경이 보여 사용자에게 물었다(작업은 대기열에 답을 기다리며 남음)."""


# 버튼 처리(발행 결과·업로드 안내처럼 메시지를 잇달아 보냄) 중에는 맨 아래 버튼을 끼워 넣지 않는다
_BOTTOM_LOCK = threading.RLock()

YOUTUBE_CHECK_SECONDS = 60                 # 유튜브 쇼츠 올릴 차례 확인 주기
YOUTUBE_SLOT_SALT = "youtube"              # 유튜브 업로드 시각을 클립과 다르게 뽑는 시드 구분자
YOUTUBE_LATEST = (21, 35)                  # 가장 늦은 차례(21시 30분)를 확인 주기 때문에 놓치지 않게 5분 여유
YOUTUBE_DONE_SAVE_RETRIES = 3              # 업로드 완료 뒤 장부 저장 재시도 횟수
YOUTUBE_DONE_SAVE_RETRY_SECONDS = 1.0      # 완료 장부 저장 재시도 간격
YOUTUBE_DB_RETRY_SECONDS = 10              # 유튜브 업로드 스레드 DB 연결 실패 시 재시도 간격
YOUTUBE_RECONCILE_MIN_AGE = 30 * 60        # 미전송 실패(not_sent) 뒤 재시도까지 최소 대기(30분)
YOUTUBE_RECONCILE_UNCERTAIN_MAX = 2 * 60 * 60  # 불확실 실패 확인 마감(2시간 뒤 포기)
YOUTUBE_RECONCILE_MAX_AGE = 3 * 24 * 60 * 60   # 실패 뒤 자동 확인·정리 최대 기간(3일)
YOUTUBE_RECONCILE_LIMIT = 50               # 최근 영상 조회 개수
YOUTUBE_RECONCILE_INTERVAL = 10 * 60       # 최근 영상 재확인·조회 오류 뒤 최소 간격(10분)
YOUTUBE_CLOCK_SKEW_SECONDS = 60            # 서버·유튜브 시계 차이 여유
CHECK_FAIL_RETRY_SECONDS = 30 * 60         # 글을 못 읽을 때 해당 작업만 건너뛰고 다시 볼 간격(30분)
CHECK_FAIL_GIVE_UP_SECONDS = 24 * 60 * 60  # 글을 계속 못 읽어 숫자 대조를 포기할 때까지(24시간)
CLIP_CHECK_SECONDS = 60                    # 네이버 클립 올릴 차례 확인 주기
CLIP_CONNECT_RETRY_SECONDS = 30 * 60       # 에이서 연결 실패 시 다시 시도할 때까지 대기
KST = ZoneInfo("Asia/Seoul")


class Orchestrator:
    def __init__(self, conn: sqlite3.Connection, services: Services,
                 clock=time.monotonic) -> None:
        self.conn = conn
        self.svc = services
        self.clock = clock
        self.busy_until = 0.0                     # 모델이 바빠 쉬는 중이면 이 시각까지 새 작업을 안 가져감
        self._busy_notified = False
        self._busy_since: dict[int, float] = {}   # 작업 번호 → 처음 바빴던 시각(재시작하면 초기화)
        self._pending_requeue: dict[int, tuple[dict[str, Any], Exception, str]] = {}  # 대기열 되돌리기 기록에 실패한 작업 → 다음 작업 전에 다시
        self._unrecorded: dict[int, str] = {}     # 실패 기록에 실패한 작업 → 다음 작업 전에 다시 기록
        self._last_next = -1e9                     # 마지막 [다음 글] 처리 시각(연달아 두 번 눌림 막기)
        self.news_checker = news_gate.Checker()   # 뉴스 주제 글 다른 회사 AI 확인(테스트에서 바꿔 끼움)
        self.pause = api_pause.PauseState(services.settings.data_dir)   # Gemini 계정 오류로 멈춤(파일, 재시작해도 유지)
        self._next_probe = 0.0                    # 멈춘 동안 다음 확인 시각
        self._next_hold_check = 0.0               # 제도 변경 확인 질문 다시 알림을 볼 시각
        self._next_fix_held = 0.0                 # 승인 대기 보류 글 스스로 고치기 다음 시각
        self.credit = credit_gate.CreditGate(services.settings.data_dir, getattr(services.settings, "credit_gate", True))   # 무료 크레딧 바닥이면 새 글 안 씀
        self._credit_blocked = False              # 바닥으로 멈춘 것을 로그에 한 번만 남김
        self._yt_reconcile_retry_at = 0.0         # 유튜브 실패 확인 조회 오류 뒤 최소 10분 간격

    # ---------- 작업 처리 ----------
    def _advance(self, job_id: int, status: str) -> None:
        """다음 상태로. 체크포인트로 건너뛸 때도 상태는 순서대로 지나간다."""
        if db.get_job(self.conn, job_id)["status"] != status:
            db.set_status(self.conn, job_id, status)

    def _write_content(self, job: dict[str, Any], cp: dict[str, Any]) -> None:
        """자료를 모으고 글을 써서 체크포인트에 저장한다."""
        job_id, seconds, with_shorts = job["id"], job["target_seconds"], job["mode"] == "blog_shorts"
        target = refresh.target_of(job) or {}
        fix = cp.get("self_fix") or {}
        checks = target.get("checks") or fix.get("checks") or ()   # 갱신 '바뀔 항목' 또는 스스로 고치기 지시
        # 갱신은 원래 제목 유지(발행 글 제목을 바꾸면 검색 순위가 흔들림, 2026-12-03 결정), 새 글은 최근 제목과 다른 틀로
        keep_title = (target.get("title") or "").strip() or None
        recent = () if keep_title else db.recent_titles(self.conn, exclude_job_id=job_id)
        must_read = (auto_refresh.auto_info(job) or {}).get("urls") or fix.get("urls") or ()   # 근거 변경·스스로 고치기 자료
        # 자료는 따로 저장해, Gemini가 바빠 다시 시도할 때 페이지 읽기·법령·최근 변경 확인을 반복하지 않는다
        gathered = cp.get("gathered")
        given = cp.get("given_sources") or ()
        if not gathered_usable(gathered, job["topic"], must_read, given=given):
            gathered = gather_sources(self.svc, job["topic"], must_read, given=given)
            db.save_checkpoint(self.conn, job_id, "gathered", gathered)
        if api_pause.stale(cp.get("paused_at")) and "stale_ok" not in cp:
            self._stale_gate(job, gathered)   # 7일 넘게 멈췄던 글: 바뀐 제도가 보이면 묻고 멈춤(_HeldForCheck)
        cp["content"] = make_content(self.svc, job["topic"], seconds, checks=checks, must_read=must_read,
                                     gathered=gathered, recent_titles=recent, keep_title=keep_title, given=given,
                                     with_shorts=with_shorts)
        db.save_checkpoint(self.conn, job_id, "content", cp["content"])
        db.clear_checkpoint(self.conn, job_id, ("gathered", "news_gate"))   # 글에 자료가 함께 저장되므로 비움
        cp.pop("gathered", None)
        cp.pop("news_gate", None)                                         # 글이 바뀌었으니 뉴스 주제 판정도 새로
        db.update_fields(self.conn, job_id, title=cp["content"]["content"]["title"])
        if cp["content"].get("fallback_model"):
            self._notify(f"[작업 {job_id}] 1순위 모델이 한도 초과·혼잡이라 예비 모델({cp['content']['model']})로 글을 썼습니다. "
                         "승인 요청이 오면 품질을 꼭 확인해 주세요. 마음에 안 들면 취소 후 다시 쓰기를 요청하세요.")

    def _shelve(self, job: dict[str, Any], reasons: list[str], expect_status: str,
                nonce: str | None = None) -> bool:
        """스스로 해결하지 못한 글을 보관하고 하루 요약에 남긴다."""
        job_id = job["id"]
        reason_text = "; ".join(str(r) for r in reasons if str(r).strip()) or "확인 미통과"
        short = reason_text[:200]
        note = f"보관함: {short}"
        record = {
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "day": datetime.now(KST).date().isoformat(),
            "from": expect_status,
            "reasons": list(reasons),
        }
        if not db.shelve(self.conn, job_id, note, record, expect_status, nonce=nonce):
            return False
        digest.add(self.svc.settings.data_dir,
                   f"작업 {job_id}번 '{job['topic']}': 보관했습니다({short}). 되살리려면 Claude에게 '{job_id}번 되살려 줘'")
        if expect_status == "awaiting_approval":
            msg_id = ((job.get("checkpoint") or {}).get("approval") or {}).get("message_id")
            if msg_id:
                try:
                    self.svc.telegram.mark_done(msg_id, f"[작업 {job_id}] 보관함: {short}")
                except Exception as exc:  # noqa: BLE001
                    log.warning("작업 %s번 보관 메시지 표시 실패: %s", job_id, exc)
        log.info("작업 %s번 보관(%s): %s", job_id, expect_status, short)
        return True

    def _self_check(self, job: dict[str, Any], cp: dict[str, Any]) -> str:
        """음성·영상 제작 전 확인: pass / fix / shelved."""
        job_id = job["id"]
        if news_gate.origin(cp) and "news_gate" not in cp:
            cp["news_gate"] = news_gate.evaluate(self.conn, job["topic"], cp, self.news_checker)
            db.save_checkpoint(self.conn, job_id, "news_gate", cp["news_gate"])
        dec = self_fix.decide(cp, lambda: self_fix.more_official_urls(self.svc, cp, job["topic"]))
        prev = cp.get("self_fix") or {}
        if dec.action == "pass":
            if int(prev.get("count") or 0) > 0:
                why = "; ".join(str(r) for r in (prev.get("reasons") or []) if str(r).strip())[:200] or "확인 미통과"
                gate = cp.get("news_gate")
                end = ("통과했습니다" if not gate or gate.get("ok") else
                       "승인 대기에 두었습니다. 자동 발행 전 확인이 남았습니다")   # AI 확인 실패
                digest.add(self.svc.settings.data_dir,
                           f"작업 {job_id}번 '{job['topic']}': 확인에서 막혀 스스로 고친 뒤 {end}({why})")
            return "pass"
        if dec.action == "shelve":
            self._shelve(job, dec.reasons, "generating")
            return "shelved"
        record: dict[str, Any] = {
            "count": int(prev.get("count") or 0) + 1,
            "day": datetime.now(KST).date().isoformat(),
            "reasons": dec.reasons,
            "checks": dec.checks,
            "urls": dec.urls,
            "clear_media": bool(prev.get("clear_media")),
        }
        for key in ("held_day", "print"):
            if prev.get(key):
                record[key] = prev[key]
        if not db.restart_content(self.conn, job_id, record, "generating"):
            raise RuntimeError("다시 쓰기 상태로 바꾸지 못했습니다")
        for stage in db.RESTART_STAGES:
            cp.pop(stage, None)
        cp["self_fix"] = record
        log.info("작업 %s번 확인 미통과(%s회차 다시 쓰기): %s", job_id, record["count"], "; ".join(dec.reasons))
        return "fix"

    def fix_held(self) -> int | None:
        """승인 대기에서 막힌 글을 최소 10분 간격으로 최대 1편씩 스스로 고치기 대기열에 넣거나 보관한다."""
        if self.clock() < self._next_fix_held:
            return None
        self._next_fix_held = self.clock() + FIX_HELD_SECONDS
        try:
            today = datetime.now(KST).date().isoformat()
            held_today = int(self.conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE json_extract(checkpoint, '$.self_fix.held_day') = ?",
                (today,),
            ).fetchone()[0])
            for job in self.awaiting_jobs():
                if not self_fix.applies(job):
                    continue
                cp = job.get("checkpoint") or {}
                needed_urls = [False]

                def _probe_urls() -> list[str]:
                    needed_urls[0] = True
                    return ["https://probe.invalid/"]

                probe = self_fix.decide(cp, _probe_urls)
                if probe.action == "pass":
                    continue
                draft = cp.get("draft") or {}
                saved_print = draft.get("print")
                post_id = draft.get("post_id") or job.get("post_id")
                if not saved_print:
                    db.save_checkpoint(self.conn, job["id"], "self_fix", {**(cp.get("self_fix") or {}), "edited": True})
                    continue
                if not post_id:
                    continue
                try:
                    current_print = auto_refresh.fingerprint(self.svc.wp, post_id)
                except Exception as exc:  # noqa: BLE001 - 못 읽으면 이번엔 건너뜀
                    log.warning("작업 %s번 임시 글 지문 확인 실패(건너뜀): %s", job["id"], exc)
                    continue
                if current_print != saved_print:
                    db.save_checkpoint(self.conn, job["id"], "self_fix", {**(cp.get("self_fix") or {}), "edited": True})
                    continue
                approval = cp.get("approval") or {}
                nonce = approval.get("nonce")
                if probe.action == "shelve":
                    if self._shelve(job, probe.reasons, "awaiting_approval", nonce=nonce):
                        return job["id"]
                    continue
                if held_today >= self_fix.HELD_PER_DAY:
                    continue
                dec = (self_fix.decide(cp, lambda: self_fix.more_official_urls(self.svc, cp, job["topic"]))
                       if needed_urls[0] else probe)
                if dec.action == "shelve":
                    if self._shelve(job, dec.reasons, "awaiting_approval", nonce=nonce):
                        return job["id"]
                    continue
                if dec.action != "fix":
                    continue
                prev = cp.get("self_fix") or {}
                record = {
                    "count": int(prev.get("count") or 0) + 1,
                    "day": today,
                    "held_day": today,
                    "reasons": dec.reasons,
                    "checks": dec.checks,
                    "urls": dec.urls,
                    "clear_media": True,
                    "print": saved_print,
                }
                if db.restart_content(self.conn, job["id"], record, "awaiting_approval", nonce=nonce):
                    msg_id = approval.get("message_id")
                    if msg_id:
                        try:
                            self.svc.telegram.mark_done(msg_id, f"[작업 {job['id']}] 확인에서 막혀 스스로 고치는 중입니다.")
                        except Exception as exc:  # noqa: BLE001
                            log.warning("작업 %s번 수정 중 메시지 표시 실패: %s", job["id"], exc)
                    log.info("작업 %s번 승인 대기 글 스스로 고치기 대기열 등록", job["id"])
                    return job["id"]
        except Exception:  # noqa: BLE001
            log.exception("승인 대기 보류 글 스스로 고치기 오류")
        return None

    def process(self, job: dict[str, Any]) -> None:
        """claim_next로 가져온 작업 한 건(상태 generating)을 승인 대기까지 진행한다."""
        job_id, mode, seconds = job["id"], job["mode"], job["target_seconds"]
        if mode == "shorts":
            raise PipelineError("'쇼츠만' 작업은 아직 지원하지 않습니다(유튜브 업로드 연결 후 지원)")
        with_shorts = mode == "blog_shorts"
        cp = job["checkpoint"]
        # 대본·음성·영상 재생성 시 또는 예전 검사 실패 시 다시 확인한다.
        if "audio_check" in cp and (cp["audio_check"].get("error") or
                                    any(key not in cp for key in ("content", "tts", "video"))):
            db.clear_checkpoint(self.conn, job_id, ("audio_check",))
            cp.pop("audio_check")

        while True:
            if "content" not in cp:
                try:
                    self._write_content(job, cp)
                except (_HeldForCheck, ModelBusyError):
                    raise
                except Exception as exc:  # noqa: BLE001
                    if api_pause.is_account_block(exc):
                        raise
                    if int((cp.get("self_fix") or {}).get("count") or 0) > 0 and "content" not in cp:
                        self._shelve(job, [f"다시 쓰지 못함: {exc}"], "generating")
                        return
                    raise
            if not any(k in cp for k in ("tts", "media", "draft")) and self_fix.applies(job):
                check = self._self_check(job, cp)
                if check == "fix":
                    continue
                if check == "shelved":
                    return
            break
        content = MasterContent.model_validate(cp["content"]["content"])
        sources = sources_from(cp["content"]["sources"])

        if with_shorts:
            self._advance(job_id, "tts")
            if "tts" not in cp:
                cp["tts"] = make_tts(self.svc, job_id, content, seconds)
                db.save_checkpoint(self.conn, job_id, "tts", cp["tts"])

        self._advance(job_id, "media")
        if "media" not in cp:
            cp["media"] = pick_media(self.svc, content, with_shorts,
                                     avoid=db.used_blog_media_ids(self.conn, exclude_job_id=job_id))
            db.save_checkpoint(self.conn, job_id, "media", cp["media"])

        video_path = None
        if with_shorts:
            self._advance(job_id, "rendering")
            if "video" not in cp:
                cp["video"] = make_video(self.svc, job_id, content, cp["tts"], cp["media"])
                db.save_checkpoint(self.conn, job_id, "video", cp["video"])
                db.update_fields(self.conn, job_id, video_path=cp["video"]["path"])
            video_path = Path(cp["video"]["path"])
            if self.svc.settings.audio_check and "audio_check" not in cp:
                script = " ".join(scene.narration for scene in content.shorts.scenes)
                cp["audio_check"] = audio_check.check(cp["tts"].get("audio", ""), script)
                if not cp["audio_check"]["error"]:
                    db.save_checkpoint(self.conn, job_id, "audio_check", cp["audio_check"])

        current = db.get_job(self.conn, job_id)
        if "draft" not in cp:
            fix = cp.get("self_fix") or {}
            if fix.get("clear_media"):
                old_post = current["post_id"]
                if old_post and fix.get("print") and auto_refresh.fingerprint(self.svc.wp, old_post) != fix["print"]:
                    self._shelve(job, ["고치는 사이 임시 글이 직접 수정돼 덮어쓰지 않음"], current["status"])
                    return
                # 실패하면 clear_media가 남은 채 작업이 멈춰, 다시 시도할 때 남은 사진부터 지운다
                self.svc.wp.delete_job_media(job_id, draft_id=old_post)
                cp["self_fix"] = {**fix, "clear_media": False}
                db.save_checkpoint(self.conn, job_id, "self_fix", cp["self_fix"])
            cp["draft"] = make_draft(self.svc, job_id, content, sources, cp["media"], current["post_id"],
                                     kept_category=cp.get("kept_category"), extra_tags=news_gate.region_tags(cp))
            try:
                cp["draft"]["print"] = auto_refresh.fingerprint(self.svc.wp, cp["draft"]["post_id"])
            except Exception as exc:  # noqa: BLE001
                log.warning("작업 %s번 임시 글 지문 저장 실패: %s", job_id, exc)
            db.save_checkpoint(self.conn, job_id, "draft", cp["draft"])
            db.clear_checkpoint(self.conn, job_id, ("kept_category",))   # 한 번만 쓴다(다음 redraft가 새로 남김)
        post_id = cp["draft"]["post_id"]
        db.record_post(self.conn, job_id, post_id, cp["draft"]["link"])

        if auto_refresh.auto_info(cp):   # 근거 변경 자동 갱신: 확실한 정보만 바뀌었는지(다음 날 아침 자동 반영 여부)
            held = (cp.get("auto_apply") or {}).get("held")   # 한 번 [보류]한 갱신은 다시 써도 자동 반영하지 않음
            cp["auto_apply"] = {**auto_refresh.evaluate(self.svc.generator, self.svc.wp, cp), **({"held": True} if held else {})}
            db.save_checkpoint(self.conn, job_id, "auto_apply", cp["auto_apply"])

        if news_gate.origin(cp) and "news_gate" not in cp:
            # 뉴스에서 찾은 제도: 자동 발행 추가 조건(공식 자료 2곳·숫자 경고 0·다른 회사 AI 확인)
            cp["news_gate"] = news_gate.evaluate(self.conn, job["topic"], cp, self.news_checker)
            db.save_checkpoint(self.conn, job_id, "news_gate", cp["news_gate"])

        # 승인 요청은 매번 새로 보낸다(재시작 후 다시 보내도 새 요청 번호만 유효)
        draft = cp["draft"]
        approval = request_approval(self.svc, job_id, content, self.approval_warnings(cp, content, post_id),
                                    post_id, video_path, category=draft.get("category", ""),
                                    fixes=cp["content"].get("fixes", []))
        db.save_checkpoint(self.conn, job_id, "approval", approval)
        db.set_status(self.conn, job_id, "awaiting_approval")
        log.info("작업 %s번 승인 대기(글 %s번)", job_id, post_id)

    def run_once(self) -> int | None:
        """대기 작업 하나를 처리한다. 처리한 작업 번호(없으면 None)."""
        for job_id, message in list(self._unrecorded.items()):
            db.set_status(self.conn, job_id, "failed", error=message)   # 실패하면 예외 → 루프가 잠시 뒤 재시도
            del self._unrecorded[job_id]
        for job_id, (job, exc, note) in list(self._pending_requeue.items()):
            requeued = db.requeue_busy(self.conn, job_id, note)         # 실패하면 예외 → 루프가 잠시 뒤 재시도
            del self._pending_requeue[job_id]
            if not requeued:                                             # 글 쓰는 단계가 아니었음 → 보통 실패로
                self._record_failure(job, exc)
        if self.clock() < self.busy_until:
            return None
        if not self.credit.allows():              # 무료 크레딧 바닥 + 유료 승인 없음: 대기 글은 그대로 두고 쉼
            if not self._credit_blocked:
                if self.credit.load().get("status") == "exhausted":
                    log.info("무료 크레딧 바닥: 새 글 쓰기를 멈춤(텔레그램 답 또는 새 크레딧 대기)")
                else:
                    log.info("무료 크레딧 잔액 확인 전: 첫 확인까지 새 글 쓰기 대기")
                self._credit_blocked = True
            return None
        self._credit_blocked = False
        if not self._api_ready():
            return None
        self._remind_holds()
        job = db.claim_next(self.conn)
        if job is None:
            self.fix_held()
            return None
        try:
            self.process(job)
            self._busy_notified = False
            self._busy_since.pop(job["id"], None)
            self._resumed_ok()
        except _HeldForCheck:
            self._resumed_ok()
        except ModelBusyError as exc:
            if not self._requeue_busy(job, exc):
                self._record_failure(job, exc)
        except Exception as exc:  # noqa: BLE001 - 어떤 실패든 장부에 남기고 알린다
            if api_pause.is_account_block(exc):
                self._pause_for_account(job, exc)
            else:
                self._record_failure(job, exc)
                self._resumed_ok()
        return job["id"]

    # ---------- Gemini 계정 오류 일시정지(api_pause, 2026-12-05 사용자 결정) ----------
    def _api_ready(self) -> bool:
        """멈춘 상태가 아니면 True. 멈춘 동안은 PAUSE_CHECK_SECONDS마다 짧은 확인 요청을 보내 풀렸는지 본다."""
        state = self.pause.load()
        if not state or state.get("resumed_at"):
            return True
        if self.clock() < self._next_probe:
            return False
        self._next_probe = self.clock() + api_pause.PAUSE_CHECK_SECONDS
        probe = getattr(self.svc.generator, "probe", None)
        try:
            if probe:
                probe()
        except Exception as exc:  # noqa: BLE001 - 확인 요청이 성공해야만 다시 시작(네트워크 장애로 글이 실패하지 않게)
            if api_pause.is_account_block(exc):
                log.info("Gemini 아직 막힘(일시정지 유지): %s", exc)
                self._remind_pause()
            else:
                log.warning("확인 요청 실패(계정 오류 아님), %s분 뒤 다시 확인: %s", PROBE_RETRY_SECONDS // 60, exc)
                self._next_probe = self.clock() + PROBE_RETRY_SECONDS
            return False
        if state.get("since"):
            db.stamp_paused_queued(self.conn, state["since"])   # 함께 기다린 글도 오래 멈췄으면 제도 변경 확인
        if self.pause.mark_resumed():
            since = api_pause.parse_time(state.get("since"))
            hours = int((api_pause._now() - since).total_seconds() // 3600) if since else 0
            waiting = [j for j in db.list_jobs(self.conn, status="queued", limit=500)
                       if "stale_hold" not in j["checkpoint"]]
            first = min((j["id"] for j in waiting), default=None)
            self._notify(f"[다시 시작] Gemini가 다시 정상입니다(약 {hours}시간 멈춤). "
                         + (f"멈췄던 글 {len(waiting)}편을 {first}번부터 순서대로 이어서 씁니다. " if waiting else "")
                         + f"{api_pause.STALE_AFTER.days}일 넘게 멈췄던 글은 최근 제도 변경을 먼저 확인하고, "
                           "바뀐 내용이 있을 때만 따로 묻습니다.")
        return True

    def _resumed_ok(self) -> None:
        """다시 시작한 뒤 작업 하나가 계정 오류 없이 끝났으면 멈춤 기록을 지운다."""
        state = self.pause.load()
        if state and state.get("resumed_at"):
            self.pause.clear()
            log.info("Gemini 일시정지 끝(작업이 정상 진행됨)")

    def _remind_pause(self) -> None:
        state = self.pause.due_reminder()
        if not state:
            return
        since = api_pause.parse_time(state.get("since"))
        days = (api_pause._now() - since).days if since else 0
        self._notify(f"[일시정지 계속] Gemini 계정 오류로 글쓰기가 {days}일째 멈춰 있습니다(1시간마다 확인 중). "
                     "월 지출 한도라면 다음 달 크레딧이 들어오거나 한도를 올리면 저절로 이어서 씁니다.\n"
                     f"마지막 오류: {str(state.get('error', ''))[:300]}")

    def _pause_for_account(self, job: dict[str, Any], exc: Exception) -> None:
        """다음 작업도 똑같이 실패할 계정 오류: 실패로 끝내지 않고 대기열로 되돌린 뒤 실행기 전체를 멈춘다."""
        message = f"{exc.__class__.__name__}: {exc}"[:500]
        self._busy_since.pop(job["id"], None)
        try:
            requeued = db.requeue_paused(self.conn, job["id"], f"Gemini 계정 오류로 일시정지(1시간마다 확인): {message[:200]}",
                                         api_pause._iso(api_pause._now()))
        except Exception:  # noqa: BLE001
            log.exception("작업 %s번 일시정지 기록 실패", job["id"])
            requeued = False
        if not requeued:                      # 제작 단계가 아니었음 → 보통 실패로
            self._record_failure(job, exc)
            return
        log.error("작업 %s번: Gemini 계정 오류로 일시정지", job["id"], exc_info=exc)
        self._next_probe = self.clock() + api_pause.PAUSE_CHECK_SECONDS
        if not self.pause.start(message, job["id"]):
            self._remind_pause()              # 이미 멈춘 상태(확인 요청은 되는데 글쓰기는 막힘 등): 하루 한 번만 알림
        else:
            self._notify(f"[일시정지] Gemini가 계정 오류로 글을 못 씁니다(월 지출 한도·권한·키 문제). "
                         f"작업 {job['id']}번({job['topic']})부터 실패로 끝내지 않고 대기열에 그대로 두었습니다. "
                         "1시간마다 확인해 풀리면 멈춘 글부터 번호 순서대로 이어서 씁니다. 따로 하실 일은 없습니다.\n"
                         f"오류: {message[:300]}")

    def _stale_gate(self, job: dict[str, Any], gathered: dict) -> None:
        """7일 넘게 멈췄던 글: 새로 모은 자료의 최근 변경(확정·논의 중)이 없으면 그대로 진행,
        있거나 확인이 실패했으면 텔레그램으로 묻고 답을 기다린다."""
        changes, failed = api_pause.found_changes(gathered)
        now = api_pause._iso(api_pause._now())
        if not changes and not failed:
            db.save_checkpoint(self.conn, job["id"], "stale_ok", {"at": now, "by": "auto"})
            job["checkpoint"]["stale_ok"] = {"at": now, "by": "auto"}
            return
        since = api_pause.parse_time(job["checkpoint"].get("paused_at"))
        days = (api_pause._now() - since).days if since else 0
        hold = {"days": days, "changes": changes[:5], "failed": failed}
        try:
            hold.update(nonce=self.svc.telegram.send_stale_question(job["id"], job["topic"], days, changes, failed),
                        asked=now)
        except Exception as exc:  # noqa: BLE001 - 텔레그램이 잠깐 안 돼도 글을 실패로 끝내지 않고, 곧 다시 묻는다
            log.warning("작업 %s번 확인 질문 보내기 실패(곧 다시 보냄): %s", job["id"], exc)
            hold.update(nonce="", asked="2000-01-01T00:00:00+00:00")
            self._next_hold_check = 0.0
        if not db.hold_for_check(self.conn, job["id"], hold, "멈춘 사이 제도 변경 확인: 텔레그램 답 대기"):
            raise RuntimeError("제도 변경 확인 대기로 바꾸지 못했습니다")
        log.info("작업 %s번: %s일 멈췄던 글, 제도 변경 확인 질문 보냄", job["id"], days)
        raise _HeldForCheck()

    def _remind_holds(self) -> None:
        """제도 변경 확인 질문에 REMIND_HOURS 넘게 답이 없으면 질문을 새로 보낸다(대기 자리를 계속 차지하므로)."""
        if self.clock() < self._next_hold_check:
            return
        self._next_hold_check = self.clock() + HOLD_CHECK_SECONDS
        now = api_pause._now()
        for job in db.held_jobs(self.conn):
            hold = job["checkpoint"]["stale_hold"]
            asked = api_pause.parse_time(hold.get("asked"))
            if asked and (now - asked).total_seconds() < api_pause.REMIND_HOURS * 3600:
                continue
            try:
                nonce = self.svc.telegram.send_stale_question(job["id"], job["topic"], int(hold.get("days") or 0),
                                                              hold.get("changes") or [], bool(hold.get("failed")))
            except Exception as exc:  # noqa: BLE001 - 다음 확인 때 다시
                log.warning("작업 %s번 확인 질문 다시 보내기 실패: %s", job["id"], exc)
                continue
            # 보내는 사이 예전 버튼으로 답했으면 그 답을 덮어쓰지 않는다(새 질문 버튼은 '지난 질문'으로 거절됨)
            db.refresh_hold(self.conn, job["id"], hold.get("nonce", ""), {**hold, "nonce": nonce, "asked": api_pause._iso(now)})

    def handle_stale(self, a: StaleAction) -> str:
        """제도 변경 확인 질문의 버튼."""
        if not db.resolve_hold(self.conn, a.job_id, a.nonce, a.choice):
            return "지난 질문이거나 이미 처리했습니다. 가장 최근 질문의 버튼을 눌러 주세요"
        notes = {"keep": "그대로 쓰기로 했습니다. 원래 순서대로 씁니다",
                 "later": f"나중에 쓰기로 빼 두었습니다. 다시 쓰려면 Claude에게 '{a.job_id}번 다시 써 줘'라고 하세요",
                 "cancel": "취소했습니다"}
        self.svc.telegram.mark_done(a.message_id, f"[작업 {a.job_id}] {notes[a.choice]}.")
        return notes[a.choice]

    def handle_credit(self, a: CreditAction) -> str:
        """무료 크레딧 바닥 질문의 버튼."""
        note = self.credit.choose(a.nonce, a.choice)
        log.info("크레딧 질문 답(%s): %s", a.choice, note)
        return note

    def _record_failure(self, job: dict[str, Any], exc: Exception) -> None:
        log.error("작업 %s번 실패", job["id"], exc_info=exc)
        self._busy_since.pop(job["id"], None)    # 바쁨 기록 정리: 다시 시도하면 처음부터, 다음 작업은 새로 안내
        self._busy_notified = False
        message = f"{exc.__class__.__name__}: {exc}"[:500]
        try:
            db.set_status(self.conn, job["id"], "failed", error=message)
        except Exception:  # noqa: BLE001 - 다음 작업을 가져오기 전에 다시 기록한다
            log.exception("작업 %s번 실패 기록 실패(다음 차례에 다시 기록)", job["id"])
            self._unrecorded[job["id"]] = message
        self._notify(f"[작업 {job['id']}] 실패: {job['topic']}\n{message}\n다시 하려면: jobctl retry {job['id']}")

    def _requeue_busy(self, job: dict[str, Any], exc: Exception) -> bool:
        """글 쓰는 모델이 바쁘면 실패로 끝내지 않고 대기열로 되돌린 뒤 잠시 새 작업을 쉰다.
        쉬는 시간은 BUSY_WAIT_SECONDS로 고정(우리 요청량은 구글 혼잡에 영향이 없어 늘릴 이유가 없음).
        처음 바빠진 뒤 BUSY_GIVE_UP_SECONDS가 지나도 계속 바쁘면 실패로 기록·알림하고 다음 작업으로 넘어간다.
        글 쓰는 단계(generating)가 아니면 False → 보통 실패로 기록한다."""
        now = self.clock()
        first = self._busy_since.setdefault(job["id"], now)
        if now - first >= BUSY_GIVE_UP_SECONDS:
            hours = BUSY_GIVE_UP_SECONDS // 3600
            self._record_failure(job, ModelBusyError(f"{hours}시간 넘게 Gemini가 계속 붐벼 중단했습니다. {exc}"))
            return True
        wait = BUSY_WAIT_SECONDS
        minutes = wait // 60
        note = f"모델 바쁨, {minutes}분 뒤 자동 재시도"
        try:
            if not db.requeue_busy(self.conn, job["id"], note):
                return False
        except Exception:  # noqa: BLE001 - 다음 작업을 가져오기 전에 다시 되돌린다
            log.exception("작업 %s번 대기열 되돌리기 실패(다음 차례에 다시)", job["id"])
            self._pending_requeue[job["id"]] = (job, exc, note)
        log.warning("작업 %s번: 글 쓰는 모델이 바빠 %s분 뒤 다시 시도(%s)", job["id"], minutes, exc)
        self.busy_until = now + wait
        if not self._busy_notified:
            self._busy_notified = True
            self._notify(f"[작업 {job['id']}] 구글 Gemini가 붐벼서 글을 못 썼습니다. {minutes}분마다 "
                         f"자동으로 다시 시도합니다(예비 모델로 대충 쓰지 않음). {BUSY_GIVE_UP_SECONDS // 3600}시간 넘게 "
                         "계속 붐비면 실패로 알려 드립니다. 따로 하실 일은 없습니다.")
        return True

    def _notify(self, text: str) -> None:
        try:
            self.svc.telegram.send_text(text)
        except Exception as exc:  # noqa: BLE001
            log.warning("텔레그램 알림 실패: %s", exc)

    # ---------- 버튼 처리 ----------
    def handle_decision(self, d: Decision) -> str:
        """버튼 하나를 처리하고, 사용자 화면에 띄울 짧은 안내를 돌려준다."""
        tg = self.svc.telegram
        job = db.get_job(self.conn, d.job_id)
        approval = (job or {}).get("checkpoint", {}).get("approval") or {}
        if not job or approval.get("nonce") != d.nonce:
            return "지난 승인 요청입니다. 가장 최근 메시지의 버튼을 눌러 주세요"
        if job["status"] == "published":
            return "이미 발행된 글입니다"
        if d.action == "hold":
            verdict = job["checkpoint"].get("auto_apply")
            if verdict and not verdict.get("held"):   # 보류한 갱신은 아침에·다시 써도 자동 반영하지 않음
                db.save_checkpoint(self.conn, d.job_id, "auto_apply", {**verdict, "held": True})
                self.offer_next(d.job_id, f"[작업 {d.job_id}] 보류했습니다. 내일 아침 자동 반영도 하지 않습니다. "
                                          "나중에 위 메시지의 [발행]을 눌러도 됩니다.")
                return "보류했습니다(자동 반영 안 함)"
            self.offer_next(d.job_id, f"[작업 {d.job_id}] 보류했습니다. 나중에 위 메시지의 [발행]을 눌러도 됩니다.")
            return "보류했습니다. 나중에 [발행]을 눌러도 됩니다"
        if d.action == "cancel":
            # 요청 번호 확인과 취소를 장부에서 한 번에(그사이 새 승인 요청이 끼어들어도 안전)
            if not db.cancel_if_current(self.conn, d.job_id, d.nonce):
                return "취소할 수 없는 상태이거나 지난 요청입니다"
            tg.mark_done(d.message_id, f"[작업 {d.job_id}] 취소했습니다. 워드프레스 임시 글은 그대로 남겨 두었습니다.")
            self.offer_next(d.job_id, "다음 승인 대기 글로 넘어가려면 아래 버튼을 누르세요.")
            return "취소했습니다"
        if d.action == "publish" and d.callback_id != daily_guard.AUTO_CALLBACK and job["status"] == "awaiting_approval":
            older = self.older_waiting(job)
            if older:
                return self.ask_order(job, older, d.nonce)
        # 발행: 요청 번호 확인과 선점을 장부에서 한 번에
        if not db.begin_publishing(self.conn, d.job_id, nonce=d.nonce):
            return "이미 처리 중이거나 발행할 수 없는 상태입니다"
        post_id = db.get_job(self.conn, d.job_id)["post_id"]
        target = refresh.target_of(job)
        try:
            if target:   # 갱신: 임시 글 내용을 원래 글에 덮어쓰기(주소·작성일 그대로)
                post = self.svc.wp.apply_refresh(d.job_id, post_id, target["post_id"])
            else:
                post = self.svc.wp.publish(d.job_id, post_id)
        except Exception as exc:  # noqa: BLE001
            log.exception("작업 %s번 발행 요청 실패", d.job_id)
            definite = isinstance(exc, WPError) and exc.status is not None and 400 <= exc.status < 500
            if definite:   # 워드프레스가 분명히 거절 → 승인 대기로 되돌려 다시 누를 수 있게
                db.set_status(self.conn, d.job_id, "awaiting_approval")
                self._notify(f"[작업 {d.job_id}] 발행 실패: {exc}\n문제를 고친 뒤 같은 메시지의 [발행]을 다시 누르세요.")
                return "발행에 실패했습니다"
            # 응답이 끊기는 등 결과가 불확실 → '발행 중'으로 두고 실제 상태를 확인해 맞춘다
            self._notify(f"[작업 {d.job_id}] 발행 결과를 확인하지 못했습니다({exc.__class__.__name__}). "
                         "몇 분 안에 워드프레스 실제 상태를 확인해 정리합니다.")
            return "발행 결과 확인 중입니다"
        try:
            # 갱신은 장부의 글 번호를 임시 글 번호로 둔다(원래 글 번호는 처음 쓴 작업에 이미 기록돼 있음)
            db.mark_published(self.conn, d.job_id, post_id if target else post.id, post.link)
            recorded = True
        except Exception:  # noqa: BLE001 - 발행은 됐으니 장부는 reconcile_publishing이 나중에 맞춘다
            log.exception("작업 %s번: 발행됐지만 장부 기록 실패(나중에 다시 맞춤)", d.job_id)
            recorded = False
        log.info("작업 %s번 발행(%s)", d.job_id, "아침 자동" if d.callback_id == daily_guard.AUTO_CALLBACK else "버튼")
        self.remember_news_seed(job)
        done = f"글 {target['post_id']}번을 갱신했습니다(주소 그대로)" if target else "발행했습니다"
        # 결과는 원래 승인 요청 메시지에 단다. 순서 확인 메시지에서 눌렀으면 그 메시지 버튼만 지운다.
        approval_msg = approval.get("message_id") or d.message_id
        tg.mark_done(approval_msg, f"[작업 {d.job_id}] {done}.\n{post.link}")
        if d.message_id and d.message_id != approval_msg:
            tg.clear_buttons(d.message_id)
        if recorded:   # 기록 실패면 reconcile_publishing이 장부를 맞추면서 한 번만 보낸다(중복 방지)
            if not self.send_upload_kit(d.job_id, post.link):   # 쇼츠가 없으면 다음 글 버튼만
                self.offer_next(d.job_id, "다음 승인 대기 글로 넘어가려면 아래 버튼을 누르세요.")
        return "발행했습니다"

    def older_waiting(self, job: dict[str, Any]) -> dict[str, Any] | None:
        """이 글보다 먼저 들어온 승인 대기 글 중 가장 오래된 것(사실 확인 보류 글·갱신 작업 제외). 없으면 None.
        갱신 작업 자체는 순서와 상관없는 일이라 확인하지 않는다."""
        if refresh.is_refresh(job):
            return None
        for other in self.awaiting_jobs():
            if other["id"] >= job["id"]:
                return None
            if not refresh.is_refresh(other) and not daily_guard.auto_hold(other):
                return other
        return None

    def ask_order(self, job: dict[str, Any], older: dict[str, Any], nonce: str) -> str:
        """더 오래된 대기 글이 있다고 알리고 [older번 먼저 발행] [그래도 job번 발행] 버튼을 보낸다.
        가능하면 older의 승인 요청 메시지에 답장으로 보내 인용을 눌러 그 글을 바로 볼 수 있게 한다."""
        tg = self.svc.telegram
        oa = older["checkpoint"].get("approval") or {}
        markup = tg.order_markup(older["id"], oa.get("nonce"), job["id"], nonce)
        head = (f"[작업 {job['id']}] 더 오래된 승인 대기 글이 있어 바로 발행하지 않았습니다.\n"
                f"먼저 대기 중: 작업 {older['id']}번 {older.get('title') or ''}\n")
        tail = f"순서대로 올리려면 [{older['id']}번 먼저 발행], 이 글이 급하면 [그래도 {job['id']}번 발행]을 누르세요."
        sent = False
        if oa.get("message_id"):
            try:
                tg.send_text(head + "↑ 위 인용을 누르면 그 글의 승인 요청으로 이동합니다.\n" + tail,
                             reply_markup=markup, reply_to=oa["message_id"])
                sent = True
            except TelegramError as exc:
                log.warning("작업 %s번 승인 요청에 답장 실패(그냥 보냄): %s", older["id"], exc)
        if not sent:
            tg.send_text(head + tail, reply_markup=markup)
        return f"{older['id']}번이 먼저 대기 중입니다. 아래 메시지를 확인하세요"

    def handle_refresh(self, c: RefreshCommand) -> str:
        """'갱신 80' 글자 명령: 갱신 작업을 등록하고 결과를 대화방에 답한다."""
        _, note = refresh.request_refresh(self.conn, self.svc.wp, c.post_id, source="web",
                                          checks=freshness.checks_for(self.svc.settings.data_dir, c.post_id)
                                          + source_watch.checks_for(self.svc.settings.data_dir, c.post_id))
        self._notify(note)
        return note

    def topic_deps(self) -> topic_service.TopicDeps:
        return topic_service.TopicDeps(self.svc.settings, self.svc.search, self.svc.generator, self.svc.telegram)

    def handle_topic(self, a: TopicAction) -> str:
        """주제 후보 버튼([n번 등록]·[새 후보 더 받기])."""
        return topic_service.handle(self.topic_deps(), self.conn, a)

    def approval_warnings(self, cp: dict[str, Any], content: MasterContent, post_id: int) -> list[str]:
        draft = cp.get("draft") or {}
        warnings = list(cp["content"]["warnings"]) + ([draft["category_warning"]] if draft.get("category_warning") else [])
        if "video" in cp and self.svc.settings.audio_check and cp.get("audio_check"):
            warning = audio_check.approval_warning(cp["audio_check"])
            if warning:
                warnings.insert(0, warning)
        if cp.get("target"):
            warnings.insert(0, refresh.approval_note(cp["target"]))
            if cp.get("auto_apply"):
                warnings.insert(1, auto_refresh.approval_line(cp["auto_apply"]))
        if news_gate.origin(cp):
            warnings.insert(0, news_gate.approval_line(cp.get("news_gate")))
        if "video" in cp:
            mismatch = self.shorts_number_check(content, post_id)
            if mismatch:
                warnings.append(f"쇼츠·유튜브 설명의 숫자 중 글 본문에 없는 것(영상 확인): {mismatch}")
        return warnings

    # ---------- 다음 승인 대기 글 ----------
    def awaiting_jobs(self) -> list[dict[str, Any]]:
        return sorted(db.list_jobs(self.conn, "awaiting_approval", limit=-1), key=lambda j: j["id"])   # -1: 개수 제한 없음

    @staticmethod
    def waiting_line(jobs: list[dict[str, Any]]) -> str:
        """남은 승인 대기 글 번호를 한 줄로(어디까지 발행했는지 한눈에 보이게)."""
        ids = [str(j["id"]) for j in jobs]
        shown = ", ".join(ids[:15]) + (" …" if len(ids) > 15 else "")
        return f"남은 승인 대기 {len(ids)}개: {shown}" if ids else "남은 승인 대기 글 없음"

    def next_markup(self, after_job_id: int) -> dict | None:
        """승인 대기 글이 남아 있으면 [다음 승인 대기 글 보기] 버튼, 없으면 None."""
        remaining = len(self.awaiting_jobs())
        return self.svc.telegram.next_markup(after_job_id, remaining) if remaining else None

    def offer_next(self, after_job_id: int, text: str) -> None:
        """다음 글로 넘어가는 버튼을 맨 아래에 보낸다(승인 대기 글이 없으면 보내지 않음). 실패해도 무시."""
        try:
            jobs = self.awaiting_jobs()
            markup = self.next_markup(after_job_id)
            if markup:
                self.svc.telegram.send_text(f"{text}\n{self.waiting_line(jobs)}", reply_markup=markup)
        except Exception as exc:  # noqa: BLE001
            log.warning("다음 글 버튼 전송 실패: %s", exc)

    def keep_next_at_bottom(self) -> bool:
        """대화방 맨 아래 메시지에 다음 글 버튼이 없고 승인 대기 글이 있으면 맨 아래에 버튼을 새로 붙인다.
        (새 승인 요청·알림 뒤로 버튼이 밀려 위로 찾아 올라가지 않게, 2026-11-21 사용자 요청) 보냈으면 True.
        여러 스레드가 부르므로 잠금으로 한 번만 보내고, 다른 스레드가 버튼 처리 중이면 이번엔 건너뛴다."""
        tg = self.svc.telegram
        if not _BOTTOM_LOCK.acquire(blocking=False):
            return False
        try:
            if not tg.bottom_lacks_next():
                return False
            jobs = self.awaiting_jobs()
            if not jobs:
                return False
            tg.send_text(f"다음 승인 대기 글로 가려면 아래 버튼을 누르세요.\n{self.waiting_line(jobs)}",
                         reply_markup=tg.next_markup(0, len(jobs)))   # 0: 가장 오래된 글부터
            return True
        except Exception as exc:  # noqa: BLE001 - 보조 기능이라 실패해도 흐름을 막지 않는다
            log.warning("맨 아래 다음 글 버튼 전송 실패: %s", exc)
            return False
        finally:
            _BOTTOM_LOCK.release()

    def handle_next(self, a: NextAction) -> str:
        """after_job_id 다음 번호의 승인 대기 글(끝이면 처음으로)로 바로 이동할 수 있게,
        그 글의 원래 승인 요청 메시지에 답장하는 짧은 메시지를 보낸다(인용을 누르면 그 메시지로 올라감).
        원래 메시지가 없어 답장할 수 없을 때만 승인 요청을 새로 보낸다(화면 캡처 때문에 1분쯤 걸림)."""
        now = self.clock()
        if now - self._last_next < NEXT_DEBOUNCE_SECONDS:
            # 손가락이 두 번 닿거나, 첫 번째 응답으로 화면이 밀려 새로 생긴 버튼이 눌린 경우(2026-11-24 실제 사례)
            return "방금 눌러서 이번 누름은 건너뜀"
        self._last_next = now
        try:
            return self._go_next(a)
        finally:
            # 처리(다시 보내기는 1분쯤)가 끝난 뒤부터 잼: 그동안 쌓인 두 번째 누름도 무시. 실패면 바로 다시 누를 수 있게.
            self._last_next = self.clock() if self._last_next == now else self._last_next

    def _go_next(self, a: NextAction) -> str:
        tg = self.svc.telegram
        try:
            jobs = self.awaiting_jobs()
            if not jobs:
                tg.send_text("승인 대기 중인 글이 없습니다.")
                return "승인 대기 글이 없습니다"
            job = next((j for j in jobs if j["id"] > a.after_job_id), jobs[0])
            title = job.get("title") or ""
            message_id = (job["checkpoint"].get("approval") or {}).get("message_id")
            if message_id:
                try:
                    tg.send_text(f"[작업 {job['id']}] {title}\n↑ 위 인용을 누르면 이 글의 승인 요청으로 이동합니다.\n"
                                 f"{self.waiting_line(jobs)}", reply_to=message_id,
                                 reply_markup=tg.next_markup(job["id"], len(jobs)))   # 이 글을 건너뛸 때 바로 누르게
                    return f"작업 {job['id']}번으로 가는 메시지를 보냈습니다"
                except TelegramError as exc:
                    log.warning("작업 %s번 승인 요청에 답장 실패(새로 보냄): %s", job["id"], exc)
            try:
                tg.answer(a.callback_id, f"작업 {job['id']}번 원래 메시지가 없어 새로 보내는 중입니다(1분쯤)")
            except Exception:  # noqa: BLE001 - 안내 실패가 다시 보내기를 막지 않게
                pass
            self.resend_approval(job)
            return f"작업 {job['id']}번을 아래로 다시 보냈습니다"
        except Exception as exc:  # noqa: BLE001 - 실패하면 다시 누를 수 있는 버튼을 새로 준다
            log.exception("다음 글 안내 실패")
            self._last_next = -1e9
            self.offer_next(a.after_job_id, f"다음 글로 이동하지 못했습니다({exc.__class__.__name__}). "
                                            "아래 버튼으로 다시 시도해 주세요.")
            return "다음 글로 이동하지 못했습니다"

    def resend_approval(self, job: dict[str, Any]) -> None:
        """승인 요청(화면 캡처·쇼츠·버튼)을 다시 보내고 새 요청 번호로 바꾼다. 예전 메시지 버튼은 지운다."""
        cp = job["checkpoint"]
        content = MasterContent.model_validate(cp["content"]["content"])
        post_id = cp["draft"]["post_id"]
        video = (cp.get("video") or {}).get("path")
        video_path = Path(video) if video and Path(video).exists() else None
        old = cp.get("approval") or {}
        old_message = old.get("message_id")
        # 빠르게: 승인 요청 때 찍어 둔 화면 캡처를 다시 쓰고(없을 때만 새로 찍음), 전에 올린 파일은 번호로 보낸다
        saved = job_dir(self.svc.settings, job["id"]) / "screens" / f"post{int(post_id)}_mobile.png"
        approval = request_approval(self.svc, job["id"], content, self.approval_warnings(cp, content, post_id),
                                    post_id, video_path, category=cp["draft"].get("category", ""),
                                    screenshots=[saved] if saved.exists() else None,
                                    file_ids=old.get("file_ids") or {},
                                    fixes=cp["content"].get("fixes", []))
        try:
            db.save_checkpoint(self.conn, job["id"], "approval", approval)
        except Exception:
            # 장부에는 예전 요청 번호가 남아 새 메시지 버튼이 안 먹으므로, 새 메시지 버튼을 지우고 실패로 알린다
            self.svc.telegram.clear_buttons(approval.get("message_id"))
            raise
        self.svc.telegram.clear_buttons(old_message)

    def shorts_number_check(self, content: MasterContent, post_id: int | None, strict: bool = False) -> str | None:
        """쇼츠·설명에 쓰는 숫자 중 지금 글 본문에 없는 것. 확인 자체가 실패하면 빈 문자열(알림·발행은 계속).
        strict면 확인하지 못했을 때 None(유튜브 자동 업로드는 확인된 영상만 올린다)."""
        if not post_id:
            return None if strict else ""
        try:
            missing = numbers_missing_from_post(content, self.svc.wp.get_post_content(post_id), all_digits=strict)
        except Exception as exc:  # noqa: BLE001 - 보조 확인이라 실패해도 흐름을 막지 않는다
            log.warning("글 %s번 쇼츠 숫자 대조 실패: %s", post_id, exc)
            return None if strict else ""
        more = len(missing) - MAX_REPORTED_NUMBERS
        return ", ".join(missing[:MAX_REPORTED_NUMBERS]) + (f" 외 {more}개" if more > 0 else "")

    @staticmethod
    def _job_written_date(job: dict[str, Any], fallback: date) -> date:
        """글이 쓰인 날(KST). created_at이 없거나 못 읽으면 fallback."""
        raw = job.get("created_at")
        if isinstance(raw, str) and raw.strip():
            try:
                dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(KST).date()
            except ValueError:
                pass
        return fallback

    def _deadline_expired(self, job: dict[str, Any], content: MasterContent) -> date | None:
        """발행된 워드프레스 글의 신청 마감이 분명히 지났으면 그 마감일. 읽기 실패·예외·애매하면 None."""
        post_id = job.get("post_id")
        if not post_id:
            return None
        try:
            body = post_text(self.svc.wp.get_post_content(post_id))
        except Exception as exc:  # noqa: BLE001 - 읽기 실패면 건너뛰지 않고 그대로 올림
            log.warning("작업 %s번 마감 확인용 글 읽기 실패: %s", job.get("id"), exc)
            return None
        title = ""
        get_title = getattr(self.svc.wp, "get_post_title", None)
        if callable(get_title):
            try:
                title = get_title(post_id) or ""
            except Exception:  # noqa: BLE001
                title = ""
        title = title or job.get("title") or content.title or ""
        today = datetime.now(KST).date()
        try:   # 갱신된 글의 연도 없는 날짜는 고친 날 기준으로 본다(옛 해로 보면 아직 안 지난 마감을 지났다고 오판)
            modified = date.fromisoformat(self.svc.wp.get_post_modified(post_id)[:10])
            written = max(self._job_written_date(job, modified), modified)
            return deadline.expired_on(f"{title}\n{body}", written, today)
        except Exception as exc:  # noqa: BLE001 - 판정 예외면 건너뛰지 않고 그대로 올림
            log.warning("작업 %s번 마감 판정 오류: %s", job.get("id"), exc)
            return None

    def _queued_count(self, service: str) -> int:
        states = db.youtube_states(self.conn) if service == "youtube" else db.clip_states(self.conn)
        return sum(1 for s in states.values() if isinstance(s, dict) and s.get("state") == "queued")

    def check_youtube_login(self, now: datetime | None = None) -> bool:
        """유튜브 로그인 상태를 필요할 때 확인한다. 정상(또는 일시 연결 오류)이면 True, 풀렸으면 False."""
        if self.svc.youtube is None:
            return False
        probe = getattr(self.svc.youtube, "check_login", None)
        if not callable(probe):
            return login_watch.is_ok(self.svc.settings.data_dir, "youtube")
        return login_watch.check_if_due(
            self.svc.settings.data_dir, "youtube", probe,
            self.svc.telegram.send_text, lambda: self._queued_count("youtube"), now=now,
        )

    def check_clip_login(self, now: datetime | None = None) -> bool:
        """네이버 클립 로그인 상태를 필요할 때 확인한다. 정상(또는 일시 연결 오류)이면 True, 풀렸으면 False."""
        clip = getattr(self.svc, "clip", None)
        if clip is None:
            return False
        probe = getattr(clip, "check_login", None)
        if not callable(probe):
            return login_watch.is_ok(self.svc.settings.data_dir, "clip")
        return login_watch.check_if_due(
            self.svc.settings.data_dir, "clip", probe,
            self.svc.telegram.send_text, lambda: self._queued_count("clip"), now=now,
        )

    def youtube_upload_step(self, now: datetime | None = None) -> None:
        """유튜브 업로드 스레드의 한 차례 반복(로그인 확인 → 실패 정리 → 다음 영상 업로드)."""
        yt_ok = True
        try:
            yt_ok = self.check_youtube_login(now=now)
        except Exception:  # noqa: BLE001
            log.exception("유튜브 로그인 상태 확인 실패")
        now_ts = now.timestamp() if now is not None else None
        try:
            self.reconcile_youtube_uploads(now=now_ts)
        except Exception:  # noqa: BLE001
            log.exception("실패한 유튜브 업로드 확인 실패")
        if yt_ok:
            try:
                job_id = self.next_youtube_job(now=now_ts)
                if job_id is not None:
                    self.finish_upload(job_id)
            except Exception:  # noqa: BLE001 - 장부 기록 실패 등: 다음 확인 때 다시 판단
                log.exception("유튜브 업로드 스레드 오류")

    def clip_upload_step(self, now: datetime | None = None) -> None:
        """네이버 클립 업로드 스레드의 한 차례 반복(로그인 확인 → 다음 영상 업로드)."""
        clip_ok = True
        try:
            clip_ok = self.check_clip_login(now=now)
        except Exception:  # noqa: BLE001
            log.exception("네이버 클립 로그인 상태 확인 실패")
        if clip_ok:
            now_ts = now.timestamp() if now is not None else None
            try:
                job_id = self.next_clip_job(now=now_ts)
                if job_id is not None:
                    self.finish_clip(job_id)
            except Exception:  # noqa: BLE001 - 장부 기록 실패 등: 다음 확인 때 다시 판단
                log.exception("네이버 클립 업로드 스레드 오류")

    def _upload_plan(self, job: dict[str, Any], mismatch: str | None) -> tuple[str, str]:
        """유튜브를 어떻게 할지: ("done", 쇼츠 주소) / ("upload", "") / ("queued", "") / ("skip", 안내) / ("manual", "")."""
        if self.svc.youtube is None:
            return "manual", ""
        state = (job.get("checkpoint") or {}).get("youtube") or {}
        if state.get("state") == "done":
            return "done", state.get("url", "")
        if state.get("state") == "queued":   # 이미 올릴 차례를 기다리는 중(안내를 다시 보내는 경우)
            return "queued", ""
        if state.get("state") in ("uploading", "failed"):
            if state.get("reconciled"):
                return "skip", "지난번 유튜브 자동 업로드가 끝나지 않아 이 쇼츠는 건너뛰었습니다."
            return "skip", "지난번 유튜브 자동 업로드가 끝나지 않았습니다. 올라갔는지 자동으로 확인해 정리합니다."
        if state.get("state") == "skipped":
            return "skip", "이 쇼츠는 유튜브에 자동으로 올리지 않고 건너뛰었습니다."
        if mismatch:
            return "skip", f"유튜브는 숫자가 달라 자동으로 건너뛰었습니다({mismatch})"
        return "upload", ""

    def send_upload_kit(self, job_id: int, post_url: str) -> bool:
        """쇼츠가 있는 작업이면 업로드 안내를 보낸다. 끝까지 보냈으면 True(마지막 메시지에 다음 글 버튼 포함),
        쇼츠가 없거나 실패하면 False. 실패해도 발행 결과에는 영향이 없다(알림만 남김).
        - 유튜브 자동 업로드가 켜져 있으면: 숫자가 실제로 다를 때만 건너뛰고, 통과하거나 글을 못 읽었으면
          올릴 차례('queued')로 기록한다(올리기 직전에 다시 대조). 유튜브 제목·설명은 보내지 않는다.
        - 자동 업로드가 꺼져 있으면(youtube None): 유튜브 제목·설명·클립 설명을 따로 보내 직접 올리게 한다."""
        tg = self.svc.telegram
        try:
            job = db.get_job(self.conn, job_id) or {}
            video = (job.get("checkpoint", {}).get("video") or {}).get("path")
            if not video or not Path(video).exists():
                return False
            content = MasterContent.model_validate(job["checkpoint"]["content"]["content"])
            kit = build_upload_kit(content, post_url)
            # 승인 전에 글을 직접 고쳤으면 영상은 옛 내용 그대로라, 수동 업로드일 때만 먼저 확인 요청을 보낸다
            auto = self.svc.youtube is not None or getattr(self.svc, "clip", None) is not None
            mismatch = self.shorts_number_check(content, job.get("post_id"), strict=auto)
            if mismatch and self.svc.youtube is None:
                try:   # 확인 요청을 못 보내도 아래 영상·제목·설명은 보낸다
                    tg.send_text(f"[작업 {job_id}] 올리기 전 확인 필요\n"
                                 f"쇼츠 영상·설명의 숫자 중 지금 글에 없는 것이 있습니다: {mismatch}\n"
                                 "글을 고친 뒤 영상이 옛 내용 그대로이거나, 표기만 다른 같은 값일 수 있습니다. "
                                 "영상에서 이 숫자가 맞는지 확인하고 올려 주세요.")
                except Exception as exc:  # noqa: BLE001
                    log.warning("작업 %s번 쇼츠 숫자 확인 요청 전송 실패: %s", job_id, exc)
            plan, note = self._upload_plan(job, mismatch)
            if plan == "upload":
                try:
                    saved = db.save_youtube_if(self.conn, job_id, None,
                                               {"state": "queued", "post_url": post_url, "at": int(time.time())})
                    if not saved:
                        fresh = db.get_job(self.conn, job_id) or {}
                        plan, note = self._upload_plan(fresh, mismatch)
                        if plan == "upload":
                            plan, note = "skip", "유튜브 자동 업로드 대기열에 넣지 못해 이 쇼츠는 건너뛰었습니다."
                except Exception as exc:  # noqa: BLE001 - 기록 없이 올리면 중복될 수 있어 건너뜀
                    log.warning("작업 %s번 유튜브 업로드 기록 실패: %s", job_id, exc)
                    plan, note = "skip", "유튜브 자동 업로드 대기열에 넣지 못해 이 쇼츠는 건너뛰었습니다."
            clip_note = self._queue_clip(job_id, job, mismatch, post_url)
            if plan == "done":
                tg.send_text(f"[작업 {job_id}] 유튜브 쇼츠는 이미 올렸습니다: {note}")
            if plan in ("upload", "queued", "done"):
                yt_wait = (f"\n유튜브는 하루 {self.svc.settings.youtube_daily_max}편씩 정해진 시각에 "
                           "자동으로 올릴 차례를 기다리는 중(직접 올리지 마세요)" if plan != "done" else "")
                tg.send_video(Path(video), f"[작업 {job_id}] 네이버 클립 업로드용 영상"
                              + yt_wait
                              + "\n아래 메시지를 길게 눌러 복사해 클립 설명에 붙여 넣으세요."
                              + (f"\n{clip_note}" if clip_note else ""))
            elif plan == "skip":
                clip_line = (f"\n{clip_note}" if clip_note
                             else "\n아래 메시지를 길게 눌러 복사해 클립 설명에 붙여 넣으세요.")
                tg.send_video(Path(video), f"[작업 {job_id}] 쇼츠 업로드 안내\n{note}{clip_line}")
            else:
                tg.send_video(Path(video), (f"{note}\n" if note else "")
                              + f"[작업 {job_id}] 유튜브 쇼츠·네이버 클립 업로드용 영상\n"
                              "아래 메시지를 길게 눌러 복사해 붙여 넣으세요: "
                              "① 유튜브 제목 ② 유튜브 설명 ③ 네이버 클립 설명(같은 영상을 클립에도 올림)"
                              + (f"\n{clip_note}" if clip_note else ""))
                tg.send_text(kit.title)
                tg.send_text(kit.description)
            try:
                markup = self.next_markup(job_id)
            except Exception as exc:  # noqa: BLE001 - 버튼이 없어도 설명은 보낸다
                log.warning("다음 글 버튼 만들기 실패: %s", exc)
                markup = None
            tg.send_text(kit.clip_text, reply_markup=markup)   # 다음 글 버튼은 맨 마지막 메시지에
            return True
        except Exception as exc:  # noqa: BLE001 - 발행은 끝났으니 업로드 안내 실패는 알리기만
            log.exception("작업 %s번 유튜브 업로드 안내 실패", job_id)
            self._notify(f"[작업 {job_id}] 유튜브 업로드용 제목·설명을 보내지 못했습니다({exc.__class__.__name__}). "
                         "영상은 승인 요청 메시지에 있습니다.")
            return False      # 안내가 끊겼으면 다음 글 버튼은 따로 보낸다

    @staticmethod
    def _published_timestamp(video: dict[str, Any]) -> float | None:
        raw = video.get("publishedAt")
        if not isinstance(raw, str) or not raw.strip():
            return None
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()

    def _notify_privacy_lock(self, job_id: int, state: dict[str, Any], message: str) -> None:
        """공개 확인 잠금 알림을 보내고, 전송이 성공한 뒤에만 privacy_notified를 저장한다."""
        if state.get("privacy_notified"):
            return
        try:
            self.svc.telegram.send_text(message)
        except Exception as exc:  # noqa: BLE001 - 전송 실패면 표시하지 않고 다음 확인 때 다시 시도
            log.warning("작업 %s번 유튜브 공개 확인 알림 전송 실패: %s", job_id, exc)
            return
        try:
            db.save_youtube_if(self.conn, job_id, state, {**state, "privacy_notified": True})
        except Exception:  # noqa: BLE001
            log.exception("작업 %s번 유튜브 공개 확인 알림 표시 실패", job_id)

    def _youtube_public_ok(self, states: dict[int, dict[str, Any]]) -> bool:
        """공개 확인 잠금: 마지막으로 올린 유튜브 영상이 public일 때만 다음 업로드를 허용한다.
        - 가장 최근에 시작한 기록(started_at)이 uploading·failed이면 recent_videos로 그 시각 이후 올라온
          영상을 찾아 하나라도 public이 아니면 잠근다(알림은 그 기록에 표시해 한 번만).
          하나도 없으면 올라가지 않은 것이므로 아래 마지막 done 규칙으로 이어진다.
        - done이 하나도 없으면 첫 영상은 올린다.
        - public이 아니거나 영상이 없으면 올리지 않고 그 기록에 표시해 한 번만 알린다.
        - 조회 오류면 이번에는 올리지 않고 다음 확인 때 다시 본다."""
        started_records: list[tuple[float, int, dict[str, Any]]] = []
        for jid, st in states.items():
            if not isinstance(st, dict):
                continue
            s = st.get("state")
            if s in ("uploading", "failed") and st.get("started_at") not in (None, ""):
                started_records.append((float(st["started_at"]), jid, st))
            elif s == "done":
                ts = st.get("started_at")
                if ts in (None, ""):
                    ts = st.get("at") or 0
                started_records.append((float(ts), jid, st))

        if started_records:
            rec_started, rec_id, rec_state = max(started_records)
            if rec_state.get("state") in ("uploading", "failed"):
                try:
                    videos = self.svc.youtube.recent_videos(limit=50)
                except Exception as exc:  # noqa: BLE001 - 조회 오류면 다음 확인 때 다시 본다
                    log.warning("작업 %s번 유튜브 최근 영상 조회 실패: %s", rec_id, exc)
                    if is_youtube_login_error(exc):
                        login_watch.mark_expired(self.svc.settings.data_dir, "youtube", self.svc.telegram.send_text)
                    return False
                after: list[dict[str, Any]] = []
                for v in videos:
                    if not isinstance(v, dict):
                        log.warning("작업 %s번 유튜브 최근 영상 응답 형식 오류: %r", rec_id, v)
                        return False
                    pub = self._published_timestamp(v)
                    if pub is None:
                        log.warning("작업 %s번 유튜브 최근 영상 올린 시각 누락: %r", rec_id, v.get("id"))
                        return False
                    if pub >= rec_started - 60:      # 서버 시계 차이 여유(업로드 간격은 몇 시간이라 이전 영상과 안 섞임)
                        after.append(v)
                if after:
                    non_public = [v for v in after if v.get("privacyStatus") != "public"]
                    if not non_public:
                        return True
                    bad = non_public[0]
                    vid = bad.get("id")
                    status = bad.get("privacyStatus")
                    log.warning("작업 %s번 이후 올라온 유튜브 영상(%s)이 공개(public)가 아님(%r) — 다음 자동 업로드 잠금",
                                rec_id, vid, status)
                    ref = shorts_url(vid) if vid else "최근 영상"
                    why = f"현재 상태: {status}" if status else "공개 상태를 확인할 수 없음"
                    self._notify_privacy_lock(
                        rec_id, rec_state,
                        f"[작업 {rec_id}] 최근 업로드 시도 이후 올라온 유튜브 영상({ref})이 공개(public)가 아닙니다"
                        f"({why}).\n다음 유튜브 자동 업로드를 멈추고 대기열에 그대로 두었습니다. "
                        "유튜브 스튜디오에서 공개(public)로 바꾸면 다음 확인 때 저절로 이어집니다.",
                    )
                    return False

        done = [(float(st["started_at"]) if st.get("started_at") not in (None, "") else float(st.get("at") or 0),
                 float(st.get("at") or 0), jid, st)
                for jid, st in states.items()
                if isinstance(st, dict) and st.get("state") == "done" and st.get("video_id")]
        if not done:
            return True
        _, _, last_id, last_state = max(done)
        video_id = last_state["video_id"]
        try:
            status = self.svc.youtube.privacy_status(video_id)
        except Exception as exc:  # noqa: BLE001 - 조회 오류면 다음 확인 때 다시 본다
            log.warning("작업 %s번 유튜브 공개 상태 조회 실패(%s): %s", last_id, video_id, exc)
            if is_youtube_login_error(exc):
                login_watch.mark_expired(self.svc.settings.data_dir, "youtube", self.svc.telegram.send_text)
            return False
        if status == "public":
            return True
        log.warning("작업 %s번 유튜브 영상(%s)이 공개(public)가 아님(%r) — 다음 자동 업로드 잠금", last_id, video_id, status)
        why = f"현재 상태: {status}" if status else "영상을 찾을 수 없음"
        self._notify_privacy_lock(
            last_id, last_state,
            f"[작업 {last_id}] 마지막으로 올린 유튜브 영상({shorts_url(video_id)})이 공개(public)가 아닙니다"
            f"({why}).\n다음 유튜브 자동 업로드를 멈추고 대기열에 그대로 두었습니다. "
            "유튜브 스튜디오에서 공개(public)로 바꾸면 다음 확인 때 저절로 이어집니다.",
        )
        return False

    def next_youtube_job(self, now: float | None = None) -> int | None:
        """유튜브에 올릴 차례인 작업 번호. 시간대(9시~21시 35분)·하루 횟수·간격·not_before·공개 확인 잠금에 걸리면 None."""
        if self.svc.youtube is None:
            return None
        s = self.svc.settings
        states = db.youtube_states(self.conn)
        job_id = pick_next_upload(states, time.time() if now is None else now,
                                  s.youtube_daily_max, s.youtube_min_gap_hours * 3600,
                                  salt=YOUTUBE_SLOT_SALT, latest=YOUTUBE_LATEST)
        if job_id is None:
            return None
        if not self._youtube_public_ok(states):
            return None
        return job_id

    @staticmethod
    def _norm_title(title: str) -> str:
        return " ".join(title.replace("<", "〈").replace(">", "〉").split())

    def _send_youtube_notice(self, job_id: int, message: str) -> None:
        """유튜브 실패·건너뜀·확인 결과 짧은 글 안내 한 번. 전송 실패는 장부·스레드에 영향 없음."""
        with _BOTTOM_LOCK:
            try:
                self.svc.telegram.send_text(f"[작업 {job_id}] {message}")
            except Exception:  # noqa: BLE001
                log.exception("작업 %s번 유튜브 안내 전송 실패", job_id)

    def finish_upload(self, job_id: int) -> str | None:
        """올릴 차례('queued')인 작업의 쇼츠를 유튜브에 올리고 결과를 알린다. 올렸으면 쇼츠 주소.
        - 올리기 직전 글과 숫자를 다시 대조한다(기다리는 사이 글을 고쳤을 수 있음).
        - 글을 못 읽으면(None) queued로 둔 채 check_failed_at·check_retry_after(+30분)를 남기고,
          24시간 넘게 계속 실패할 때만 skipped.
        - 대조를 통과하면 check_failed_at·check_retry_after를 조건부 저장으로 먼저 지운 뒤 순서를 다시 확인한다.
        - 올리기 직전 'uploading'과 started_at·queued_at을 남긴다. PUT 시작 전 실패(YouTubeNotSentError)만
          not_sent=True로 남겨 30분 뒤 1회 재시도하고, 그 밖의 실패는 확인만 한다(중복 업로드 방지).
        - 장부 기록이 실패하면 예외를 그대로 올린다(작업은 'queued'로 남고 업로드 스레드가 다음 확인 때 다시 판단)."""
        job = db.get_job(self.conn, job_id) or {}
        cp = job.get("checkpoint") or {}
        state = cp.get("youtube") or {}
        if state.get("state") != "queued":
            return None
        post_url = state.get("post_url") or job.get("post_url") or ""
        video_str = (cp.get("video") or {}).get("path") or job.get("video_path")
        video = Path(video_str) if video_str else None
        try:
            content = MasterContent.model_validate(cp["content"]["content"])
            kit = build_upload_kit(content, post_url)
            if not video or not video.exists():
                raise FileNotFoundError(video.name if video else "video")
        except Exception as exc:  # noqa: BLE001 - 다시 해도 안 되는 문제: 자동 건너뜀
            log.exception("작업 %s번 유튜브 업로드 준비 실패", job_id)
            self._skip_upload(job_id, state,
                              f"유튜브 자동 업로드를 준비하지 못했습니다({exc.__class__.__name__}). "
                              "이 쇼츠는 건너뛰고 다음 쇼츠로 넘어갑니다.")
            return None
        mismatch = self.shorts_number_check(content, job.get("post_id"), strict=True)
        if mismatch is None:
            now = time.time()
            first_failed = state.get("check_failed_at")
            if first_failed is None or now - float(first_failed) < CHECK_FAIL_GIVE_UP_SECONDS:
                first_ts = int(now) if first_failed is None else first_failed
                updated = {**state, "check_failed_at": first_ts,
                           "check_retry_after": int(now) + CHECK_FAIL_RETRY_SECONDS}
                if not db.save_youtube_if(self.conn, job_id, state, updated):
                    log.info("작업 %s번 유튜브 상태가 바뀌어 대조 실패 시각을 기록하지 않음", job_id)
                return None
            self._skip_upload(job_id, state,
                              "24시간 넘게 글을 읽지 못해 숫자를 확인하지 못했습니다. "
                              "이 쇼츠는 건너뛰고 다음 쇼츠로 넘어갑니다.")
            return None
        if mismatch:
            self._skip_upload(job_id, state,
                              f"올리기 직전 확인에서 글과 숫자가 다릅니다({mismatch}). "
                              "이 쇼츠는 건너뛰고 다음 쇼츠로 넘어갑니다.",
                              clear_check_failed=True)
            return None
        due = self._deadline_expired(job, content)
        if due is not None:
            reason = f"신청 마감({due.month}월 {due.day}일)이 지나 유튜브에 올리지 않았습니다."
            if self._skip_upload(job_id, state, reason, clear_check_failed=True, notify=False):
                topic = job.get("topic") or content.title or f"작업 {job_id}"
                digest.add(
                    self.svc.settings.data_dir,
                    f"작업 {job_id}번 '{topic}': 신청 마감({due.month}월 {due.day}일)이 지나 유튜브에 올리지 않았습니다",
                )
            return None
        if "check_failed_at" in state or "check_retry_after" in state:
            cleared = {k: v for k, v in state.items() if k not in ("check_failed_at", "check_retry_after")}
            if not db.save_youtube_if(self.conn, job_id, state, cleared):
                log.info("작업 %s번 유튜브 상태가 바뀌어 대조 실패 시각을 지우지 못함", job_id)
                return None
            state = cleared
        now = time.time()
        if pick_queued_upload(db.youtube_states(self.conn), now, KST) != job_id:
            log.info("작업 %s번 유튜브 업로드 직전 대기열 순서가 바뀌어 올리지 않음", job_id)
            return None
        started = int(now)
        queued_at = state.get("queued_at")
        if queued_at is None:
            queued_at = state.get("at") if state.get("at") is not None else started
        uploading = {**state, "state": "uploading", "queued_at": queued_at, "started_at": started, "at": started}
        if not db.save_youtube_if(self.conn, job_id, state, uploading):
            log.info("작업 %s번 유튜브 상태가 바뀌어 올리지 않음", job_id)
            return None
        state = uploading
        try:
            video_id = self.svc.youtube.upload(video, kit.title, kit.description, kit.hashtags)
        except Exception as exc:  # noqa: BLE001 - 전송 전 실패만 1회 재시도, 전송 중 실패는 확인만
            if is_youtube_login_error(exc):
                log.warning("작업 %s번 유튜브 업로드 전 로그인 풀림(%s) — 대기열로 되돌림", job_id, exc)
                requeued = {k: v for k, v in state.items()
                            if k not in ("started_at", "error", "not_sent", "reconciled")}
                requeued["state"] = "queued"
                requeued["at"] = queued_at
                try:
                    if not db.save_youtube_if(self.conn, job_id, state, requeued):
                        log.info("작업 %s번 유튜브 상태가 바뀌어 로그인 풀림 대기열 복귀를 건너뜀", job_id)
                except Exception:  # noqa: BLE001 - 'uploading'으로 남아도 다시 올리지 않으니 안전
                    log.exception("작업 %s번 유튜브 로그인 풀림 대기열 복귀 저장 실패", job_id)
                login_watch.mark_expired(self.svc.settings.data_dir, "youtube", self.svc.telegram.send_text)
                return None
            not_sent = isinstance(exc, YouTubeNotSentError)
            log.warning("작업 %s번 유튜브 자동 업로드 실패(not_sent=%s): %s", job_id, not_sent, exc)
            failed_state = {**state, "state": "failed", "error": str(exc)[:300], "at": int(time.time())}
            if not_sent:
                failed_state["not_sent"] = True
            else:
                failed_state.pop("not_sent", None)
            try:
                db.save_checkpoint(self.conn, job_id, "youtube", failed_state)
            except Exception:  # noqa: BLE001 - 'uploading'으로 남아도 다시 올리지 않으니 안전
                log.exception("작업 %s번 유튜브 실패 기록 실패", job_id)
            retries = int(state.get("retries") or 0)
            if not_sent and retries == 0:
                msg = (f"유튜브 자동 업로드 실패({str(exc)[:120]}). "
                       "유튜브에 올라가지 않은 상태라 30분쯤 뒤 한 번 더 올립니다. 직접 올리지 않으셔도 됩니다.")
            elif not_sent:
                msg = (f"유튜브 자동 업로드 재시도 실패({str(exc)[:120]}). "
                       "이 쇼츠는 건너뛰고 다음 쇼츠로 넘어갑니다.")
            else:
                msg = (f"유튜브 자동 업로드 실패({str(exc)[:120]}). "
                       "올라갔는지 자동으로 확인합니다. 중복을 막기 위해 다시 올리지는 않습니다.")
            self._send_youtube_notice(job_id, msg)
            return None
        url = shorts_url(video_id)
        log.info("작업 %s번 유튜브 업로드: %s", job_id, url)
        for attempt in range(YOUTUBE_DONE_SAVE_RETRIES):
            try:
                db.save_checkpoint(self.conn, job_id, "youtube", {"state": "done", "started_at": started,
                                                                  "video_id": video_id, "url": url,
                                                                  "at": int(time.time())})
                break
            except Exception:  # noqa: BLE001 - 'uploading'으로 남으면 다시 올리지 않음
                log.exception("작업 %s번 유튜브 업로드 결과 기록 실패(%s/%s)",
                              job_id, attempt + 1, YOUTUBE_DONE_SAVE_RETRIES)
                if attempt + 1 < YOUTUBE_DONE_SAVE_RETRIES:
                    time.sleep(YOUTUBE_DONE_SAVE_RETRY_SECONDS)
        self._notify(f"[작업 {job_id}] 유튜브 쇼츠를 자동으로 올렸습니다: {url}")
        return url

    def recover_youtube_uploads(self) -> list[int]:
        """'uploading'으로 남은 작업(업로드 도중 실행기가 멈춤)을 실패(불확실)로 바꾼다.
        중복 방지를 위해 다시 올리지 않으며, started_at이 있으면 reconcile_youtube_uploads가 올라갔는지 확인한다."""
        fixed = []
        for job_id, state in db.youtube_states(self.conn).items():
            if not isinstance(state, dict) or state.get("state") != "uploading":
                continue
            has_started = state.get("started_at") not in (None, "")
            if has_started:
                message = ("유튜브 자동 업로드 도중 실행기가 다시 시작됐습니다. "
                           "올라갔는지 자동으로 확인합니다. 중복을 막기 위해 다시 올리지는 않습니다.")
            else:
                message = ("유튜브 자동 업로드 도중 실행기가 다시 시작돼 중단했습니다. "
                           "이 쇼츠는 건너뛰고 다음 쇼츠로 넘어갑니다.")
            failed_state = {**state, "state": "failed", "error": message[:300], "at": int(time.time())}
            failed_state.pop("not_sent", None)
            saved = False
            try:
                db.save_checkpoint(self.conn, job_id, "youtube", failed_state)
                saved = True
            except Exception:  # noqa: BLE001 - 한 건 기록 실패가 나머지 정리를 막지 않게(다음 재시작 때 다시)
                log.exception("작업 %s번 유튜브 중단 기록 실패", job_id)
            self._upload_notice(job_id, "유튜브", f"[작업 {job_id}] {message}")
            if saved:
                fixed.append(job_id)
        return fixed

    def reconcile_youtube_uploads(self, now: float | None = None) -> list[int]:
        """실패한 유튜브 업로드(3일 이내, 미정리)를 정리한다.
        - not_sent=True(본문 전송 전 실패): 목록 조회 없이 30분 뒤 retries==0이면 queued로 1회 복귀,
          retries>=1이면 reconciled=True로 끝내고 알린다.
        - not_sent 없음(전송 중 실패·재시작 중단): 절대 다시 올리지 않는다. 최근 영상 목록에서 제목·시각이
          1대1로 정확히 맞을 때만 done(at=영상 게시 시각). 못 찾으면 2시간까지 최소 10분 간격으로 재확인하고,
          2시간이 지나도 못 찾으면 reconciled=True로 끝내고 알린다."""
        if self.svc.youtube is None:
            return []
        now_ts = time.time() if now is None else float(now)
        states = db.youtube_states(self.conn)
        not_sent_jobs: list[tuple[float, int, dict[str, Any]]] = []
        uncertain_jobs: list[tuple[float, int, dict[str, Any]]] = []
        for jid, st in states.items():
            if not isinstance(st, dict) or st.get("state") != "failed":
                continue
            if "reconciled" in st:
                continue
            raw_started = st.get("started_at")
            if raw_started in (None, ""):
                continue
            try:
                started_at = float(raw_started)
            except (TypeError, ValueError):
                continue
            age = now_ts - started_at
            if age < 0 or age > YOUTUBE_RECONCILE_MAX_AGE:
                continue
            if st.get("not_sent"):
                not_sent_jobs.append((started_at, jid, st))
            else:
                uncertain_jobs.append((started_at, jid, st))

        changed: list[int] = []
        not_sent_jobs.sort(key=lambda x: (x[0], x[1]))
        for started_at, job_id, st in not_sent_jobs:
            age = now_ts - started_at
            retries = int(st.get("retries") or 0)
            if retries == 0:
                if age < YOUTUBE_RECONCILE_MIN_AGE:
                    continue
                job = db.get_job(self.conn, job_id) or {}
                orig_at = st["queued_at"] if st.get("queued_at") is not None else st.get("at", int(now_ts))
                requeued: dict[str, Any] = {
                    "state": "queued",
                    "at": orig_at,
                    "retries": 1,
                }
                if st.get("queued_at") is not None:
                    requeued["queued_at"] = st["queued_at"]
                post_url = st.get("post_url") or job.get("post_url")
                if post_url:
                    requeued["post_url"] = post_url
                if st.get("not_before") is not None:
                    requeued["not_before"] = st["not_before"]
                try:
                    saved = db.save_youtube_if(self.conn, job_id, st, requeued)
                except Exception:  # noqa: BLE001
                    log.exception("작업 %s번 유튜브 대기열 복귀 저장 실패", job_id)
                    saved = False
                if saved:
                    changed.append(job_id)
                    log.info("작업 %s번 미전송 실패 — 대기열로 되돌려 1회 재시도(at=%s)", job_id, orig_at)
            else:
                try:
                    saved = db.save_youtube_if(self.conn, job_id, st, {**st, "reconciled": True})
                except Exception:  # noqa: BLE001
                    log.exception("작업 %s번 유튜브 재시도 포기 저장 실패", job_id)
                    saved = False
                if saved:
                    changed.append(job_id)
                    log.info("작업 %s번 미전송 재시도 실패 — 포기(reconciled)", job_id)
                    self._send_youtube_notice(
                        job_id,
                        "유튜브 자동 업로드 재시도에 실패해 이 쇼츠는 건너뛰고 다음 쇼츠로 넘어갑니다.",
                    )

        if not uncertain_jobs or now_ts < self._yt_reconcile_retry_at:
            return changed

        try:
            videos = self.svc.youtube.recent_videos(limit=YOUTUBE_RECONCILE_LIMIT)
        except Exception as exc:  # noqa: BLE001 - 조회 오류면 아무것도 바꾸지 않고 최소 10분 뒤 다시
            log.warning("실패한 유튜브 업로드 확인용 최근 영상 조회 실패: %s", exc)
            if is_youtube_login_error(exc):
                login_watch.mark_expired(self.svc.settings.data_dir, "youtube", self.svc.telegram.send_text)
            self._yt_reconcile_retry_at = now_ts + YOUTUBE_RECONCILE_INTERVAL
            return changed
        if not isinstance(videos, list):
            log.warning("유튜브 최근 영상 응답 형식 오류: %r", type(videos).__name__)
            self._yt_reconcile_retry_at = now_ts + YOUTUBE_RECONCILE_INTERVAL
            return changed
        parsed_videos: list[tuple[float, dict[str, Any]]] = []
        for v in videos:
            if not isinstance(v, dict):
                log.warning("유튜브 최근 영상 항목 형식 오류: %r", v)
                self._yt_reconcile_retry_at = now_ts + YOUTUBE_RECONCILE_INTERVAL
                return changed
            vid = v.get("id")
            pub = self._published_timestamp(v)
            title = v.get("title")
            if not isinstance(vid, str) or not vid.strip() or pub is None or not isinstance(title, str):
                log.warning("유튜브 최근 영상 필수 항목 누락/형식 오류: %r", v)
                self._yt_reconcile_retry_at = now_ts + YOUTUBE_RECONCILE_INTERVAL
                return changed
            parsed_videos.append((pub, v))

        done_video_ids: set[str] = {
            st["video_id"] for st in states.values()
            if isinstance(st, dict) and st.get("state") == "done"
            and isinstance(st.get("video_id"), str) and st["video_id"]
        }
        uncertain_jobs.sort(key=lambda x: (x[0], x[1]))
        active: list[tuple[float, int, dict[str, Any], str]] = []
        for started_at, job_id, st in uncertain_jobs:
            job = db.get_job(self.conn, job_id) or {}
            cp = job.get("checkpoint") or {}
            try:
                content = MasterContent.model_validate(cp["content"]["content"])
                post_url = st.get("post_url") or job.get("post_url") or ""
                expected_title = self._norm_title(build_upload_kit(content, post_url).title)
            except Exception as exc:  # noqa: BLE001
                log.warning("작업 %s번 유튜브 업로드 제목 확인 실패: %s", job_id, exc)
                expected_title = ""
            active.append((started_at, job_id, st, expected_title))

        # 각 실패 작업에 맞는 영상과, 각 영상에 맞는 실패 작업을 모두 구해 1대1로 정확히 맞을 때만 done
        job_matches: dict[int, list[tuple[float, dict[str, Any]]]] = {}
        video_to_jobs: dict[str, list[int]] = {}
        for started_at, job_id, _, expected_title in active:
            cutoff = started_at - YOUTUBE_CLOCK_SKEW_SECONDS
            matches = [
                (pub, v) for pub, v in parsed_videos
                if expected_title and pub >= cutoff
                and v["id"] not in done_video_ids
                and self._norm_title(v["title"]) == expected_title
            ]
            job_matches[job_id] = matches
            for _, v in matches:
                video_to_jobs.setdefault(v["id"], []).append(job_id)

        still_pending = False
        for started_at, job_id, st, _ in active:
            matches = job_matches[job_id]
            if len(matches) == 1 and len(video_to_jobs[matches[0][1]["id"]]) == 1:
                pub, vid_item = matches[0]
                vid = vid_item["id"]
                url = shorts_url(vid)
                new_state = {
                    "state": "done",
                    "started_at": st["started_at"],
                    "video_id": vid,
                    "url": url,
                    "at": int(pub),
                }
                try:
                    saved = db.save_youtube_if(self.conn, job_id, st, new_state)
                except Exception:  # noqa: BLE001
                    log.exception("작업 %s번 유튜브 완료 확인 저장 실패", job_id)
                    saved = False
                if saved:
                    done_video_ids.add(vid)
                    changed.append(job_id)
                    log.info("작업 %s번 유튜브 업로드 완료 확인: %s", job_id, url)
                    self._send_youtube_notice(job_id, f"지난번 실패했던 유튜브 쇼츠가 실제로 올라간 것을 확인했습니다: {url}")
                else:
                    still_pending = True
                continue
            # 실패를 기록한 시각부터 잰다: 오래 꺼져 있다 다시 켜진 경우에도 2시간은 확인한다
            if now_ts - float(st.get("at") or started_at) < YOUTUBE_RECONCILE_UNCERTAIN_MAX:
                still_pending = True
                continue
            try:
                saved = db.save_youtube_if(self.conn, job_id, st, {**st, "reconciled": True})
            except Exception:  # noqa: BLE001
                log.exception("작업 %s번 유튜브 불확실 실패 포기 저장 실패", job_id)
                saved = False
            if saved:
                changed.append(job_id)
                log.info("작업 %s번 유튜브 업로드 여부 미확인(2시간 경과) — 재시도 없이 포기", job_id)
                self._send_youtube_notice(
                    job_id,
                    "올라갔는지 확실하지 않아 중복을 막기 위해 다시 올리지 않고 다음 쇼츠로 넘어갑니다.",
                )
            else:
                still_pending = True

        self._yt_reconcile_retry_at = now_ts + YOUTUBE_RECONCILE_INTERVAL if still_pending else 0.0
        return changed

    # ---------- 네이버 클립 ----------
    def _queue_clip(self, job_id: int, job: dict[str, Any], mismatch: str | None, post_url: str) -> str:
        """클립 자동 업로드가 켜져 있고 숫자가 실제로 다르지 않으면 올릴 차례로 기록한다. 영상 설명에 붙일 한 줄을 돌려준다.
        이미 기록이 있으면(안내를 다시 보내는 경우) 새로 기록하지 않는다(중복 업로드 방지)."""
        if getattr(self.svc, "clip", None) is None:
            return ""
        state = ((job.get("checkpoint") or {}).get("clip") or {}).get("state")
        if state:     # 안내를 다시 보내는 경우: 새로 기록하지 않고 지금 상태만 알린다
            return {"queued": "네이버 클립은 정해진 간격에 맞춰 자동으로 올릴 차례를 기다리는 중입니다(직접 올리지 마세요).",
                    "drafted": "네이버 클립 초안은 이미 만들어 두었습니다. 클립 크리에이터스 > 콘텐츠에서 초안을 열어 [등록]만 눌러 주세요.",
                    "done": "네이버 클립에는 이미 자동으로 올렸습니다.",
                    "skipped": "이 쇼츠는 네이버 클립에 자동으로 올리지 않고 건너뛰었습니다.",
                    }.get(state, "지난번 네이버 클립 자동 업로드가 끝나지 않아 이 쇼츠는 건너뛰었습니다.")
        if mismatch:
            return f"네이버 클립은 숫자가 달라 자동으로 건너뛰었습니다({mismatch})"
        try:
            db.save_checkpoint(self.conn, job_id, "clip", {"state": "queued", "post_url": post_url, "at": int(time.time())})
        except Exception as exc:  # noqa: BLE001 - 기록 없이 올리면 중복될 수 있어 건너뜀
            log.warning("작업 %s번 클립 업로드 기록 실패: %s", job_id, exc)
            return "네이버 클립 자동 업로드 대기열에 넣지 못해 이 쇼츠는 건너뛰었습니다."
        log.info("작업 %s번 네이버 클립 올릴 차례로 기록", job_id)
        return ("네이버 클립은 정해진 간격에 맞춰 자동으로 초안을 만들어 알려 드립니다(지금 직접 올리지 마세요)."
                if self.svc.clip.settings.mode != "full" else
                "네이버 클립은 정해진 간격에 맞춰 자동으로 올리고 알려 드립니다(지금 직접 올리지 마세요).")

    def next_clip_job(self, now: float | None = None) -> int | None:
        s = self.svc.settings
        return pick_next_upload(db.clip_states(self.conn), now or time.time(),
                                s.clip_daily_max, s.clip_min_gap_hours * 3600)

    def finish_clip(self, job_id: int) -> str | None:
        """올릴 차례('queued')인 작업의 쇼츠를 네이버 클립에 올리고 결과를 알린다. 결과 상태를 돌려준다.
        - 올리기 직전 글과 숫자를 다시 대조한다. 글을 못 읽으면(None) queued로 둔 채 24시간 넘게 실패할 때만 skipped.
        - 시작 전에 'uploading'을 남긴다. 에이서 연결 실패(ClipConnectError, 네이버 화면을 열기 전)만
          'queued'로 되돌려 자동 재시도하고, 그 밖의 실패는 자동 재시도하지 않는다(초안이 생겼을 수 있어 중복 방지).
        - 장부 기록이 실패하면 예외를 그대로 올린다('queued'면 잠시 뒤 다시 판단, 'uploading'이면 재시작 때 정리)."""
        job = db.get_job(self.conn, job_id) or {}
        cp = job.get("checkpoint") or {}
        state = cp.get("clip") or {}
        if state.get("state") != "queued":
            return None
        post_url = state.get("post_url") or job.get("post_url") or ""
        try:
            content = MasterContent.model_validate(cp["content"]["content"])
            kit = build_upload_kit(content, post_url)
            video = Path(cp["video"]["path"])
            if not video.exists():
                raise FileNotFoundError(video.name)
        except Exception as exc:  # noqa: BLE001
            log.exception("작업 %s번 클립 업로드 준비 실패", job_id)
            return self._end_clip(job_id, state, "skipped",
                                  f"네이버 클립 자동 업로드를 준비하지 못했습니다({exc.__class__.__name__}). "
                                  "이 쇼츠는 건너뛰고 다음 쇼츠로 넘어갑니다.")
        mismatch = self.shorts_number_check(content, job.get("post_id"), strict=True)
        if mismatch is None:
            now = time.time()
            first_failed = state.get("check_failed_at")
            if first_failed is None or now - float(first_failed) < CHECK_FAIL_GIVE_UP_SECONDS:
                first_ts = int(now) if first_failed is None else first_failed
                db.save_checkpoint(self.conn, job_id, "clip",
                                   {**state, "check_failed_at": first_ts,
                                    "check_retry_after": int(now) + CHECK_FAIL_RETRY_SECONDS})
                return "queued"
            return self._end_clip(job_id, state, "skipped",
                                  "24시간 넘게 글을 읽지 못해 숫자를 확인하지 못했습니다. "
                                  "이 쇼츠는 건너뛰고 다음 쇼츠로 넘어갑니다.")
        if mismatch:
            clean = {k: v for k, v in state.items() if k not in ("check_failed_at", "check_retry_after")}
            return self._end_clip(job_id, clean, "skipped",
                                  f"올리기 직전 확인에서 글과 숫자가 다릅니다({mismatch}). "
                                  "이 쇼츠는 건너뛰고 다음 쇼츠로 넘어갑니다.")
        due = self._deadline_expired(job, content)
        if due is not None:
            clean = {k: v for k, v in state.items() if k not in ("check_failed_at", "check_retry_after")}
            reason = f"신청 마감({due.month}월 {due.day}일)이 지나 네이버 클립에 올리지 않았습니다."
            ended = self._end_clip(job_id, clean, "skipped", reason, notify=False)
            topic = job.get("topic") or content.title or f"작업 {job_id}"
            digest.add(
                self.svc.settings.data_dir,
                f"작업 {job_id}번 '{topic}': 신청 마감({due.month}월 {due.day}일)이 지나 네이버 클립에 올리지 않았습니다",
            )
            return ended
        started = int(time.time())
        queued_at = state["at"] if state.get("at") is not None else started
        clean = {k: v for k, v in state.items() if k not in ("check_failed_at", "check_retry_after")}
        db.save_checkpoint(self.conn, job_id, "clip", {**clean, "state": "uploading", "started_at": started, "at": started})
        state = {**clean, "started_at": started}
        shot = job_dir(self.svc.settings, job_id) / "clip_form.png"
        try:
            result = self.svc.clip.upload(video, kit.clip_text, shot)
        except ClipConnectError as exc:
            log.warning("작업 %s번 클립: 에이서 연결 실패(%s) — %s분 뒤 재시도",
                        job_id, exc, CLIP_CONNECT_RETRY_SECONDS // 60)
            now = int(time.time())
            today = datetime.fromtimestamp(now, KST).strftime("%Y-%m-%d")
            need_notice = state.get("connect_noted") != today
            requeued = {
                "state": "queued",
                "post_url": post_url,
                "at": queued_at,
                "retry_after": now + CLIP_CONNECT_RETRY_SECONDS,
                "connect_noted": today,
            }
            try:
                db.save_checkpoint(self.conn, job_id, "clip", requeued)
            except Exception:  # noqa: BLE001 - uploading으로 남고 재시작 때 recover_clip_uploads가 처리
                log.exception("작업 %s번 클립 연결 실패 대기열 복귀 기록 실패", job_id)
                raise
            if need_notice:
                detail = str(exc)[:200] or exc.__class__.__name__
                self._clip_notice(
                    job_id,
                    f"[작업 {job_id}] 에이서에 연결이 안 돼 네이버 클립을 아직 못 올렸습니다({detail}).\n"
                    "네이버에는 아무것도 올라가지 않았습니다. 대기열에 그대로 남아 "
                    f"{CLIP_CONNECT_RETRY_SECONDS // 60}분 뒤부터 자동으로 다시 시도하니 직접 올리지 마세요.",
                )
            return "queued"
        except ClipLoginRequired as exc:
            log.warning("작업 %s번 클립: 로그인 필요(sent=%s): %s", job_id, exc.sent, exc)
            if not exc.sent:
                requeued = {
                    "state": "queued",
                    "post_url": post_url,
                    "at": queued_at,
                }
                if clean.get("not_before") is not None:
                    requeued["not_before"] = clean["not_before"]
                try:
                    db.save_checkpoint(self.conn, job_id, "clip", requeued)
                except Exception:  # noqa: BLE001 - uploading으로 남고 재시작 때 recover_clip_uploads가 처리
                    log.exception("작업 %s번 클립 로그인 풀림 대기열 복귀 기록 실패", job_id)
                    raise
                login_watch.mark_expired(self.svc.settings.data_dir, "clip", self.svc.telegram.send_text)
                return "queued"
            ended = self._end_clip(job_id, state, "failed",
                                   "영상을 보낸 뒤 네이버 로그인이 풀려 중복을 막으려고 다시 올리지 않습니다.", notify=False)
            digest.add(self.svc.settings.data_dir,
                       f"작업 {job_id}번: 영상을 보낸 뒤 네이버 로그인이 풀려, 중복을 막으려고 클립에 다시 올리지 않습니다")
            # 풀림 안내는 login_watch가 보낸다(전송에 실패하면 다음 확인 때 다시 보냄)
            login_watch.mark_expired(self.svc.settings.data_dir, "clip", self.svc.telegram.send_text)
            return ended
        except Exception as exc:  # noqa: BLE001 - 연결 실패 외에는 다시 올리지 않고 건너뜀
            log.warning("작업 %s번 클립 자동 업로드 실패: %s", job_id, exc)
            return self._end_clip(job_id, state, "failed",
                                  f"네이버 클립 자동 업로드 실패({str(exc)[:300]}). "
                                  "중복을 막기 위해 다시 올리지 않고 이 쇼츠는 건너뛰고 다음 쇼츠로 넘어갑니다.")
        clean = {k: v for k, v in state.items() if k not in ("retry_after", "connect_noted")}
        new = {**clean, "state": result.state, "draft_url": result.draft_url, "at": int(time.time())}
        try:
            db.save_checkpoint(self.conn, job_id, "clip", new)
        except Exception:  # noqa: BLE001 - 'uploading'으로 남으면 다시 올리지 않음
            log.exception("작업 %s번 클립 결과 기록 실패", job_id)
        if result.state == "drafted":
            text = (f"[작업 {job_id}] 네이버 클립 초안을 만들었습니다(설명·카테고리·AI 활용 표시까지 채워 임시저장).\n"
                    f"화면을 확인하고 클립 크리에이터스 > 콘텐츠에서 초안을 열어 [등록]을 눌러 주세요: {result.draft_url}")
        else:
            text = f"[작업 {job_id}] 네이버 클립을 자동으로 올렸습니다. 클립 크리에이터스 > 콘텐츠에서 확인할 수 있습니다."
        log.info("작업 %s번 네이버 클립: %s", job_id, result.state)
        self._clip_notice(job_id, text, result.screenshot)
        return result.state

    def _upload_notice(self, job_id: int, label: str, text: str, screenshot: Path | None = None) -> None:
        """업로드 결과 안내. 장부는 이미 끝난 상태라 다시 보낼 기회가 없으니, 실패하면 재시도하고 예외는 삼킨다."""
        for attempt in range(3):
            try:
                with _BOTTOM_LOCK:
                    if attempt == 0 and screenshot and screenshot.exists():
                        self.svc.telegram.send_document(screenshot, text)
                    else:
                        self.svc.telegram.send_text(text)
                return
            except Exception:  # noqa: BLE001
                log.exception("작업 %s번 %s 안내 전송 실패(%s번째)", job_id, label, attempt + 1)
                if attempt == 1:
                    time.sleep(30)

    def _clip_notice(self, job_id: int, text: str, screenshot: Path | None = None) -> None:
        """클립 결과 안내(화면 전송 실패 시 글로, 그것도 실패하면 잠시 뒤 재시도)."""
        self._upload_notice(job_id, "클립", text, screenshot)

    def recover_clip_uploads(self) -> list[int]:
        """'uploading'으로 남은 작업(업로드 도중 실행기가 멈춤)을 실패로 바꾸고 알린다.
        클립 업로드는 이 스레드 하나만 하므로, 스레드가 시작할 때 남아 있는 'uploading'은 모두 멈춘 것이다."""
        fixed = []
        for job_id, state in db.clip_states(self.conn).items():
            if not isinstance(state, dict) or state.get("state") != "uploading":
                continue
            try:
                self._end_clip(job_id, state, "failed",
                               "네이버 클립 자동 업로드 도중 실행기가 다시 시작됐습니다. "
                               "중복을 막기 위해 다시 올리지 않고 이 쇼츠는 건너뛰고 다음 쇼츠로 넘어갑니다.")
            except Exception:  # noqa: BLE001 - 한 건 기록 실패가 나머지 정리를 막지 않게(다음 재시작 때 다시)
                log.exception("작업 %s번 클립 중단 정리 실패", job_id)
                continue
            fixed.append(job_id)
        return fixed

    def _end_clip(self, job_id: int, state: dict[str, Any], end: str, message: str,
                  notify: bool = True) -> str:
        """자동 업로드를 끝낸 기록(skipped/failed)을 남긴 뒤 안내한다. 기록 실패는 그대로 올린다
        ('queued'면 잠시 뒤 다시 판단, 'uploading'이면 다시 올리지 않음)."""
        clean = {k: v for k, v in state.items() if k not in ("retry_after", "connect_noted")}
        try:
            db.save_checkpoint(self.conn, job_id, "clip", {**clean, "state": end, "reason": message[:300],
                                                           "at": int(time.time())})
        except Exception:  # noqa: BLE001
            log.exception("작업 %s번 클립 기록 실패", job_id)
            if notify and state.get("started_at"):
                self._clip_notice(job_id, f"[작업 {job_id}] {message}")
            raise
        if notify:
            self._clip_notice(job_id, f"[작업 {job_id}] {message}")
        return end

    def _skip_upload(self, job_id: int, state: dict[str, Any], message: str,
                     clear_check_failed: bool = False, notify: bool = True) -> bool:
        """자동 업로드를 건너뛰기로 기록한 뒤 짧게 알린다. 포기 기록('skipped')을 남긴 뒤에만 알린다."""
        if pick_queued_upload(db.youtube_states(self.conn), time.time(), KST) != job_id:
            log.info("작업 %s번 유튜브 건너뜀 직전 대기열 순서가 바뀌어 건너뛰지 않음", job_id)
            return False
        base = ({k: v for k, v in state.items() if k not in ("check_failed_at", "check_retry_after")}
                if clear_check_failed else state)
        try:
            saved = db.save_youtube_if(self.conn, job_id, state, {**base, "state": "skipped", "reason": message[:300],
                                                                  "at": int(time.time())})
        except Exception:  # noqa: BLE001 - 'queued'로 남아 업로드 스레드가 다음 확인 때 다시 판단
            log.exception("작업 %s번 유튜브 건너뜀 기록 실패", job_id)
            raise
        if not saved:
            log.info("작업 %s번 유튜브 상태가 바뀌어 건너뜀을 기록하지 않음", job_id)
            return False
        if notify:
            self._send_youtube_notice(job_id, message)
        return True

    def recheck_news_gate(self, job: dict[str, Any]) -> dict[str, Any]:
        """뉴스 주제 글의 판정이 오늘 것이 아니면 다시 확인해 저장한다(아침 자동 발행 직전).
        실패하면 원래 작업을 돌려준다(news_gate.hold가 오늘 판정이 아닌 글을 보류로 본다)."""
        cp = job.get("checkpoint") or {}
        if not news_gate.origin(cp) or not news_gate.stale(cp.get("news_gate")):
            return job
        nonce = (cp.get("approval") or {}).get("nonce")
        try:
            gate = news_gate.evaluate(self.conn, job["topic"], cp, self.news_checker)
            now = db.get_job(self.conn, job["id"])
            # AI 확인(수십 초) 사이에 다시 만들기·취소 등으로 글이 바뀌었으면 늦은 판정을 버린다(되살리면 새 글에 낡은 판정)
            if not now or now["status"] != "awaiting_approval" \
                    or ((now.get("checkpoint") or {}).get("approval") or {}).get("nonce") != nonce:
                log.info("작업 %s번 뉴스 주제 재확인 중 글이 바뀌어 판정을 버림", job["id"])
                return now or job
            db.save_checkpoint(self.conn, job["id"], "news_gate", gate)
            log.info("작업 %s번 뉴스 주제 조건 다시 확인: %s", job["id"], "통과" if gate["ok"] else gate["reasons"])
            if (cp.get("news_gate") or {}).get("ok") and not gate["ok"] and not self_fix.applies(now):   # 통과였던 글이 오늘 막힘 → 한 번만 알림
                self._notify(f"[자동 발행 보류] 작업 {job['id']}번 {job['topic']}\n{news_gate.approval_line(gate)}\n"
                             "내용을 확인하고 고치거나 직접 [발행]을 눌러 주세요.")
        except Exception:  # noqa: BLE001
            log.exception("작업 %s번 뉴스 주제 조건 다시 확인 실패", job["id"])
            return job
        return db.get_job(self.conn, job["id"]) or job

    def remember_news_seed(self, job: dict[str, Any]) -> None:
        """발행된 뉴스 제도를 주제 기본 목록(data/topic_seeds_news.txt)에 더한다. 실패해도 발행에는 영향 없음."""
        try:
            if news_gate.remember_published(topic_service.news_seeds_path(self.svc.settings), job):
                log.info("작업 %s번 뉴스 제도를 기본 목록에 더함", job["id"])
        except Exception:  # noqa: BLE001
            log.exception("작업 %s번 뉴스 제도 목록 추가 실패", job["id"])

    def reconcile_publishing(self, older_than_seconds: int = 180) -> list[int]:
        """'발행 중'으로 오래 멈춘 작업을 워드프레스 실제 상태와 맞춘다(버튼 수신 스레드에서 주기적으로)."""
        fixed = []
        for job in db.stale_publishing(self.conn, older_than_seconds):
            try:
                target = refresh.target_of(job)
                if target:
                    post = self.svc.wp.refresh_applied(job["id"], target["post_id"])
                    if post:   # 이미 반영됨(승인된 작업) → 남은 임시 글만 정리
                        post = self.svc.wp.apply_refresh(job["id"], job["post_id"], target["post_id"])
                else:
                    post = self.svc.wp.get_post(job["post_id"])
                if post and post.status == "publish":
                    db.mark_published(self.conn, job["id"], job["post_id"] if target else post.id, post.link)
                    self.remember_news_seed(job)
                    if not self.send_upload_kit(job["id"], post.link):
                        self.offer_next(job["id"], "다음 승인 대기 글로 넘어가려면 아래 버튼을 누르세요.")
                else:
                    db.set_status(self.conn, job["id"], "awaiting_approval")
                fixed.append(job["id"])
            except Exception:  # noqa: BLE001
                log.exception("작업 %s번 발행 상태 맞추기 실패", job["id"])
        return fixed

    def poll_once(self, offset: int | None, wait: int = POLL_WAIT_SECONDS) -> int | None:
        decisions, next_offset = self.svc.telegram.poll_decisions(offset, wait_seconds=wait)
        for d in decisions:
            _BOTTOM_LOCK.acquire()
            try:
                if isinstance(d, RefreshCommand):
                    note = self.handle_refresh(d)
                elif isinstance(d, NextAction):
                    note = self.handle_next(d)
                elif isinstance(d, TopicAction):
                    note = self.handle_topic(d)
                elif isinstance(d, StaleAction):
                    note = self.handle_stale(d)
                elif isinstance(d, CreditAction):
                    note = self.handle_credit(d)
                else:
                    note = self.handle_decision(d)
            except Exception as exc:  # noqa: BLE001 - 버튼 하나의 실패가 수신을 멈추지 않게
                log.exception("버튼 처리 실패")
                note = f"처리 중 오류: {exc.__class__.__name__}"
            finally:
                _BOTTOM_LOCK.release()
            try:   # 화면 안내 실패가 이미 처리한 결정의 offset 저장을 막지 않게
                self.svc.telegram.answer(d.callback_id, f"[{NAMES.get(d.action, d.action)}] {note}")
            except Exception as exc:  # noqa: BLE001
                log.warning("버튼 화면 안내 실패: %s", exc)
        return next_offset


# ---------- 상시 실행 ----------

def _load_offset(path: Path) -> int | None:
    try:
        return int(json.loads(path.read_text())["offset"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _save_offset(path: Path, offset: int | None) -> None:
    if offset is None:
        return
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"offset": offset}))
    tmp.replace(path)


@contextmanager
def single_instance(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("실행기가 이미 돌고 있습니다(중복 실행 방지)") from None
        yield


def run_forever(services: Services, stop: threading.Event | None = None) -> None:
    """작업 처리(본 스레드)와 버튼 수신(별도 스레드)을 함께 돌린다. Ctrl+C·종료 신호로 멈춘다."""
    stop = stop or threading.Event()
    settings = services.settings
    with single_instance(settings.data_dir / ".worker.lock"):
        main_conn = db.connect(settings.db_path)
        recovered = db.recover_interrupted(main_conn)
        if recovered:
            log.info("멈춰 있던 작업 되돌림: %s", recovered)
        offset_file = settings.data_dir / "telegram_offset.json"

        def listen() -> None:
            conn = db.connect(settings.db_path)
            orch = Orchestrator(conn, services)
            offset = _load_offset(offset_file)
            while not stop.is_set():
                try:
                    with _BOTTOM_LOCK:                # 발행 확인 뒤 업로드 안내를 잇달아 보내는 중 버튼이 끼지 않게
                        orch.reconcile_publishing()
                    new = orch.poll_once(offset)
                    if new != offset:
                        _save_offset(offset_file, new)    # 결정을 처리한 뒤에 저장
                        offset = new
                except TelegramError as exc:
                    log.warning("텔레그램 수신 오류: %s", exc)
                    stop.wait(10)
                except Exception:  # noqa: BLE001
                    log.exception("버튼 수신 스레드 오류")
                    stop.wait(10)

        listener = threading.Thread(target=listen, name="telegram-listener", daemon=True)

        if services.youtube is not None:
            def youtube_upload() -> None:
                """유튜브 업로드 전담. 장부의 'queued'를 하루 횟수·간격·시간대·공개 확인에 맞춰 하나씩 처리."""
                conn = None
                while not stop.is_set():
                    try:
                        conn = db.connect(settings.db_path)
                        break
                    except Exception:  # noqa: BLE001 - 시작 때 DB 잠김 등: 스레드가 죽지 않게 재시도
                        log.exception("유튜브 업로드 스레드 DB 연결 실패(%s초 뒤 재시도)", YOUTUBE_DB_RETRY_SECONDS)
                        stop.wait(YOUTUBE_DB_RETRY_SECONDS)
                if conn is None:
                    return
                try:
                    orch = Orchestrator(conn, services)
                    try:
                        orch.recover_youtube_uploads()
                    except Exception:  # noqa: BLE001
                        log.exception("멈춘 유튜브 업로드 정리 실패")
                    while not stop.is_set():
                        orch.youtube_upload_step()
                        stop.wait(YOUTUBE_CHECK_SECONDS)
                finally:
                    conn.close()

            threading.Thread(target=youtube_upload, name="youtube-upload", daemon=True).start()

        if services.clip is not None:
            def clip_upload() -> None:
                """네이버 클립 업로드 전담. 장부의 'queued'를 하루 횟수·간격·시간대에 맞춰 하나씩 처리(clip_upload.pick_next)."""
                orch = Orchestrator(db.connect(settings.db_path), services)
                try:
                    orch.recover_clip_uploads()
                except Exception:  # noqa: BLE001
                    log.exception("멈춘 네이버 클립 업로드 정리 실패")
                while not stop.is_set():
                    orch.clip_upload_step()
                    stop.wait(CLIP_CHECK_SECONDS)

            threading.Thread(target=clip_upload, name="clip-upload", daemon=True).start()
        listener.start()
        credit = credit_gate.CreditGate(settings.data_dir, settings.credit_gate)

        def credit_check() -> None:
            """한 시간마다 무료 크레딧 잔액 확인. 바닥이면 묻고, 새 크레딧이 들어오면 다시 시작(credit_gate)."""
            conn = db.connect(settings.db_path)
            deps = credit_gate.Deps(credit, settings.gemini_monthly_credit_usd, services.telegram,
                                    awaiting=lambda: len(db.list_jobs(conn, status="awaiting_approval", limit=500)),
                                    probe=getattr(services.generator, "probe", None))
            while not stop.is_set():          # 켜지자마자 한 번 확인
                try:
                    note = credit_gate.check(deps)
                    if note:
                        log.info("%s", note)
                except Exception:  # noqa: BLE001
                    log.exception("크레딧 확인 오류")
                stop.wait(credit_gate.CHECK_SECONDS)

        if settings.credit_gate:
            threading.Thread(target=credit_check, name="credit-check", daemon=True).start()

        def weekly_topics() -> None:
            """주 1회 블로그 주제 후보(월요일 오전, 한국 시간)와 주제 자동 등록. 실패해도 글 작성·승인 버튼과 무관."""
            deps = topic_service.TopicDeps(settings, services.search, services.generator, services.telegram)
            while not stop.wait(topic_service.CHECK_SECONDS):
                if not credit.allows():           # 무료 크레딧 바닥: 주제 찾기도 Gemini를 씀
                    continue
                try:
                    note = topic_service.run_weekly_if_due(deps)
                    if note:
                        log.info("주간 주제 후보: %s", note)
                except Exception:  # noqa: BLE001
                    log.exception("주간 주제 후보 확인 오류")
                if not credit.allows():           # 주간 후보를 만드는 사이 바닥으로 바뀌었을 수 있음
                    continue
                try:   # 대기 글이 줄면 회차(오전 9시·오후 3시)마다 자동 등록
                    note = topic_service.auto_register_if_due(deps)
                    if note:
                        log.info("주제 자동 등록: %s", note)
                except Exception:  # noqa: BLE001
                    log.exception("주제 자동 등록 확인 오류")

        threading.Thread(target=weekly_topics, name="topic-weekly", daemon=True).start()

        def daily_publish() -> None:
            """매일 오전 8시 가장 오래된 승인 대기 글 자동 발행. 실패하면 1분 뒤 다시 확인."""
            guard = DailyGuard(Orchestrator(db.connect(settings.db_path), services),
                               settings.data_dir / "daily_guard.json")
            while not stop.is_set():          # 켜지자마자 한 번 확인(자정 직전 재시작에도 놓치지 않게)
                try:
                    with _BOTTOM_LOCK:            # 자동 발행 알림을 잇달아 보내는 중 버튼이 끼지 않게
                        note = guard.run_if_due()
                        refreshed = guard.apply_refreshes()
                        sent_digest = digest.send_if_due(settings.data_dir, services.telegram.send_text)
                    if note:
                        log.info("오늘의 발행: %s", note)
                    if refreshed:
                        log.info("%s", refreshed)
                    if sent_digest:
                        log.info("하루 요약 전송")
                except Exception:  # noqa: BLE001
                    log.exception("오늘의 발행 확인 오류")
                stop.wait(daily_guard.CHECK_SECONDS)

        threading.Thread(target=daily_publish, name="daily-publish", daemon=True).start()

        def bottom_keeper() -> None:
            """대화방 맨 아래에 다음 글 버튼이 없으면 붙인다(새 승인 요청·알림 뒤로 밀리지 않게, 5초마다 확인)."""
            orch = Orchestrator(db.connect(settings.db_path), services)
            while not stop.wait(BOTTOM_CHECK_SECONDS):
                orch.keep_next_at_bottom()            # 실패는 안에서 기록만

        threading.Thread(target=bottom_keeper, name="bottom-next", daemon=True).start()

        def freshness_check() -> None:
            """하루 한 번(오전 10시 이후) 발행된 글의 '다시 볼 날짜'를 정하고 지난 글을 알린다. 글은 고치지 않는다."""
            deps = freshness.Deps(services.wp, services.generator, services.telegram, settings.data_dir)
            while not stop.wait(freshness.CHECK_SECONDS):
                if not credit.allows():
                    continue
                try:
                    note = freshness.run_if_due(deps)
                    if note:
                        log.info("글 점검: %s", note)
                except Exception:  # noqa: BLE001
                    log.exception("글 점검 오류")

        threading.Thread(target=freshness_check, name="freshness", daemon=True).start()

        if (settings.google_service_account_file or "").strip():
            def index_request_check() -> None:
                """하루 한 번(오전 9시 이후) 구글에 아직 색인되지 않은 글 목록을 텔레그램으로 보낸다."""
                deps = index_requests.Deps(services.wp, services.telegram, settings)
                while not stop.wait(index_requests.CHECK_SECONDS):
                    try:
                        note = index_requests.run_if_due(deps)
                        if note:
                            log.info("구글 색인 요청: %s", note)
                    except Exception:  # noqa: BLE001
                        log.exception("구글 색인 요청 오류")

            threading.Thread(target=index_request_check, name="index-requests", daemon=True).start()

        def source_check() -> None:
            """하루 한 번(오후 2시 이후) 발행 글의 근거 공식 페이지를 다시 읽어 글에 영향 있는 변화를 알린다."""
            deps = source_watch.Deps(services.wp, services.generator, services.telegram, settings.data_dir,
                                     lambda: db.connect(settings.db_path))
            while not stop.wait(source_watch.CHECK_SECONDS):
                if not credit.allows():
                    continue
                try:
                    note = source_watch.run_if_due(deps)
                    if note:
                        log.info("근거 페이지 감시: %s", note)
                except Exception:  # noqa: BLE001
                    log.exception("근거 페이지 감시 오류")

        threading.Thread(target=source_check, name="source-watch", daemon=True).start()

        def relay_check() -> None:
            """10분마다 한국 통로(에이서 경유)를 확인해 1시간 넘게 끊기면 알리고, 다시 이어지면 알린다."""
            deps = relay_watch.Deps(services.telegram, settings.data_dir)
            while not stop.wait(relay_watch.CHECK_SECONDS):
                try:
                    note = relay_watch.check(deps)
                    if note:
                        log.info("한국 통로: %s", note.splitlines()[0])
                except Exception:  # noqa: BLE001
                    log.exception("한국 통로 확인 오류")

        threading.Thread(target=relay_check, name="relay-watch", daemon=True).start()
        worker = Orchestrator(main_conn, services)
        log.info("실행기 시작")
        try:
            while not stop.is_set():
                try:
                    if worker.run_once() is None:
                        stop.wait(IDLE_SECONDS)
                except Exception:  # noqa: BLE001 - 장부 일시 오류 등: 실행기는 멈추지 않고 잠시 뒤 다시
                    log.exception("작업 처리 루프 오류, 30초 뒤 다시 시도")
                    stop.wait(30)
        except KeyboardInterrupt:
            log.info("종료 요청")
        finally:
            stop.set()
            listener.join(timeout=POLL_WAIT_SECONDS + 20)
            log.info("실행기 종료")
