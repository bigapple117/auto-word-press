from dataclasses import dataclass
from pathlib import Path

import sqlite3
import pytest

from src import db
from src.ai_generator import GenerationResult
from src.config import Settings
from src.content_schema import MasterContent
from src.orchestrator import Orchestrator
from src.pipeline import Services
from src.source_fetcher import Source
from src.telegram_notifier import ApprovalRequest, Decision, NextAction
from src.wp_client import WPMedia, WPPost
from tests.test_content import good_data


@dataclass
class Hit:
    published: str
    title: str
    url: str


class FakeSearch:
    def news(self, topic, display=5):
        return [Hit("Mon, 02 Nov 2026 07:50", "근로장려금 기한 후 신청", "https://news/1")]


class FakeGenerator:
    def __init__(self):
        self.calls = 0

    model = "gemini-3.8-flash"

    def generate(self, topic, sources, seconds, news=(), checks=(), recent_titles=(), keep_title=None):
        self.calls += 1
        self.title_args = (list(recent_titles), keep_title)
        self.last_checks = list(checks)
        return GenerationResult(MasterContent.model_validate(good_data()), self.model, 1, ["경고 하나"])

    def review(self, topic, sources, seconds, result):
        return GenerationResult(result.content, result.model, result.attempts, result.warnings, ["표 하나 고침"])

    hold_topics: set = set()           # 사실 확인에서 근거 못 찾은 문장이 남는 주제(자동 발행 보류)

    def polish_shorts_title(self, result):
        return result

    def fact_check(self, topic, sources, seconds, result):
        from src.ai_generator import FactReport
        hold = topic in self.hold_topics
        warnings = list(result.warnings) + (["사실 확인: 자료에서 근거를 못 찾음: '문장'"] if hold else [])
        return (GenerationResult(result.content, result.model, result.attempts, warnings, result.fixes),
                FactReport(hold=hold, remaining=["문장"] if hold else []))

    category = "tax"

    def choose_category(self, title, summary, tags, options):
        self.category_options = list(options)
        if isinstance(self.category, Exception):
            raise self.category
        return self.category


@dataclass
class Pick:
    path: Path
    kind: str = "image"
    media_id: int = 1
    credit: str = "u / Pixabay"
    page_url: str = "https://pixabay.com/p/1"


class FakePicker:
    def __init__(self, tmp):
        self.tmp = tmp

    def _file(self, name):
        from PIL import Image
        p = self.tmp / name
        if not p.exists():
            Image.new("RGB", (1600, 1000), "blue").save(p)
        return p

    def pick_blog_images(self, queries, avoid=()):
        return [Pick(self._file(f"b{i}.jpg"), media_id=i) if q else None for i, q in enumerate(queries)]

    def pick_blog_image(self, query, avoid=()):
        return Pick(self._file("extra.jpg"), media_id=99)

    def pick_scene_backgrounds(self, queries):
        return [None for _ in queries]


class FakeWP:
    def __init__(self):
        self.drafts = {}
        self.titles = {}
        self.published = []
        self.fail_publish = 0
        self.uploads = []
        self.deleted_media = []

    def get_post_title(self, post_id):
        if getattr(self, "fail_content", False):
            raise RuntimeError("제목 조회 실패 시험")
        if post_id in getattr(self, "edited_title", {}):
            return self.edited_title[post_id]
        return self.titles.get(post_id, "")

    def get_post_content(self, post_id):
        if getattr(self, "fail_content", False):
            raise RuntimeError("본문 조회 실패 시험")
        if post_id in getattr(self, "edited", {}):              # 관리자 화면에서 직접 고친 본문
            return self.edited[post_id]
        return next(html for pid, html in self.drafts.values() if pid == post_id)

    def get_post_modified(self, post_id):
        return getattr(self, "modified", {}).get(post_id, "2020-01-01T00:00:00")

    def delete_job_media(self, job_id, draft_id=None):
        self.deleted_media.append(job_id)
        return []

    def upload_media(self, path, job_id, index, alt="", caption=""):
        self.uploads.append((job_id, index))
        return WPMedia(100 + index, f"https://jalcheck.com/wp-content/uploads/jcjob-{job_id}-{index}.jpg")

    def ensure_tags(self, names):
        self.tag_names = list(names)
        return [900 + i for i, _ in enumerate(names)]

    def list_categories(self):
        return [{"id": 1, "slug": "benefits", "name": "지원금·복지", "description": "받는 지원금"},
                {"id": 48, "slug": "tax", "name": "세금·절세", "description": "내고 돌려받는 세금"}]

    def save_draft(self, job_id, title, html, slug="", excerpt="", featured_media=None, post_id=None, tags=None,
                   categories=None):
        self.last_tags = tags
        self.last_categories = categories
        pid = post_id or self.drafts.get(job_id, (500 + job_id,))[0]
        self.drafts[job_id] = (pid, html)
        self.titles[pid] = title
        return WPPost(pid, "draft", f"https://jalcheck.com/?p={pid}")

    def publish(self, job_id, post_id):
        if self.fail_publish:
            self.fail_publish -= 1
            from src.wp_client import WPError
            raise WPError("워드프레스 오류 403", 403)
        if getattr(self, "timeout_publish", 0):
            self.timeout_publish -= 1
            self.published.append((job_id, post_id))     # 실제로는 발행됐지만 응답이 끊김
            raise ConnectionError("응답 끊김")
        self.published.append((job_id, post_id))
        return WPPost(post_id, "publish", f"https://jalcheck.com/post-{post_id}/")


class FakeTG:
    def __init__(self):
        self.requests = []
        self.texts = []
        self.done = []
        self.counter = 0

    def send_approval_request(self, job_id, title, summary, edit_url, warnings=(), video_path=None, screenshots=(),
                              category="", file_ids=None, fixes=()):
        self.last_fixes = list(fixes)
        self.last_file_ids = file_ids
        if getattr(self, "fail_request", 0):
            self.fail_request -= 1
            raise RuntimeError("승인 요청 전송 실패 시험")
        self.counter += 1
        self.last_category = category
        req = ApprovalRequest(self.counter, f"{self.counter:08x}", {**(file_ids or {}), "v": f"id{self.counter}"})
        self.requests.append((job_id, req, list(warnings), video_path, list(screenshots), edit_url))
        return req

    def send_text(self, text, reply_markup=None, reply_to=None):
        if reply_to is not None and reply_to in getattr(self, "deleted", ()):
            from src.telegram_notifier import TelegramError
            raise TelegramError("텔레그램 오류 400: message to be replied not found")
        self.texts.append(text)
        self.markups = getattr(self, "markups", []) + [reply_markup]
        self.replies = getattr(self, "replies", []) + [reply_to]

    def next_markup(self, after_job_id, remaining):
        return {"next": after_job_id, "remaining": remaining}

    def bottom_lacks_next(self, settle_seconds=3):
        return getattr(self, "lacks_next", False)

    def order_markup(self, older_id, older_nonce, job_id, nonce):
        return {"older": (older_id, older_nonce), "force": (job_id, nonce)}

    def clear_buttons(self, message_id):
        self.cleared = getattr(self, "cleared", []) + [message_id]

    def send_video(self, path, caption=""):
        if getattr(self, "fail_video", False):
            raise RuntimeError("영상 전송 실패 시험")
        self.videos = getattr(self, "videos", []) + [(Path(path).name, caption)]

    def send_document(self, path, caption="", file_ids=None):
        self.documents = getattr(self, "documents", []) + [(Path(path).name, caption)]

    def mark_done(self, message_id, note):
        self.done.append((message_id, note))

    def answer(self, callback_id, text):
        pass


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr("src.audio_check.transcribe", lambda audio, run: " ".join(
        s["narration"] for s in good_data()["shorts"]["scenes"]))
    settings = Settings(data_dir=tmp_path / "data", wp_base_url="https://jalcheck.com",
                        credit_gate=False)   # 크레딧 게이트는 test_credit_gate에서 따로 시험
    calls = {"render": 0, "tts": 0}

    def synthesize(narrations, out, voice, ffmpeg, target_seconds=None):
        calls["tts"] += 1
        out.mkdir(parents=True, exist_ok=True)
        from types import SimpleNamespace
        return SimpleNamespace(audio_path=out / "n.wav", timeline_path=out / "t.json", duration=30.0, rate=0)

    def render(timeline, audio, media, out, ffmpeg, ffprobe, fonts, title=None, **style):
        calls["render"] += 1
        calls["render_style"] = style
        if calls.get("render_fail"):
            calls["render_fail"] -= 1
            raise RuntimeError("렌더링 실패 시험")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"mp4")
        from types import SimpleNamespace
        return SimpleNamespace(path=out, duration=30.6, seconds_taken=1.0)

    def fetch(urls, max_sources=4, fallback=None):
        return [Source("S1", "https://www.nts.go.kr/a", "근로장려금 소개", "자료1 " * 50),
                Source("S2", "https://www.nts.go.kr/b", "신청자격", "자료2 " * 50)], []

    def synthesize_gemini(narrations, out, api_key, model, voice, ffmpeg):
        calls["gemini"] = calls.get("gemini", 0) + 1
        from src.gemini_tts import GeminiTTSError
        raise GeminiTTSError("시험: 한도 초과")

    shots = []
    svc = Services(settings=settings, synthesize_gemini=synthesize_gemini, search=FakeSearch(), reader=None, generator=FakeGenerator(),
                   picker=FakePicker(tmp_path), wp=FakeWP(), telegram=FakeTG(), synthesize=synthesize,
                   render=render, fetch=fetch, find_urls=lambda search, topic: ["https://www.nts.go.kr/a"],
                   screenshot=lambda pid, out: shots.append(pid) or [out / f"post{pid}_mobile.png"])
    conn = db.connect(settings.db_path)
    return Orchestrator(conn, svc), svc, conn, calls


def decision(job_id, action, nonce, msg=1):
    return Decision(job_id, action, nonce, f"cb-{action}", msg)


def test_full_flow_to_approval_then_publish_once(env):
    orch, svc, conn, calls = env
    job_id = db.create_job(conn, "근로장려금 신청 자격")
    assert orch.run_once() == job_id
    job = db.get_job(conn, job_id)
    assert job["status"] == "awaiting_approval" and job["post_id"] == 500 + job_id
    assert set(job["checkpoint"]) >= {"content", "tts", "media", "video", "draft", "approval"}
    assert job["title"] == good_data()["title"] and job["video_path"].endswith("short.mp4")
    (jid, req, warnings, video, shots, edit_url) = svc.telegram.requests[0]
    assert jid == job_id and "경고 하나" in warnings and video.name == "short.mp4" and shots
    assert edit_url.endswith(f"post={500 + job_id}&action=edit")
    assert svc.wp.uploads[0] == (job_id, 0)                         # 첫 사진(대표 사진)

    assert orch.handle_decision(decision(job_id, "publish", req.nonce)) == "발행했습니다"
    assert db.get_job(conn, job_id)["status"] == "published"
    assert orch.handle_decision(decision(job_id, "publish", req.nonce)) == "이미 발행된 글입니다"
    assert svc.wp.published == [(job_id, 500 + job_id)]
    assert "발행했습니다" in svc.telegram.done[-1][1]


def test_old_or_forged_nonce_is_ignored(env):
    orch, svc, conn, _ = env
    job_id = db.create_job(conn, "주제")
    orch.run_once()
    assert "지난 승인 요청" in orch.handle_decision(decision(job_id, "publish", "deadbeef"))
    assert "지난 승인 요청" in orch.handle_decision(decision(999, "publish", "deadbeef"))
    assert svc.wp.published == []


def test_hold_then_publish_and_cancel(env):
    orch, svc, conn, _ = env
    a = db.create_job(conn, "A")
    b = db.create_job(conn, "B")
    orch.run_once()
    orch.run_once()
    na = db.get_job(conn, a)["checkpoint"]["approval"]["nonce"]
    nb = db.get_job(conn, b)["checkpoint"]["approval"]["nonce"]
    assert "보류" in orch.handle_decision(decision(a, "hold", na))
    assert db.get_job(conn, a)["status"] == "awaiting_approval"
    assert orch.handle_decision(decision(a, "publish", na)) == "발행했습니다"
    assert orch.handle_decision(decision(b, "cancel", nb)) == "취소했습니다"
    assert db.get_job(conn, b)["status"] == "canceled"
    assert "발행할 수 없는" in orch.handle_decision(decision(b, "publish", nb))


def test_failure_is_recorded_and_retry_skips_finished_steps(env):
    orch, svc, conn, calls = env
    calls["render_fail"] = 1
    job_id = db.create_job(conn, "주제")
    orch.run_once()
    job = db.get_job(conn, job_id)
    assert job["status"] == "failed" and "렌더링 실패 시험" in job["error"]
    assert "실패" in svc.telegram.texts[-1] and f"retry {job_id}" in svc.telegram.texts[-1]
    db.set_status(conn, job_id, "queued")
    orch.run_once()
    assert db.get_job(conn, job_id)["status"] == "awaiting_approval"
    assert svc.generator.calls == 1 and calls["tts"] == 1             # 글·성우는 다시 만들지 않음


def test_publish_failure_returns_to_approval_and_can_retry(env):
    orch, svc, conn, _ = env
    job_id = db.create_job(conn, "주제")
    orch.run_once()
    nonce = db.get_job(conn, job_id)["checkpoint"]["approval"]["nonce"]
    svc.wp.fail_publish = 1
    assert "실패" in orch.handle_decision(decision(job_id, "publish", nonce))
    assert db.get_job(conn, job_id)["status"] == "awaiting_approval"
    assert orch.handle_decision(decision(job_id, "publish", nonce)) == "발행했습니다"


def test_blog_only_skips_shorts(env):
    orch, svc, conn, calls = env
    job_id = db.create_job(conn, "주제", mode="blog")
    orch.run_once()
    job = db.get_job(conn, job_id)
    assert job["status"] == "awaiting_approval" and "tts" not in job["checkpoint"] and "video" not in job["checkpoint"]
    assert calls["tts"] == 0 and calls["render"] == 0 and svc.telegram.requests[0][3] is None


def test_restart_after_crash_sends_new_approval_and_old_buttons_stop_working(env):
    orch, svc, conn, _ = env
    job_id = db.create_job(conn, "주제")
    orch.run_once()
    old = db.get_job(conn, job_id)["checkpoint"]["approval"]["nonce"]
    # 승인 요청을 보내는 도중 멈췄다고 가정: 상태를 렌더링 단계로 되돌린 뒤 재시작 복구
    conn.execute("UPDATE jobs SET status='rendering' WHERE id=?", (job_id,))
    assert db.recover_interrupted(conn) == [job_id]
    orch.run_once()
    new = db.get_job(conn, job_id)["checkpoint"]["approval"]["nonce"]
    assert new != old and len(svc.wp.drafts) == 1                     # 임시 글은 그대로 하나
    assert "지난 승인 요청" in orch.handle_decision(decision(job_id, "publish", old))
    assert orch.handle_decision(decision(job_id, "publish", new)) == "발행했습니다"


def test_shorts_only_mode_fails_clearly(env):
    orch, svc, conn, _ = env
    job_id = db.create_job(conn, "주제", mode="shorts")
    orch.run_once()
    assert "아직 지원하지 않습니다" in db.get_job(conn, job_id)["error"]


def test_db_nonce_checks_are_atomic(env):
    orch, svc, conn, _ = env
    job_id = db.create_job(conn, "주제")
    orch.run_once()
    nonce = db.get_job(conn, job_id)["checkpoint"]["approval"]["nonce"]
    assert db.begin_publishing(conn, job_id, nonce="00000000") is False      # 예전 요청 번호
    assert db.cancel_if_current(conn, job_id, "00000000") is False
    assert db.get_job(conn, job_id)["status"] == "awaiting_approval"
    assert db.cancel_if_current(conn, job_id, nonce) is True
    assert db.get_job(conn, job_id)["status"] == "canceled"


