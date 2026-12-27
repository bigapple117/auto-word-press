"""작업 관리 도구.

  .venv/bin/python scripts/jobctl.py add "주제" [--mode blog_shorts|blog] [--seconds 30]
  .venv/bin/python scripts/jobctl.py list [--status awaiting_approval]
  .venv/bin/python scripts/jobctl.py show 번호
  .venv/bin/python scripts/jobctl.py retry 번호      # 실패·취소된 작업을 다시 대기열로(끝난 단계는 건너뜀)
  .venv/bin/python scripts/jobctl.py cancel 번호
  .venv/bin/python scripts/jobctl.py once            # 대기 작업 하나만 처리(버튼 수신 없음)
  .venv/bin/python scripts/jobctl.py run             # 상시 실행(작업 처리 + 텔레그램 버튼 수신)
  .venv/bin/python scripts/jobctl.py youtube [번호 ...] [--not-before YYYY-MM-DD] [--first]
"""
from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import db  # noqa: E402
from src.config import load_settings  # noqa: E402

STATUS_KO = {"queued": "대기", "generating": "1단계:자료·글", "tts": "2단계:성우", "media": "3단계:사진·영상",
             "rendering": "4단계:합성·임시글", "awaiting_approval": "승인대기", "publishing": "발행 중",
             "published": "발행완료", "failed": "실패", "canceled": "취소"}


def _refresh_blocked(conn, settings, job_id: int) -> bool:
    """갱신 작업이 이미 원래 글에 반영됐거나 같은 글에 다른 갱신이 진행 중이면 막는다."""
    from src import refresh
    j = db.get_job(conn, job_id)
    if not j or not refresh.is_refresh(j):
        return False
    from src.wp_client import WordPressClient
    reason = refresh.rework_blocker(conn, WordPressClient.from_settings(settings), j)
    if reason:
        print(reason)
    return bool(reason)


