"""블로그 글에서 신청·접수 마감일이 분명히 지났는지 규칙으로만 판정한다(AI 호출 없음).

마감이 '분명히' 지난 경우에만 그 마감일(가장 늦은 것)을 돌려주고,
조금이라도 애매하면 None을 돌려줘 쇼츠를 그대로 올리게 한다.
"""
from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date

from src.ai_generator import _OTHER_FIELD, _PERIOD_KEY, _dates

# 반복·상시·추가 신청 가능성이 보이면 마감 완료로 단정하지 않는다
_REPEAT_OR_EXTRA = re.compile(
    r"상시|수시|연중|언제든|예산\s*소진|소진\s*시|매년|매월|매달|분기별|"
    r"(?:정기|반기)\s*신청|기한\s*후|추가\s*(?:모집|접수|신청)|"
    r"(?<!\d)[23]\s*차|다음\s*신청|하반기|별도\s*공고|연장|월\s*말|연말|"
    r"(?:이후|지나|늦)(?:에도|도|더라도|게)\s*[^.\n]{0,12}(?:신청|접수)"
)

# 신청 기간 항목 뒤에서 다른 날짜 항목이 시작되는 경계
_STOP_FIELD = re.compile(
    r"(?:지급|발표|선정|보완|사용|이용|개시)\s*(?:일|날짜|시기|예정)|서류\s*보완|결과\s*발표|\n\s*\n"
)

# 본 신청이 아닌 부가 절차(서류 보완·이의·취소 등) 접두사
_NON_APPLY_PREFIX = re.compile(
    r"(?:서류\s*보완|보완\s*서류|보완|이의|정정|재심|사용|이용|지급|발표|환불|취소|변경)\s*(?:은|는|이|가|을|를)?\s*$"
)
_NON_APPLY_NEAR = re.compile(r"서류\s*보완|보완\s*서류|이의\s*신청|사용\s*기간|이용\s*기간|지급\s*일|발표\s*일")

# 날짜 바로 뒤에 붙을 수 있는 요일·시각 표기
_DATE_TAIL = (
    r"(?:\s*\([월화수목금토일]\))?"
    r"(?:\s*(?:(?:오전|오후|저녁|밤|새벽|낮)\s*)?"
    r"(?:\d{1,2}\s*시(?:\s*\d{1,2}\s*분|\s*반)?|\d{1,2}:\d{2}|자정|정오))?"
)
_CHANNEL_WORDS = r"(?:(?:온라인|방문|모바일|인터넷|홈페이지|우편|정부24|복지로|홈택스)(?:으로|에서|로)?\s*){0,2}"

_UNTIL_APPLY = re.compile(_DATE_TAIL + r"\s*까지(?:는|만)?\s*" + _CHANNEL_WORDS
                          + r"(?P<verb>신청|접수)(?!\s*(?:을|를)?\s*(?:마친|완료한|한|했|하신|된|분|하면|하시면|할\s*경우|했다면|시(?![가-힣])))")   # '~까지 신청한 사람·신청하면'은 자격·조건
_REV_DEADLINE = re.compile(_DATE_TAIL + r"\s*(?:에\s*)?(?P<verb>신청|접수)\s*마감")
_FROM_APPLY = re.compile(_DATE_TAIL + r"\s*부터\s*" + _CHANNEL_WORDS + r"(?P<verb>신청|접수)")
_FROM_SUFFIX = re.compile(_DATE_TAIL + r"\s*부터")
_UNTIL_SUFFIX = re.compile(_DATE_TAIL + r"\s*(?:까지|마감)")
_DEADLINE_KEY = re.compile(r"(?:신청|접수)\s*마감(?:일)?")
_START_KEY = re.compile(r"(?:신청|접수)\s*(?:시작(?:일)?|개시(?:일)?)")
_KEY_SEP = re.compile(r"^\s*(?:[:：]|은|는|이|가)?\s*")
_DATE_Y_TOKEN = re.compile(r"20\d{2}\s*(?:년|[.\-/])\s*\d{1,2}\s*(?:월|[.\-/])\s*\d{1,2}\s*(?:일|\.)?")
_DATE_NOY_TOKEN = re.compile(r"\d{1,2}\s*(?:월\s*\d{1,2}\s*일|\.\s*\d{1,2}\s*\.)")
_TILDE_RE = re.compile(r"[∼～]")


@dataclass(frozen=True)
class _DateTok:
    start: int
    end: int
    year: int | None
    month: int
    day: int


def _date_tokens(text: str) -> list[_DateTok]:
    """src.ai_generator._dates 결과를 끝 위치까지 담아 돌려준다."""
    out: list[_DateTok] = []
    for pos, year, month, day in _dates(text):
        pat = _DATE_Y_TOKEN if year is not None else _DATE_NOY_TOKEN
        m = pat.match(text, pos)
        end = m.end() if m else pos
        out.append(_DateTok(pos, end, year, month, day))
    return out