def test_ledger_failure_after_publish_is_reconciled(env, monkeypatch):
    orch, svc, conn, _ = env
    job_id = db.create_job(conn, "주제")
    orch.run_once()
    nonce = db.get_job(conn, job_id)["checkpoint"]["approval"]["nonce"]
    real = db.mark_published
    monkeypatch.setattr(db, "mark_published", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db busy")))
    assert orch.handle_decision(decision(job_id, "publish", nonce)) == "발행했습니다"
    assert db.get_job(conn, job_id)["status"] == "publishing"
    monkeypatch.setattr(db, "mark_published", real)
    svc.wp.get_post = lambda pid: WPPost(pid, "publish", f"https://jalcheck.com/post-{pid}/")
    assert orch.reconcile_publishing(older_than_seconds=0) == [job_id]
    assert db.get_job(conn, job_id)["status"] == "published"


def test_stale_publishing_not_published_goes_back_to_approval(env):
    orch, svc, conn, _ = env
    job_id = db.create_job(conn, "주제")
    orch.run_once()
    nonce = db.get_job(conn, job_id)["checkpoint"]["approval"]["nonce"]
    db.begin_publishing(conn, job_id, nonce=nonce)
    svc.wp.get_post = lambda pid: WPPost(pid, "draft", "")
    assert orch.reconcile_publishing(older_than_seconds=0) == [job_id]
    assert db.get_job(conn, job_id)["status"] == "awaiting_approval"


def test_answer_failure_does_not_block_offset(env):
    orch, svc, conn, _ = env
    job_id = db.create_job(conn, "주제")
    orch.run_once()
    nonce = db.get_job(conn, job_id)["checkpoint"]["approval"]["nonce"]
    svc.telegram.poll_decisions = lambda offset, wait_seconds=25: ([decision(job_id, "hold", nonce),
                                                                    decision(job_id, "publish", nonce)], 42)

    def boom(*a):
        raise RuntimeError("answer 실패")

    svc.telegram.answer = boom
    assert orch.poll_once(None) == 42
    assert db.get_job(conn, job_id)["status"] == "published"


def test_run_once_survives_failure_recording_error(env, monkeypatch):
    orch, svc, conn, calls = env
    calls["render_fail"] = 1
    db.create_job(conn, "주제")
    real = db.set_status

    def flaky(c, job_id, status, error=None):
        if status == "failed":
            raise RuntimeError("db locked")
        return real(c, job_id, status, error)

    monkeypatch.setattr(db, "set_status", flaky)
    assert orch.run_once() is not None                                # 예외가 밖으로 새지 않음


def test_uncertain_publish_stays_publishing_and_reconciles(env):
    orch, svc, conn, _ = env
    job_id = db.create_job(conn, "주제")
    orch.run_once()
    nonce = db.get_job(conn, job_id)["checkpoint"]["approval"]["nonce"]
    svc.wp.timeout_publish = 1
    assert "확인 중" in orch.handle_decision(decision(job_id, "publish", nonce))
    assert db.get_job(conn, job_id)["status"] == "publishing"
    assert "취소할 수 없는" in orch.handle_decision(decision(job_id, "cancel", nonce))   # 공개된 글을 취소로 기록하지 않음
    svc.wp.get_post = lambda pid: WPPost(pid, "publish", f"https://jalcheck.com/post-{pid}/")
    orch.reconcile_publishing(older_than_seconds=0)
    assert db.get_job(conn, job_id)["status"] == "published"


def test_failure_record_retried_before_next_job(env, monkeypatch):
    orch, svc, conn, calls = env
    calls["render_fail"] = 1
    first = db.create_job(conn, "A")
    real = db.set_status
    state = {"fail": True}

    def flaky(c, job_id, status, error=None):
        if status == "failed" and state["fail"]:
            raise RuntimeError("db locked")
        return real(c, job_id, status, error)

    monkeypatch.setattr(db, "set_status", flaky)
    orch.run_once()
    assert db.get_job(conn, first)["status"] == "rendering" and first in orch._unrecorded
    state["fail"] = False
    db.create_job(conn, "B")
    orch.run_once()
    assert db.get_job(conn, first)["status"] == "failed" and not orch._unrecorded


def test_fallback_model_is_flagged_and_notified(env):
    orch, svc, conn, _ = env
    svc.generator.model = "gemini-3.5-flash-lite"
    job_id = db.create_job(conn, "주제")
    orch.run_once()
    assert any("예비 모델" in t for t in svc.telegram.texts)
    assert svc.telegram.requests[0][2][0].startswith("예비 모델(gemini-3.5-flash-lite) 작성")


def test_redo_clears_checkpoints_keeps_post(env):
    orch, svc, conn, _ = env
    job_id = db.create_job(conn, "주제")
    orch.run_once()
    old_post = db.get_job(conn, job_id)["post_id"]
    old_nonce = db.get_job(conn, job_id)["checkpoint"]["approval"]["nonce"]
    db.set_status(conn, job_id, "canceled")
    db.clear_checkpoint(conn, job_id, ("content", "tts", "media", "video", "draft", "approval"))
    db.set_status(conn, job_id, "queued")
    orch.run_once()
    job = db.get_job(conn, job_id)
    assert svc.generator.calls == 2 and job["post_id"] == old_post and job["status"] == "awaiting_approval"
    assert "지난 승인 요청" in orch.handle_decision(decision(job_id, "publish", old_nonce))


def test_draft_gets_tags_editorial_box_and_alt(env):
    orch, svc, conn, _ = env
    job_id = db.create_job(conn, "주제")
    orch.run_once()
    html = svc.wp.drafts[job_id][1]
    assert 'class="jc-editorial"' in html and "자료 확인일:" in html and 'href="/about/"' in html
    assert svc.wp.tag_names[0] == good_data()["focus_keyword"] and svc.wp.last_tags


def test_busy_model_requeues_and_pauses_queue(env):
    from src.ai_generator import ModelBusyError
    from src.orchestrator import BUSY_WAIT_SECONDS
    orch, svc, conn, _ = env
    now = [1000.0]
    orch.clock = lambda: now[0]
    real = svc.generator.generate
    state = {"busy": 2}

    def generate(*a, **kw):
        if state["busy"]:
            state["busy"] -= 1
            raise ModelBusyError("503")
        return real(*a, **kw)

    svc.generator.generate = generate
    first = db.create_job(conn, "A")
    second = db.create_job(conn, "B")
    assert orch.run_once() == first
    job = db.get_job(conn, first)
    assert job["status"] == "queued" and "자동 재시도" in job["error"]
    assert orch.run_once() is None and db.get_job(conn, second)["status"] == "queued"   # 쉬는 중
    now[0] += BUSY_WAIT_SECONDS + 1
    assert orch.run_once() == first and db.get_job(conn, first)["status"] == "queued"  # 또 바쁨
    assert sum("붐벼서" in t for t in svc.telegram.texts) == 1                          # 알림은 한 번만
    now[0] += BUSY_WAIT_SECONDS + 1
    orch.run_once()
    assert db.get_job(conn, first)["status"] == "awaiting_approval"
    assert not any("] 실패:" in t for t in svc.telegram.texts)


def test_busy_retry_reuses_gathered_sources(env):
    # Gemini가 바빠 다시 시도할 때 공식 자료를 다시 읽지 않는다(저장해 둔 자료 재사용), 글을 쓰면 저장본은 비운다
    from src.ai_generator import ModelBusyError
    from src.orchestrator import BUSY_WAIT_SECONDS
    orch, svc, conn, _ = env
    now = [1000.0]
    orch.clock = lambda: now[0]
    real_gen, real_fetch = svc.generator.generate, svc.fetch
    state = {"busy": 1, "fetches": 0}

    def generate(*a, **kw):
        if state["busy"]:
            state["busy"] -= 1
            raise ModelBusyError("503")
        return real_gen(*a, **kw)

    def fetch(*a, **kw):
        state["fetches"] += 1
        return real_fetch(*a, **kw)

    svc.generator.generate, svc.fetch = generate, fetch
    job_id = db.create_job(conn, "A")
    orch.run_once()
    assert db.get_job(conn, job_id)["checkpoint"]["gathered"]["sources"]
    now[0] += BUSY_WAIT_SECONDS + 1
    orch.run_once()
    job = db.get_job(conn, job_id)
    assert job["status"] == "awaiting_approval" and state["fetches"] == 1
    assert "gathered" not in job["checkpoint"]


def test_gathered_usable_checks_topic_must_read_and_age():
    from datetime import datetime, timedelta, timezone
    from src.pipeline import GATHER_TTL_HOURS, gathered_usable
    now = datetime(2026, 11, 23, tzinfo=timezone.utc)
    g = {"at": now.isoformat(), "topic": "A", "must_read": ["u"], "sources": []}
    assert gathered_usable(g, "A", ["u"], now=now)
    assert not gathered_usable(g, "B", ["u"], now=now)
    assert not gathered_usable(g, "A", [], now=now)
    assert not gathered_usable(g, "A", ["u"], now=now + timedelta(hours=GATHER_TTL_HOURS))
    assert not gathered_usable(None, "A", [], now=now)
    busy = {**g, "errors": ["법령 조문 고르기 실패: ModelBusyError"]}   # 혼잡으로 법령이 빠진 자료는 다시 안 씀
    assert not gathered_usable(busy, "A", ["u"], now=now)


def test_busy_gives_up_after_limit_and_moves_on(env):
    from src.ai_generator import ModelBusyError
    from src.orchestrator import BUSY_GIVE_UP_SECONDS, BUSY_WAIT_SECONDS
    orch, svc, conn, _ = env
    now = [1000.0]
    orch.clock = lambda: now[0]
    svc.generator.generate = lambda *a, **k: (_ for _ in ()).throw(ModelBusyError("503"))
    first = db.create_job(conn, "A")
    second = db.create_job(conn, "B")
    seen = []
    while db.get_job(conn, first)["status"] == "queued":
        assert orch.run_once() == first
        seen.append(orch.busy_until - now[0])
        now[0] = max(now[0], orch.busy_until) + 1
    job = db.get_job(conn, first)
    assert job["status"] == "failed" and "12시간" in job["error"]
    assert all(w == BUSY_WAIT_SECONDS for w in seen[:-1])                # 간격은 고정
    assert len(seen) - 1 >= BUSY_GIVE_UP_SECONDS // (BUSY_WAIT_SECONDS + 1)
    assert any("] 실패:" in t and "12시간" in t for t in svc.telegram.texts)
    assert db.get_job(conn, second)["status"] == "queued"
    assert orch.run_once() == second                                  # 바로 다음 작업으로
    assert db.get_job(conn, second)["status"] == "queued" and "15분" in db.get_job(conn, second)["error"]
    assert sum("붐벼서" in t for t in svc.telegram.texts) == 2         # 새 작업도 한 번 안내


def test_busy_requeue_db_failure_is_retried_before_next_claim(env, monkeypatch):
    from src.ai_generator import ModelBusyError
    orch, svc, conn, _ = env
    svc.generator.generate = lambda *a, **k: (_ for _ in ()).throw(ModelBusyError("503"))
    job_id = db.create_job(conn, "A")
    real = db.requeue_busy
    state = {"fail": True}

    def flaky(c, jid, note):
        if state["fail"]:
            raise sqlite3.OperationalError("locked")
        return real(c, jid, note)

    monkeypatch.setattr(db, "requeue_busy", flaky)
    orch.run_once()
    assert db.get_job(conn, job_id)["status"] == "generating" and job_id in orch._pending_requeue
    state["fail"] = False
    orch.run_once()
    assert db.get_job(conn, job_id)["status"] == "queued" and not orch._pending_requeue


def test_requeue_busy_only_from_generating(env):
    orch, svc, conn, _ = env
    job_id = db.create_job(conn, "A")
    assert db.requeue_busy(conn, job_id, "x") is False          # queued 상태면 안 바뀜
    db.claim_next(conn)
    assert db.requeue_busy(conn, job_id, "x") is True


def test_publish_sends_youtube_upload_kit(env):
    orch, svc, conn, calls = env
    job_id = db.create_job(conn, "근로장려금 신청 자격")
    orch.run_once()
    req = svc.telegram.requests[0][1]
    svc.telegram.texts.clear()
    assert orch.handle_decision(decision(job_id, "publish", req.nonce)) == "발행했습니다"
    assert svc.telegram.videos[0][0] == "short.mp4" and "업로드용" in svc.telegram.videos[0][1]
    title, desc, clip = svc.telegram.texts
    assert title == good_data()["shorts"]["title"]
    assert f"https://jalcheck.com/post-{500 + job_id}/" in desc and desc.rstrip().endswith("#잘체크")
    assert clip.startswith(title) and f"https://jalcheck.com/post-{500 + job_id}/" in clip and "Daily Beetle" in clip and clip.rstrip().endswith("#잘체크")


def test_blog_only_publish_sends_no_upload_kit(env):
    orch, svc, conn, calls = env
    job_id = db.create_job(conn, "주제", mode="blog")
    orch.run_once()
    req = svc.telegram.requests[0][1]
    svc.telegram.texts.clear()
    assert orch.handle_decision(decision(job_id, "publish", req.nonce)) == "발행했습니다"
    assert not getattr(svc.telegram, "videos", []) and svc.telegram.texts == []


def test_upload_kit_failure_does_not_undo_publish(env):
    orch, svc, conn, calls = env
    job_id = db.create_job(conn, "근로장려금 신청 자격")
    orch.run_once()
    req = svc.telegram.requests[0][1]
    svc.telegram.fail_video = True
    assert orch.handle_decision(decision(job_id, "publish", req.nonce)) == "발행했습니다"
    assert db.get_job(conn, job_id)["status"] == "published"
    assert "보내지 못했습니다" in svc.telegram.texts[-1]


def test_upload_kit_sent_once_when_ledger_write_fails(env, monkeypatch):
    orch, svc, conn, calls = env
    job_id = db.create_job(conn, "근로장려금 신청 자격")
    orch.run_once()
    req = svc.telegram.requests[0][1]
    real = db.mark_published
    monkeypatch.setattr(db, "mark_published", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("잠김")))
    assert orch.handle_decision(decision(job_id, "publish", req.nonce)) == "발행했습니다"
    assert not getattr(svc.telegram, "videos", [])                  # 장부 기록 전에는 보내지 않음
    monkeypatch.setattr(db, "mark_published", real)
    svc.wp.get_post = lambda pid: WPPost(pid, "publish", f"https://jalcheck.com/post-{pid}/")
    assert orch.reconcile_publishing(older_than_seconds=0) == [job_id]
    assert len(svc.telegram.videos) == 1


def test_draft_gets_category_chosen_from_site_list(env):
    orch, svc, conn, _ = env
    job_id = db.create_job(conn, "주제")
    orch.run_once()
    assert svc.wp.last_categories == [48] and svc.telegram.last_category == "세금·절세"
    assert ("tax", "세금·절세", "내고 돌려받는 세금") in svc.generator.category_options
    assert not any("분류" in w for w in svc.telegram.requests[-1][2])


def test_category_failure_keeps_default_and_warns(env):
    from src.ai_generator import GenerationError
    orch, svc, conn, _ = env
    svc.generator.category = GenerationError("목록에 없는 분류를 골랐습니다: x")
    job_id = db.create_job(conn, "주제")
    orch.run_once()
    assert svc.wp.last_categories is None and svc.telegram.last_category == ""
    assert db.get_job(conn, job_id)["status"] == "awaiting_approval"
    assert any(w.startswith("분류 자동 선택 실패") for w in svc.telegram.requests[-1][2])


def test_resume_with_old_draft_checkpoint_skips_category_and_keeps_warning(env):
    from src.ai_generator import GenerationError
    orch, svc, conn, _ = env
    svc.telegram.fail_request = 1                    # 글 저장 뒤 승인 요청에서 멈춘 작업
    job_id = db.create_job(conn, "주제")
    orch.run_once()
    pid = db.get_job(conn, job_id)["post_id"]
    assert db.get_job(conn, job_id)["status"] == "failed" and pid
    # 분류 기능 전의 체크포인트(분류 키 없음)로 다시: 분류를 다시 고르지 않고 승인 요청은 그대로
    db.save_checkpoint(conn, job_id, "draft", {"post_id": pid, "status": "draft", "link": "x", "featured": None})
    svc.generator.category = GenerationError("다시 부르면 안 됨")
    svc.wp.last_categories = "unchanged"
    db.set_status(conn, job_id, "queued")
    orch.run_once()
    assert db.get_job(conn, job_id)["status"] == "awaiting_approval" and svc.telegram.last_category == ""
    assert not any("분류" in w for w in svc.telegram.requests[-1][2]) and svc.wp.last_categories == "unchanged"


def test_resume_keeps_saved_category_warning(env):
    orch, svc, conn, _ = env
    svc.telegram.fail_request = 1
    job_id = db.create_job(conn, "주제")
    orch.run_once()
    pid = db.get_job(conn, job_id)["post_id"]
    db.save_checkpoint(conn, job_id, "draft", {"post_id": pid, "status": "draft", "link": "x", "featured": None,
                                               "category": "", "category_warning": "분류 자동 선택 실패 — 시험"})
    svc.wp.last_categories = "unchanged"
    db.set_status(conn, job_id, "queued")
    orch.run_once()
    assert svc.wp.last_categories == "unchanged" and db.get_job(conn, job_id)["status"] == "awaiting_approval"
    assert svc.telegram.requests[-1][2][-1] == "분류 자동 선택 실패 — 시험"


def test_category_failure_on_existing_draft_does_not_send_categories(env):
    from src.ai_generator import GenerationError
    from src.pipeline import make_draft
    orch, svc, conn, _ = env
    job_id = db.create_job(conn, "주제")
    orch.run_once()
    pid = db.get_job(conn, job_id)["post_id"]
    svc.generator.category = GenerationError("x")
    content = MasterContent.model_validate(good_data())
    media = {"blog": [None] * len(content.sections), "scenes": []}
    out = make_draft(svc, job_id, content, [], media, pid)
    assert out["post_id"] == pid and svc.wp.last_categories is None      # 원래 분류를 건드리지 않음
    assert "분류를 바꾸지 않고 저장" in out["category_warning"]


def test_redraft_keeps_category_without_asking_again(env):
    # 화면만 다시 만들 때(kept_category) 분류를 다시 고르지 않고 워드프레스의 분류를 그대로 둔다
    from src.pipeline import make_draft
    orch, svc, conn, _ = env
    job_id = db.create_job(conn, "주제")
    orch.run_once()
    pid = db.get_job(conn, job_id)["post_id"]
    svc.generator.category = AssertionError("분류를 다시 고르면 안 됨")
    content = MasterContent.model_validate(good_data())
    media = {"blog": [None] * len(content.sections), "scenes": []}
    out = make_draft(svc, job_id, content, [], media, pid, kept_category="세금")
    assert out["category"] == "세금" and out["category_warning"] == "" and svc.wp.last_categories is None


def _mismatched_content(narration):
    data = good_data()
    data["shorts"]["scenes"][0]["narration"] = narration
    return MasterContent.model_validate(data)


def test_approval_warns_when_shorts_number_not_in_post(env):
    orch, svc, conn, _ = env
    svc.generator.generate = lambda *a, **k: GenerationResult(_mismatched_content("최대 9,876만 원까지"), "m", 1, [])
    db.create_job(conn, "주제")
    orch.run_once()
    warnings = svc.telegram.requests[-1][2]
    assert any("글 본문에 없는 것" in w and "장면 1: 9,876" in w for w in warnings)


def test_upload_kit_warns_first_when_post_edited_after_approval(env):
    orch, svc, conn, _ = env
    job_id = db.create_job(conn, "근로장려금 신청 자격")
    orch.run_once()
    req = svc.telegram.requests[0][1]
    pid = db.get_job(conn, job_id)["post_id"]
    svc.telegram.texts.clear()
    svc.wp.edited = {pid: "<p>직접 고친 본문</p>"}
    cp = db.get_job(conn, job_id)["checkpoint"]["content"]       # 영상 대사에 숫자가 있는 작업
    cp["content"]["shorts"]["scenes"][0]["narration"] = "2026년 기준 1,200원"
    db.save_checkpoint(conn, job_id, "content", cp)
    assert orch.handle_decision(decision(job_id, "publish", req.nonce)) == "발행했습니다"
    warn, title, desc, clip = svc.telegram.texts
    assert "올리기 전 확인 필요" in warn and "장면 1:" in warn
    assert title == good_data()["shorts"]["title"] and len(svc.telegram.videos) == 1


def test_upload_kit_still_sent_when_number_check_fails(env):
    orch, svc, conn, _ = env
    job_id = db.create_job(conn, "근로장려금 신청 자격")
    orch.run_once()
    req = svc.telegram.requests[0][1]
    svc.telegram.texts.clear()
    svc.wp.fail_content = True
    assert orch.handle_decision(decision(job_id, "publish", req.nonce)) == "발행했습니다"
    assert len(svc.telegram.texts) == 3 and len(svc.telegram.videos) == 1


def test_upload_kit_still_sent_when_number_warning_fails_to_send(env):
    orch, svc, conn, _ = env
    job_id = db.create_job(conn, "근로장려금 신청 자격")
    orch.run_once()
    req = svc.telegram.requests[0][1]
    pid = db.get_job(conn, job_id)["post_id"]
    cp = db.get_job(conn, job_id)["checkpoint"]["content"]
    cp["content"]["shorts"]["scenes"][0]["narration"] = "2026년 기준 1,200원"
    db.save_checkpoint(conn, job_id, "content", cp)
    svc.wp.edited = {pid: "<p>직접 고친 본문</p>"}
    sent = []

    def flaky_send(text, **_):
        if "확인 필요" in text:
            raise RuntimeError("텔레그램 오류 시험")
        sent.append(text)
    svc.telegram.send_text = flaky_send
    assert orch.handle_decision(decision(job_id, "publish", req.nonce)) == "발행했습니다"
    assert len(sent) == 3 and len(svc.telegram.videos) == 1
    assert not any("보내지 못했습니다" in t for t in sent)


def _awaiting(orch, svc, conn, n):
    ids = [db.create_job(conn, f"주제 {i}") for i in range(n)]
    for _ in ids:
        orch.run_once()
    return ids


def test_upload_kit_description_has_next_button_when_others_wait(env):
    orch, svc, conn, _ = env
    a, b = _awaiting(orch, svc, conn, 2)
    req = svc.telegram.requests[0][1]
    svc.telegram.texts.clear(); svc.telegram.markups = []
    assert orch.handle_decision(decision(a, "publish", req.nonce)) == "발행했습니다"
    assert svc.telegram.markups[-1] == {"next": a, "remaining": 1}


def test_no_next_button_when_nothing_waits(env):
    orch, svc, conn, _ = env
    (a,) = _awaiting(orch, svc, conn, 1)
    req = svc.telegram.requests[0][1]
    svc.telegram.markups = []
    orch.handle_decision(decision(a, "publish", req.nonce))
    assert svc.telegram.markups[-1] is None


def test_next_replies_to_original_approval_message_instantly(env):
    orch, svc, conn, _ = env
    a, b, c = _awaiting(orch, svc, conn, 3)
    b_req = svc.telegram.requests[1][1]
    sent_before = len(svc.telegram.requests)
    note = orch.handle_next(NextAction(a, "cb", 9))
    assert note == f"작업 {b}번으로 가는 메시지를 보냈습니다"
    assert svc.telegram.replies[-1] == b_req.message_id and f"[작업 {b}]" in svc.telegram.texts[-1]
    assert svc.telegram.markups[-1] == {"next": b, "remaining": 3}     # 이동 안내에도 다음 글 버튼(맨 아래 유지)
    assert f"남은 승인 대기 3개: {a}, {b}, {c}" in svc.telegram.texts[-1]   # 어디까지 했는지 보이게
    assert len(svc.telegram.requests) == sent_before                      # 새로 보내지 않음
    assert db.get_job(conn, b)["checkpoint"]["approval"]["nonce"] == b_req.nonce   # 원래 버튼 그대로 유효
    assert orch.handle_decision(decision(b, "force", b_req.nonce)) == "발행했습니다"


def test_next_falls_back_to_resend_when_original_message_gone(env):
    orch, svc, conn, _ = env
    a, b = _awaiting(orch, svc, conn, 2)
    old_b = svc.telegram.requests[1][1]
    svc.telegram.deleted = {old_b.message_id}
    assert orch.handle_next(NextAction(a, "cb", 9)) == f"작업 {b}번을 아래로 다시 보냈습니다"
    new_b = svc.telegram.requests[-1][1]
    assert svc.telegram.requests[-1][0] == b and old_b.message_id in svc.telegram.cleared
    assert db.get_job(conn, b)["checkpoint"]["approval"]["nonce"] == new_b.nonce != old_b.nonce
    assert "지난 승인 요청" in orch.handle_decision(decision(b, "publish", old_b.nonce))


def test_next_wraps_to_first_waiting_job(env):
    orch, svc, conn, _ = env
    a, b = _awaiting(orch, svc, conn, 2)
    orch.handle_next(NextAction(b, "cb", None))
    assert svc.telegram.replies[-1] == svc.telegram.requests[0][1].message_id


def test_next_double_press_is_ignored(env):
    """맨 아래 버튼을 누른 직후 새로 생긴 [n번 다음 글] 버튼이 또 눌려도 한 칸만 이동(2026-11-24 실제 사례)."""
    orch, svc, conn, _ = env
    t = [100.0]
    orch.clock = lambda: t[0]
    a, b, c = _awaiting(orch, svc, conn, 3)
    orch.handle_next(NextAction(0, "cb", None))
    sent = len(svc.telegram.texts)
    t[0] += 1
    assert "건너뜀" in orch.handle_next(NextAction(a, "cb", None))
    assert len(svc.telegram.texts) == sent
    t[0] += 3
    orch.handle_next(NextAction(a, "cb", None))
    assert f"[작업 {b}]" in svc.telegram.texts[-1]


def test_next_when_nothing_waits(env):
    orch, svc, conn, _ = env
    assert orch.handle_next(NextAction(0, "cb", None)) == "승인 대기 글이 없습니다"
    assert svc.telegram.texts[-1] == "승인 대기 중인 글이 없습니다."


def test_hold_and_cancel_offer_next_button(env):
    orch, svc, conn, _ = env
    a, b = _awaiting(orch, svc, conn, 2)
    svc.telegram.markups = []
    orch.handle_decision(decision(a, "hold", svc.telegram.requests[0][1].nonce))
    assert svc.telegram.markups[-1] == {"next": a, "remaining": 2}
    orch.handle_decision(decision(b, "cancel", svc.telegram.requests[1][1].nonce))
    assert svc.telegram.markups[-1] == {"next": b, "remaining": 1}


