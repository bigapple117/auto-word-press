"""SQLite 작업 장부: 작업 상태, 단계별 중간 결과(체크포인트), 중복 발행 방지.

- 같은 출처(시트 행 등)에서 같은 작업이 두 번 들어와도 한 건만 만든다 (source + source_ref 고유).
- 워드프레스 글 번호는 한 번만 기록된다. 이미 있으면 다시 발행하지 않는다.
- 작업 가져가기(claim)는 한 번에 한 실행기만 성공한다.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterator

# 상태 흐름: queued → generating → tts → media → rendering → awaiting_approval
#            → publishing → published
# 어느 제작 단계에서든 failed 가능, failed/canceled는 다시 queued로 돌릴 수 있음.
# publishing은 begin_publishing()으로만 들어가며, 그동안은 취소할 수 없다.
#
# 워드프레스 쪽 중복 방지 주의: 글을 만든 뒤 record_post() 전에 멈추면 장부에는 글 번호가
# 없다. wp_client는 글에 작업 번호 표시를 남기고, 새 글을 만들기 전에 그 표시로 먼저 찾아야 한다.
STATUSES = (
    "queued",
    "generating",
    "tts",
    "media",
    "rendering",
    "awaiting_approval",
    "publishing",
    "published",
    "failed",
    "canceled",
)
RUNNING_STATUSES = ("generating", "tts", "media", "rendering")
MODES = ("blog_shorts", "blog", "shorts")
SOURCES = ("sheet", "web", "cli")

# DB 구조를 바꾸면 이 번호를 올리고, connect()에 이전(마이그레이션) 단계를 추가한다.
SCHEMA_VERSION = 1

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS jobs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    topic           TEXT    NOT NULL CHECK (length(trim(topic)) > 0),
    mode            TEXT    NOT NULL CHECK (mode IN ({", ".join(repr(m) for m in MODES)})),
    target_seconds  INTEGER NOT NULL CHECK (target_seconds BETWEEN 15 AND 180),
    source          TEXT    NOT NULL CHECK (source IN ({", ".join(repr(s) for s in SOURCES)})),
    source_ref      TEXT,
    status          TEXT    NOT NULL DEFAULT 'queued'
                            CHECK (status IN ({", ".join(repr(s) for s in STATUSES)})),
    title           TEXT,
    checkpoint      TEXT    NOT NULL DEFAULT '{{}}',
    post_id         INTEGER,
    post_url        TEXT,
    video_path      TEXT,
    error           TEXT,
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS jobs_source_ref
    ON jobs (source, source_ref) WHERE source_ref IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS jobs_post_id
    ON jobs (post_id) WHERE post_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS jobs_status ON jobs (status, id);
"""


class JobError(RuntimeError):
    """잘못된 작업 요청(없는 작업, 허용되지 않는 상태 변경 등)."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: Path) -> sqlite3.Connection:
    """DB를 열고 테이블을 준비한다. 자동 커밋 모드로 열어 트랜잭션을 직접 관리한다."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    try:
        _prepare_schema(conn, path)
    except BaseException:
        conn.close()
        raise
    return conn


def _prepare_schema(conn: sqlite3.Connection, path: Path) -> None:
    with _write(conn):
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'jobs'"
        ).fetchone() is not None
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if not has_table:
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        elif version != SCHEMA_VERSION:
            raise JobError(
                f"작업 DB 구조 버전({version})이 프로그램({SCHEMA_VERSION})과 다릅니다. "
                "DB 이전이 필요합니다: " + str(path)
            )