def _make_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _add_months(base: date, months: int) -> date:
    total = base.month - 1 + months
    year = base.year + total // 12
    month = total % 12 + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(base.day, last_day))


def _resolve_without_year(month: int, day: int, written: date) -> date | None:
    """연도가 없는 날짜를 written 이후 처음 오는 월·일로 본다. 6개월 넘게 뒤면 애매함(None)."""
    limit = _add_months(written, 6)
    for year in range(written.year, written.year + 2):
        cand = _make_date(year, month, day)
        if cand is not None and cand >= written:
            return cand if cand <= limit else None
    return None


def _closest_date(month: int, day: int, ref: date) -> date | None:
    """연도가 없는 시작일 전용: 글 쓴 날과 가장 가까운 연도의 날짜."""
    cands = [d for y in (ref.year - 1, ref.year, ref.year + 1) if (d := _make_date(y, month, day)) is not None]
    return min(cands, key=lambda d: abs((d - ref).days)) if cands else None


def _cut_window(window: str) -> str:
    """신청 기간 항목 뒤에서 다른 날짜 항목이나 빈 줄이 나오면 그 앞에서 자른다."""
    cut = len(window)
    for pat in (_OTHER_FIELD, _STOP_FIELD):
        m = pat.search(window)
        if m and m.start() < cut:
            cut = m.start()
    return window[:cut]


def _prev_start_token(text: str, before_pos: int) -> _DateTok | None:
    """마감 날짜 바로 앞에 'A ~ ' 또는 'A부터 '가 있으면 시작 날짜 A를 돌려준다."""
    head = text[max(0, before_pos - 45):before_pos]
    m = re.search(r"(?:~|부터)\s*$", head)
    if not m:
        return None
    toks = _date_tokens(head[:m.start()])
    return toks[-1] if toks else None


def _is_non_apply(text: str, pos: int) -> bool:
    return bool(_NON_APPLY_PREFIX.search(text[max(0, pos - 16):pos]))


def _extract_period_entries(text: str) -> tuple[list[tuple[_DateTok | None, _DateTok]], list[_DateTok]]:
    """'신청/접수 기간(일정·기한): A ~ B' 등에서 (시작, 마감) 쌍과 시작일만 있는 경우를 모은다."""
    pairs: list[tuple[_DateTok | None, _DateTok]] = []
    starts_only: list[_DateTok] = []
    for key in _PERIOD_KEY.finditer(text):
        if _is_non_apply(text, key.start()):
            continue
        window = _cut_window(text[key.end():key.end() + 160])
        found_tilde = False
        pos = 0
        while (tilde := window.find("~", pos)) != -1:
            pos = tilde + 1
            after = _date_tokens(window[tilde + 1:tilde + 30])
            if not after or after[0].start > 8:
                continue
            before = _date_tokens(window[max(0, tilde - 40):tilde])
            pairs.append((before[-1] if before else None, after[0]))
            found_tilde = True
        if found_tilde:
            continue
        toks = _date_tokens(window)
        if not toks:
            continue
        # 'A부터 B까지' 또는 'A부터'(시작일만)
        first = toks[0]
        if first.start <= 12 and _FROM_SUFFIX.match(window, first.end):
            if len(toks) >= 2 and toks[1].start - first.end <= 35 and _UNTIL_SUFFIX.match(window, toks[1].end):
                pairs.append((first, toks[1]))
            else:
                starts_only.append(first)
            continue
        # 단일 마감일: '신청 기한: 1월 7일' 또는 '신청 기간: 1월 7일까지'
        sep = _KEY_SEP.match(window)
        lead = sep.end() if sep else 0
        if first.start <= lead + 4 and (_UNTIL_SUFFIX.match(window, first.end) or key.group(0).endswith("기한")):
            pairs.append((None, first))
    return pairs, starts_only