def test_blog_only_publish_offers_next_button(env):
    orch, svc, conn, _ = env
    a = db.create_job(conn, "블로그만", mode="blog")
    orch.run_once()
    _awaiting(orch, svc, conn, 1)
    svc.telegram.markups = []
    assert orch.handle_decision(decision(a, "publish", svc.telegram.requests[0][1].nonce)) == "발행했습니다"
    assert svc.telegram.markups[-1] == {"next": a, "remaining": 1}


def test_next_button_can_be_pressed_again(env):
    orch, svc, conn, _ = env
    a, b = _awaiting(orch, svc, conn, 2)
    t = [100.0]
    orch.clock = lambda: t[0]
    orch.handle_next(NextAction(a, "cb1", 55))
    t[0] += 5                                    # 연달아 눌림(3초 안)이 아니면 다시 누를 수 있음
    orch.handle_next(NextAction(a, "cb2", 55))
    assert svc.telegram.replies[-2:] == [svc.telegram.requests[1][1].message_id] * 2


def test_next_failure_gives_retry_button(env, monkeypatch):
    orch, svc, conn, _ = env
    a, b = _awaiting(orch, svc, conn, 2)
    svc.telegram.deleted = {svc.telegram.requests[1][1].message_id}
    monkeypatch.setattr(orch, "resend_approval", lambda job: (_ for _ in ()).throw(RuntimeError("캡처 실패")))
    svc.telegram.markups = []
    assert orch.handle_next(NextAction(a, "cb", 70)) == "다음 글로 이동하지 못했습니다"
    assert "다시 시도" in svc.telegram.texts[-1] and svc.telegram.markups[-1] == {"next": a, "remaining": 2}
    assert orch._last_next < 0                   # 실패 뒤 [다시 시도]는 바로 눌림


def test_resend_ledger_failure_clears_new_buttons_and_keeps_old_nonce(env, monkeypatch):
    orch, svc, conn, _ = env
    a, b = _awaiting(orch, svc, conn, 2)
    old = db.get_job(conn, b)["checkpoint"]["approval"]["nonce"]
    svc.telegram.deleted = {svc.telegram.requests[1][1].message_id}
    real = db.save_checkpoint
    monkeypatch.setattr(db, "save_checkpoint", lambda *a_, **k: (_ for _ in ()).throw(sqlite3.OperationalError("잠김")))
    assert orch.handle_next(NextAction(a, "cb", 71)) == "다음 글로 이동하지 못했습니다"
    monkeypatch.setattr(db, "save_checkpoint", real)
    new_msg = svc.telegram.requests[-1][1].message_id
    assert new_msg in svc.telegram.cleared
    assert db.get_job(conn, b)["checkpoint"]["approval"]["nonce"] == old


def test_reconcile_blog_only_publish_offers_next(env):
    orch, svc, conn, _ = env
    a = db.create_job(conn, "블로그만", mode="blog")
    orch.run_once()
    _awaiting(orch, svc, conn, 1)
    assert db.begin_publishing(conn, a)
    svc.wp.get_post = lambda pid: WPPost(pid, "publish", f"https://jalcheck.com/post-{pid}/")
    svc.telegram.markups = []
    assert orch.reconcile_publishing(older_than_seconds=0) == [a]
    assert svc.telegram.markups[-1] == {"next": a, "remaining": 1}


def test_next_reuses_saved_screenshot_and_file_ids(env):
    orch, svc, conn, _ = env
    a, b = _awaiting(orch, svc, conn, 2)
    post_b = db.get_job(conn, b)["post_id"]
    saved = svc.settings.data_dir / "jobs" / str(b) / "screens" / f"post{post_b}_mobile.png"
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_bytes(b"png")
    stored = db.get_job(conn, b)["checkpoint"]["approval"]["file_ids"]
    shots_before = list(svc.telegram.requests)
    # 원래 메시지가 지워져 답장할 수 없을 때만 다시 보낸다(7e59ee7부터 기본은 원래 메시지에 답장)
    svc.telegram.deleted = {db.get_job(conn, b)["checkpoint"]["approval"]["message_id"]}
    svc.screenshot = lambda *a_: (_ for _ in ()).throw(AssertionError("새로 찍으면 안 됨"))
    orch.handle_next(NextAction(a, "cb", 80))
    assert svc.telegram.requests[-1][4] == [saved] and svc.telegram.last_file_ids == stored
    assert len(svc.telegram.requests) == len(shots_before) + 1


def test_first_photo_is_featured_and_also_in_body(env, tmp_path):
    """글 화면 맨 위엔 대표 사진이 없으므로 첫 사진도 본문 제 소제목 아래에 들어가야 한다."""
    from PIL import Image
    from src.pipeline import make_draft
    orch, svc, conn, _ = env
    job_id = db.create_job(conn, "주제")
    content = MasterContent.model_validate(good_data())
    photo = tmp_path / "p.jpg"
    Image.new("RGB", (1600, 1000), "white").save(photo)
    pick = {"file": str(photo), "credit": "Pixabay", "page": "https://pixabay.com/x"}
    media = {"blog": [pick] + [None] * (len(content.sections) - 1), "scenes": []}
    out = make_draft(svc, job_id, content, [], media, None)
    assert out["featured"] == 100
    assert f"jcjob-{job_id}-0.jpg" in svc.wp.drafts[job_id][1]


# ---------- 순서 확인(더 오래된 대기 글이 있으면 한 번 더 묻기, 2026-11-21) ----------
def _req(svc, i):
    return svc.telegram.requests[i][1]


def test_newer_publish_asks_order_first(env):
    orch, svc, conn, _ = env
    a, b = _awaiting(orch, svc, conn, 2)
    a_req, b_req = _req(svc, 0), _req(svc, 1)
    note = orch.handle_decision(decision(b, "publish", b_req.nonce, msg=b_req.message_id))
    assert note == f"{a}번이 먼저 대기 중입니다. 아래 메시지를 확인하세요"
    assert db.get_job(conn, b)["status"] == "awaiting_approval" and not svc.wp.published
    assert svc.telegram.replies[-1] == a_req.message_id and f"작업 {a}번" in svc.telegram.texts[-1]
    assert svc.telegram.markups[-1] == {"older": (a, a_req.nonce), "force": (b, b_req.nonce)}


def test_force_publishes_and_marks_original_message(env):
    orch, svc, conn, _ = env
    a, b = _awaiting(orch, svc, conn, 2)
    b_req = _req(svc, 1)
    assert orch.handle_decision(decision(b, "force", b_req.nonce, msg=77)) == "발행했습니다"
    assert db.get_job(conn, b)["status"] == "published" and db.get_job(conn, a)["status"] == "awaiting_approval"
    assert svc.telegram.done[-1][0] == b_req.message_id      # 결과는 원래 승인 요청 메시지에
    assert svc.telegram.cleared[-1] == 77                     # 순서 확인 메시지 버튼은 지움


def test_older_first_button_publishes_older(env):
    orch, svc, conn, _ = env
    a, b = _awaiting(orch, svc, conn, 2)
    a_req = _req(svc, 0)
    assert orch.handle_decision(decision(a, "publish", a_req.nonce, msg=77)) == "발행했습니다"
    assert svc.telegram.done[-1][0] == a_req.message_id


def test_order_check_skips_fact_hold_and_auto(env):
    orch, svc, conn, _ = env
    a, b = _awaiting(orch, svc, conn, 2)
    job_a = db.get_job(conn, a)
    cp = job_a["checkpoint"]
    cp["content"]["fact_check"] = {"hold": True}
    db.save_checkpoint(conn, a, "content", cp["content"])
    b_req = _req(svc, 1)
    assert orch.handle_decision(decision(b, "publish", b_req.nonce)) == "발행했습니다"   # 보류 글은 순서에서 뺌


def test_auto_publish_does_not_ask_order(env):
    orch, svc, conn, _ = env
    a, b = _awaiting(orch, svc, conn, 2)
    b_req = _req(svc, 1)
    d = Decision(b, "publish", b_req.nonce, "auto", b_req.message_id)
    assert orch.handle_decision(d) == "발행했습니다"


def test_order_message_without_quote_when_older_message_gone(env):
    orch, svc, conn, _ = env
    a, b = _awaiting(orch, svc, conn, 2)
    a_req, b_req = _req(svc, 0), _req(svc, 1)
    svc.telegram.deleted = {a_req.message_id}
    orch.handle_decision(decision(b, "publish", b_req.nonce))
    assert svc.telegram.replies[-1] is None and "인용" not in svc.telegram.texts[-1]


# ---------- 맨 아래 다음 글 버튼 유지(2026-11-21) ----------
def test_keep_next_at_bottom_sends_button_when_bottom_lacks_it(env):
    orch, svc, conn, _ = env
    a, b = _awaiting(orch, svc, conn, 2)
    svc.telegram.lacks_next = False
    assert orch.keep_next_at_bottom() is False
    svc.telegram.lacks_next = True
    assert orch.keep_next_at_bottom() is True
    assert svc.telegram.markups[-1] == {"next": 0, "remaining": 2}     # 가장 오래된 글부터
    assert f"남은 승인 대기 2개: {a}, {b}" in svc.telegram.texts[-1]


def test_keep_next_at_bottom_skips_when_nothing_waits_or_busy(env, monkeypatch):
    import threading
    from src import orchestrator as o
    orch, svc, conn, _ = env
    svc.telegram.lacks_next = True
    assert orch.keep_next_at_bottom() is False                           # 대기 글 없음
    _awaiting(orch, svc, conn, 1)
    sent = len(svc.telegram.texts)
    busy = threading.Lock()
    busy.acquire()                                                       # 다른 스레드가 버튼 처리 중
    monkeypatch.setattr(o, "_BOTTOM_LOCK", busy)
    assert orch.keep_next_at_bottom() is False and len(svc.telegram.texts) == sent


def test_new_post_gets_recent_titles_and_refresh_keeps_original_title(env):
    orch, svc, conn, calls = env
    first = db.create_job(conn, "근로장려금 신청 자격")
    orch.run_once()
    first_title = db.get_job(conn, first)["title"]
    db.create_job(conn, "자녀장려금")
    orch.run_once()
    assert svc.generator.title_args == ([first_title], None)
    db.create_job(conn, "근로장려금", mode="blog", source_ref="refresh:7:2026-12-03T00:00:00",
                  checkpoint={"target": {"post_id": 7, "link": "https://jalcheck.com/a", "title": "원래 제목 그대로",
                                         "checks": []}})
    orch.run_once()
    assert svc.generator.title_args == ([], "원래 제목 그대로")


# ── 유튜브 자동 업로드 ──────────────────────────────────────────────
class FakeYouTube:
    def __init__(self, fail=None, privacy="public", recent=None):
        self.calls, self.fail, self.privacy = [], fail, privacy
        self.privacy_calls = []
        self.recent = [] if recent is None else recent
        self.recent_calls = 0

    def upload(self, video, title, description, hashtags):
        self.calls.append((Path(video).name, title, description, hashtags))
        if self.fail:
            raise self.fail
        return "VID123"

    def privacy_status(self, video_id):
        self.privacy_calls.append(video_id)
        p = self.privacy
        if isinstance(p, Exception):
            raise p
        if callable(p):
            return p(video_id)
        if isinstance(p, dict):
            val = p.get(video_id, "public")
            if isinstance(val, Exception):
                raise val
            return val
        return p

    def recent_videos(self, limit=10):
        self.recent_calls += 1
        r = self.recent
        if isinstance(r, Exception):
            raise r
        if callable(r):
            return r(limit)
        return list(r)


def _publish(env, edit=None, fail_content=False):
    orch, svc, conn, _ = env
    job_id = db.create_job(conn, "근로장려금 신청 자격")
    orch.run_once()
    req = svc.telegram.requests[0][1]
    svc.telegram.texts.clear()
    if edit:
        pid = db.get_job(conn, job_id)["post_id"]
        cp = db.get_job(conn, job_id)["checkpoint"]["content"]
        cp["content"]["shorts"]["scenes"][0]["narration"] = "2026년 기준 1,200원"
        db.save_checkpoint(conn, job_id, "content", cp)
        svc.wp.edited = {pid: "<p>직접 고친 본문</p>"}
    svc.wp.fail_content = fail_content
    assert orch.handle_decision(decision(job_id, "publish", req.nonce)) == "발행했습니다"
    return job_id


def test_auto_upload_posts_to_youtube_and_sends_only_clip_kit(env):
    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube()
    job_id = _publish(env)
    # 발행 직후에는 queued만 기록하고 올리지 않는다(스레드가 정해진 시각에 올림)
    assert svc.youtube.calls == []
    assert db.get_job(conn, job_id)["checkpoint"]["youtube"]["state"] == "queued"
    assert "하루 2편씩 정해진 시각에 자동으로 올릴 차례를 기다리는 중(직접 올리지 마세요)" in svc.telegram.videos[0][1]
    assert len(svc.telegram.texts) == 1 and svc.telegram.texts[0].startswith(good_data()["shorts"]["title"])

    assert orch.finish_upload(job_id) == "https://youtube.com/shorts/VID123"
    assert len(svc.youtube.calls) == 1
    name, title, desc, tags = svc.youtube.calls[0]
    assert name == "short.mp4" and title == good_data()["shorts"]["title"] and "#잘체크" in tags
    clip, link = svc.telegram.texts
    assert "https://youtube.com/shorts/VID123" in link and clip.startswith(title)
    yt = db.get_job(conn, job_id)["checkpoint"]["youtube"]
    assert yt["state"] == "done" and yt["video_id"] == "VID123" and isinstance(yt["started_at"], int)
    # 같은 작업 안내를 다시 보내도 또 올리지 않음
    svc.telegram.texts.clear()
    assert orch.send_upload_kit(job_id, "https://jalcheck.com/x/") and len(svc.youtube.calls) == 1
    assert "이미 올렸습니다" in svc.telegram.texts[0]


def test_auto_upload_queued_for_worker_when_running(env):
    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube()
    job_id = _publish(env)
    assert svc.youtube.calls == []                                     # 발행 때는 queued만 기록
    assert db.get_job(conn, job_id)["checkpoint"]["youtube"]["state"] == "queued"
    assert orch.finish_upload(job_id) == "https://youtube.com/shorts/VID123"
    assert orch.finish_upload(job_id) is None and len(svc.youtube.calls) == 1   # 두 번 꺼내도 한 번만


def test_auto_upload_skipped_when_numbers_differ(env):
    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube()
    job_id = _publish(env, edit=True)
    assert svc.youtube.calls == []
    # 유튜브 제목·설명은 보내지 않고 클립 설명 1건만 + 영상 캡션에 사유 안내
    assert len(svc.telegram.texts) == 1
    caption = svc.telegram.videos[0][1]
    assert "숫자가 달라 자동으로 건너뛰었습니다(" in caption and "장면 1: 1,200" in caption
    assert "직접 올려" not in caption
    assert "youtube" not in db.get_job(conn, job_id)["checkpoint"]


def test_auto_upload_compares_single_digits(env):
    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube()
    job_id = db.create_job(conn, "근로장려금 신청 자격")
    orch.run_once()
    req = svc.telegram.requests[0][1]
    pid = db.get_job(conn, job_id)["post_id"]
    cp = db.get_job(conn, job_id)["checkpoint"]["content"]
    cp["content"]["shorts"]["scenes"][0]["narration"] = "신청 기한은 3개월입니다"
    db.save_checkpoint(conn, job_id, "content", cp)
    svc.wp.edited = {pid: "<p>신청 기한은 6개월입니다</p>"}
    assert orch.handle_decision(decision(job_id, "publish", req.nonce)) == "발행했습니다"
    assert svc.youtube.calls == []


def test_auto_upload_queued_when_number_check_fails_on_publish(env):
    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube()
    svc.clip = FakeClip()
    job_id = _publish(env, fail_content=True)
    assert svc.youtube.calls == []
    cp = db.get_job(conn, job_id)["checkpoint"]
    assert cp["youtube"]["state"] == "queued"
    assert cp["clip"]["state"] == "queued"
    assert len(svc.telegram.texts) == 1      # 클립 설명만(유튜브 제목·설명 없음)
    assert "직접 올려" not in svc.telegram.videos[0][1]


def test_auto_upload_failure_notifies_shortly_and_records_queued_at(env):
    orch, svc, conn, _ = env
    from src.youtube_upload import YouTubeError, YouTubeNotSentError
    # 1) PUT 시작 전 실패(YouTubeNotSentError) -> not_sent=True + 30분 뒤 재시도 안내
    svc.youtube = FakeYouTube(fail=YouTubeNotSentError("업로드 시작 실패 403: quotaExceeded"))
    job_id = _publish(env)
    orig_at = db.get_job(conn, job_id)["checkpoint"]["youtube"]["at"]
    svc.telegram.texts.clear()
    svc.telegram.videos.clear()
    assert orch.finish_upload(job_id) is None
    assert len(svc.youtube.calls) == 1
    assert len(svc.telegram.texts) == 1
    fail = svc.telegram.texts[0]
    assert "quotaExceeded" in fail and "30분쯤 뒤 한 번 더 올립니다" in fail and "직접 올리지 않으셔도 됩니다" in fail
    assert "직접 올려" not in fail
    assert svc.telegram.videos == []         # 영상·제목·설명 재전송 없음
    yt = db.get_job(conn, job_id)["checkpoint"]["youtube"]
    assert yt["state"] == "failed" and yt["not_sent"] is True and isinstance(yt["started_at"], int) and yt["queued_at"] == orig_at
    svc.youtube.fail = None
    orch.send_upload_kit(job_id, "https://jalcheck.com/x/")
    assert orch.finish_upload(job_id) is None
    assert len(svc.youtube.calls) == 1 and "끝나지 않았습니다" in svc.telegram.videos[-1][1]
    assert "직접 올려" not in svc.telegram.videos[-1][1]

    # 2) PUT 시작 뒤 불확실 실패(YouTubeError) -> not_sent 없음 + 재시도 안 함 안내
    svc.telegram.requests.clear()
    svc.youtube = FakeYouTube(fail=YouTubeError("업로드 중 연결 오류: ConnectionError"))
    job2 = _publish(env)
    svc.telegram.texts.clear()
    svc.telegram.videos.clear()
    assert orch.finish_upload(job2) is None
    yt2 = db.get_job(conn, job2)["checkpoint"]["youtube"]
    assert yt2["state"] == "failed" and "not_sent" not in yt2
    assert len(svc.telegram.texts) == 1 and svc.telegram.videos == []
    assert "올라갔는지 자동으로 확인합니다. 중복을 막기 위해 다시 올리지는 않습니다" in svc.telegram.texts[0]


def test_auto_upload_not_repeated_after_crash_mid_upload(env):
    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube()
    job_id = db.create_job(conn, "근로장려금 신청 자격")
    orch.run_once()
    db.save_checkpoint(conn, job_id, "youtube", {"state": "uploading", "at": 1})
    req = svc.telegram.requests[0][1]
    assert orch.handle_decision(decision(job_id, "publish", req.nonce)) == "발행했습니다"
    assert orch.finish_upload(job_id) is None
    assert svc.youtube.calls == [] and "끝나지 않았습니다" in svc.telegram.videos[0][1]


def test_no_uploader_keeps_manual_kit(env):
    orch, svc, conn, _ = env
    assert svc.youtube is None
    _publish(env)
    assert len(svc.telegram.texts) == 3 and "유튜브 쇼츠·네이버 클립" in svc.telegram.videos[0][1]


def test_finish_upload_rechecks_numbers_before_upload(env):
    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube()
    job_id = _publish(env)
    pid = db.get_job(conn, job_id)["post_id"]
    cp = db.get_job(conn, job_id)["checkpoint"]["content"]
    cp["content"]["shorts"]["scenes"][0]["narration"] = "신청 기한은 3개월입니다"
    db.save_checkpoint(conn, job_id, "content", cp)
    svc.wp.edited = {pid: "<p>신청 기한은 6개월입니다</p>"}     # 기다리는 사이 글을 고침
    svc.telegram.texts.clear()
    svc.telegram.videos.clear()
    assert orch.finish_upload(job_id) is None and svc.youtube.calls == []
    yt = db.get_job(conn, job_id)["checkpoint"]["youtube"]
    assert yt["state"] == "skipped" and "started_at" not in yt
    assert len(svc.telegram.texts) == 1
    assert "올리기 직전 확인" in svc.telegram.texts[0] and "건너뛰고 다음 쇼츠로" in svc.telegram.texts[0]
    assert "직접 올려" not in svc.telegram.texts[0]
    assert svc.telegram.videos == []         # 영상·제목·설명 재전송 없음
    assert orch.finish_upload(job_id) is None                    # 다시 꺼내도 안 올림


def test_finish_upload_ledger_failure_keeps_queued_and_no_manual_prompt(env, monkeypatch):
    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube()
    job_id = _publish(env)
    svc.telegram.texts.clear()
    real = db.save_youtube_if
    monkeypatch.setattr(db, "save_youtube_if", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("잠김")))
    with pytest.raises(sqlite3.OperationalError):
        orch.finish_upload(job_id)
    assert svc.youtube.calls == [] and svc.telegram.texts == []   # 직접 올리라는 안내 없음
    monkeypatch.setattr(db, "save_youtube_if", real)
    assert db.get_job(conn, job_id)["checkpoint"]["youtube"]["state"] == "queued"
    assert orch.finish_upload(job_id) == "https://youtube.com/shorts/VID123"