def _read_given(path: str) -> dict[str, str]:
    try:
        url, title, body = Path(path).read_text(encoding="utf-8-sig").split("\n", 2)
    except (OSError, ValueError) as exc:
        raise argparse.ArgumentTypeError(f"{path}: UTF-8 파일에 URL, 제목, 본문을 줄로 나눠 적어 주세요 ({exc})") from exc
    url, body = url.strip(), body.strip()
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or any(c.isspace() for c in url):
            raise ValueError
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{path}: 첫 줄에 http/https URL을 적어 주세요") from exc
    if not 1 <= len(body) <= 20_000:
        raise argparse.ArgumentTypeError(f"{path}: 본문은 1~20000자여야 합니다")
    return {"url": url, "title": title.strip(), "text": body}


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("topic")
    a.add_argument("--mode", default="blog_shorts", choices=["blog_shorts", "blog"])
    a.add_argument("--seconds", type=int, default=30)
    a.add_argument("--given", action="append", type=_read_given, metavar="파일",
                   help="직접 읽은 자료(첫 줄 URL, 다음 줄 제목, 이후 본문). 여러 번 지정 가능, 수동 발행 전용")
    a.add_argument("--ref", default=None, help="중복 등록 방지용 출처 번호(예: 시트 행)")
    rf = sub.add_parser("refresh", help="발행된 글을 같은 주소에서 고쳐 쓰기(승인 후 반영)")
    rf.add_argument("post_id", type=int)
    lst = sub.add_parser("list")
    lst.add_argument("--status", default=None)
    for name in ("show", "retry", "cancel", "redo", "redraft"):
        sub.add_parser(name).add_argument("job_id", type=int)
    sub.add_parser("once")
    sub.add_parser("run")
    yt = sub.add_parser("youtube", help="유튜브 쇼츠 업로드 대기열 조회·등록")
    yt.add_argument("job_ids", nargs="*", type=int, metavar="번호")
    yt.add_argument("--not-before", default=None, metavar="YYYY-MM-DD",
                    help="이 날짜(한국 시간) 전에는 올리지 않음")
    yt.add_argument("--first", action="store_true", help="기존 대기 작업보다 먼저 올림")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for noisy in ("httpx", "google_genai", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    settings = load_settings()
    conn = db.connect(settings.db_path)
    if args.cmd in ("retry", "redo", "redraft", "cancel"):
        from src import refresh
        with refresh.lock(conn):   # 확인부터 상태 변경까지 갱신 요청 등록(텔레그램)과 겹치지 않게
            return _run(args, settings, conn)
    return _run(args, settings, conn)


def _run(args, settings, conn) -> int:
    if args.cmd == "add":
        checkpoint = {"given_sources": args.given, "manual_publish": True} if args.given else None
        job_id = db.create_job(conn, args.topic, args.mode, args.seconds, source="cli", source_ref=args.ref,
                               checkpoint=checkpoint)
        print(f"작업 {job_id}번 등록: {args.topic} ({args.mode}, {args.seconds}초)")
    elif args.cmd == "refresh":
        from src import freshness, refresh, source_watch
        from src.wp_client import WordPressClient
        job_id, note = refresh.request_refresh(conn, WordPressClient.from_settings(settings), args.post_id,
                                               checks=freshness.checks_for(settings.data_dir, args.post_id)
                                               + source_watch.checks_for(settings.data_dir, args.post_id))
        print(note)
        return 0 if job_id else 1
    elif args.cmd == "list":
        for j in db.list_jobs(conn, status=args.status, limit=50):
            print(f"{j['id']:>4}  {STATUS_KO.get(j['status'], j['status']):<12} {j['topic'][:30]:<30} "
                  f"글 {j['post_id'] or '-'}  {j['updated_at']}" + (f"\n      오류: {j['error']}" if j["error"] else ""))
    elif args.cmd == "show":
        j = db.get_job(conn, args.job_id)
        if not j:
            print("없는 작업입니다")
            return 1
        cp = j.pop("checkpoint")
        if "content" in cp:
            cp["content"] = {k: v for k, v in cp["content"].items() if k in ("warnings", "source_errors", "model")}
            cp["content"]["title"] = j.get("title")
        print(json.dumps({**j, "checkpoint": cp}, ensure_ascii=False, indent=2))
    elif args.cmd in ("retry", "redo", "redraft", "cancel") and _refresh_blocked(conn, settings, args.job_id):
        return 1
    elif args.cmd == "retry":
        db.set_status(conn, args.job_id, "queued")
        print(f"작업 {args.job_id}번을 다시 대기열에 넣었습니다")
    elif args.cmd == "redo":
        # 글을 처음부터 다시 쓴다: 같은 워드프레스 임시 글을 고쳐 쓰고, 예전 승인 요청 버튼은 무효가 된다
        from src.wp_client import WordPressClient
        j = db.get_job(conn, args.job_id)
        if not j or j["status"] in ("published", "publishing"):
            print("다시 쓸 수 없는 작업입니다(없거나 이미 발행)")
            return 1
        if j["status"] not in ("failed", "canceled"):
            db.set_status(conn, args.job_id, "canceled")
        removed = WordPressClient.from_settings(settings).delete_job_media(args.job_id)
        db.clear_checkpoint(conn, args.job_id, ("content", "tts", "media", "video", "draft", "approval", "kept_category", "news_gate",
                                                   "gathered", "audio_check", "self_fix", "shelved"))
        db.set_status(conn, args.job_id, "queued")
        print(f"작업 {args.job_id}번을 다시 쓰기 대기열에 넣었습니다(예전 사진 {len(removed)}장 삭제, 임시 글 번호 유지)")
    elif args.cmd == "redraft":
        # 글 내용·쇼츠는 그대로 두고 HTML(디자인)만 다시 만들어 같은 임시 글에 반영, 승인 요청은 새로
        from src.ai_generator import FACT_WARNING, check_content
        from src.content_schema import MasterContent
        from src.pipeline import sources_from
        j = db.get_job(conn, args.job_id)
        if not j or j["status"] in ("published", "publishing") or "content" not in j["checkpoint"]:
            print("다시 만들 수 없는 작업입니다(없거나 이미 발행, 또는 글이 아직 없음)")
            return 1
        cp = j["checkpoint"]["content"]
        content = MasterContent.model_validate(cp["content"])
        _problems, warnings = check_content(content, sources_from(cp["sources"]), j["target_seconds"])
        if cp.get("fallback_model"):
            warnings.insert(0, next(w for w in cp["warnings"] if w.startswith("예비 모델")))
        warnings += [w for w in cp["warnings"] if w.startswith(FACT_WARNING)]   # 사실 확인 결과는 글이 같으면 그대로
        db.save_checkpoint(conn, args.job_id, "content", {**cp, "warnings": warnings})
        if j["status"] not in ("failed", "canceled"):
            db.set_status(conn, args.job_id, "canceled")
        old_draft = j["checkpoint"].get("draft") or {}
        if old_draft.get("category") and not old_draft.get("category_warning"):   # 분류는 글 내용이 같으니 다시 안 고름
            db.save_checkpoint(conn, args.job_id, "kept_category", old_draft["category"])
        else:
            db.clear_checkpoint(conn, args.job_id, ("kept_category",))
        db.clear_checkpoint(conn, args.job_id, ("draft", "approval", "news_gate"))
        db.set_status(conn, args.job_id, "queued")
        print(f"작업 {args.job_id}번: 화면만 다시 만들도록 대기열에 넣었습니다(글 내용 유지, 새 승인 요청 예정)")
    elif args.cmd == "cancel":
        db.set_status(conn, args.job_id, "canceled")
        print(f"작업 {args.job_id}번을 취소했습니다")
    elif args.cmd == "youtube":
        if not args.job_ids:
            if args.not_before is not None or args.first:
                print("작업 번호를 함께 적어 주세요")
                return 1
            rows = db.list_youtube_jobs(conn)
            if not rows:
                print("유튜브 업로드 기록이 없습니다")
                return 0
            rows.sort(key=lambda j: (
                0 if (j["checkpoint"].get("youtube") or {}).get("state") == "queued" else 1,
                float((j["checkpoint"].get("youtube") or {}).get("at") or 0)
                if (j["checkpoint"].get("youtube") or {}).get("state") == "queued" else j["id"],
                j["id"],
            ))
            for j in rows:
                yt_st = j["checkpoint"].get("youtube") or {}
                nb = str(yt_st.get("not_before") or "-")
                title = (j.get("title") or j.get("topic") or "")
                print(f"{j['id']:>4}  {yt_st.get('state', '-'):<10}  {nb:<10}  {title}")
            return 0
        try:
            queued = db.queue_youtube_jobs(conn, args.job_ids, not_before=args.not_before, first=args.first)
        except db.JobError as exc:
            print(f"오류: {exc}")
            return 1
        note = f" (not_before={args.not_before})" if args.not_before else ""
        head = " [맨 앞]" if args.first else ""
        print(f"유튜브 대기열 등록·갱신 완료: {', '.join(str(i) for i in queued)}{head}{note}")
    elif args.cmd in ("once", "run"):
        from src.orchestrator import Orchestrator, run_forever, single_instance
        from src.pipeline import Services
        services = Services.from_settings(settings)
        if args.cmd == "once":
            with single_instance(settings.data_dir / ".worker.lock"):   # 상시 실행기와 동시에 돌지 않게
                done = Orchestrator(conn, services).run_once()
            print("처리한 작업:", done if done else "없음")
        else:
            stop = threading.Event()
            signal.signal(signal.SIGTERM, lambda *_: stop.set())
            run_forever(services, stop)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
