"""2026-12-29 일회성: 11-17 이전 글에 빠진 소제목 사진을 넣고 "기준: … 기준" 중복을 지운다.
기본은 미리보기(저장 안 함). --apply로 저장, --only 글번호[,글번호]로 일부만.
수정안은 data/old-post-photos-20261229/plan.json, 최초 원본은 data/backups/old-post-photos-20261229/."""
import json, sys
from pathlib import Path
sys.path.insert(0, ".")
PLAN = Path("data/old-post-photos-20261229/plan.json")
BACKUP = Path("data/backups/old-post-photos-20261229")


def edit(raw: str, e: dict) -> tuple[str, list[str], str]:
    """(새 본문, 한 일, 문제). 자리가 정확히 한 곳이 아니면 그 글은 전혀 고치지 않는다."""
    new, done = raw, []
    if e.get("fig") and e["img"] not in raw:
        if raw.count(e["anchor"]) != 1:
            return raw, [], "사진 넣을 자리를 한 곳으로 못 정함(글이 바뀜)"
        new = new.replace(e["anchor"], e["anchor"] + "\n" + e["fig"])
        done.append("사진")
    if e.get("old") and e["old"] in raw:
        if raw.count(e["old"]) != 1:
            return raw, [], "중복 문구가 여러 곳임"
        new = new.replace(e["old"], e["rep"])
        done.append("문구")
    return new, done, ""


def main() -> int:
    from src.config import load_settings
    from src.wp_client import WordPressClient, job_lock
    apply = "--apply" in sys.argv
    only = {int(x) for x in sys.argv[sys.argv.index("--only") + 1].split(",")} if "--only" in sys.argv else None
    wp = WordPressClient.from_settings(load_settings())
    changed = problems = 0
    for e in json.loads(PLAN.read_text()):
        pid = e["id"]
        if only and pid not in only:
            continue
        with job_lock(e["job"]):
            raw = wp.get_post_content(pid)
            new, done, why = edit(raw, e)
            if why:
                problems += 1
                print(pid, "건너뜀:", why)
                continue
            if not done:
                print(pid, "이미 적용됨")
                continue
            if apply:
                BACKUP.mkdir(parents=True, exist_ok=True)
                keep = BACKUP / f"post-{pid}.html"
                if not keep.exists():       # 다시 돌려도 최초 원본을 덮어쓰지 않는다
                    keep.write_text(raw)
                wp._request("POST", f"/posts/{pid}", json={"content": new})
                if wp.get_post_content(pid) != new:
                    print(pid, "저장 뒤 내용이 예상과 다름 - 여기서 멈춤. 원본:", keep)
                    return 1
            changed += 1
            print(pid, "저장" if apply else "미리보기", "+".join(done), e["title"][:30])
    print(f"{'저장' if apply else '바뀔 글'} {changed}편, 건너뜀 {problems}편")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