def test_recover_youtube_uploads_marks_failed_and_notifies(env):
    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube()
    stuck_id = db.create_job(conn, "멈춘 쇼츠")
    queued_id = db.create_job(conn, "대기 쇼츠")
    done_id = db.create_job(conn, "끝난 쇼츠")
    stuck = {"state": "uploading", "post_url": "https://jalcheck.com/post-1/", "started_at": 100, "queued_at": 50, "at": 100}
    queued = {"state": "queued", "post_url": "https://jalcheck.com/post-2/", "at": 200}
    done = {"state": "done", "video_id": "VID99", "url": "https://youtube.com/shorts/VID99", "at": 300}
    db.save_checkpoint(conn, stuck_id, "youtube", stuck)
    db.save_checkpoint(conn, queued_id, "youtube", queued)
    db.save_checkpoint(conn, done_id, "youtube", done)
    assert db.youtube_states(conn) == {stuck_id: stuck, queued_id: queued, done_id: done}

    assert orch.recover_youtube_uploads() == [stuck_id]
    yt = db.get_job(conn, stuck_id)["checkpoint"]["youtube"]
    assert yt["state"] == "failed" and yt["post_url"] == "https://jalcheck.com/post-1/"
    assert yt["started_at"] == 100 and yt["queued_at"] == 50
    assert "다시 시작됐습니다" in yt["error"] and isinstance(yt["at"], int) and yt["at"] >= 100
    assert len(svc.telegram.texts) == 1
    assert f"[작업 {stuck_id}] 유튜브 자동 업로드 도중 실행기가 다시 시작됐습니다" in svc.telegram.texts[0]
    assert "올라갔는지 자동으로 확인합니다. 중복을 막기 위해 다시 올리지는 않습니다" in svc.telegram.texts[0]
    assert "not_sent" not in yt and "직접 올려" not in svc.telegram.texts[0]
    assert svc.youtube.calls == []
    assert db.get_job(conn, queued_id)["checkpoint"]["youtube"] == queued
    assert db.get_job(conn, done_id)["checkpoint"]["youtube"] == done

    assert orch.recover_youtube_uploads() == []                      # 두 번째 호출은 빈 목록·중복 안내 없음
    assert len(svc.telegram.texts) == 1 and svc.youtube.calls == []


def test_recover_youtube_uploads_continues_when_one_record_fails(env, monkeypatch):
    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube()
    first = db.create_job(conn, "첫째 멈춤")
    second = db.create_job(conn, "둘째 멈춤")
    db.save_checkpoint(conn, first, "youtube", {"state": "uploading", "post_url": "https://jalcheck.com/1/", "at": 1})
    db.save_checkpoint(conn, second, "youtube", {"state": "uploading", "post_url": "https://jalcheck.com/2/", "at": 2})

    real = db.save_checkpoint

    def flaky(c, jid, stage, data):
        if jid == first and stage == "youtube":
            raise sqlite3.OperationalError("잠김")
        return real(c, jid, stage, data)

    monkeypatch.setattr(db, "save_checkpoint", flaky)
    assert orch.recover_youtube_uploads() == [second]                # 기록 실패 건은 목록에서 제외
    assert db.get_job(conn, first)["checkpoint"]["youtube"]["state"] == "uploading"
    assert db.get_job(conn, second)["checkpoint"]["youtube"]["state"] == "failed"
    assert any(f"[작업 {first}]" in t for t in svc.telegram.texts)
    assert any(f"[작업 {second}]" in t for t in svc.telegram.texts)
    assert svc.youtube.calls == []

    monkeypatch.setattr(db, "save_checkpoint", real)
    assert orch.recover_youtube_uploads() == [first]                 # 다음 재시작 때 다시 정리
    assert db.get_job(conn, first)["checkpoint"]["youtube"]["state"] == "failed"


def test_recover_youtube_uploads_survives_telegram_failure(env, monkeypatch):
    from src import orchestrator
    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube()
    job_id = db.create_job(conn, "알림 실패 시험")
    db.save_checkpoint(conn, job_id, "youtube", {"state": "uploading", "post_url": "https://jalcheck.com/p/", "at": 1})
    sleeps = []
    attempts = {"n": 0}
    monkeypatch.setattr(orchestrator.time, "sleep", sleeps.append)

    def fail_send(*a, **kw):
        attempts["n"] += 1
        raise RuntimeError("텔레그램 오류")

    svc.telegram.send_text = fail_send
    assert orch.recover_youtube_uploads() == [job_id]
    assert db.get_job(conn, job_id)["checkpoint"]["youtube"]["state"] == "failed"
    assert attempts["n"] == 3 and sleeps == [30]