@contextmanager
def _write(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """쓰기 잠금을 먼저 잡는 트랜잭션. 동시에 두 곳이 같은 작업을 바꾸지 못하게 한다."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    job = dict(row)
    job["checkpoint"] = json.loads(job["checkpoint"])
    return job


def _get_for_update(conn: sqlite3.Connection, job_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise JobError(f"작업 {job_id}번이 없습니다")
    return row


def create_job(
    conn: sqlite3.Connection,
    topic: str,
    mode: str = "blog_shorts",
    target_seconds: int = 30,
    source: str = "web",
    source_ref: str | None = None,
    checkpoint: dict[str, Any] | None = None,
) -> int:
    """작업을 등록하고 번호를 돌려준다. 같은 source + source_ref가 이미 있으면 그 번호를 돌려준다.

    checkpoint: 처음부터 넣어 둘 체크포인트(예: 갱신 대상 글). 등록과 같은 순간에 넣어야
    실행기가 그 사이에 작업을 가져가 일반 새 글로 처리하는 일이 없다."""
    topic = topic.strip()
    if not topic:
        raise JobError("주제가 비어 있습니다")
    if mode not in MODES:
        raise JobError(f"알 수 없는 작업모드: {mode}")
    if source not in SOURCES:
        raise JobError(f"알 수 없는 출처: {source}")
    now = _now()
    with _write(conn):
        if source_ref is not None:
            row = conn.execute(
                "SELECT id FROM jobs WHERE source = ? AND source_ref = ?",
                (source, source_ref),
            ).fetchone()
            if row is not None:
                return row["id"]
        try:
            cur = conn.execute(
                """INSERT INTO jobs (topic, mode, target_seconds, source, source_ref,
                                     checkpoint, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (topic, mode, target_seconds, source, source_ref,
                 json.dumps(checkpoint or {}, ensure_ascii=False), now, now),
            )
        except sqlite3.IntegrityError as exc:
            raise JobError(f"작업 값이 올바르지 않습니다: {exc}") from exc
        return cur.lastrowid


def get_job(conn: sqlite3.Connection, job_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return _row_to_dict(row)


def clip_states(conn: sqlite3.Connection) -> dict[int, dict[str, Any]]:
    """네이버 클립 장부가 있는 모든 작업(개수 제한 없이: 오래 기다린 차례·오늘 횟수가 빠지지 않게)."""
    rows = conn.execute("SELECT id, json_extract(checkpoint, '$.clip') FROM jobs "
                        "WHERE json_extract(checkpoint, '$.clip') IS NOT NULL").fetchall()
    return {int(r[0]): json.loads(r[1]) for r in rows}


def youtube_states(conn: sqlite3.Connection) -> dict[int, dict[str, Any]]:
    """유튜브 장부가 있는 모든 작업(개수 제한 없이: 멈춘 업로드가 빠지지 않게)."""
    rows = conn.execute("SELECT id, json_extract(checkpoint, '$.youtube') FROM jobs "
                        "WHERE json_extract(checkpoint, '$.youtube') IS NOT NULL ORDER BY id").fetchall()
    return {int(r[0]): json.loads(r[1]) for r in rows}


def save_youtube_if(
    conn: sqlite3.Connection,
    job_id: int,
    expected: dict[str, Any] | None,
    data: dict[str, Any],
) -> bool:
    """checkpoint.youtube가 기대한 이전 값(expected)과 같을 때만 data로 바꾼다(원자적).
    바꿨으면 True, 그사이 다른 곳이 바꿨으면 아무것도 고치지 않고 False."""
    payload = json.loads(json.dumps(data, ensure_ascii=False))
    with _write(conn):
        checkpoint = json.loads(_get_for_update(conn, job_id)["checkpoint"])
        if checkpoint.get("youtube") != expected:
            return False
        checkpoint["youtube"] = payload
        conn.execute(
            "UPDATE jobs SET checkpoint = ?, updated_at = ? WHERE id = ?",
            (json.dumps(checkpoint, ensure_ascii=False), _now(), job_id),
        )
        return True


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def list_youtube_jobs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """유튜브 장부가 있는 모든 작업(번호 순)."""
    rows = conn.execute(
        "SELECT * FROM jobs WHERE json_extract(checkpoint, '$.youtube') IS NOT NULL ORDER BY id"
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def queue_youtube_jobs(
    conn: sqlite3.Connection,
    job_ids: list[int],
    not_before: str | None = None,
    first: bool = False,
    now: int | None = None,
) -> list[int]:
    """발행 완료된 작업을 유튜브 대기열(queued)에 한 트랜잭션으로 등록·갱신한다.

    - 발행됨(published), 영상 파일 존재, post_url 존재 조건을 모두 만족해야 한다.
    - 이미 queued면 not_before·순서(at)만 갱신하고, uploading·done·failed·skipped는 거부한다.
    - 하나라도 거부되면 아무것도 바꾸지 않는다(BEGIN IMMEDIATE로 실행기와 충돌 방지).
    """
    if not job_ids:
        raise JobError("작업 번호를 하나 이상 적어 주세요")
    if len(set(job_ids)) != len(job_ids):
        seen: set[int] = set()
        dups: list[int] = []
        for i in job_ids:
            if i in seen:
                dups.append(i)
            else:
                seen.add(i)
        raise JobError(f"중복된 작업 번호가 있습니다: {', '.join(str(i) for i in dups)}")
    if not_before is not None:
        if not isinstance(not_before, str) or not _ISO_DATE_RE.match(not_before):
            raise JobError(f"not-before는 YYYY-MM-DD 형식이어야 합니다: {not_before!r}")
        try:
            date.fromisoformat(not_before)
        except ValueError as exc:
            raise JobError(f"올바른 날짜가 아닙니다: {not_before!r}") from exc

    now_int = int(time.time() if now is None else now)
    id_set = set(job_ids)
    with _write(conn):
        targets: list[tuple[int, dict[str, Any], dict[str, Any], str]] = []
        for job_id in job_ids:
            row = _get_for_update(conn, job_id)
            if row["status"] != "published":
                raise JobError(f"작업 {job_id}번은 발행 완료(published) 상태가 아닙니다 ({row['status']})")
            cp = json.loads(row["checkpoint"])
            video = (cp.get("video") or {}).get("path") or row["video_path"]
            if not video or not Path(video).is_file():
                raise JobError(f"작업 {job_id}번에 영상 파일이 없습니다")
            post_url = (row["post_url"] or "").strip()
            if not post_url:
                raise JobError(f"작업 {job_id}번에 발행 글 주소(post_url)가 없습니다")
            yt = cp.get("youtube")
            if yt is not None:
                if not isinstance(yt, dict) or yt.get("state") != "queued":
                    st = yt.get("state") if isinstance(yt, dict) else type(yt).__name__
                    raise JobError(f"작업 {job_id}번은 유튜브 상태가 '{st}'여서 대기열에 넣을 수 없습니다")
            targets.append((job_id, cp, dict(yt) if isinstance(yt, dict) else {}, post_url))

        other_ats: list[float] = []
        for r in conn.execute(
            "SELECT id, json_extract(checkpoint, '$.youtube') FROM jobs "
            "WHERE json_extract(checkpoint, '$.youtube') IS NOT NULL"
        ).fetchall():
            if r[0] in id_set:
                continue
            st = json.loads(r[1])
            if isinstance(st, dict) and st.get("state") == "queued":
                other_ats.append(float(st["at"]) if st.get("at") is not None else 0.0)

        if first and other_ats:
            base = min(now_int, math.floor(min(other_ats)) - len(job_ids))
        elif other_ats:
            base = max(now_int, math.ceil(max(other_ats)) + 1)
        else:
            base = now_int

        updated_at = _now()
        for idx, (job_id, cp, prev_yt, post_url) in enumerate(targets):
            if prev_yt:
                new_yt = {**prev_yt, "state": "queued", "at": base + idx}
                if not new_yt.get("post_url"):
                    new_yt["post_url"] = post_url
            else:
                new_yt = {"state": "queued", "post_url": post_url, "at": base + idx}
            if not_before is not None:
                new_yt["not_before"] = not_before
            cp["youtube"] = new_yt
            conn.execute(
                "UPDATE jobs SET checkpoint = ?, updated_at = ? WHERE id = ?",
                (json.dumps(cp, ensure_ascii=False), updated_at, job_id),
            )
    return list(job_ids)


def list_jobs(
    conn: sqlite3.Connection, status: str | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    if status is None:
        rows = conn.execute(
            "SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE status = ? ORDER BY id DESC LIMIT ?",
            (status, limit),
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


def recent_titles(conn: sqlite3.Connection, limit: int = 20,
                  exclude_job_id: int | None = None) -> list[str]:
    """최근에 쓴 글 제목(발행·승인 대기, 최신순). 새 글 제목이 같은 틀을 반복하지 않게 AI에 보여 준다."""
    rows = conn.execute(
        "SELECT title FROM jobs WHERE status IN ('awaiting_approval', 'publishing', 'published')"
        " AND title IS NOT NULL AND trim(title) != '' AND id IS NOT ? ORDER BY id DESC LIMIT ?",
        (exclude_job_id, limit),
    ).fetchall()
    return [r[0] for r in rows]


def used_blog_media_ids(conn: sqlite3.Connection, exclude_job_id: int | None = None) -> set[int]:
    """다른 작업들이 블로그 사진으로 고른 사진 번호(Pixabay). 새 글에서 같은 사진을 피하는 데 쓴다."""
    used: set[int] = set()
    for row in conn.execute("SELECT id, checkpoint FROM jobs"):
        if row["id"] == exclude_job_id:
            continue
        try:
            blog = (json.loads(row["checkpoint"] or "{}").get("media") or {}).get("blog") or []
        except (ValueError, AttributeError):
            continue
        used.update(int(p["id"]) for p in blog if isinstance(p, dict) and isinstance(p.get("id"), int))
    return used


def claim_next(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """가장 오래된 대기 작업을 가져가 첫 단계(generating)로 바꾼다. 없으면 None."""
    with _write(conn):
        row = conn.execute(
            "SELECT id FROM jobs WHERE status = 'queued' AND json_extract(checkpoint, '$.stale_hold') IS NULL "
            "ORDER BY id LIMIT 1"   # 제도 변경 확인 질문에 답을 기다리는 작업(stale_hold)은 건너뜀
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE jobs SET status = 'generating', error = NULL, updated_at = ? WHERE id = ?",
            (_now(), row["id"]),
        )
        return _row_to_dict(_get_for_update(conn, row["id"]))


# 허용되는 상태 변경 (현재 → 다음)
_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"generating", "canceled"}),
    "generating": frozenset({"tts", "media", "awaiting_approval", "failed"}),
    "tts": frozenset({"media", "failed"}),
    "media": frozenset({"rendering", "awaiting_approval", "failed"}),
    "rendering": frozenset({"awaiting_approval", "failed"}),
    # publishing은 begin_publishing(), published는 mark_published()로만
    "awaiting_approval": frozenset({"failed", "canceled"}),
    "publishing": frozenset({"awaiting_approval", "failed"}),  # 발행 실패 시 되돌림
    "published": frozenset(),
    "failed": frozenset({"queued", "canceled"}),
    "canceled": frozenset({"queued"}),
}


def set_status(
    conn: sqlite3.Connection, job_id: int, status: str, error: str | None = None
) -> None:
    """상태를 바꾼다. 흐름에 맞지 않는 변경은 막는다. failed일 때만 error를 남긴다."""
    if status not in STATUSES:
        raise JobError(f"알 수 없는 상태: {status}")
    if status == "published":
        raise JobError("발행 완료는 mark_published()로만 기록합니다")
    if status == "publishing":
        raise JobError("발행 시작은 begin_publishing()으로만 합니다")
    with _write(conn):
        current = _get_for_update(conn, job_id)["status"]
        if status not in _TRANSITIONS[current]:
            raise JobError(f"작업 {job_id}번: {current} → {status} 변경은 허용되지 않습니다")
        conn.execute(
            "UPDATE jobs SET status = ?, error = ?, updated_at = ? WHERE id = ?",
            (status, error if status == "failed" else None, _now(), job_id),
        )


def save_checkpoint(
    conn: sqlite3.Connection, job_id: int, stage: str, data: Any
) -> None:
    """단계 결과를 저장한다. 다시 실행할 때 끝난 단계는 건너뛸 수 있게 한다."""
    payload = json.dumps(data, ensure_ascii=False)  # 저장 전에 JSON 가능 여부 확인
    with _write(conn):
        checkpoint = json.loads(_get_for_update(conn, job_id)["checkpoint"])
        checkpoint[stage] = json.loads(payload)
        conn.execute(
            "UPDATE jobs SET checkpoint = ?, updated_at = ? WHERE id = ?",
            (json.dumps(checkpoint, ensure_ascii=False), _now(), job_id),
        )


def clear_checkpoint(conn: sqlite3.Connection, job_id: int, stages: tuple[str, ...]) -> None:
    """다시 만들 단계의 체크포인트를 지운다(글 번호·다른 단계는 그대로)."""
    with _write(conn):
        checkpoint = json.loads(_get_for_update(conn, job_id)["checkpoint"])
        for stage in stages:
            checkpoint.pop(stage, None)
        conn.execute("UPDATE jobs SET checkpoint = ?, updated_at = ? WHERE id = ?",
                     (json.dumps(checkpoint, ensure_ascii=False), _now(), job_id))


RESTART_STAGES = (
    "content", "tts", "media", "video", "audio_check",
    "draft", "approval", "kept_category", "news_gate", "gathered",
)


def restart_content(
    conn: sqlite3.Connection,
    job_id: int,
    record: dict[str, Any],
    expect_status: str,
    nonce: str | None = None,
) -> bool:
    """글을 처음부터 다시 쓰도록 한 트랜잭션으로 체크포인트를 비우고 self_fix 기록을 남긴다.
    상태가 expect_status(generating·awaiting_approval)이고 nonce가 일치할 때만 바꾼다."""
    if expect_status not in ("generating", "awaiting_approval"):
        return False
    payload = json.loads(json.dumps(record, ensure_ascii=False))
    with _write(conn):
        row = conn.execute("SELECT status, checkpoint FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None or row["status"] != expect_status:
            return False
        cp = json.loads(row["checkpoint"])
        if nonce is not None and (cp.get("approval") or {}).get("nonce") != nonce:
            return False
        if cp.get("manual_publish"):     # 확인하는 사이 사용자가 직접 발행하기로 정한 글
            return False
        for stage in RESTART_STAGES:
            cp.pop(stage, None)
        cp["self_fix"] = payload
        if expect_status == "generating":
            conn.execute(
                "UPDATE jobs SET checkpoint = ?, updated_at = ? WHERE id = ?",
                (json.dumps(cp, ensure_ascii=False), _now(), job_id),
            )
        else:
            conn.execute(
                "UPDATE jobs SET status = 'queued', error = NULL, checkpoint = ?, updated_at = ? WHERE id = ?",
                (json.dumps(cp, ensure_ascii=False), _now(), job_id),
            )
        return True


def shelve(
    conn: sqlite3.Connection,
    job_id: int,
    note: str,
    record: dict[str, Any],
    expect_status: str,
    nonce: str | None = None,
) -> bool:
    """스스로 해결하지 못한 글을 보관(failed + checkpoint.shelved)한다. 다른 체크포인트는 유지해 retry로 되살릴 수 있다."""
    if expect_status not in (*RUNNING_STATUSES, "awaiting_approval"):
        return False
    payload = json.loads(json.dumps(record, ensure_ascii=False))
    with _write(conn):
        row = conn.execute("SELECT status, checkpoint FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None or row["status"] != expect_status:
            return False
        cp = json.loads(row["checkpoint"])
        if nonce is not None and (cp.get("approval") or {}).get("nonce") != nonce:
            return False
        cp["shelved"] = payload
        conn.execute(
            "UPDATE jobs SET status = 'failed', error = ?, checkpoint = ?, updated_at = ? WHERE id = ?",
            (note, json.dumps(cp, ensure_ascii=False), _now(), job_id),
        )
        return True


def update_fields(conn: sqlite3.Connection, job_id: int, **values: Any) -> None:
    """제목·영상 경로 같은 결과 칸을 채운다. 상태·글 번호는 여기서 바꾸지 않는다."""
    allowed = {"title", "video_path"}
    bad = set(values) - allowed
    if bad:
        raise JobError(f"여기서 바꿀 수 없는 칸: {', '.join(sorted(bad))}")
    if not values:
        return
    cols = ", ".join(f"{k} = ?" for k in values)
    with _write(conn):
        _get_for_update(conn, job_id)
        conn.execute(
            f"UPDATE jobs SET {cols}, updated_at = ? WHERE id = ?",
            (*values.values(), _now(), job_id),
        )


def record_post(
    conn: sqlite3.Connection, job_id: int, post_id: int, post_url: str
) -> None:
    """워드프레스에 만든 글(임시 저장 포함)의 번호를 한 번만 기록한다.

    재실행 시 이 번호가 있으면 새 글을 만들지 말고 이 글을 고쳐 써야 한다.
    """
    with _write(conn):
        job = _get_for_update(conn, job_id)
        if job["post_id"] is not None:
            if job["post_id"] != post_id:
                raise JobError(
                    f"작업 {job_id}번에는 이미 글 {job['post_id']}번이 연결돼 있습니다"
                )
            return
        if job["status"] in ("publishing", "published", "canceled"):
            raise JobError(f"작업 {job_id}번은 끝난 작업입니다 ({job['status']})")
        try:
            conn.execute(
                "UPDATE jobs SET post_id = ?, post_url = ?, updated_at = ? WHERE id = ?",
                (post_id, post_url, _now(), job_id),
            )
        except sqlite3.IntegrityError as exc:
            raise JobError(f"글 {post_id}번은 다른 작업에 이미 기록돼 있습니다") from exc


def _approval_nonce(job: sqlite3.Row) -> str | None:
    return (json.loads(job["checkpoint"]).get("approval") or {}).get("nonce")


def begin_publishing(conn: sqlite3.Connection, job_id: int, nonce: str | None = None) -> bool:
    """승인 대기 → 발행 중으로 선점한다. 성공한 호출 하나만 True를 받아 실제 발행을 진행한다.

    nonce를 주면 같은 트랜잭션 안에서 '현재 승인 요청 번호'와 같은지도 확인한다(예전 버튼 차단).
    워드프레스 호출은 이 함수가 끝난 뒤(트랜잭션 밖에서) 한다.
    """
    with _write(conn):
        job = _get_for_update(conn, job_id)
        if nonce is not None and _approval_nonce(job) != nonce:
            return False
        if job["post_id"] is None:
            raise JobError(f"작업 {job_id}번에는 발행할 워드프레스 글이 없습니다")
        cur = conn.execute(
            """UPDATE jobs SET status = 'publishing', updated_at = ?
               WHERE id = ? AND status = 'awaiting_approval'""",
            (_now(), job_id),
        )
        return cur.rowcount == 1


def cancel_if_current(conn: sqlite3.Connection, job_id: int, nonce: str) -> bool:
    """승인 대기 중이고 현재 승인 요청 번호가 같을 때만 취소한다(확인과 변경을 한 트랜잭션에서)."""
    with _write(conn):
        job = _get_for_update(conn, job_id)
        if _approval_nonce(job) != nonce or job["status"] != "awaiting_approval":
            return False
        conn.execute("UPDATE jobs SET status = 'canceled', error = NULL, updated_at = ? WHERE id = ?",
                     (_now(), job_id))
        return True


def stale_publishing(conn: sqlite3.Connection, older_than_seconds: int) -> list[dict[str, Any]]:
    """'발행 중'으로 오래 멈춘 작업(발행 후 장부 기록 실패 등) — 실제 상태와 맞춰야 한다."""
    cutoff = (datetime.now(timezone.utc).timestamp() - older_than_seconds)
    rows = conn.execute("SELECT * FROM jobs WHERE status = 'publishing'").fetchall()
    return [_row_to_dict(r) for r in rows
            if datetime.fromisoformat(r["updated_at"]).timestamp() < cutoff]


def requeue_busy(conn: sqlite3.Connection, job_id: int, note: str) -> bool:
    """글 쓰는 단계(generating)에서 모델이 바빠 멈춘 작업을 한 번에 대기열로 되돌린다.

    체크포인트·글 번호는 그대로 둔다. 다른 상태면 아무것도 바꾸지 않고 False.
    """
    with _write(conn):
        cur = conn.execute(
            "UPDATE jobs SET status = 'queued', error = ?, updated_at = ? WHERE id = ? AND status = 'generating'",
            (note, _now(), job_id),
        )
        return cur.rowcount == 1


def requeue_paused(conn: sqlite3.Connection, job_id: int, note: str, paused_at: str) -> bool:
    """Gemini 계정 오류(지출 한도 등)로 멈춘 제작 중 작업을 대기열로 되돌린다(api_pause).
    처음 멈춘 시각(paused_at)은 체크포인트에 한 번만 남긴다(다시 시작할 때 오래 멈췄는지 보려고).
    제작 단계가 아니면 아무것도 바꾸지 않고 False."""
    running = ", ".join(repr(s) for s in RUNNING_STATUSES)
    with _write(conn):
        row = conn.execute(f"SELECT checkpoint FROM jobs WHERE id = ? AND status IN ({running})", (job_id,)).fetchone()
        if row is None:
            return False
        cp = json.loads(row["checkpoint"])
        if cp.pop("stale_ok", None) is not None:   # 지난 멈춤의 확인은 끝났다: 이번 멈춤부터 새로 센다
            cp["paused_at"] = paused_at
        cp.setdefault("paused_at", paused_at)
        conn.execute("UPDATE jobs SET status = 'queued', error = ?, checkpoint = ?, updated_at = ? WHERE id = ?",
                     (note, json.dumps(cp, ensure_ascii=False), _now(), job_id))
        return True


def stamp_paused_queued(conn: sqlite3.Connection, since: str) -> int:
    """멈춘 동안 대기열에서 기다리기만 한 작업에도 멈춘 시각을 남긴다(오래 멈췄으면 다시 쓰기 전 제도 변경 확인).
    멈춘 뒤 들어온 작업은 들어온 시각. 이미 있으면 그대로(지난 확인이 끝난 작업은 이번 멈춤부터). 바꾼 수."""
    changed = 0
    with _write(conn):
        rows = conn.execute("SELECT id, checkpoint, created_at FROM jobs WHERE status = 'queued'").fetchall()
        for row in rows:
            cp = json.loads(row["checkpoint"])
            if "stale_hold" in cp or ("paused_at" in cp and "stale_ok" not in cp):
                continue
            cp.pop("stale_ok", None)
            cp["paused_at"] = max(since, row["created_at"] or since)
            conn.execute("UPDATE jobs SET checkpoint = ? WHERE id = ?", (json.dumps(cp, ensure_ascii=False), row["id"]))
            changed += 1
    return changed


def refresh_hold(conn: sqlite3.Connection, job_id: int, old_nonce: str, hold: dict[str, Any]) -> bool:
    """확인 질문을 다시 보낸 뒤 새 질문 번호로 바꾼다. 그 사이 예전 버튼으로 이미 답했으면(표시가 없거나 번호가 다름)
    아무것도 바꾸지 않고 False(답을 덮어쓰지 않게)."""
    with _write(conn):
        row = conn.execute("SELECT checkpoint FROM jobs WHERE id = ? AND status = 'queued'", (job_id,)).fetchone()
        if row is None:
            return False
        cp = json.loads(row["checkpoint"])
        if (cp.get("stale_hold") or {}).get("nonce") != old_nonce:
            return False
        cp["stale_hold"] = hold
        conn.execute("UPDATE jobs SET checkpoint = ? WHERE id = ?", (json.dumps(cp, ensure_ascii=False), job_id))
        return True


def hold_for_check(conn: sqlite3.Connection, job_id: int, hold: dict[str, Any], note: str) -> bool:
    """오래 멈췄던 글에 최근 제도 변경이 보여 사용자에게 묻는 동안: 대기열에 두되 가져가지 않게 표시한다.
    대기 글로 계속 세어진다(새 자동 주제가 끼어들지 않게). 글 쓰는 단계가 아니면 False."""
    with _write(conn):
        row = conn.execute("SELECT checkpoint FROM jobs WHERE id = ? AND status = 'generating'", (job_id,)).fetchone()
        if row is None:
            return False
        cp = json.loads(row["checkpoint"])
        cp["stale_hold"] = hold
        conn.execute("UPDATE jobs SET status = 'queued', error = ?, checkpoint = ?, updated_at = ? WHERE id = ?",
                     (note, json.dumps(cp, ensure_ascii=False), _now(), job_id))
        return True


HOLD_ACTIONS = ("keep", "later", "cancel")


def resolve_hold(conn: sqlite3.Connection, job_id: int, nonce: str, action: str) -> bool:
    """제도 변경 확인 질문의 답. 질문 번호(nonce)가 지금 것과 같을 때만 한 번에 처리한다.
    keep: 표시를 지우고 원래 순서대로 다시 쓰기(이번 확인은 끝난 것으로 기록)
    later: 대기열에서 빼 실패(사용자 보류)로 — jobctl retry로 다시 쓸 수 있음
    cancel: 취소."""
    if action not in HOLD_ACTIONS:
        raise JobError(f"알 수 없는 답: {action}")
    with _write(conn):
        row = conn.execute("SELECT checkpoint FROM jobs WHERE id = ? AND status = 'queued'", (job_id,)).fetchone()
        cp = json.loads(row["checkpoint"]) if row else {}
        hold = cp.get("stale_hold") or {}
        if not row or hold.get("nonce") != nonce:
            return False
        cp.pop("stale_hold", None)
        now = _now()
        if action == "keep":
            cp["stale_ok"] = {"at": now, "by": "user"}
            status, error = "queued", None
        elif action == "later":
            cp.pop("paused_at", None)        # 다시 쓰게 되면 그때 새로 판단(사용자가 이미 봄)
            status, error = "failed", "나중에 쓰기(멈춘 사이 제도 변경 확인됨, 사용자 선택). 다시 쓰려면 jobctl retry"
        else:
            status, error = "canceled", "취소(멈춘 사이 제도 변경 확인됨, 사용자 선택)"
        conn.execute("UPDATE jobs SET status = ?, error = ?, checkpoint = ?, updated_at = ? WHERE id = ?",
                     (status, error, json.dumps(cp, ensure_ascii=False), now, job_id))
        return True


def held_jobs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """제도 변경 확인 질문에 답을 기다리는 작업들(번호 순)."""
    rows = conn.execute("SELECT * FROM jobs WHERE status = 'queued' AND json_extract(checkpoint, '$.stale_hold') "
                        "IS NOT NULL ORDER BY id").fetchall()
    return [_row_to_dict(r) for r in rows]


def recover_interrupted(conn: sqlite3.Connection) -> list[int]:
    """실행기가 멈췄다가 다시 켜질 때 한 번 부른다. 다른 실행기가 돌고 있을 때는 부르면 안 된다.

    - 제작 단계에 멈춘 작업은 대기열로 되돌린다(체크포인트·글 번호는 그대로).
    - 발행 중에 멈춘 작업은 승인 대기로 되돌리고 오류 칸에 표시한다.
      실제 워드프레스 글 상태를 확인한 뒤 다시 발행해야 한다.
    돌려준 값: 되돌린 작업 번호들.
    """
    now = _now()
    running = ", ".join(repr(s) for s in RUNNING_STATUSES)
    with _write(conn):
        ids = [r["id"] for r in conn.execute(
            f"SELECT id FROM jobs WHERE status IN ({running}, 'publishing') ORDER BY id"
        )]
        conn.execute(
            f"""UPDATE jobs SET status = 'queued', error = '중단 후 재시작으로 다시 대기',
                               updated_at = ? WHERE status IN ({running})""",
            (now,),
        )
        conn.execute(
            """UPDATE jobs SET status = 'awaiting_approval',
                               error = '발행 중 중단: 워드프레스 글 상태 확인 필요',
                               updated_at = ? WHERE status = 'publishing'""",
            (now,),
        )
    return ids


def mark_published(
    conn: sqlite3.Connection, job_id: int, post_id: int, post_url: str
) -> None:
    """발행 결과를 한 번만 기록한다. 같은 작업에 다른 글 번호를 덮어쓰지 않는다."""
    with _write(conn):
        job = _get_for_update(conn, job_id)
        if job["post_id"] is not None and job["post_id"] != post_id:
            raise JobError(
                f"작업 {job_id}번은 이미 글 {job['post_id']}번으로 발행됐습니다"
            )
        if job["status"] not in ("publishing", "published"):
            raise JobError(f"작업 {job_id}번은 발행 중 상태가 아닙니다 ({job['status']})")
        try:
            conn.execute(
                """UPDATE jobs SET status = 'published', post_id = ?, post_url = ?,
                                  error = NULL, updated_at = ? WHERE id = ?""",
                (post_id, post_url, _now(), job_id),
            )
        except sqlite3.IntegrityError as exc:
            raise JobError(f"글 {post_id}번은 다른 작업에 이미 기록돼 있습니다") from exc