def _extract_inline_entries(text: str) -> tuple[list[tuple[_DateTok | None, _DateTok]], list[_DateTok]]:
    """본문 문장 안의 'M월 D일까지 신청/접수', '신청 마감 M월 D일', 'M월 D일부터 신청'을 모은다."""
    pairs: list[tuple[_DateTok | None, _DateTok]] = []
    starts_only: list[_DateTok] = []
    tokens = _date_tokens(text)

    for tok in tokens:
        near_before = text[max(0, tok.start - 18):tok.start]
        m_until = _UNTIL_APPLY.match(text, tok.end)
        if m_until:
            verb_pos = m_until.start("verb")
            if not _is_non_apply(text, verb_pos) and not _NON_APPLY_NEAR.search(near_before):
                pairs.append((_prev_start_token(text, tok.start), tok))
            continue
        m_rev = _REV_DEADLINE.match(text, tok.end)
        if m_rev:
            verb_pos = m_rev.start("verb")
            if not _is_non_apply(text, verb_pos) and not _NON_APPLY_NEAR.search(near_before):
                pairs.append((_prev_start_token(text, tok.start), tok))
            continue
        m_from = _FROM_APPLY.match(text, tok.end)
        if m_from and not _is_non_apply(text, m_from.start("verb")) and not _NON_APPLY_NEAR.search(near_before):
            starts_only.append(tok)

    for m in _DEADLINE_KEY.finditer(text):
        if _is_non_apply(text, m.start()):
            continue
        window = _cut_window(text[m.end():m.end() + 35].split("\n", 1)[0])
        sep = _KEY_SEP.match(window)
        lead = sep.end() if sep else 0
        toks = _date_tokens(window)
        if toks and toks[0].start <= lead + 4:
            pairs.append((None, toks[0]))

    for m in _START_KEY.finditer(text):
        if _is_non_apply(text, m.start()):
            continue
        window = _cut_window(text[m.end():m.end() + 35].split("\n", 1)[0])
        sep = _KEY_SEP.match(window)
        lead = sep.end() if sep else 0
        toks = _date_tokens(window)
        if toks and toks[0].start <= lead + 4:
            starts_only.append(toks[0])

    return pairs, starts_only


def _resolve_pair(start_tok: _DateTok | None, end_tok: _DateTok,
                  written: date) -> tuple[date | None, date | None]:
    """(시작일, 마감일)을 date로 바꾼다. 마감일이 애매하거나 잘못된 날짜면 (None, None)."""
    if end_tok.year is not None:
        end_date = _make_date(end_tok.year, end_tok.month, end_tok.day)
    elif start_tok is not None and start_tok.year is not None:
        ey = start_tok.year + (1 if (end_tok.month, end_tok.day) < (start_tok.month, start_tok.day) else 0)
        end_date = _make_date(ey, end_tok.month, end_tok.day)
    else:
        end_date = _resolve_without_year(end_tok.month, end_tok.day, written)
    if end_date is None:
        return None, None
    if start_tok is None:
        return None, end_date
    if start_tok.year is not None:
        start_date = _make_date(start_tok.year, start_tok.month, start_tok.day)
    else:
        sy = end_date.year - (1 if (start_tok.month, start_tok.day) > (end_date.month, end_date.day) else 0)
        start_date = _make_date(sy, start_tok.month, start_tok.day)
    if start_date is None:
        return None, None
    return start_date, end_date


def _open_until(text: str, written: date, today: date) -> bool:
    """무엇의 마감이든 '~까지'·'마감'·'~ B' 날짜 중 아직 안 지난 것이 하나라도 있는지."""
    for tok in _date_tokens(text):
        if not (_UNTIL_SUFFIX.match(text, tok.end) or text[:tok.start].rstrip().endswith("~")):
            continue
        head = text[max(0, tok.start - 45):tok.start].rsplit("\n", 1)[-1]
        label = re.findall(r"사용|이용|지급|발표|신청|접수", head)
        if label and label[-1] not in ("신청", "접수"):   # 사용 기간·지급일은 신청 마감이 아니다
            continue
        end = _resolve_pair(_prev_start_token(text, tok.start), tok, written)[1]
        if end is None or end >= today:
            return True
    return False


def expired_on(text: str, written: date, today: date) -> date | None:
    """신청·접수 마감이 분명히 지났으면 가장 늦은 마감일, 조금이라도 애매하면 None."""
    if not text or _REPEAT_OR_EXTRA.search(text):
        return None
    norm = _TILDE_RE.sub("~", text)
    p_pairs, p_starts = _extract_period_entries(norm)
    i_pairs, i_starts = _extract_inline_entries(norm)
    if _open_until(norm, written, today):   # 온라인은 끝났어도 방문 접수가 남은 경우 등
        return None
    pairs = p_pairs + i_pairs
    starts_only = p_starts + i_starts
    if not pairs:
        return None

    expired: list[date] = []
    for start_tok, end_tok in pairs:
        start_date, end_date = _resolve_pair(start_tok, end_tok, written)
        if end_date is None:
            return None
        if start_date is not None and start_date >= today:
            return None
        if end_date >= today:
            return None
        expired.append(end_date)

    for tok in starts_only:
        if tok.year is not None:
            sd = _make_date(tok.year, tok.month, tok.day)
        else:
            sd = _closest_date(tok.month, tok.day, written)
        if sd is None or sd >= today:
            return None

    return max(expired) if expired else None