def test_run_forever_recovers_stuck_youtube_upload_on_start(env, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import threading
    import time as time_mod
    from src import orchestrator
    orch, svc, conn, _ = env
    stuck_id = _publish(env)
    queued_id = db.create_job(conn, "자녀장려금 신청 자격")
    orch.run_once()
    req2 = svc.telegram.requests[-1][1]
    assert orch.handle_decision(decision(queued_id, "publish", req2.nonce)) == "발행했습니다"
    # 멈춘 작업은 4일 전 시작(3일 초과라 자동 재시도 대상 아님, 오늘 횟수·간격에도 영향 없음)
    kst = ZoneInfo("Asia/Seoul")
    now_due = datetime(2026, 12, 26, 21, 30, tzinfo=kst).timestamp()
    stuck_started = int(now_due) - 4 * 86400
    db.save_checkpoint(conn, stuck_id, "youtube", {"state": "uploading", "started_at": stuck_started,
                                                   "post_url": "https://jalcheck.com/post-1/", "at": 1})
    db.save_checkpoint(conn, queued_id, "youtube", {"state": "queued", "post_url": "https://jalcheck.com/post-2/", "at": 2})
    svc.telegram.texts.clear()
    svc.youtube = FakeYouTube()
    monkeypatch.setattr(orchestrator.time, "time", lambda: now_due)

    stop = threading.Event()
    svc.telegram.poll_decisions = lambda offset, wait_seconds=25: (stop.wait(0.05), ([], offset))[1]
    worker = threading.Thread(target=orchestrator.run_forever, args=(svc, stop))
    worker.start()
    try:
        deadline = time_mod.monotonic() + 5.0
        while time_mod.monotonic() < deadline:
            s_state = db.get_job(conn, stuck_id)["checkpoint"]["youtube"]["state"]
            q_state = db.get_job(conn, queued_id)["checkpoint"]["youtube"]["state"]
            notified = any(f"[작업 {stuck_id}]" in t for t in list(svc.telegram.texts))
            if s_state == "failed" and q_state == "done" and notified:
                break
            time_mod.sleep(0.02)
    finally:
        stop.set()
        worker.join(timeout=5)
    assert not worker.is_alive()
    assert db.get_job(conn, stuck_id)["checkpoint"]["youtube"]["state"] == "failed"
    assert db.get_job(conn, stuck_id)["checkpoint"]["youtube"]["started_at"] == stuck_started
    assert db.get_job(conn, queued_id)["checkpoint"]["youtube"]["state"] == "done"
    assert len(svc.youtube.calls) == 1                               # 3일 넘은 멈춘 작업은 다시 올리지 않음
    assert any(f"[작업 {stuck_id}] 유튜브 자동 업로드 도중 실행기가 다시 시작됐습니다" in t
               and "직접 올려" not in t for t in svc.telegram.texts)


def test_run_forever_youtube_thread_survives_recovery_failure(env, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import threading
    import time as time_mod
    from src import orchestrator
    orch, svc, conn, _ = env
    queued_id = _publish(env)
    db.save_checkpoint(conn, queued_id, "youtube", {"state": "queued", "post_url": "https://jalcheck.com/post-1/", "at": 1})
    svc.youtube = FakeYouTube()
    now_due = datetime(2026, 12, 26, 21, 30, tzinfo=ZoneInfo("Asia/Seoul")).timestamp()
    monkeypatch.setattr(orchestrator.time, "time", lambda: now_due)
    monkeypatch.setattr(orchestrator.Orchestrator, "recover_youtube_uploads",
                        lambda self: (_ for _ in ()).throw(RuntimeError("정리 실패")))

    stop = threading.Event()
    svc.telegram.poll_decisions = lambda offset, wait_seconds=25: (stop.wait(0.05), ([], offset))[1]
    worker = threading.Thread(target=orchestrator.run_forever, args=(svc, stop))
    worker.start()
    try:
        deadline = time_mod.monotonic() + 5.0
        while time_mod.monotonic() < deadline:
            if db.get_job(conn, queued_id)["checkpoint"]["youtube"]["state"] == "done":
                break
            time_mod.sleep(0.02)
    finally:
        stop.set()
        worker.join(timeout=5)
    assert not worker.is_alive()
    assert db.get_job(conn, queued_id)["checkpoint"]["youtube"]["state"] == "done"
    assert len(svc.youtube.calls) == 1


def test_daily_slots_salt_differs_and_clip_regression():
    import random
    from datetime import date, datetime, timedelta
    from zoneinfo import ZoneInfo
    from src.clip_upload import daily_slots

    kst = ZoneInfo("Asia/Seoul")
    gap = 4 * 3600
    diff_days = 0
    for i in range(60):
        day = date(2026, 12, 1) + timedelta(days=i)
        clip_slots = daily_slots(day, 2, gap, kst)
        # salt가 없을 때 기존 random.Random(day.isoformat()) 결과와 완전히 같아야 함(클립 회귀)
        rng = random.Random(day.isoformat())
        offsets = sorted(rng.randint(0, 750 - 240) for _ in range(2))
        start = datetime(day.year, day.month, day.day, 9, tzinfo=kst)
        expected = [start + timedelta(minutes=off + idx * 240) for idx, off in enumerate(offsets)]
        assert clip_slots == expected

        yt_slots = daily_slots(day, 2, gap, kst, salt="youtube")
        assert yt_slots == daily_slots(day, 2, gap, kst, salt="youtube")
        assert all(start <= s <= start + timedelta(hours=12, minutes=30) for s in yt_slots)
        assert (yt_slots[1] - yt_slots[0]).total_seconds() >= gap
        if yt_slots != clip_slots:
            diff_days += 1
    assert diff_days >= 55


def test_pick_next_youtube_started_at_skipped_legacy_done_and_not_before(caplog):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src.clip_upload import daily_slots, pick_next

    kst = ZoneInfo("Asia/Seoul")
    t = lambda d, h, m=0: datetime(2026, 12, d, h, m, tzinfo=kst).timestamp()
    gap = 4 * 3600
    first, second = [s.timestamp() for s in daily_slots(datetime(2026, 12, 26).date(), 2, gap, kst, salt="youtube")]

    # skipped는 하루 횟수·간격에서 제외, 예전 done(started_at 없음)은 오류 없이 무시
    states = {
        1: {"state": "done", "video_id": "OLD", "at": t(26, 10)},
        2: {"state": "skipped", "at": t(26, 11)},
        3: {"state": "queued", "at": 100},
    }
    assert pick_next(states, first, 2, gap, salt="youtube") == 3

    # failed도 started_at으로 횟수·간격에 셈
    with_failed = {**states, 4: {"state": "failed", "started_at": t(26, 9), "at": t(26, 9)}}
    assert pick_next(with_failed, second - 1, 2, gap, salt="youtube") is None
    assert pick_next(with_failed, second, 2, gap, salt="youtube") == 3

    # not_before: 해당 한국 날짜 전에는 건너뛰고, 당일부터 선택. 잘못된 값은 경고 로그 후 그 작업만 건너뜀
    nb_states = {
        10: {"state": "queued", "at": 1, "not_before": "2026-12-27"},
        11: {"state": "queued", "at": 2, "not_before": "2026-13-40"},   # 잘못된 날짜
        12: {"state": "queued", "at": 5},
        13: {"state": "queued", "at": 5},                               # 같은 at이면 작업 번호 작은 것(12)
    }
    with caplog.at_level("WARNING"):
        assert pick_next(nb_states, first, 2, gap, salt="youtube") == 12
    assert any("not_before" in rec.message and "11" in rec.message for rec in caplog.records)

    # 다음 날(2026-12-27)에는 not_before="2026-12-27"인 10번이 at=1로 가장 먼저 선택됨
    next_first = daily_slots(datetime(2026, 12, 27).date(), 2, gap, kst, salt="youtube")[0].timestamp()
    assert pick_next(nb_states, next_first, 2, gap, salt="youtube") == 10


def test_next_youtube_job_public_lock_flow(env):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src.clip_upload import daily_slots
    from src.youtube_upload import YouTubeError

    orch, svc, conn, _ = env
    kst = ZoneInfo("Asia/Seoul")
    day = datetime(2026, 12, 26).date()
    gap = 4 * 3600
    first = daily_slots(day, 2, gap, kst, salt="youtube")[0].timestamp()

    q1 = db.create_job(conn, "첫 대기")
    db.save_checkpoint(conn, q1, "youtube", {"state": "queued", "post_url": "https://jalcheck.com/1/", "at": 100})
    svc.youtube = FakeYouTube(privacy="private")

    # 1) done이 하나도 없으면 videos.list 호출 없이 첫 영상 선택
    assert orch.next_youtube_job(first - 1) is None                    # 시각 전이면 선택 안 함
    assert orch.next_youtube_job(first) == q1
    assert svc.youtube.privacy_calls == []

    # 2) done이 생겼는데 아직 올릴 차례가 아니면 videos.list를 호출하지 않음
    done_id = db.create_job(conn, "이전 완료")
    db.save_checkpoint(conn, done_id, "youtube", {
        "state": "done", "started_at": int(first) - 86400, "video_id": "LAST1",
        "url": "https://youtube.com/shorts/LAST1", "at": int(first) - 86300,
    })
    assert orch.next_youtube_job(first - 1) is None
    assert svc.youtube.privacy_calls == []

    # 3) 올릴 차례가 됐는데 private -> 올리지 않고 queued 유지 + 텔레그램 한 번만 알림 + done에 표시
    svc.telegram.texts.clear()
    assert orch.next_youtube_job(first) is None
    assert svc.youtube.privacy_calls == ["LAST1"]
    assert db.get_job(conn, q1)["checkpoint"]["youtube"]["state"] == "queued"
    assert db.get_job(conn, done_id)["checkpoint"]["youtube"]["privacy_notified"] is True
    assert len(svc.telegram.texts) == 1 and "public" in svc.telegram.texts[0]

    # 재시작 뒤(새 Orchestrator) 다시 확인해도 반복 알림 없음
    orch2 = Orchestrator(conn, svc)
    assert orch2.next_youtube_job(first + 60) is None
    assert len(svc.telegram.texts) == 1

    # 4) 영상이 없음(None)도 잠금 + 한 번만 알림
    done2 = db.create_job(conn, "삭제된 완료")
    db.save_checkpoint(conn, done2, "youtube", {
        "state": "done", "started_at": int(first) - 50000, "video_id": "GONE1",
        "url": "https://youtube.com/shorts/GONE1", "at": int(first) - 49900,
    })
    svc.youtube.privacy = {"GONE1": None}
    assert orch2.next_youtube_job(first + 120) is None
    assert db.get_job(conn, done2)["checkpoint"]["youtube"]["privacy_notified"] is True
    assert len(svc.telegram.texts) == 2

    # 5) 조회 오류면 올리지 않고 알림 없이 다음 확인 때 다시 봄
    done3 = db.create_job(conn, "오류 확인용")
    db.save_checkpoint(conn, done3, "youtube", {
        "state": "done", "started_at": int(first) - 40000, "video_id": "ERR1",
        "url": "https://youtube.com/shorts/ERR1", "at": int(first) - 39900,
    })
    svc.youtube.privacy = {"ERR1": YouTubeError("일시 오류")}
    assert orch2.next_youtube_job(first + 180) is None
    assert "privacy_notified" not in db.get_job(conn, done3)["checkpoint"]["youtube"]
    assert len(svc.telegram.texts) == 2

    # 6) 나중에 public이 되면 저절로 이어짐
    svc.youtube.privacy = {"ERR1": "public"}
    assert orch2.next_youtube_job(first + 240) == q1


def test_youtube_failure_and_skip_do_not_resend_video_and_survive_notice_error(env):
    from src.youtube_upload import YouTubeError

    orch, svc, conn, _ = env
    # 1) 업로드 실패 시 영상·제목·설명을 재전송하지 않고, 알림 전송이 실패해도 장부(failed)는 정상 저장
    svc.youtube = FakeYouTube(fail=YouTubeError("일시 실패"))
    j_fail = _publish(env)
    svc.telegram.texts.clear()
    svc.telegram.videos.clear()
    svc.telegram.fail_video = True
    assert orch.finish_upload(j_fail) is None
    yt_fail = db.get_job(conn, j_fail)["checkpoint"]["youtube"]
    assert yt_fail["state"] == "failed" and isinstance(yt_fail["started_at"], int)
    assert len(svc.telegram.texts) == 1 and svc.telegram.videos == []
    assert "직접 올려" not in svc.telegram.texts[0]

    # 2) 건너뜀(숫자 불일치) 시 영상·제목·설명을 재전송하지 않고 짧은 글 안내 1건만
    svc.telegram.fail_video = False
    svc.telegram.requests.clear()
    svc.youtube = FakeYouTube()
    j_skip = _publish(env)
    svc.wp.edited = {db.get_job(conn, j_skip)["post_id"]: "<p>고친 본문</p>"}
    svc.telegram.texts.clear()
    svc.telegram.videos.clear()
    svc.telegram.fail_video = True
    assert orch.finish_upload(j_skip) is None
    yt_skip = db.get_job(conn, j_skip)["checkpoint"]["youtube"]
    assert yt_skip["state"] == "skipped" and "started_at" not in yt_skip
    assert len(svc.telegram.texts) == 1 and svc.telegram.videos == []
    assert "건너뛰고 다음 쇼츠로" in svc.telegram.texts[0] and "직접 올려" not in svc.telegram.texts[0]


# ── 리뷰 7건 회귀 테스트 ────────────────────────────────────────────
def test_send_upload_kit_does_not_overwrite_concurrent_youtube_state(env, monkeypatch):
    """1번 회귀: send_upload_kit이 대조하는 사이 jobctl·업로드가 상태를 바꾸면 덮어쓰지 않고 현재 상태로 안내."""
    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube()

    def run_race(concurrent_state):
        svc.telegram.requests.clear()
        job_id = db.create_job(conn, "근로장려금 신청 자격")
        orch.run_once()
        req = svc.telegram.requests[-1][1]
        svc.telegram.texts.clear()
        svc.telegram.videos = []
        real_check = orch.shorts_number_check

        def race_check(content, post_id, strict=False):
            res = real_check(content, post_id, strict=strict)
            db.save_checkpoint(conn, job_id, "youtube", concurrent_state)
            return res

        monkeypatch.setattr(orch, "shorts_number_check", race_check)
        assert orch.handle_decision(decision(job_id, "publish", req.nonce)) == "발행했습니다"
        monkeypatch.setattr(orch, "shorts_number_check", real_check)
        return job_id

    # (a) 그사이 done으로 끝남 -> done 유지 + 이미 올렸습니다 안내
    done_st = {"state": "done", "video_id": "VID77", "url": "https://youtube.com/shorts/VID77", "started_at": 100, "at": 105}
    j_done = run_race(done_st)
    assert db.get_job(conn, j_done)["checkpoint"]["youtube"] == done_st
    assert any("이미 올렸습니다" in t and "VID77" in t for t in svc.telegram.texts)
    assert "차례를 기다리는 중" not in svc.telegram.videos[-1][1]

    # (b) 그사이 uploading 중 -> uploading 유지 + 끝나지 않았습니다 안내
    up_st = {"state": "uploading", "started_at": 200, "at": 200}
    j_up = run_race(up_st)
    assert db.get_job(conn, j_up)["checkpoint"]["youtube"] == up_st
    assert "끝나지 않았습니다" in svc.telegram.videos[-1][1]

    # (c) 그사이 jobctl이 not_before와 함께 queued 등록 -> jobctl 값 보존 + 대기 안내
    q_st = {"state": "queued", "post_url": "https://jalcheck.com/q/", "at": 50, "not_before": "2026-12-30"}
    j_q = run_race(q_st)
    assert db.get_job(conn, j_q)["checkpoint"]["youtube"] == q_st
    assert "차례를 기다리는 중" in svc.telegram.videos[-1][1]


def test_finish_upload_aborts_when_state_or_order_changes_during_check(env, monkeypatch):
    """2번 회귀: 대조 중 jobctl로 not_before·순서가 바뀌거나 다른 작업이 --first로 오면 올리지·건너뛰지 않음."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src import orchestrator as orch_mod

    kst = ZoneInfo("Asia/Seoul")
    now = datetime(2026, 12, 26, 15, 0, tzinfo=kst).timestamp()
    monkeypatch.setattr(orch_mod.time, "time", lambda: now)
    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube()

    # (a) 대조 중 jobctl로 not_before 변경 -> 올리지 않고 새 not_before 보존
    j1 = _publish(env)
    real_check = orch.shorts_number_check
    monkeypatch.setattr(orch, "shorts_number_check", lambda c, p, strict=False: (
        db.queue_youtube_jobs(conn, [j1], not_before="2026-12-30", now=int(now)),
        real_check(c, p, strict=strict),
    )[1])
    assert orch.finish_upload(j1) is None
    assert svc.youtube.calls == []
    assert db.get_job(conn, j1)["checkpoint"]["youtube"]["state"] == "queued"
    assert db.get_job(conn, j1)["checkpoint"]["youtube"]["not_before"] == "2026-12-30"
    monkeypatch.setattr(orch, "shorts_number_check", real_check)

    # (b) 대조 중 같은 날짜로 순서(at)만 변경 -> 읽은 state와 달라 CAS 실패, 올리지 않음
    db.queue_youtube_jobs(conn, [j1], not_before="2026-12-26", now=1000)
    monkeypatch.setattr(orch, "shorts_number_check", lambda c, p, strict=False: (
        db.queue_youtube_jobs(conn, [j1], not_before="2026-12-26", now=2000),
        real_check(c, p, strict=strict),
    )[1])
    assert orch.finish_upload(j1) is None
    assert svc.youtube.calls == []
    assert db.get_job(conn, j1)["checkpoint"]["youtube"]["at"] == 2000
    monkeypatch.setattr(orch, "shorts_number_check", real_check)

    # (c) 대조 중 다른 작업이 --first로 진입 -> 전환 직전 재선정으로 올리지 않음(공개 조회 반복 없음)
    svc.telegram.requests.clear()
    j2 = _publish(env)
    db.queue_youtube_jobs(conn, [j1], not_before="2026-12-26", now=3000)
    db.queue_youtube_jobs(conn, [j2], not_before="2026-12-26", now=4000)
    svc.youtube.privacy_calls.clear()
    svc.youtube.recent_calls = 0
    monkeypatch.setattr(orch, "shorts_number_check", lambda c, p, strict=False: (
        db.queue_youtube_jobs(conn, [j2], first=True, now=5000),
        real_check(c, p, strict=strict),
    )[1])
    assert orch.finish_upload(j1) is None
    assert svc.youtube.calls == []
    assert svc.youtube.privacy_calls == [] and svc.youtube.recent_calls == 0
    assert db.get_job(conn, j1)["checkpoint"]["youtube"]["state"] == "queued"
    assert db.get_job(conn, j2)["checkpoint"]["youtube"]["state"] == "queued"
    monkeypatch.setattr(orch, "shorts_number_check", real_check)

    # (d) queued -> skipped 저장도 상태·순서가 바뀌면 건너뛰지 않고 수동 안내도 보내지 않음
    svc.telegram.texts.clear()
    svc.telegram.videos.clear()
    monkeypatch.setattr(orch, "shorts_number_check", lambda c, p, strict=False: (
        db.queue_youtube_jobs(conn, [j2], not_before="2026-12-30", now=6000),
        "1,200원",
    )[1])
    assert orch.finish_upload(j2) is None
    assert db.get_job(conn, j2)["checkpoint"]["youtube"]["state"] == "queued"
    assert db.get_job(conn, j2)["checkpoint"]["youtube"]["not_before"] == "2026-12-30"
    assert svc.telegram.texts == [] and svc.telegram.videos == []


def test_finish_upload_retries_done_save_briefly(env, monkeypatch):
    """3(a)번 회귀: 업로드 성공 뒤 done 저장이 일시 실패하면 짧게 몇 번 재시도해 저장한다."""
    from src import orchestrator as orch_mod

    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube()
    job_id = _publish(env)

    real_save = db.save_checkpoint
    attempts = {"done": 0}
    sleeps = []
    monkeypatch.setattr(orch_mod.time, "sleep", sleeps.append)

    def flaky_done(c, jid, stage, data):
        if jid == job_id and stage == "youtube" and data.get("state") == "done":
            attempts["done"] += 1
            if attempts["done"] < 3:
                raise sqlite3.OperationalError("일시 잠김")
        return real_save(c, jid, stage, data)

    monkeypatch.setattr(db, "save_checkpoint", flaky_done)
    assert orch.finish_upload(job_id) == "https://youtube.com/shorts/VID123"
    assert attempts["done"] == 3 and len(sleeps) == 2
    assert db.get_job(conn, job_id)["checkpoint"]["youtube"]["state"] == "done"


def test_public_lock_checks_recent_videos_when_latest_started_is_uploading_or_failed(env):
    """3(b)번 회귀: 가장 최근 시작 기록이 uploading·failed이면 recent_videos로 started_at 이후 영상을 확인한다."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    from src.clip_upload import daily_slots
    from src.youtube_upload import YouTubeError

    orch, svc, conn, _ = env
    kst = ZoneInfo("Asia/Seoul")
    day = datetime(2026, 12, 26).date()
    gap = 4 * 3600
    first = daily_slots(day, 2, gap, kst, salt="youtube")[0].timestamp()

    iso = lambda ts: datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    done_old = db.create_job(conn, "이전 완료")
    db.save_checkpoint(conn, done_old, "youtube", {
        "state": "done", "started_at": int(first) - 90000, "video_id": "OLD_DONE",
        "url": "https://youtube.com/shorts/OLD_DONE", "at": int(first) - 89900,
    })
    stuck = db.create_job(conn, "저장 실패 업로드")
    stuck_started = int(first) - 50000
    db.save_checkpoint(conn, stuck, "youtube", {
        "state": "uploading", "started_at": stuck_started, "at": stuck_started,
    })
    q1 = db.create_job(conn, "다음 대기")
    db.save_checkpoint(conn, q1, "youtube", {"state": "queued", "post_url": "https://jalcheck.com/q1/", "at": 100})

    # (a) started_at 이후 올라온 영상 중 비공개가 하나라도 있으면 잠금 + 그 기록에 1회 표시
    svc.youtube = FakeYouTube(
        privacy={"OLD_DONE": "public"},
        recent=[
            {"id": "PUB_NEW", "publishedAt": iso(stuck_started + 10), "privacyStatus": "public"},
            {"id": "PRIV_NEW", "publishedAt": iso(stuck_started + 20), "privacyStatus": "private"},
        ],
    )
    svc.telegram.texts.clear()
    assert orch.next_youtube_job(first) is None
    assert svc.youtube.recent_calls == 1 and svc.youtube.privacy_calls == []
    assert db.get_job(conn, stuck)["checkpoint"]["youtube"]["privacy_notified"] is True
    assert len(svc.telegram.texts) == 1 and "PRIV_NEW" in svc.telegram.texts[0]

    # 재확인해도 반복 알림 없음
    assert orch.next_youtube_job(first + 60) is None
    assert len(svc.telegram.texts) == 1

    # (b) 모두 public이 되면 잠금 해제
    svc.youtube.recent = [
        {"id": "PUB_NEW", "publishedAt": iso(stuck_started + 10), "privacyStatus": "public"},
        {"id": "PRIV_NEW", "publishedAt": iso(stuck_started + 20), "privacyStatus": "public"},
    ]
    assert orch.next_youtube_job(first + 120) == q1

    # (c) recent_videos 조회 오류면 이번에는 올리지 않음
    failed_job = db.create_job(conn, "재시작 실패")
    failed_started = int(first) - 40000
    db.save_checkpoint(conn, failed_job, "youtube", {
        "state": "failed", "started_at": failed_started, "at": failed_started + 5,
    })
    svc.youtube = FakeYouTube(privacy={"OLD_DONE": "public"}, recent=YouTubeError("조회 오류"))
    svc.telegram.texts.clear()
    assert orch.next_youtube_job(first + 180) is None
    assert "privacy_notified" not in db.get_job(conn, failed_job)["checkpoint"]["youtube"]
    assert svc.telegram.texts == []

    # (d) started_at 이후 올라온 영상이 하나도 없으면 기존 규칙대로 마지막 done을 확인
    svc.youtube = FakeYouTube(
        privacy={"OLD_DONE": "private"},
        recent=[{"id": "OLD_DONE", "publishedAt": iso(int(first) - 89900), "privacyStatus": "private"}],
    )
    assert orch.next_youtube_job(first + 240) is None
    assert svc.youtube.privacy_calls == ["OLD_DONE"]
    assert db.get_job(conn, done_old)["checkpoint"]["youtube"]["privacy_notified"] is True
    assert "privacy_notified" not in db.get_job(conn, failed_job)["checkpoint"]["youtube"]

    svc.youtube.privacy = {"OLD_DONE": "public"}
    assert orch.next_youtube_job(first + 300) == q1


def test_privacy_notified_saved_only_after_telegram_success(env):
    """4번 회귀: 텔레그램 전송이 실패하면 privacy_notified를 저장하지 않고 다음 확인 때 재시도."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    from src.clip_upload import daily_slots

    orch, svc, conn, _ = env
    kst = ZoneInfo("Asia/Seoul")
    first = daily_slots(datetime(2026, 12, 26).date(), 2, 4 * 3600, kst, salt="youtube")[0].timestamp()
    iso = lambda ts: datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    q1 = db.create_job(conn, "대기")
    db.save_checkpoint(conn, q1, "youtube", {"state": "queued", "post_url": "https://jalcheck.com/q/", "at": 100})
    done_id = db.create_job(conn, "비공개 완료")
    db.save_checkpoint(conn, done_id, "youtube", {
        "state": "done", "started_at": int(first) - 86400, "video_id": "V_PRIV",
        "url": "https://youtube.com/shorts/V_PRIV", "at": int(first) - 86300,
    })
    svc.youtube = FakeYouTube(privacy={"V_PRIV": "private"})

    # 1) done 경로: 전송 실패 -> privacy_notified 미저장
    real_send = svc.telegram.send_text
    svc.telegram.send_text = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("전송 실패"))
    assert orch.next_youtube_job(first) is None
    assert "privacy_notified" not in db.get_job(conn, done_id)["checkpoint"]["youtube"]

    # 다음 확인 때 전송 성공 -> 알림 1회 + privacy_notified 저장
    svc.telegram.send_text = real_send
    svc.telegram.texts.clear()
    assert orch.next_youtube_job(first + 60) is None
    assert db.get_job(conn, done_id)["checkpoint"]["youtube"]["privacy_notified"] is True
    assert len(svc.telegram.texts) == 1
    assert orch.next_youtube_job(first + 120) is None
    assert len(svc.telegram.texts) == 1

    # 2) recent_videos 경로(failed): 전송 실패 -> 미저장, 다음 성공 시 저장
    fail_id = db.create_job(conn, "실패 기록")
    fail_started = int(first) - 50000
    db.save_checkpoint(conn, fail_id, "youtube", {"state": "failed", "started_at": fail_started, "at": fail_started})
    svc.youtube = FakeYouTube(recent=[{"id": "V_FAIL", "publishedAt": iso(fail_started + 5), "privacyStatus": "private"}])
    svc.telegram.send_text = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("전송 실패"))
    assert orch.next_youtube_job(first + 180) is None
    assert "privacy_notified" not in db.get_job(conn, fail_id)["checkpoint"]["youtube"]

    svc.telegram.send_text = real_send
    svc.telegram.texts.clear()
    assert orch.next_youtube_job(first + 240) is None
    assert db.get_job(conn, fail_id)["checkpoint"]["youtube"]["privacy_notified"] is True
    assert len(svc.telegram.texts) == 1


def test_youtube_stops_after_2130_while_clip_runs_until_2200(env):
    """5번 회귀: 유튜브는 21시 35분(차례 21:30 + 여유 5분)을 지나면 새로 올리지 않지만, 클립은 기존처럼 22시 전까지 올린다."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    orch, svc, conn, _ = env
    kst = ZoneInfo("Asia/Seoul")
    t = lambda h, m=0, s=0: datetime(2026, 12, 26, h, m, s, tzinfo=kst).timestamp()

    jid = db.create_job(conn, "시간 마감 시험")
    db.save_checkpoint(conn, jid, "youtube", {"state": "queued", "post_url": "https://jalcheck.com/1/", "at": 100})
    db.save_checkpoint(conn, jid, "clip", {"state": "queued", "post_url": "https://jalcheck.com/1/", "at": 100})
    svc.youtube = FakeYouTube()

    assert orch.next_youtube_job(t(21, 30, 0)) == jid
    assert orch.next_youtube_job(t(21, 30, 50)) == jid     # 확인 주기(60초) 때문에 21:30 차례를 놓치지 않음
    assert orch.next_youtube_job(t(21, 35, 1)) is None
    assert orch.next_youtube_job(t(21, 36, 0)) is None
    assert orch.next_youtube_job(t(21, 50, 0)) is None

    # 클립은 기존 동작 그대로 22시 전까지 허용
    assert orch.next_clip_job(t(21, 31, 0)) == jid
    assert orch.next_clip_job(t(21, 59, 0)) == jid
    assert orch.next_clip_job(t(22, 0, 0)) is None


def test_recover_youtube_uploads_never_resends_video_and_notifies(env, monkeypatch, tmp_path):
    """6번 회귀: recover_youtube_uploads는 영상을 재전송하지 않고 짧은 글 안내만 보낸다."""
    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube()
    first = db.create_job(conn, "첫째 멈춤")
    second = db.create_job(conn, "둘째 멈춤")
    v1 = tmp_path / "v1.mp4"
    v2 = tmp_path / "v2.mp4"
    v1.write_bytes(b"mp4-1")
    v2.write_bytes(b"mp4-2")
    db.update_fields(conn, first, video_path=str(v1))
    db.update_fields(conn, second, video_path=str(v2))
    db.save_checkpoint(conn, first, "youtube", {"state": "uploading", "started_at": 1, "at": 1})
    db.save_checkpoint(conn, second, "youtube", {"state": "uploading", "started_at": 2, "at": 2})

    real = db.save_checkpoint

    def flaky(c, jid, stage, data):
        if jid == first and stage == "youtube":
            raise sqlite3.OperationalError("잠김")
        return real(c, jid, stage, data)

    monkeypatch.setattr(db, "save_checkpoint", flaky)
    svc.telegram.texts.clear()
    svc.telegram.videos = []

    assert orch.recover_youtube_uploads() == [second]
    assert svc.telegram.videos == []
    assert any(f"[작업 {first}]" in t and "직접 올려" not in t for t in svc.telegram.texts)
    assert any(f"[작업 {second}]" in t and "직접 올려" not in t for t in svc.telegram.texts)


def test_run_forever_youtube_thread_retries_db_connect_and_respects_stop(env, monkeypatch, caplog):
    """7번 회귀: 유튜브 업로드 스레드 DB 연결 실패 시 로그를 남기고 stop을 확인하며 재연결한다."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import threading
    import time as time_mod
    from src import orchestrator

    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube()
    queued_id = _publish(env)
    now_due = datetime(2026, 12, 26, 21, 30, tzinfo=ZoneInfo("Asia/Seoul")).timestamp()
    monkeypatch.setattr(orchestrator.time, "time", lambda: now_due)
    monkeypatch.setattr(orchestrator, "YOUTUBE_DB_RETRY_SECONDS", 0.01)

    real_connect = db.connect
    yt_attempts = {"n": 0}

    def flaky_connect(path):
        if threading.current_thread().name == "youtube-upload":
            yt_attempts["n"] += 1
            if yt_attempts["n"] <= 2:
                raise sqlite3.OperationalError("DB 연결 실패")
        return real_connect(path)

    monkeypatch.setattr(db, "connect", flaky_connect)
    stop = threading.Event()
    svc.telegram.poll_decisions = lambda offset, wait_seconds=25: (stop.wait(0.05), ([], offset))[1]
    with caplog.at_level("ERROR"):
        worker = threading.Thread(target=orchestrator.run_forever, args=(svc, stop))
        worker.start()
        try:
            deadline = time_mod.monotonic() + 5.0
            while time_mod.monotonic() < deadline:
                if db.get_job(conn, queued_id)["checkpoint"]["youtube"]["state"] == "done":
                    break
                time_mod.sleep(0.02)
        finally:
            stop.set()
            worker.join(timeout=5)
    assert not worker.is_alive()
    assert yt_attempts["n"] == 3
    assert db.get_job(conn, queued_id)["checkpoint"]["youtube"]["state"] == "done"
    assert any("유튜브 업로드 스레드 DB 연결 실패" in rec.message for rec in caplog.records)

    # 계속 실패해도 stop.set()이면 즉시 빠져나옴
    always_fail_attempts = {"n": 0}
    stop2 = threading.Event()

    def always_fail(path):
        if threading.current_thread().name == "youtube-upload":
            always_fail_attempts["n"] += 1
            raise sqlite3.OperationalError("계속 실패")
        return real_connect(path)

    monkeypatch.setattr(db, "connect", always_fail)
    svc.telegram.poll_decisions = lambda offset, wait_seconds=25: (stop2.wait(0.05), ([], offset))[1]
    worker2 = threading.Thread(target=orchestrator.run_forever, args=(svc, stop2))
    worker2.start()
    try:
        deadline = time_mod.monotonic() + 5.0
        while time_mod.monotonic() < deadline and always_fail_attempts["n"] < 2:
            time_mod.sleep(0.01)
    finally:
        stop2.set()
        worker2.join(timeout=5)
    assert not worker2.is_alive()
    assert always_fail_attempts["n"] >= 2


# ── 네이버 클립 자동 업로드 ──────────────────────────────────────────
class FakeClip:
    def __init__(self, fail=None, mode="semi"):
        from src.clip_upload import ClipSettings
        self.calls, self.fail, self.settings = [], fail, ClipSettings(mode=mode)

    def upload(self, video, description, shot):
        from src.clip_upload import ClipResult
        self.calls.append((Path(video).name, description))
        if self.fail:
            raise self.fail
        shot.write_bytes(b"png")
        return ClipResult("drafted" if self.settings.mode == "semi" else "done", "https://clipcreators.naver.com/web/draft/1", shot)


def test_clip_queued_on_publish_and_drafted_by_worker(env):
    orch, svc, conn, _ = env
    svc.clip = FakeClip()
    job_id = _publish(env)
    assert svc.clip.calls == []                                  # 발행 때는 기록만(간격에 맞춰 스레드가 올림)
    assert db.get_job(conn, job_id)["checkpoint"]["clip"]["state"] == "queued"
    assert "지금 직접 올리지 마세요" in svc.telegram.videos[0][1]
    assert orch.finish_clip(job_id) == "drafted"
    name, desc = svc.clip.calls[0]
    assert name == "short.mp4" and desc.startswith(good_data()["shorts"]["title"])
    clip = db.get_job(conn, job_id)["checkpoint"]["clip"]
    assert clip["state"] == "drafted" and clip["started_at"] and clip["draft_url"].endswith("/draft/1")
    assert "[등록]" in svc.telegram.documents[0][1]
    assert orch.finish_clip(job_id) is None and len(svc.clip.calls) == 1     # 두 번 꺼내도 한 번만
    orch.send_upload_kit(job_id, "https://jalcheck.com/x/")                    # 안내를 다시 보내도 다시 기록 안 함
    assert db.get_job(conn, job_id)["checkpoint"]["clip"]["state"] == "drafted"


def test_clip_not_queued_when_numbers_differ(env):
    orch, svc, conn, _ = env
    svc.clip = FakeClip()
    job_id = _publish(env, edit=True)
    assert "clip" not in db.get_job(conn, job_id)["checkpoint"]
    assert "숫자가 달라 자동으로 건너뛰었습니다" in svc.telegram.videos[0][1]
    assert "직접 올려" not in svc.telegram.videos[0][1]


def test_clip_failure_never_retries(env):
    orch, svc, conn, _ = env
    from src.clip_upload import ClipError
    svc.clip = FakeClip(fail=ClipError("초안 화면으로 넘어가지 않았습니다"))
    job_id = _publish(env)
    svc.telegram.texts.clear()
    assert orch.finish_clip(job_id) == "failed"
    assert "넘어가지 않았습니다" in svc.telegram.texts[0] and "건너뛰고 다음 쇼츠로" in svc.telegram.texts[0]
    assert "직접 올려" not in svc.telegram.texts[0]
    svc.clip.fail = None
    assert orch.finish_clip(job_id) is None and len(svc.clip.calls) == 1
    assert orch.next_clip_job() is None


def test_clip_login_required_asks_remote_login(env):
    orch, svc, conn, _ = env
    from src import login_watch
    from src.clip_upload import ClipLoginRequired

    # sent=True(파일 전송 뒤 로그인 화면) -> failed + 원격 로그인 안내 + login_watch 풀림 기록
    svc.clip = FakeClip(fail=ClipLoginRequired("로그인 풀림", sent=True))
    job_id = _publish(env)
    svc.telegram.texts.clear()
    assert orch.finish_clip(job_id) == "failed"
    assert len(svc.telegram.texts) == 1 and "다시 로그인해 주세요" in svc.telegram.texts[0]
    assert "직접 올려" not in svc.telegram.texts[0]
    assert login_watch.is_ok(svc.settings.data_dir, "clip") is False


def test_clip_rechecks_numbers_before_upload(env):
    orch, svc, conn, _ = env
    svc.clip = FakeClip()
    job_id = _publish(env)
    svc.wp.edited = {db.get_job(conn, job_id)["post_id"]: "<p>직접 고친 본문</p>"}
    assert orch.finish_clip(job_id) == "skipped" and svc.clip.calls == []


def test_clip_crash_mid_upload_not_repeated(env):
    orch, svc, conn, _ = env
    svc.clip = FakeClip()
    job_id = _publish(env)
    db.save_checkpoint(conn, job_id, "clip", {"state": "uploading", "started_at": 1, "at": 1})
    assert orch.finish_clip(job_id) is None and svc.clip.calls == []


@pytest.mark.parametrize("count", [1, 2, 3])
def test_daily_slots(count):
    from datetime import date, datetime, timedelta
    from zoneinfo import ZoneInfo
    from src.clip_upload import daily_slots
    kst = ZoneInfo("Asia/Seoul")
    gap = 4 * 3600
    schedules = set()
    minutes = set()
    for i in range(365):
        day = date(2026, 1, 1) + timedelta(days=i)
        slots = daily_slots(day, count, gap, kst)
        assert len(slots) == count
        assert slots == daily_slots(day, count, gap, kst)
        start = datetime(day.year, day.month, day.day, 9, tzinfo=kst)
        assert all(start <= slot <= start + timedelta(hours=12, minutes=30) for slot in slots)
        assert all((b - a).total_seconds() >= gap for a, b in zip(slots, slots[1:]))
        schedules.add(tuple(slot.time() for slot in slots))
        minutes.update(slot.minute for slot in slots)
    assert len(schedules) > 250
    assert minutes == set(range(60))


def test_daily_slots_when_gap_cannot_fit():
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from src.clip_upload import daily_slots
    kst = ZoneInfo("Asia/Seoul")
    start = datetime(2026, 12, 9, 9, tzinfo=kst)
    assert daily_slots(start.date(), 3, 7 * 3600, kst) == [
        start, start + timedelta(minutes=375), start + timedelta(minutes=750)]


def test_pick_next_clip_spacing_and_daily_cap():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src.clip_upload import daily_slots, pick_next
    kst = ZoneInfo("Asia/Seoul")
    t = lambda h, m=0: datetime(2026, 12, 9, h, m, tzinfo=kst).timestamp()
    gap = 4 * 3600
    first, second = [s.timestamp() for s in daily_slots(datetime(2026, 12, 9).date(), 2, gap, kst)]
    q = {1: {"state": "queued", "at": t(8)}, 2: {"state": "queued", "at": t(7)}}
    assert pick_next(q, t(6), 2, gap) is None                    # 새벽엔 안 올림
    assert pick_next(q, first - 1, 2, gap) is None
    assert pick_next(q, first, 2, gap) == 2                       # 가장 오래 기다린 것부터
    assert pick_next(q, t(21, 59), 2, gap) == 2
    assert pick_next(q, t(22), 2, gap) is None
    one = {**q, 3: {"state": "drafted", "started_at": t(9)}}
    assert pick_next(one, second - 1, 2, gap) is None
    assert pick_next(one, second, 2, gap) == 2
    late = {**q, 3: {"state": "drafted", "started_at": t(17, 45)}}
    assert pick_next(late, t(21, 44), 2, gap) is None             # 슬롯이 지나도 실제 시작부터 4시간
    assert pick_next(late, t(21, 45), 2, gap) == 2
    two = {**one, 4: {"state": "failed", "started_at": t(13, 30)}}
    assert pick_next(two, t(21, 59), 2, gap) is None              # 하루 2편(실패도 셈)
    yesterday = {**q, 3: {"state": "done", "started_at": t(9) - 86400}, 4: {"state": "done", "started_at": t(15) - 86400}}
    assert pick_next(yesterday, first, 2, gap) == 2


def test_clip_helpers():
    from src.clip_upload import is_login_page, parse_category
    assert parse_category("경제 / 재테크") == ("경제", "재테크")
    with pytest.raises(ValueError):
        parse_category("경제")
    assert is_login_page("https://nid.naver.com/nidlogin.login")
    assert is_login_page("https://clipcreators.naver.com/web/upload", "자동입력 방지문자를 입력해 주세요")
    assert not is_login_page("https://clipcreators.naver.com/web/upload", "동영상 업로드")


def test_clip_reannounce_shows_state_and_recover_stuck_upload(env):
    orch, svc, conn, _ = env
    svc.clip = FakeClip()
    job_id = _publish(env)
    db.save_checkpoint(conn, job_id, "clip", {"state": "uploading", "started_at": 1, "at": 1})
    orch.send_upload_kit(job_id, "https://jalcheck.com/x/")
    assert "끝나지 않아" in svc.telegram.videos[-1][1] and "직접 올려" not in svc.telegram.videos[-1][1]
    svc.telegram.texts.clear()
    assert orch.recover_clip_uploads() == [job_id]               # 실행기 재시작 때 멈춘 업로드를 알림
    assert db.get_job(conn, job_id)["checkpoint"]["clip"]["state"] == "failed"
    assert "다시 시작됐습니다" in svc.telegram.texts[0] and "건너뛰고 다음 쇼츠로" in svc.telegram.texts[0]
    assert "직접 올려" not in svc.telegram.texts[0]
    assert orch.recover_clip_uploads() == []
    assert db.clip_states(conn) == {job_id: db.get_job(conn, job_id)["checkpoint"]["clip"]}


def test_recover_clip_uploads_continues_when_one_record_fails(env, monkeypatch):
    orch, svc, conn, _ = env
    svc.clip = FakeClip()
    first = db.create_job(conn, "첫째 클립 멈춤")
    second = db.create_job(conn, "둘째 클립 멈춤")
    db.save_checkpoint(conn, first, "clip", {"state": "uploading", "started_at": 1, "at": 1})
    db.save_checkpoint(conn, second, "clip", {"state": "uploading", "started_at": 2, "at": 2})

    real = db.save_checkpoint

    def flaky(c, jid, stage, data):
        if jid == first and stage == "clip":
            raise sqlite3.OperationalError("잠김")
        return real(c, jid, stage, data)

    monkeypatch.setattr(db, "save_checkpoint", flaky)
    assert orch.recover_clip_uploads() == [second]               # 기록 실패 건은 목록에서 제외
    assert db.get_job(conn, first)["checkpoint"]["clip"]["state"] == "uploading"
    assert db.get_job(conn, second)["checkpoint"]["clip"]["state"] == "failed"
    assert sum(f"[작업 {first}]" in t for t in svc.telegram.texts) == 1
    assert sum(f"[작업 {second}]" in t for t in svc.telegram.texts) == 1
    assert len(svc.telegram.texts) == 2
    assert svc.clip.calls == []

    monkeypatch.setattr(db, "save_checkpoint", real)
    assert orch.recover_clip_uploads() == [first]                # 다음 재시작 때 다시 정리
    assert db.get_job(conn, first)["checkpoint"]["clip"]["state"] == "failed"
    assert svc.clip.calls == []


def test_clip_uploader_stops_chrome_when_tunnel_fails(monkeypatch, tmp_path):
    from src.clip_upload import ClipConnectError, ClipError, ClipSettings, ClipUploader
    u = ClipUploader(ClipSettings())
    log = []
    monkeypatch.setattr(u, "start_chrome", lambda: log.append("start"))
    monkeypatch.setattr(u, "stop_chrome", lambda: log.append("stop"))
    monkeypatch.setattr(u, "open_tunnel", lambda: (_ for _ in ()).throw(ClipError("포트 사용 중")))
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    with pytest.raises(ClipError) as exc:
        u.upload(video, "설명", tmp_path / "s.png")
    assert not isinstance(exc.value, ClipConnectError)
    assert log == ["start", "stop"]


def _install_fake_playwright(monkeypatch, *, connect_error=None, new_page_error=None, page=None):
    """실제 Playwright/네트워크 없이 sync_playwright()를 흉내 낸다."""
    import sys
    import types
    from contextlib import contextmanager

    class FakePage:
        url = "https://clipcreators.naver.com/web/upload"
        closed = False

        def close(self):
            self.closed = True

    class FakeContext:
        def new_page(self):
            if new_page_error:
                raise new_page_error
            return page or FakePage()

    class FakeBrowser:
        contexts = [FakeContext()]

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


def test_clip_error_classification_start_chrome_tunnel_wait_cdp(monkeypatch):
    import subprocess
    import urllib.request
    import src.clip_upload as cu

    u = cu.ClipUploader(cu.ClipSettings())
    assert issubclass(cu.ClipConnectError, cu.ClipError)

    # 1) ssh 종료 코드 255 -> ClipConnectError
    monkeypatch.setattr(u, "_ssh", lambda cmd, timeout=40: subprocess.CompletedProcess(
        ["ssh"], 255, stdout="", stderr="ssh: connect to host acer port 22: No route to host"))
    with pytest.raises(cu.ClipConnectError):
        u.start_chrome()

    # 2) ssh TimeoutExpired -> ClipConnectError
    def _timeout(cmd, timeout=40):
        raise subprocess.TimeoutExpired(cmd="ssh", timeout=timeout)
    monkeypatch.setattr(u, "_ssh", _timeout)
    with pytest.raises(cu.ClipConnectError):
        u.start_chrome()

    # 3) PORT_BUSY -> 기존 ClipError (ClipConnectError 아님)
    monkeypatch.setattr(u, "_ssh", lambda cmd, timeout=40: subprocess.CompletedProcess(
        ["ssh"], 3, stdout="PORT_BUSY\n", stderr=""))
    with pytest.raises(cu.ClipError) as exc:
        u.start_chrome()
    assert not isinstance(exc.value, cu.ClipConnectError)

    # 4) 255가 아닌 systemctl 실패 -> 기존 ClipError (ClipConnectError 아님)
    monkeypatch.setattr(u, "_ssh", lambda cmd, timeout=40: subprocess.CompletedProcess(
        ["ssh"], 1, stdout="", stderr="Failed to start chrome-clip.service"))
    with pytest.raises(cu.ClipError) as exc:
        u.start_chrome()
    assert not isinstance(exc.value, cu.ClipConnectError)

    # 5) open_tunnel 실패 -> 기존 ClipError (ClipConnectError 아님)
    monkeypatch.setattr(u, "_port_free", lambda: False)
    with pytest.raises(cu.ClipError) as exc:
        u.open_tunnel()
    assert not isinstance(exc.value, cu.ClipConnectError)

    # 6) wait_cdp 시간 초과 -> ClipConnectError (실제 네트워크·sleep 없음)
    ticks = iter([1000.0, 1001.0, 2000.0])
    monkeypatch.setattr(cu.time, "time", lambda: next(ticks))
    monkeypatch.setattr(cu.time, "sleep", lambda s: None)
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(OSError("refused")))
    with pytest.raises(cu.ClipConnectError):
        u.wait_cdp()


def test_clip_upload_cdp_new_page_fill_and_cleanup_error_isolation(monkeypatch, tmp_path):
    from src.clip_upload import ClipConnectError, ClipError, ClipLoginRequired, ClipSettings, ClipUploader

    video = tmp_path / "v.mp4"
    video.write_bytes(b"mp4")
    shot = tmp_path / "s.png"

    class FakeTunnel:
        def __init__(self, fail_terminate=False):
            self.terminated = False
            self.fail_terminate = fail_terminate

        def terminate(self):
            self.terminated = True
            if self.fail_terminate:
                raise OSError("tunnel terminate error")

        def wait(self, timeout=10):
            return 0

        def kill(self):
            pass

    def make_uploader(tunnel=None, fail_stop=False):
        u = ClipUploader(ClipSettings())
        t = tunnel or FakeTunnel()
        monkeypatch.setattr(u, "start_chrome", lambda: None)
        monkeypatch.setattr(u, "open_tunnel", lambda: t)
        monkeypatch.setattr(u, "wait_cdp", lambda: None)
        if fail_stop:
            monkeypatch.setattr(u, "stop_chrome", lambda: (_ for _ in ()).throw(RuntimeError("stop failed")))
        else:
            monkeypatch.setattr(u, "stop_chrome", lambda: None)
        return u, t

    # connect_over_cdp 실패 -> ClipConnectError, 정리 오류가 원래 오류를 덮지 않음
    _install_fake_playwright(monkeypatch, connect_error=RuntimeError("ECONNREFUSED"))
    u, t = make_uploader(FakeTunnel(fail_terminate=True), fail_stop=True)
    with pytest.raises(ClipConnectError, match="ECONNREFUSED"):
        u.upload(video, "설명", shot)
    assert t.terminated

    # ctx.new_page() 실패 -> ClipConnectError가 아님
    _install_fake_playwright(monkeypatch, new_page_error=RuntimeError("target closed"))
    u, _ = make_uploader()
    with pytest.raises(RuntimeError, match="target closed") as exc:
        u.upload(video, "설명", shot)
    assert not isinstance(exc.value, ClipConnectError)

    # _fill 실패(일반 ClipError) -> ClipConnectError가 아님
    _install_fake_playwright(monkeypatch)
    u, _ = make_uploader()
    monkeypatch.setattr(u, "_fill", lambda *a: (_ for _ in ()).throw(ClipError("업로드 화면 오류")))
    with pytest.raises(ClipError) as exc:
        u.upload(video, "설명", shot)
    assert not isinstance(exc.value, ClipConnectError)

    # _fill에서 혹시 ClipConnectError가 올라와도 절대 ClipConnectError로 내보내지 않음
    u, _ = make_uploader()
    monkeypatch.setattr(u, "_fill", lambda *a: (_ for _ in ()).throw(ClipConnectError("중간 끊김")))
    with pytest.raises(ClipError, match="중간 끊김") as exc:
        u.upload(video, "설명", shot)
    assert not isinstance(exc.value, ClipConnectError)

    # _fill에서 ClipLoginRequired -> 그대로 ClipLoginRequired
    u, _ = make_uploader()
    monkeypatch.setattr(u, "_fill", lambda *a: (_ for _ in ()).throw(ClipLoginRequired("로그인 필요")))
    with pytest.raises(ClipLoginRequired):
        u.upload(video, "설명", shot)


def test_clip_new_page_and_fill_failure_stay_failed_without_retry(env, monkeypatch):
    from src.clip_upload import ClipError, ClipSettings, ClipUploader

    orch, svc, conn, _ = env
    u = ClipUploader(ClipSettings())
    monkeypatch.setattr(u, "start_chrome", lambda: None)
    monkeypatch.setattr(u, "open_tunnel", lambda: type("T", (), {"terminate": lambda s: None, "wait": lambda s, timeout=10: 0})())
    monkeypatch.setattr(u, "wait_cdp", lambda: None)
    monkeypatch.setattr(u, "stop_chrome", lambda: None)
    svc.clip = u

    # 1) new_page 실패 -> failed, 재시도 없음
    _install_fake_playwright(monkeypatch, new_page_error=RuntimeError("new_page failed"))
    j1 = _publish(env)
    svc.telegram.texts.clear()
    assert orch.finish_clip(j1) == "failed"
    assert db.get_job(conn, j1)["checkpoint"]["clip"]["state"] == "failed"
    assert orch.finish_clip(j1) is None

    # 2) _fill 실패 -> failed, 재시도 없음
    _install_fake_playwright(monkeypatch)
    monkeypatch.setattr(u, "_fill", lambda *a: (_ for _ in ()).throw(ClipError("폼 오류")))
    svc.telegram.requests.clear()
    j2 = _publish(env)
    svc.telegram.texts.clear()
    assert orch.finish_clip(j2) == "failed"
    assert db.get_job(conn, j2)["checkpoint"]["clip"]["state"] == "failed"
    assert orch.finish_clip(j2) is None
    assert orch.next_clip_job() is None


def test_clip_port_busy_stays_failed_without_retry(env, monkeypatch):
    import subprocess
    from src.clip_upload import ClipSettings, ClipUploader

    orch, svc, conn, _ = env
    u = ClipUploader(ClipSettings())
    monkeypatch.setattr(u, "_ssh", lambda cmd, timeout=40: subprocess.CompletedProcess(
        ["ssh"], 3, stdout="PORT_BUSY\n", stderr=""))
    monkeypatch.setattr(u, "stop_chrome", lambda: None)
    svc.clip = u

    job_id = _publish(env)
    svc.telegram.texts.clear()
    assert orch.finish_clip(job_id) == "failed"
    clip = db.get_job(conn, job_id)["checkpoint"]["clip"]
    assert clip["state"] == "failed"
    assert "retry_after" not in clip and "connect_noted" not in clip
    assert orch.finish_clip(job_id) is None


def test_clip_connect_error_requeues_preserves_order_quota_and_30min_backoff(env, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import src.orchestrator as orch_mod
    from src.clip_upload import ClipConnectError, daily_slots

    kst = ZoneInfo("Asia/Seoul")
    orch, svc, conn, _ = env
    svc.settings = Settings(
        **{**svc.settings.__dict__, "clip_daily_max": 1, "clip_min_gap_hours": 4.0},
    )
    svc.clip = FakeClip(fail=ClipConnectError("에이서 SSH 연결 실패: No route to host"))

    slot = daily_slots(datetime(2026, 12, 22).date(), 1, 4 * 3600, kst)[0].timestamp()
    t_first_q = int(slot - 7200)
    t_second_q = int(slot - 3600)
    t_try = int(slot + 60)

    monkeypatch.setattr(orch_mod.time, "time", lambda: t_first_q)
    first = _publish(env)
    svc.telegram.requests.clear()
    monkeypatch.setattr(orch_mod.time, "time", lambda: t_second_q)
    second = _publish(env)
    first_post_url = db.get_job(conn, first)["checkpoint"]["clip"]["post_url"]
    svc.telegram.texts.clear()

    # 첫 번째 작업이 연결 실패 -> queued 유지, at·post_url 보존, started_at 제거, retry_after=+30분
    monkeypatch.setattr(orch_mod.time, "time", lambda: t_try)
    assert orch.finish_clip(first) == "queued"
    clip = db.get_job(conn, first)["checkpoint"]["clip"]
    assert clip["state"] == "queued"
    assert clip["post_url"] == first_post_url
    assert clip["at"] == t_first_q                      # uploading 저장의 started로 덮어쓰지 않음
    assert "started_at" not in clip                     # 하루 횟수·간격에 안 셈
    assert clip["retry_after"] == t_try + orch_mod.CLIP_CONNECT_RETRY_SECONDS
    assert clip["connect_noted"] == "2026-12-22"

    # 안내 문구 확인
    assert len(svc.telegram.texts) == 1
    msg = svc.telegram.texts[0]
    assert "에이서에 연결이 안 돼" in msg and "아무것도 올라가지 않았" in msg
    assert "직접 올리지 마세요" in msg and "No route to host" in msg

    # 30분 동안은 같은 에이서를 쓰는 다른 클립(second)도 기다림
    assert orch.next_clip_job(t_try + orch_mod.CLIP_CONNECT_RETRY_SECONDS - 1) is None
    # 30분 뒤에는 하루 횟수(daily_max=1)·간격(4시간)을 쓰지 않았고, 대기 순서(first < second)도 유지됨
    assert orch.next_clip_job(t_try + orch_mod.CLIP_CONNECT_RETRY_SECONDS) == first


def test_clip_connect_error_notifies_once_per_kst_day_and_again_next_day(env, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import src.orchestrator as orch_mod
    from src.clip_upload import ClipConnectError

    kst = ZoneInfo("Asia/Seoul")
    orch, svc, conn, _ = env
    svc.clip = FakeClip(fail=ClipConnectError("에이서 SSH 연결 시간 초과"))

    t0 = int(datetime(2026, 12, 22, 10, 0, tzinfo=kst).timestamp())
    monkeypatch.setattr(orch_mod.time, "time", lambda: t0 - 600)
    job_id = _publish(env)
    orig_at = db.get_job(conn, job_id)["checkpoint"]["clip"]["at"]
    svc.telegram.texts.clear()

    # 12-22 첫 실패 -> 알림 1회
    monkeypatch.setattr(orch_mod.time, "time", lambda: t0)
    assert orch.finish_clip(job_id) == "queued"
    assert len(svc.telegram.texts) == 1
    assert db.get_job(conn, job_id)["checkpoint"]["clip"]["connect_noted"] == "2026-12-22"

    # 같은 한국 날짜(12-22 23:30 KST) 재실패 -> 추가 알림 없음, connect_noted·at 유지
    t_same = int(datetime(2026, 12, 22, 23, 30, tzinfo=kst).timestamp())
    monkeypatch.setattr(orch_mod.time, "time", lambda: t_same)
    assert orch.finish_clip(job_id) == "queued"
    assert len(svc.telegram.texts) == 1
    clip = db.get_job(conn, job_id)["checkpoint"]["clip"]
    assert clip["connect_noted"] == "2026-12-22"
    assert clip["at"] == orig_at
    assert clip["retry_after"] == t_same + orch_mod.CLIP_CONNECT_RETRY_SECONDS

    # 다음 한국 날짜(12-23 00:05 KST, UTC 기준으론 아직 12-22) 재실패 -> 그날 1회 다시 알림
    t_next = int(datetime(2026, 12, 23, 0, 5, tzinfo=kst).timestamp())
    monkeypatch.setattr(orch_mod.time, "time", lambda: t_next)
    assert orch.finish_clip(job_id) == "queued"
    assert len(svc.telegram.texts) == 2
    assert db.get_job(conn, job_id)["checkpoint"]["clip"]["connect_noted"] == "2026-12-23"

    # 같은 날(12-23 10:00 KST) 또 실패 -> 추가 알림 없음
    t_next_later = int(datetime(2026, 12, 23, 10, 0, tzinfo=kst).timestamp())
    monkeypatch.setattr(orch_mod.time, "time", lambda: t_next_later)
    assert orch.finish_clip(job_id) == "queued"
    assert len(svc.telegram.texts) == 2


def test_clip_connect_error_save_failure_sends_no_notice_and_leaves_uploading(env, monkeypatch):
    from src.clip_upload import ClipConnectError

    orch, svc, conn, _ = env
    svc.clip = FakeClip(fail=ClipConnectError("연결 불가"))
    job_id = _publish(env)
    svc.telegram.texts.clear()

    real_save = db.save_checkpoint

    def fail_on_requeue(c, jid, stage, data):
        if jid == job_id and stage == "clip" and data.get("state") == "queued":
            raise sqlite3.OperationalError("database is locked")
        return real_save(c, jid, stage, data)

    monkeypatch.setattr(db, "save_checkpoint", fail_on_requeue)
    with pytest.raises(sqlite3.OperationalError):
        orch.finish_clip(job_id)
    assert svc.telegram.texts == []                              # 저장 실패 시 안내 안 보냄
    assert db.get_job(conn, job_id)["checkpoint"]["clip"]["state"] == "uploading"

    # 재시작 때 기존 recover_clip_uploads가 정리
    monkeypatch.setattr(db, "save_checkpoint", real_save)
    assert orch.recover_clip_uploads() == [job_id]
    assert db.get_job(conn, job_id)["checkpoint"]["clip"]["state"] == "failed"


def test_clip_retry_cleans_retry_fields_on_success_failed_and_skipped(env):
    from src.clip_upload import ClipConnectError, ClipError

    orch, svc, conn, _ = env

    # 1) 연결 실패 후 재시도 성공 -> retry_after·connect_noted 제거
    svc.clip = FakeClip(fail=ClipConnectError("일시 단절"))
    j_ok = _publish(env)
    assert orch.finish_clip(j_ok) == "queued"
    assert "retry_after" in db.get_job(conn, j_ok)["checkpoint"]["clip"]
    svc.clip.fail = None
    assert orch.finish_clip(j_ok) == "drafted"
    clip_ok = db.get_job(conn, j_ok)["checkpoint"]["clip"]
    assert clip_ok["state"] == "drafted" and clip_ok["started_at"]
    assert "retry_after" not in clip_ok and "connect_noted" not in clip_ok

    # 2) 연결 실패 후 재시도에서 일반 실패(failed) -> retry_after·connect_noted 제거
    svc.clip = FakeClip(fail=ClipConnectError("일시 단절"))
    svc.telegram.requests.clear()
    j_fail = _publish(env)
    assert orch.finish_clip(j_fail) == "queued"
    svc.clip.fail = ClipError("초안 실패")
    assert orch.finish_clip(j_fail) == "failed"
    clip_fail = db.get_job(conn, j_fail)["checkpoint"]["clip"]
    assert clip_fail["state"] == "failed"
    assert "retry_after" not in clip_fail and "connect_noted" not in clip_fail

    # 3) 연결 실패 후 재시도 직전 숫자 불일치(skipped) -> retry_after·connect_noted 제거
    svc.clip = FakeClip(fail=ClipConnectError("일시 단절"))
    svc.telegram.requests.clear()
    j_skip = _publish(env)
    assert orch.finish_clip(j_skip) == "queued"
    svc.wp.edited = {db.get_job(conn, j_skip)["post_id"]: "<p>고친 본문</p>"}
    assert orch.finish_clip(j_skip) == "skipped"
    clip_skip = db.get_job(conn, j_skip)["checkpoint"]["clip"]
    assert clip_skip["state"] == "skipped"
    assert "retry_after" not in clip_skip and "connect_noted" not in clip_skip

    # 4) 연결 실패 후 재시도 중 중단(uploading) 복구 -> retry_after·connect_noted 제거
    svc.clip = FakeClip(fail=ClipConnectError("일시 단절"))
    svc.telegram.requests.clear()
    j_rec = _publish(env)
    assert orch.finish_clip(j_rec) == "queued"
    prev = db.get_job(conn, j_rec)["checkpoint"]["clip"]
    db.save_checkpoint(conn, j_rec, "clip", {**prev, "state": "uploading", "started_at": 123, "at": 123})
    assert orch.recover_clip_uploads() == [j_rec]
    clip_rec = db.get_job(conn, j_rec)["checkpoint"]["clip"]
    assert clip_rec["state"] == "failed"
    assert "retry_after" not in clip_rec and "connect_noted" not in clip_rec


def test_pick_next_clip_waits_for_any_queued_retry_after():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src.clip_upload import daily_slots, pick_next

    kst = ZoneInfo("Asia/Seoul")
    gap = 4 * 3600
    first = daily_slots(datetime(2026, 12, 9).date(), 2, gap, kst)[0].timestamp()
    states = {
        1: {"state": "queued", "at": first - 1000, "retry_after": first + 1800},
        2: {"state": "queued", "at": first - 500},
    }
    assert pick_next(states, first, 2, gap) is None
    assert pick_next(states, first + 1799, 2, gap) is None
    assert pick_next(states, first + 1800, 2, gap) == 1
    # failed에 남아 있는 retry_after(방어)는 queued 대기에 영향 없음
    only_failed = {
        1: {"state": "failed", "started_at": first - 86400, "retry_after": first + 1800},
        2: {"state": "queued", "at": first - 500},
    }
    assert pick_next(only_failed, first, 2, gap) == 2


# ── B: 글을 못 읽은 경우(check_failed_at) + C: 유튜브 실패 확인·재시도 ──
def test_finish_upload_and_clip_defer_when_post_unreadable_then_skip_after_24h(env, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src import orchestrator as orch_mod

    kst = ZoneInfo("Asia/Seoul")
    t0 = datetime(2026, 12, 26, 12, 0, tzinfo=kst).timestamp()
    now_box = {"t": t0}
    monkeypatch.setattr(orch_mod.time, "time", lambda: now_box["t"])

    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube()
    svc.clip = FakeClip()
    job_id = _publish(env, fail_content=True)
    # 발행 직후 둘 다 queued
    assert db.get_job(conn, job_id)["checkpoint"]["youtube"]["state"] == "queued"
    assert db.get_job(conn, job_id)["checkpoint"]["clip"]["state"] == "queued"

    # at·not_before·retry_after 보존 확인을 위해 필드 설정
    yt_init = {
        "state": "queued", "post_url": "https://jalcheck.com/p/",
        "at": 111, "not_before": "2026-12-26", "retry_after": int(t0) - 10,
    }
    clip_init = {
        "state": "queued", "post_url": "https://jalcheck.com/p/",
        "at": 222, "not_before": "2026-12-26", "retry_after": int(t0) - 10,
    }
    db.save_checkpoint(conn, job_id, "youtube", yt_init)
    db.save_checkpoint(conn, job_id, "clip", clip_init)
    svc.telegram.texts.clear()
    svc.telegram.videos.clear()

    # 1) 첫 대조 실패: skipped로 안 끝나고 queued 유지 + check_failed_at·check_retry_after(+30분) 기록 + 기존 필드 보존 + 알림 없음
    assert orch.finish_upload(job_id) is None
    assert orch.finish_clip(job_id) == "queued"
    assert svc.youtube.calls == [] and svc.clip.calls == [] and svc.telegram.texts == []
    yt1 = db.get_job(conn, job_id)["checkpoint"]["youtube"]
    cl1 = db.get_job(conn, job_id)["checkpoint"]["clip"]
    assert yt1 == {**yt_init, "check_failed_at": int(t0), "check_retry_after": int(t0) + 1800}
    assert cl1 == {**clip_init, "check_failed_at": int(t0), "check_retry_after": int(t0) + 1800}

    # 2) check_retry_after 전에는 이 작업만 건너뛰어 다음 작업이 선택됨(at·not_before·retry_after 의미 유지)
    from src.clip_upload import pick_queued
    other_states = {
        job_id: yt1,
        999: {"state": "queued", "at": 500, "not_before": "2026-12-26"},
    }
    assert pick_queued(other_states, t0 + 1799, kst) == 999
    assert pick_queued(other_states, t0 + 1800, kst) == job_id

    # 3) 23시간 뒤에도 계속 실패: 여전히 queued, 처음 실패 시각(t0) 유지, check_retry_after 갱신
    now_box["t"] = t0 + 23 * 3600
    assert orch.finish_upload(job_id) is None
    assert orch.finish_clip(job_id) == "queued"
    yt23 = db.get_job(conn, job_id)["checkpoint"]["youtube"]
    cl23 = db.get_job(conn, job_id)["checkpoint"]["clip"]
    assert yt23["check_failed_at"] == int(t0) and yt23["check_retry_after"] == int(now_box["t"]) + 1800
    assert cl23["check_failed_at"] == int(t0) and cl23["check_retry_after"] == int(now_box["t"]) + 1800
    assert svc.telegram.texts == []

    # 4) 대조에 성공하면 check_failed_at·check_retry_after를 지우고 업로드 진행
    now_box["t"] = t0 + 23 * 3600 + 1800
    svc.wp.fail_content = False
    assert orch.finish_upload(job_id) == "https://youtube.com/shorts/VID123"
    assert orch.finish_clip(job_id) == "drafted"
    yt_done = db.get_job(conn, job_id)["checkpoint"]["youtube"]
    cl_done = db.get_job(conn, job_id)["checkpoint"]["clip"]
    assert yt_done["state"] == "done" and "check_failed_at" not in yt_done and "check_retry_after" not in yt_done
    assert cl_done["state"] == "drafted" and "check_failed_at" not in cl_done and "check_retry_after" not in cl_done

    # 5) 24시간 넘게 계속 실패하면 그때만 skipped + 짧은 포기 안내(영상·제목·설명 재전송 없음)
    svc.telegram.requests.clear()
    now_box["t"] = t0
    job2 = _publish(env, fail_content=True)
    svc.telegram.texts.clear()
    svc.telegram.videos.clear()
    assert orch.finish_upload(job2) is None
    assert orch.finish_clip(job2) == "queued"
    now_box["t"] = t0 + 24 * 3600
    assert orch.finish_upload(job2) is None
    assert orch.finish_clip(job2) == "skipped"
    assert db.get_job(conn, job2)["checkpoint"]["youtube"]["state"] == "skipped"
    assert db.get_job(conn, job2)["checkpoint"]["clip"]["state"] == "skipped"
    assert len(svc.telegram.texts) == 2 and svc.telegram.videos == []
    assert all("24시간 넘게" in t and "건너뛰고 다음 쇼츠로" in t and "직접 올려" not in t for t in svc.telegram.texts)


def test_finish_upload_clears_check_failed_before_order_recheck(env, monkeypatch):
    """대조를 통과하면 순서 재확인에서 밀려 반환되더라도 옛 check_failed_at·check_retry_after는 지워진다."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src import orchestrator as orch_mod

    kst = ZoneInfo("Asia/Seoul")
    now = datetime(2026, 12, 26, 15, 0, tzinfo=kst).timestamp()
    monkeypatch.setattr(orch_mod.time, "time", lambda: now)

    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube()
    j1 = _publish(env)
    svc.telegram.requests.clear()
    j2 = _publish(env)
    db.save_checkpoint(conn, j1, "youtube", {
        "state": "queued", "post_url": "https://jalcheck.com/1/", "at": 100,
        "check_failed_at": int(now) - 3600, "check_retry_after": int(now) - 10,
    })
    db.save_checkpoint(conn, j2, "youtube", {"state": "queued", "post_url": "https://jalcheck.com/2/", "at": 200})

    real_check = orch.shorts_number_check
    monkeypatch.setattr(orch, "shorts_number_check", lambda c, p, strict=False: (
        db.queue_youtube_jobs(conn, [j2], first=True, now=int(now)),
        real_check(c, p, strict=strict),
    )[1])
    assert orch.finish_upload(j1) is None
    assert svc.youtube.calls == []
    yt1 = db.get_job(conn, j1)["checkpoint"]["youtube"]
    assert yt1["state"] == "queued" and yt1["at"] == 100
    assert "check_failed_at" not in yt1 and "check_retry_after" not in yt1


def test_finish_upload_check_failed_at_uses_cas(env, monkeypatch):
    """유튜브 check_failed_at 기록은 save_youtube_if로 하여 동시 변경을 덮어쓰지 않는다."""
    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube()
    job_id = _publish(env, fail_content=True)
    real_check = orch.shorts_number_check

    def race_check(content, post_id, strict=False):
        res = real_check(content, post_id, strict=strict)
        db.queue_youtube_jobs(conn, [job_id], not_before="2026-12-30", now=9999)
        return res

    monkeypatch.setattr(orch, "shorts_number_check", race_check)
    assert orch.finish_upload(job_id) is None
    yt = db.get_job(conn, job_id)["checkpoint"]["youtube"]
    assert yt["state"] == "queued" and yt["not_before"] == "2026-12-30" and "check_failed_at" not in yt


def test_reconcile_youtube_not_sent_and_uncertain_branches(env):
    from datetime import datetime, timezone
    from src.youtube_upload import YouTubeError

    orch, svc, conn, _ = env
    iso = lambda ts: datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    t0 = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc).timestamp()
    t30 = t0 + 30 * 60

    # youtube=None이면 아무것도 안 함
    assert orch.reconcile_youtube_uploads(now=t30) == []

    # 대상이 없으면 recent_videos를 조회하지 않음
    svc.youtube = FakeYouTube()
    assert orch.reconcile_youtube_uploads(now=t30) == []
    assert svc.youtube.recent_calls == 0

    def make_failed(started_at, queued_at=100, retries=0, not_before=None, reconciled=False,
                    not_sent=False, custom_title=None):
        svc.telegram.requests.clear()
        jid = _publish(env)
        if custom_title is not None:
            cp = db.get_job(conn, jid)["checkpoint"]["content"]
            cp["content"]["shorts"]["title"] = custom_title
            db.save_checkpoint(conn, jid, "content", cp)
        st = {"state": "failed", "post_url": f"https://jalcheck.com/p-{jid}/",
              "started_at": int(started_at), "queued_at": queued_at, "at": int(started_at) + 5,
              "error": "일시 오류"}
        if retries:
            st["retries"] = retries
        if not_before:
            st["not_before"] = not_before
        if reconciled:
            st["reconciled"] = True
        if not_sent:
            st["not_sent"] = True
        db.save_checkpoint(conn, jid, "youtube", st)
        return jid

    # 경계: 3일 초과·reconciled 있음·not_sent 30분 미만은 건드리지 않음(API 미호출)
    j_ns_young = make_failed(t30 - 20 * 60, not_sent=True)
    j_old = make_failed(t0 - 3 * 86400 - 1)
    j_done_rec = make_failed(t0, reconciled=True)
    assert orch.reconcile_youtube_uploads(now=t30) == []
    assert svc.youtube.recent_calls == 0

    # 1) not_sent=True, retries==0: 목록 조회 없이 30분 뒤 queued로 1회 복귀(not_sent·started_at·error 제거)
    j_ns = make_failed(t0, queued_at=30, not_before="2026-12-27", not_sent=True)
    svc.telegram.texts.clear()
    assert orch.reconcile_youtube_uploads(now=t30) == [j_ns]
    assert svc.youtube.recent_calls == 0
    yt_req = db.get_job(conn, j_ns)["checkpoint"]["youtube"]
    assert yt_req == {
        "state": "queued", "at": 30, "queued_at": 30,
        "post_url": f"https://jalcheck.com/p-{j_ns}/",
        "not_before": "2026-12-27", "retries": 1,
    }
    assert "not_sent" not in yt_req and "started_at" not in yt_req and "error" not in yt_req
    assert svc.telegram.texts == []
    assert db.get_job(conn, j_ns_young)["checkpoint"]["youtube"]["state"] == "failed"  # 아직 20분이라 미복귀
    # 이후 시나리오에 섞이지 않도록 j_ns_young은 reconciled 표시
    db.save_checkpoint(conn, j_ns_young, "youtube", {**db.get_job(conn, j_ns_young)["checkpoint"]["youtube"], "reconciled": True})

    # 2) not_sent=True, retries>=1: 목록 조회 없이 reconciled=True로 끝내고 알림 1회
    j_ns_giveup = make_failed(t0, queued_at=40, retries=1, not_sent=True)
    svc.telegram.texts.clear()
    assert orch.reconcile_youtube_uploads(now=t30) == [j_ns_giveup]
    assert svc.youtube.recent_calls == 0
    yt_g = db.get_job(conn, j_ns_giveup)["checkpoint"]["youtube"]
    assert yt_g["state"] == "failed" and yt_g["reconciled"] is True
    assert len(svc.telegram.texts) == 1 and "건너뛰고 다음 쇼츠로" in svc.telegram.texts[0]

    # 3) 불확실 실패(not_sent 없음): 1대1 일치 시 done + at=실제 게시 시각(정수) + 알림 1회
    j_uploaded = make_failed(t0, queued_at=10, custom_title="  <연금저축>   한도  ")
    pub_ts = int(t0) - 30
    svc.youtube = FakeYouTube(recent=[
        {"id": "VID_UP", "title": "〈연금저축〉 한도", "publishedAt": iso(pub_ts), "privacyStatus": "public"},
    ])
    svc.telegram.texts.clear()
    assert orch.reconcile_youtube_uploads(now=t30) == [j_uploaded]
    yt_up = db.get_job(conn, j_uploaded)["checkpoint"]["youtube"]
    assert yt_up["state"] == "done" and yt_up["video_id"] == "VID_UP"
    assert yt_up["url"] == "https://youtube.com/shorts/VID_UP"
    assert yt_up["started_at"] == int(t0) and yt_up["at"] == pub_ts  # 지금 시각(t30)이 아닌 실제 게시 시각
    assert len(svc.telegram.texts) == 1 and "VID_UP" in svc.telegram.texts[0]

    # 나중에 올라간 done 영상이 있으면, 예전 실패를 뒤늦게 done으로 맞춰도 _youtube_public_ok는 최신 영상을 확인
    svc.telegram.requests.clear()
    j_newer_done = _publish(env)
    db.save_checkpoint(conn, j_newer_done, "youtube", {
        "state": "done", "started_at": int(t0) + 14400, "at": int(t0) + 14410,
        "video_id": "VID_NEWER", "url": "https://youtube.com/shorts/VID_NEWER",
    })
    svc.youtube = FakeYouTube(privacy={"VID_UP": "private", "VID_NEWER": "public"})
    assert orch._youtube_public_ok(db.youtube_states(conn)) is True
    assert svc.youtube.privacy_calls == ["VID_NEWER"]

    # 4) 불확실 실패: 영상이 2개 맞거나, 실패 작업 2개가 같은 1개 영상에 맞으면 done으로 맞추지 않음
    j_amb_v = make_failed(t0, custom_title="중복 영상 제목")
    svc.youtube = FakeYouTube(recent=[
        {"id": "VID_A1", "title": "중복 영상 제목", "publishedAt": iso(t0 + 5), "privacyStatus": "public"},
        {"id": "VID_A2", "title": "중복 영상 제목", "publishedAt": iso(t0 + 10), "privacyStatus": "public"},
    ])
    orch._yt_reconcile_retry_at = 0.0
    assert orch.reconcile_youtube_uploads(now=t0 + 60) == []
    assert db.get_job(conn, j_amb_v)["checkpoint"]["youtube"]["state"] == "failed"

    j_amb_j1 = make_failed(t0, custom_title="같은 제목 실패")
    j_amb_j2 = make_failed(t0 + 10, custom_title="같은 제목 실패")
    svc.youtube = FakeYouTube(recent=[
        {"id": "VID_ONE", "title": "같은 제목 실패", "publishedAt": iso(t0 + 20), "privacyStatus": "public"},
    ])
    orch._yt_reconcile_retry_at = 0.0
    assert orch.reconcile_youtube_uploads(now=t0 + 120) == []
    assert db.get_job(conn, j_amb_j1)["checkpoint"]["youtube"]["state"] == "failed"
    assert db.get_job(conn, j_amb_j2)["checkpoint"]["youtube"]["state"] == "failed"

    # 5) 불확실 실패: 2시간 전까지는 최소 10분 간격으로 재확인, 2시간 경과 후 reconciled=True + 알림 1회(절대 재시도 안 함)
    svc.youtube = FakeYouTube(recent=[])
    orch._yt_reconcile_retry_at = 0.0
    svc.telegram.texts.clear()
    assert orch.reconcile_youtube_uploads(now=t0 + 60) == []
    assert svc.youtube.recent_calls == 1
    assert orch.reconcile_youtube_uploads(now=t0 + 60 + 9 * 60) == []   # 10분 전엔 미조회
    assert svc.youtube.recent_calls == 1
    assert orch.reconcile_youtube_uploads(now=t0 + 60 + 10 * 60) == []  # 10분 뒤 재조회
    assert svc.youtube.recent_calls == 2
    assert svc.telegram.texts == []

    # 조회 오류·형식 이상: 아무것도 바꾸지 않고 10분 뒤 다시
    for bad_recent in (
        YouTubeError("일시 오류"),
        [{"id": "X", "title": "제목", "publishedAt": "not-a-date"}],
        ["not-a-dict"],
    ):
        orch._yt_reconcile_retry_at = 0.0
        svc.youtube = FakeYouTube(recent=bad_recent)
        assert orch.reconcile_youtube_uploads(now=t0 + 3 * 3600) == []
        assert "reconciled" not in db.get_job(conn, j_amb_v)["checkpoint"]["youtube"]
        assert orch.reconcile_youtube_uploads(now=t0 + 3 * 3600 + 9 * 60) == []
        assert svc.youtube.recent_calls == 1

    # 2시간 지난 뒤 정상 조회에서 못 찾으면 reconciled=True로 끝내고 알림 1회(queued로 절대 안 돌림)
    orch._yt_reconcile_retry_at = 0.0
    svc.youtube = FakeYouTube(recent=[])
    svc.telegram.texts.clear()
    reconciled_ids = orch.reconcile_youtube_uploads(now=t0 + 2 * 3600 + 20)
    assert set(reconciled_ids) == {j_amb_v, j_amb_j1, j_amb_j2}
    for jid in reconciled_ids:
        yt = db.get_job(conn, jid)["checkpoint"]["youtube"]
        assert yt["state"] == "failed" and yt["reconciled"] is True
    assert len(svc.telegram.texts) == 3
    assert all("올라갔는지 확실하지 않아 중복을 막기 위해 다시 올리지 않고 다음 쇼츠로 넘어갑니다" in t
               for t in svc.telegram.texts)

    # 경계 미대상은 그대로
    assert db.get_job(conn, j_old)["checkpoint"]["youtube"]["state"] == "failed"
    assert db.get_job(conn, j_done_rec)["checkpoint"]["youtube"]["reconciled"] is True


def test_reconcile_youtube_does_not_notify_when_cas_fails(env, monkeypatch):
    """조건부 저장(save_youtube_if)이 실패(경합)하면 알림을 보내지 않는다."""
    from datetime import datetime, timezone

    orch, svc, conn, _ = env
    iso = lambda ts: datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    t0 = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc).timestamp()
    t30 = t0 + 30 * 60
    svc.youtube = FakeYouTube(recent=[
        {"id": "VID_RACE", "title": good_data()["shorts"]["title"], "publishedAt": iso(t0 + 5), "privacyStatus": "public"},
    ])
    jid = _publish(env)
    db.save_checkpoint(conn, jid, "youtube", {
        "state": "failed", "post_url": "https://jalcheck.com/p/",
        "started_at": int(t0), "queued_at": 10, "at": int(t0) + 5,
    })
    svc.telegram.texts.clear()
    monkeypatch.setattr(db, "save_youtube_if", lambda *a, **k: False)
    assert orch.reconcile_youtube_uploads(now=t30) == []
    assert svc.telegram.texts == []


