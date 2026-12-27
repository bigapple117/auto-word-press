"""발행 전 확인에서 막힌 새 글을 스스로 다시 쓸지, 보관할지, 통과할지 판단한다(순수 판단만, DB 쓰기 없음)."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlparse

from src import auto_refresh, news_gate, refresh
from src.link_check import is_home
from src.source_finder import is_official

log = logging.getLogger(__name__)

MAX_FIXES = 2          # 스스로 다시 쓰기 최대 횟수
HELD_PER_DAY = 2       # 승인 대기 글 하루 스스로 고치기 상한
MAX_URLS = 4
_URL_RE = re.compile(r"https?://[^\s<>\"'()\[\]「」]+")


@dataclass
class Decision:
    action: str                                      # "pass" | "fix" | "shelve"
    reasons: list[str] = field(default_factory=list)
    checks: list[str] = field(default_factory=list)
    urls: list[str] = field(default_factory=list)


def applies(job: dict[str, Any] | None) -> bool:
    """스스로 고치기 대상(일반 새 글)인지. 갱신·수동 전용·직접 자료·보관·사람 수정·쇼츠만은 제외."""
    if not job or job.get("mode") == "shorts" or refresh.is_refresh(job):
        return False
    cp = job.get("checkpoint") or {}
    if any(cp.get(k) for k in ("manual_publish", "given_sources", "target", "shelved")):
        return False
    if (cp.get("self_fix") or {}).get("edited"):
        return False
    return True


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower().removeprefix("www.")


def _official_urls_in(text: str) -> list[str]:
    out: list[str] = []
    for raw in _URL_RE.findall(text or ""):
        u = raw.rstrip(".,;:!?\"'”’)")
        if u and is_official(u) and u not in out:
            out.append(u)
    return out


def decide(cp: dict[str, Any], more_urls: Callable[[], list[str]]) -> Decision:
    """체크포인트의 확인 결과를 보고 pass / fix / shelve를 결정한다. more_urls는 hosts 문제일 때만 부른다."""
    gate = cp.get("news_gate") if news_gate.origin(cp) else None
    content = cp.get("content") or {}
    fact = content.get("fact_check") or {}

    # codes가 없는 옛 news_gate 기록은 문제로 보지 않는다
    codes = set(gate["codes"]) if isinstance(gate, dict) and not gate.get("ok") and isinstance(gate.get("codes"), list) else set()

    if "not_exists" in codes or "not_open" in codes:
        reasons = list(gate.get("reasons") or [])
        verdict = (gate.get("verdict") or "").strip()
        if verdict and verdict not in reasons:
            reasons.append(verdict)
        return Decision("shelve", reasons or ["지금 신청할 수 있는 실제 제도가 아님"], [], [])

    fix_fact = bool(fact.get("hold"))
    fix_figures = "figures" in codes
    fix_update = "needs_update" in codes
    fix_hosts = "hosts" in codes

    if not (fix_fact or fix_figures or fix_update or fix_hosts):
        return Decision("pass", [], [], [])

    reasons: list[str] = []
    figs = auto_refresh.split_figures(content.get("warnings") or []) if fix_figures else []
    update_note = ((gate or {}).get("update_note") or "").strip() if fix_update else ""
    if fix_fact:
        if fact.get("failed"):
            reasons.append("사실 확인을 끝까지 하지 못함")
        elif fact.get("remaining"):
            reasons.append(f"사실 확인 미근거 문장 {len(fact['remaining'])}개")
        else:
            reasons.append("사실 확인 보류")
    if fix_hosts:
        reasons.append(f"공식 사이트 자료 부족({len((gate or {}).get('hosts') or [])}곳)")
    if fix_figures:
        reasons.append(f"자료에서 못 찾은 숫자({', '.join(figs[:5])})" if figs else "자료에서 못 찾은 숫자")
    if fix_update:
        reasons.append(f"옛 기준 내용 갱신 필요: {update_note}" if update_note else "옛 기준 내용 갱신 필요")

    prev = cp.get("self_fix") or {}
    if int(prev.get("count") or 0) >= MAX_FIXES:
        return Decision("shelve", [f"{MAX_FIXES}회 다시 써도 해결 안 됨", *reasons], [], [])

    extra_urls: list[str] = []
    if fix_hosts:
        extra_urls = [u for u in (more_urls() or []) if isinstance(u, str) and u.strip()]
        if not extra_urls:
            return Decision("shelve", ["공식 자료를 더 찾지 못함", *reasons], [], [])

    # prompt_template의 '[다시 확인할 항목]' 머리말이 예전 글 값으로 안내하므로, 지시 뜻이 헷갈리지 않게 분명히 적는다
    checks: list[str] = []
    if fix_fact:
        for item in fact.get("remaining") or []:
            checks.append(f"지난 글에서 근거를 못 찾은 문장이다. [자료]에 그대로 없으면 아예 쓰지 않는다: {item}")
    if fix_figures:
        for fig in figs:
            checks.append(f"지난 글의 [자료]에 없는 숫자다. 자료에 없으면 쓰지 않는다: {fig}")
    if fix_update:
        if update_note:
            checks.append(
                f"지난 글이 옛 기준이라는 지적이다(아래 변경 내용을 [자료]에서 확인해 새 기준으로 고쳐 쓴다): {update_note}"
            )
        else:
            checks.append("지난 글이 옛 기준이었다. [자료]에서 최신 기준을 확인해 새 기준으로 고쳐 쓴다")

    note_urls = _official_urls_in(update_note) if fix_update else []
    prev_urls = [u for u in (prev.get("urls") or []) if isinstance(u, str) and u.strip()]
    cur_urls = [
        s["url"] for s in (content.get("sources") or [])
        if isinstance(s, dict) and s.get("via", "direct") in news_gate.COUNTED_VIA and is_official(s.get("url") or "")
    ]
    combined = list(dict.fromkeys([*extra_urls[:2], *note_urls, *prev_urls, *cur_urls]))
    urls = combined[:MAX_URLS]
    if fix_hosts and cur_urls and not any(u in urls for u in cur_urls):
        urls = urls[: MAX_URLS - 1] + [cur_urls[0]]

    return Decision("fix", reasons, checks, urls)


def more_official_urls(svc: Any, cp: dict[str, Any], topic: str) -> list[str]:
    """공식 자료가 부족할 때 제도 이름·주관 기관으로 새 공식 사이트 주소를 호스트당 1개, 최대 2개 찾는다."""
    o = news_gate.origin(cp) or {}
    name = (o.get("name") or "").strip() or (topic or "").strip()
    if not name:
        return []
    agency = (o.get("agency") or "").strip()
    queries = list(dict.fromkeys(q for q in (f"{name} {agency}".strip(), f"{name} 신청 안내") if q))
    existing = {_host(s.get("url") or "") for s in ((cp.get("content") or {}).get("sources") or [])
                if isinstance(s, dict) and s.get("url")}
    existing.discard("")
    seen_hosts = set(existing)
    found: list[str] = []
    for q in queries:
        if len(found) >= 2:
            break
        try:
            candidates = svc.find_urls(svc.search, q) or []
        except Exception as exc:  # noqa: BLE001
            log.warning("추가 공식 자료 검색 실패(%s): %s", q, exc)
            continue
        for u in candidates:
            if not isinstance(u, str) or not u or not is_official(u) or is_home(u):
                continue
            h = _host(u)
            if not h or h in seen_hosts:
                continue
            seen_hosts.add(h)
            found.append(u)
            if len(found) >= 2:
                break
    return found
