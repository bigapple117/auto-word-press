#!/usr/bin/env python3
"""2026-12-02 '지원금·복지' 분류 나누기(사용자 승인). 한 번 쓰는 스크립트.

하는 일:
1. 모든 글(발행·임시·대기)의 현재 분류를 backups/categories-YYYYmmdd-HHMMSS.json에 저장
2. 새 분류 4개 생성(이미 있으면 설명만 맞춤), 기존 3개 설명 갱신
3. 정해 둔 글만 새 분류로 옮김(제목으로 확인 — 제목이 다르면 건드리지 않고 멈춤)

분류 설명은 자동 발행 프로그램이 새 글의 분류를 고를 때 읽는다(pipeline.choose_category).
그래서 어떤 글이 어디로 가는지 예시 제도를 넣어 둔다.

사용:  --dry-run  바꿀 내용만 출력
       --restore backups/categories-….json  저장해 둔 분류로 되돌림(새로 만든 분류는 남김)
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.config import load_settings  # noqa: E402
from src.wp_client import WordPressClient  # noqa: E402

# slug: (이름, 설명)
CATEGORIES = {
    "tax": ("세금·절세", "연말정산, 세액공제, 양도소득세·재산세·종합부동산세, 자동차세처럼 내고 돌려받는 세금 제도를 "
            "공식 자료로 확인해 정리합니다."),
    "benefits": ("지원금·복지", "생계급여, 긴급복지, 근로장려금, 장애인연금, 소상공인·채무조정 지원처럼 "
                 "받을 수 있는 정부 지원금과 복지 제도를 공식 자료로 확인해 정리합니다."),
    "youth-jobs": ("청년·일자리", "청년 자산형성, 청년월세, 실업급여, 직업훈련, 장학금·학자금처럼 청년과 구직자가 "
                   "챙길 제도를 공식 자료로 확인해 정리합니다."),
    "parenting": ("출산·육아", "부모급여, 아동수당, 첫만남이용권, 출산·육아휴직 급여, 아이돌봄, 자녀장려금처럼 "
                  "임신·출산과 아이 키우는 가정이 받을 수 있는 제도를 공식 자료로 확인해 정리합니다."),
    "living-costs": ("생활비·할인", "전기·가스 요금 감면, 에너지바우처, 통신비 감면, 교통비 환급, 지역사랑상품권, "
                     "문화누리카드처럼 매달 나가는 생활비를 줄여 주는 제도를 공식 자료로 확인해 정리합니다."),
    "housing": ("주거·부동산", "디딤돌·버팀목 대출, 신생아 특례대출, 주거급여, 전세사기 피해 지원처럼 "
                "집을 사고 빌리는 데 쓰는 대출과 주거 지원 제도를 공식 자료로 확인해 정리합니다."),
    "retirement": ("연금·노후", "국민연금, 기초연금, 노인일자리처럼 노후 소득과 어르신 지원 제도를 "
                   "공식 자료로 확인해 정리합니다."),
}

# 글 번호: (새 분류 slug, 제목 앞부분 — 번호가 엉뚱한 글을 가리키지 않는지 확인용)
MOVES = {
    229: ("parenting", "부모급여"), 149: ("parenting", "2026년 아동수당"), 186: ("parenting", "첫만남이용권"),
    224: ("parenting", "육아휴직급여"), 140: ("parenting", "출산휴가급여"), 285: ("parenting", "아이돌봄서비스"),
    155: ("parenting", "산모·신생아"), 35: ("parenting", "2026년 자녀장려금"),
    189: ("living-costs", "전기요금"), 183: ("living-costs", "도시가스"), 70: ("living-costs", "2026년 에너지바우처"),
    274: ("living-costs", "통신비"), 211: ("living-costs", "K-패스"), 147: ("living-costs", "탄소중립포인트"),
    175: ("living-costs", "지역사랑상품권"), 59: ("living-costs", "문화누리카드"),
    306: ("housing", "디딤돌대출"), 288: ("housing", "신생아 특례대출"), 169: ("housing", "전세사기"),
    144: ("housing", "2026년 주거급여"),
    134: ("retirement", "2026년 기초연금"), 316: ("retirement", "국민연금 조기수령"), 205: ("retirement", "노인일자리"),
}


def all_posts(wp: WordPressClient) -> list[dict]:
    return wp._get_all("/posts", {"status": "publish,draft,pending,future,private",
                                  "_fields": "id,status,title,categories", "context": "edit"})


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--restore")
    args = ap.parse_args()
    wp = WordPressClient.from_settings(load_settings())

    if args.restore:
        saved = json.loads(Path(args.restore).read_text())
        for p in saved:
            wp._request("POST", f"/posts/{p['id']}", json={"categories": p["categories"]})
        print(f"되돌림: 글 {len(saved)}개")
        return 0

    posts = {p["id"]: p for p in all_posts(wp)}
    for pid, (_slug, head) in MOVES.items():
        title = posts.get(pid, {}).get("title", {}).get("raw", "")
        if not title.startswith(head):
            print(f"멈춤: 글 {pid} 제목이 예상과 다름 ({title!r} / 예상 시작 {head!r})")
            return 1

    if args.dry_run:
        for pid, (slug, _h) in MOVES.items():
            print(pid, posts[pid]["categories"], "→", slug, posts[pid]["title"]["raw"])
        return 0

    backup = ROOT / "backups" / f"categories-{datetime.now():%Y%m%d-%H%M%S}.json"
    backup.parent.mkdir(exist_ok=True)
    backup.write_text(json.dumps([{"id": p["id"], "categories": p["categories"], "status": p["status"],
                                   "title": p["title"]["raw"]} for p in posts.values()],
                                 ensure_ascii=False, indent=1))
    print("저장:", backup)

    existing = {c["slug"]: c for c in wp.list_categories()}
    ids = {}
    for slug, (name, desc) in CATEGORIES.items():
        if slug in existing:
            c = wp._request("POST", f"/categories/{existing[slug]['id']}", json={"name": name, "description": desc})
        else:
            c = wp._request("POST", "/categories", json={"name": name, "slug": slug, "description": desc})
        ids[slug] = c["id"]
        print("분류", slug, c["id"], name)

    for pid, (slug, _h) in MOVES.items():
        wp._request("POST", f"/posts/{pid}", json={"categories": [ids[slug]]})
        print("옮김", pid, "→", slug)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