def test_youtube_retry_preserves_queue_order_and_succeeds_end_to_end(env, monkeypatch):
    """미전송 실패(YouTubeNotSentError) -> 30분 뒤 목록 조회 없이 원래 순서(at)로 복귀 -> 뒤 작업보다 먼저 선택 -> 재시도 성공."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src import orchestrator as orch_mod
    from src.clip_upload import daily_slots
    from src.youtube_upload import YouTubeNotSentError

    kst = ZoneInfo("Asia/Seoul")
    day = datetime(2026, 12, 26).date()
    first_slot = daily_slots(day, 2, 4 * 3600, kst, salt="youtube")[0].timestamp()
    now_box = {"t": first_slot}
    monkeypatch.setattr(orch_mod.time, "time", lambda: now_box["t"])

    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube(fail=YouTubeNotSentError("업로드 시작 연결 오류"))

    # j1(at=100)이 j2(at=200)보다 먼저 대기열에 들어옴
    j1 = _publish(env)
    svc.telegram.requests.clear()
    j2 = _publish(env)
    db.save_checkpoint(conn, j1, "youtube", {**db.get_job(conn, j1)["checkpoint"]["youtube"], "at": 100})
    db.save_checkpoint(conn, j2, "youtube", {**db.get_job(conn, j2)["checkpoint"]["youtube"], "at": 200})
    svc.telegram.texts.clear()
    svc.telegram.videos.clear()

    # 1) j1 선택 -> 1차 업로드 실패(not_sent=True)
    assert orch.next_youtube_job(now_box["t"]) == j1
    assert orch.finish_upload(j1) is None
    assert len(svc.youtube.calls) == 1
    assert len(svc.telegram.texts) == 1 and "30분쯤 뒤 한 번 더 올립니다" in svc.telegram.texts[0]
    assert svc.telegram.videos == []
    yt1 = db.get_job(conn, j1)["checkpoint"]["youtube"]
    assert yt1["state"] == "failed" and yt1["not_sent"] is True and yt1["queued_at"] == 100

    # 2) 20분 뒤에는 아직 복귀 안 함
    now_box["t"] = first_slot + 20 * 60
    assert orch.reconcile_youtube_uploads(now_box["t"]) == []
    assert svc.youtube.recent_calls == 0

    # 3) 30분 뒤 목록 조회 없이 queued(at=100, retries=1) 복귀
    now_box["t"] = first_slot + 30 * 60
    svc.youtube.fail = None
    assert orch.reconcile_youtube_uploads(now_box["t"]) == [j1]
    assert svc.youtube.recent_calls == 0
    yt_req = db.get_job(conn, j1)["checkpoint"]["youtube"]
    assert yt_req["at"] == 100 and yt_req["retries"] == 1 and "not_sent" not in yt_req

    # 4) j2(at=200)보다 j1(at=100)이 먼저 선택되어 재시도 성공
    assert orch.next_youtube_job(now_box["t"]) == j1
    svc.telegram.texts.clear()
    assert orch.finish_upload(j1) == "https://youtube.com/shorts/VID123"
    assert db.get_job(conn, j1)["checkpoint"]["youtube"]["state"] == "done"
    assert db.get_job(conn, j2)["checkpoint"]["youtube"]["state"] == "queued"
    assert len(svc.youtube.calls) == 2
    assert any("VID123" in t for t in svc.telegram.texts)


def test_run_forever_reconciles_recovered_youtube_upload_without_reupload(env, monkeypatch):
    """업로드 도중 재시작으로 failed(불확실)가 된 작업은 절대 다시 올리지 않고, 실제로 올라갔으면 done으로 맞춘다."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    import threading
    import time as time_mod
    from src import orchestrator

    orch, svc, conn, _ = env
    stuck_id = _publish(env)
    kst = ZoneInfo("Asia/Seoul")
    now_due = datetime(2026, 12, 26, 21, 30, tzinfo=kst).timestamp()
    started = int(now_due) - 3600
    pub_ts = started + 15
    pub_iso = datetime.fromtimestamp(pub_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    db.save_checkpoint(conn, stuck_id, "youtube", {
        "state": "uploading",
        "started_at": started,
        "queued_at": 10,
        "post_url": "https://jalcheck.com/post-1/",
        "at": started,
    })
    svc.telegram.texts.clear()
    svc.youtube = FakeYouTube(recent=[{
        "id": "VID_RECOVERED", "title": good_data()["shorts"]["title"],
        "publishedAt": pub_iso, "privacyStatus": "public",
    }])
    monkeypatch.setattr(orchestrator.time, "time", lambda: now_due)

    stop = threading.Event()
    svc.telegram.poll_decisions = lambda offset, wait_seconds=25: (stop.wait(0.05), ([], offset))[1]
    worker = threading.Thread(target=orchestrator.run_forever, args=(svc, stop))
    worker.start()
    try:
        deadline = time_mod.monotonic() + 5.0
        while time_mod.monotonic() < deadline:
            if db.get_job(conn, stuck_id)["checkpoint"]["youtube"]["state"] == "done":
                break
            time_mod.sleep(0.02)
    finally:
        stop.set()
        worker.join(timeout=5)
    assert not worker.is_alive()
    yt = db.get_job(conn, stuck_id)["checkpoint"]["youtube"]
    assert yt["state"] == "done" and yt["video_id"] == "VID_RECOVERED" and yt["at"] == pub_ts
    assert svc.youtube.calls == [] and svc.youtube.recent_calls >= 1   # 절대 다시 올리지 않음


def test_reconcile_uncertain_deadline_counts_from_failure_record(env):
    """업로드 도중 오래 꺼졌다 켜지면, 실패로 기록한 시각부터 2시간은 확인한 뒤에 포기한다."""
    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube(recent=[])
    jid = _publish(env)
    t0 = 1_800_000_000
    recovered = t0 + 5 * 3600
    db.save_checkpoint(conn, jid, "youtube", {"state": "failed", "started_at": t0, "queued_at": t0, "at": recovered})
    assert orch.reconcile_youtube_uploads(now=recovered + 60) == []
    assert "reconciled" not in db.get_job(conn, jid)["checkpoint"]["youtube"]
    assert orch.reconcile_youtube_uploads(now=recovered + 2 * 3600 + 60) == [jid]
    yt = db.get_job(conn, jid)["checkpoint"]["youtube"]
    assert yt["state"] == "failed" and yt["reconciled"] is True


# ── [A] 마감 지난 쇼츠 건너뛰기 ──────────────────────────────────────
def test_deadline_expired_skips_youtube_and_clip_into_digest_only(env):
    import json
    from src import digest
    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube()
    svc.clip = FakeClip()
    job_id = _publish(env)
    pid = db.get_job(conn, job_id)["post_id"]
    # 숫자 대조를 통과하도록 본문에 기존 숫자를 유지하되, 반복 표현 없이 명백한 지난 마감일을 넣는다
    svc.wp.edited = {
        pid: "<p>2,200만 원 3,200만 원 2026년 2025년 신청 기간: 2025년 11월 1일 ~ 2025년 11월 20일</p>"
    }
    svc.telegram.texts.clear()

    assert orch.finish_upload(job_id) is None and svc.youtube.calls == []
    assert orch.finish_clip(job_id) == "skipped" and svc.clip.calls == []

    job = db.get_job(conn, job_id)
    yt = job["checkpoint"]["youtube"]
    clip = job["checkpoint"]["clip"]
    assert yt["state"] == "skipped" and "11월 20일" in yt["reason"] and "started_at" not in yt
    assert clip["state"] == "skipped" and "11월 20일" in clip["reason"] and "started_at" not in clip
    # 바로 알림을 보내지 않고 하루 요약에만 남긴다
    assert svc.telegram.texts == []
    items = json.loads((svc.settings.data_dir / digest.FILE).read_text(encoding="utf-8"))["items"]
    assert any("유튜브에 올리지 않았습니다" in i and "11월 20일" in i for i in items)
    assert any("네이버 클립에 올리지 않았습니다" in i and "11월 20일" in i for i in items)


def test_deadline_check_failure_does_not_skip_upload(env, monkeypatch):
    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube()
    svc.clip = FakeClip()
    job_id = _publish(env)
    calls = {"n": 0}
    orig_get = svc.wp.get_post_content

    def flaky_get(post_id):
        calls["n"] += 1
        # shorts_number_check(1·3번째)는 성공하고, 마감 확인용 읽기(2·4번째)는 실패
        if calls["n"] in (2, 4):
            raise RuntimeError("일시적 읽기 오류")
        return orig_get(post_id)

    monkeypatch.setattr(svc.wp, "get_post_content", flaky_get)
    assert orch.finish_upload(job_id) == "https://youtube.com/shorts/VID123"
    assert orch.finish_clip(job_id) == "drafted"


# ── [B] 클립 check_login & sent 구분 ─────────────────────────────────
def test_clip_check_login_preserves_already_running_chrome_and_other_tabs(monkeypatch):
    import subprocess
    from src.clip_upload import ClipLoginRequired, ClipSettings, ClipUploader

    class FakeLocator:
        def __init__(self, text):
            self._text = text

        def inner_text(self, timeout=5000):
            return self._text

    class FakePage:
        def __init__(self, url, body=""):
            self.url = url
            self._body = body
            self.closed = False
            self.gotos = []

        def goto(self, url, **kw):
            self.gotos.append(url)

        def wait_for_timeout(self, ms):
            pass

        def locator(self, sel):
            return FakeLocator(self._body)

        def close(self):
            self.closed = True

    class FakeTunnel:
        def __init__(self):
            self.terminated = False

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=10):
            return 0

        def kill(self):
            pass

    def run_check(service_active: bool, page: FakePage):
        u = ClipUploader(ClipSettings())
        events = []
        tunnel = FakeTunnel()
        _install_fake_playwright(monkeypatch, page=page)
        monkeypatch.setattr(
            u, "_ssh",
            lambda cmd, timeout=40: subprocess.CompletedProcess(
                ["ssh"], 0 if service_active else 3,
                stdout="active\n" if service_active else "inactive\n", stderr="",
            ),
        )
        monkeypatch.setattr(u, "start_chrome", lambda: events.append("start"))
        monkeypatch.setattr(u, "stop_chrome", lambda: events.append("stop"))
        monkeypatch.setattr(u, "open_tunnel", lambda: tunnel)
        monkeypatch.setattr(u, "wait_cdp", lambda: None)
        return u, events, tunnel

    # 1) 이미 켜져 있던 chrome-clip -> start/stop 모두 안 부름, 새 탭만 닫음
    p_ok = FakePage("https://clipcreators.naver.com/web/upload")
    u, events, t = run_check(True, p_ok)
    u.check_login()
    assert events == [] and p_ok.closed and t.terminated

    # 2) 이미 켜져 있는데 로그아웃 상태 -> ClipLoginRequired(sent=False), 그래도 크롬은 끄지 않음!
    p_login = FakePage("https://nid.naver.com/nidlogin.login")
    u, events, t = run_check(True, p_login)
    with pytest.raises(ClipLoginRequired) as exc:
        u.check_login()
    assert exc.value.sent is False and events == [] and p_login.closed and t.terminated

    # 3) 원래 꺼져 있었으면 켜고 끝나고 끈다
    p_off = FakePage("https://clipcreators.naver.com/web/upload")
    u, events, t = run_check(False, p_off)
    u.check_login()
    assert events == ["start", "stop"] and p_off.closed and t.terminated


def test_clip_fill_sets_sent_false_before_file_and_true_after_file(tmp_path):
    from src.clip_upload import ClipLoginRequired, ClipSettings, ClipUploader

    class FakeLoc:
        def __init__(self, body="", on_set=None):
            self._body, self._on_set = body, on_set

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

    class PageBefore:
        url = "https://nid.naver.com/nidlogin.login"

        def goto(self, url, **kw):
            pass

        def wait_for_timeout(self, ms):
            pass

        def locator(self, sel):
            return FakeLoc()

    class PageAfter:
        url = "https://clipcreators.naver.com/web/upload"

        def goto(self, url, **kw):
            pass

        def wait_for_timeout(self, ms):
            pass

        def locator(self, sel):
            return FakeLoc()

        def wait_for_url(self, pattern, timeout=0):
            self.url = "https://nid.naver.com/nidlogin.login"
            raise TimeoutError("redirected to login")

    u = ClipUploader(ClipSettings())
    v = tmp_path / "s.mp4"
    v.write_bytes(b"mp4")
    with pytest.raises(ClipLoginRequired) as e1:
        u._fill(PageBefore(), v, "설명", tmp_path / "shot.png")
    assert e1.value.sent is False

    with pytest.raises(ClipLoginRequired) as e2:
        u._fill(PageAfter(), v, "설명", tmp_path / "shot.png")
    assert e2.value.sent is True


# ── [B] 오케스트레이터 로그인 감시·대기열 복귀·하루 한도·reconcile 보호 ─
def test_finish_upload_and_clip_requeue_on_presend_login_without_daily_quota_loss(env):
    from dataclasses import replace
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src import login_watch
    from src.clip_upload import ClipLoginRequired
    from src.youtube_upload import YouTubeNotSentError

    orch, svc, conn, _ = env
    svc.settings = replace(svc.settings, youtube_daily_max=1, clip_daily_max=1)
    svc.youtube = FakeYouTube(fail=YouTubeNotSentError("유튜브 로그인이 풀림", login_required=True))
    svc.clip = FakeClip(fail=ClipLoginRequired("네이버 로그인 풀림", sent=False))

    j1 = _publish(env)
    svc.telegram.requests.clear()
    j2 = _publish(env)
    db.save_checkpoint(conn, j1, "youtube", {"state": "queued", "post_url": "https://jalcheck.com/1/", "at": 100})
    db.save_checkpoint(conn, j2, "youtube", {"state": "queued", "post_url": "https://jalcheck.com/2/", "at": 200})
    db.save_checkpoint(conn, j1, "clip", {"state": "queued", "post_url": "https://jalcheck.com/1/", "at": 100})
    db.save_checkpoint(conn, j2, "clip", {"state": "queued", "post_url": "https://jalcheck.com/2/", "at": 200})
    svc.telegram.texts.clear()

    # 전송 전 로그인 오류 -> failed/재시도 소모 없이 원래 순서(at=100)로 queued 복귀, started_at 없음
    assert orch.finish_upload(j1) is None
    assert orch.finish_clip(j1) == "queued"

    yt1 = db.get_job(conn, j1)["checkpoint"]["youtube"]
    cl1 = db.get_job(conn, j1)["checkpoint"]["clip"]
    assert yt1["state"] == "queued" and yt1["at"] == 100 and "started_at" not in yt1 and "retries" not in yt1
    assert cl1["state"] == "queued" and cl1["at"] == 100 and "started_at" not in cl1
    assert login_watch.is_ok(svc.settings.data_dir, "youtube") is False
    assert login_watch.is_ok(svc.settings.data_dir, "clip") is False
    assert any("유튜브 다시 로그인" in t for t in svc.telegram.texts)
    assert any("클립용 크롬에서 네이버에 다시 로그인" in t for t in svc.telegram.texts)

    # 하루 한도가 1이어도 되돌린 시도는 횟수에 안 들어가므로, 같은 날 j1이 여전히 1순위로 선택된다
    noon = datetime(2026, 12, 27, 21, 30, tzinfo=ZoneInfo("Asia/Seoul")).timestamp()
    assert orch.next_youtube_job(now=noon) == j1
    assert orch.next_clip_job(now=noon) == j1


def test_upload_steps_skip_queue_while_logged_out_and_resume_after_relogin(env):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    orch, svc, conn, _ = env
    kst = ZoneInfo("Asia/Seoul")
    yt_state = {"expired": True}
    clip_state = {"expired": True}

    svc.youtube = FakeYouTube()
    svc.youtube.check_login = lambda: (_ for _ in ()).throw(
        __import__("src.youtube_upload", fromlist=["YouTubeLoginRequired"]).YouTubeLoginRequired("풀림")
    ) if yt_state["expired"] else None
    svc.clip = FakeClip()
    svc.clip.check_login = lambda: (_ for _ in ()).throw(
        __import__("src.clip_upload", fromlist=["ClipLoginRequired"]).ClipLoginRequired("풀림", sent=False)
    ) if clip_state["expired"] else None

    jid = _publish(env)
    db.save_checkpoint(conn, jid, "youtube", {"state": "queued", "post_url": "https://jalcheck.com/1/", "at": 10})
    db.save_checkpoint(conn, jid, "clip", {"state": "queued", "post_url": "https://jalcheck.com/1/", "at": 10})
    svc.telegram.texts.clear()

    # 1) 풀림 감지 -> 업로드 안 함
    t1 = datetime(2026, 12, 27, 21, 0, tzinfo=kst)
    orch.youtube_upload_step(now=t1)
    orch.clip_upload_step(now=t1)
    assert svc.youtube.calls == [] and svc.clip.calls == []

    # 2) 재로그인 후 재확인 간격 경과 -> 복구 알림 + 자동으로 이어서 업로드
    yt_state["expired"] = False
    clip_state["expired"] = False
    orch.youtube_upload_step(now=datetime(2026, 12, 27, 21, 15, tzinfo=kst))
    assert len(svc.youtube.calls) == 1
    assert any("유튜브] 다시 로그인된 것을 확인했습니다" in t for t in svc.telegram.texts)

    orch.clip_upload_step(now=datetime(2026, 12, 28, 21, 30, tzinfo=kst))
    assert len(svc.clip.calls) == 1
    assert any("네이버 클립] 다시 로그인된 것을 확인했습니다" in t for t in svc.telegram.texts)


def test_public_ok_and_reconcile_do_not_lock_or_give_up_on_youtube_login_error(env):
    from src import login_watch
    from src.youtube_upload import YouTubeLoginRequired

    orch, svc, conn, _ = env
    svc.youtube = FakeYouTube(
        privacy=YouTubeLoginRequired("유튜브 로그인이 풀림"),
        recent=YouTubeLoginRequired("유튜브 로그인이 풀림"),
    )
    j_done = _publish(env)
    svc.telegram.requests.clear()
    j_fail = _publish(env)
    t0 = 1_800_000_000
    db.save_checkpoint(conn, j_done, "youtube", {"state": "done", "video_id": "V1", "started_at": t0 - 100, "at": t0 - 100})
    db.save_checkpoint(conn, j_fail, "youtube", {"state": "failed", "started_at": t0, "queued_at": t0, "at": t0})
    svc.telegram.texts.clear()

    # 1) _youtube_public_ok: 로그인 조회 실패로 공개 확인 잠금(privacy_notified)을 찍지 않는다
    assert orch._youtube_public_ok(db.youtube_states(conn)) is False
    assert "privacy_notified" not in db.get_job(conn, j_done)["checkpoint"]["youtube"]
    assert "privacy_notified" not in db.get_job(conn, j_fail)["checkpoint"]["youtube"]
    assert login_watch.is_ok(svc.settings.data_dir, "youtube") is False

    # 2) reconcile_youtube_uploads: 2시간이 훨씬 지나도 로그인 오류면 포기(reconciled)하지 않는다
    assert orch.reconcile_youtube_uploads(now=t0 + 5 * 3600) == []
    yt_fail = db.get_job(conn, j_fail)["checkpoint"]["youtube"]
    assert yt_fail["state"] == "failed" and "reconciled" not in yt_fail
