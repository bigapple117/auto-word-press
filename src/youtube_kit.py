"""유튜브 쇼츠·네이버 클립 업로드용 제목·설명·해시태그를 만든다(사용자가 휴대폰에서 복사해 붙여 넣는 용도).

AI를 다시 부르지 않고 이미 검사를 통과한 글 내용(쇼츠 제목, 검색 설명, 태그, 기준 시점)만 쓴다.
→ 추가 비용이 없고, 검사받지 않은 새 문장이 끼어들지 않는다.
"""
from __future__ import annotations

import html
import re
from decimal import Decimal, InvalidOperation
from dataclasses import dataclass, field

from src.blog_html import reference_note_text
from src.content_schema import MasterContent

TITLE_MAX = 100          # 유튜브 제목 한도
DESCRIPTION_MAX = 5000   # 유튜브 설명 한도
MAX_HASHTAGS = 5         # 많으면 유튜브가 스팸으로 볼 수 있어 적게. 앞의 3개가 제목 위에 보인다
CHANNEL_TAG = "잘체크"
NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
MAX_REPORTED_NUMBERS = 10


@dataclass(frozen=True)
class UploadKit:
    title: str
    description: str
    hashtags: list[str]
    clip_text: str = ""     # 네이버 클립 설명(쇼츠 제목·글 주소 포함)


def _hashtag(word: str) -> str:
    """해시태그는 띄어쓰기·기호가 있으면 끊기므로 한글·영문·숫자만 남긴다."""
    return re.sub(r"[^0-9A-Za-z가-힣]", "", word)


def hashtags_for(content: MasterContent) -> list[str]:
    seen: list[str] = []
    for word in [content.focus_keyword, *content.tags, CHANNEL_TAG]:
        tag = _hashtag(word or "")
        if tag and tag not in seen:
            seen.append(tag)
    if CHANNEL_TAG not in seen[:MAX_HASHTAGS]:            # 채널 이름 태그는 항상 남긴다
        seen = [t for t in seen if t != CHANNEL_TAG][:MAX_HASHTAGS - 1] + [CHANNEL_TAG]
    return ["#" + t for t in seen[:MAX_HASHTAGS]]


# 쇼츠 배경음악(assets/music/CREDITS.md) 출처 표기 - CC BY 4.0 조건
MUSIC_CREDIT = ('배경 음악: "Daily Beetle" Kevin MacLeod (incompetech.com), '
                "Licensed under Creative Commons: By Attribution 4.0 License")


def build_upload_kit(content: MasterContent, post_url: str) -> UploadKit:
    title = content.shorts.title.strip()[:TITLE_MAX]
    tags = hashtags_for(content)
    lines = [
        content.meta_description.strip(),
        "",
        f"정보 기준: {reference_note_text(content.reference_note)}",
        "",
        "자세한 조건과 신청 방법은 블로그 잘체크에서 확인하세요(프로필 링크).",
        post_url,
        "",
        "영상은 공식 자료를 바탕으로 만들었지만, 신청 전에는 담당 기관의 최신 안내를 꼭 다시 확인해 주세요.",
        "",
        MUSIC_CREDIT,
        "",
        " ".join(tags),
    ]
    return UploadKit(title, "\n".join(lines)[:DESCRIPTION_MAX], tags, clip_text(content, tags, post_url))


def clip_text(content: MasterContent, tags: list[str], post_url: str) -> str:
    """네이버 클립 설명. 클립은 제목 칸이 없어 쇼츠 제목을 첫 줄에 넣는다.
    글 주소는 눌리지 않더라도 복사해 들어갈 수 있게 넣는다(주소가 짧은 영문이라 부담 없음).
    음악 출처(CC BY 4.0 조건)는 플랫폼마다 필요하다."""
    lines = [
        content.shorts.title.strip(),
        "",
        content.meta_description.strip(),
        f"정보 기준: {reference_note_text(content.reference_note)}",
        "",
        "자세한 조건과 신청 방법은 블로그 잘체크에서 확인하세요.",
        post_url,
        "신청 전에는 담당 기관의 최신 안내를 꼭 다시 확인해 주세요.",
        "",
        MUSIC_CREDIT,
        "",
        " ".join(tags),
    ]
    return "\n".join(lines)


def _norm_number(raw: str) -> str:
    """'5,400'과 '5400'을 같은 숫자로 본다."""
    return raw.rstrip(",").replace(",", "")


def post_text(post_html: str) -> str:
    """태그 속 속성값(사진 크기·주소 번호 등)이 숫자 비교에 섞이지 않게 글자만 남긴다."""
    return html.unescape(re.sub(r"<[^>]+>", " ", post_html))


UNIT_VALUE = {"억": 10 ** 8, "천만": 10 ** 7, "만": 10 ** 4, "천": 10 ** 3}
NUMBER_UNIT = re.compile(r"(\d[\d,]*(?:\.\d+)?)(?:\s*(억|천만|만|천))?")


@dataclass(frozen=True)
class Amount:
    raw: str        # 쓰인 그대로(예: '36만 9천')
    digits: str     # 첫 숫자의 쉼표 뺀 모양(단위 없는 숫자 비교용)
    value: int      # 원 단위로 바꾼 값(단위 있는 금액 비교용)
    unit: int       # 가장 작은 자리(만 원 단위로 말했으면 10000, '1.5억'이면 1000만)
    start: int = field(default=0, repr=False, compare=False)
    end: int = field(default=0, repr=False, compare=False)


def amounts(text: str) -> list[Amount]:
    """숫자와 단위(억·천만·만·천)를 읽는다. '36만 9천'·'14만 8,000'처럼 큰 단위 뒤에 남은 자리가 이어지면 하나로 합친다."""
    out: list[Amount] = []
    starts: list[int] = []
    prev_end, prev_unit = -1, 0
    for m in NUMBER_UNIT.finditer(text):
        digits = _norm_number(m.group(1))
        unit = UNIT_VALUE.get(m.group(2) or "", 1)
        try:
            value = round(float(digits) * unit)
        except ValueError:
            continue
        if "." in digits:            # 소수점 아래 자리만큼 비교 단위를 잘게(1.5억 → 1천만 단위)
            unit = max(1, unit // 10 ** len(digits.split(".")[1]))
        right_after = out and not text[prev_end:m.start()].strip()
        # '7천500만'은 7,500만이다(천 뒤에 붙은 '…만'을 따로 읽으면 7천·500만이 된다)
        if (out and prev_unit == 10 ** 3 and prev_end == m.start() and m.group(2) == "만"
                and "." not in digits and value < 10 ** 7 and out[-1].raw.endswith("천")):
            last = out[-1]
            out[-1] = Amount(text[starts[-1]:m.end()], last.digits, last.value * 10 ** 4 + value, 10 ** 4,
                             starts[-1], m.end())
            prev_end, prev_unit = m.end(), 10 ** 4
            continue
        # '36만 9천'처럼 더 작은 단위가 이어지거나, '14만 8,000'처럼 큰 단위의 남은 자리를 숫자로 채운 경우
        tail = (not m.group(2) and "." not in digits and prev_unit > 1
                and prev_unit // 10 <= value < prev_unit)
        joined = right_after and ((m.group(2) and 1 < unit < prev_unit) or tail)
        if joined:
            last = out[-1]
            out[-1] = Amount(text[starts[-1]:m.end()], last.digits, last.value + value, unit,
                             starts[-1], m.end())
        else:
            raw = m.group(0).rstrip(",")
            out.append(Amount(raw, digits, value, unit, m.start(), m.start() + len(raw)))
            starts.append(m.start())
        prev_end, prev_unit = m.end(), unit
    return out


def _decimal(digits: str) -> Decimal | None:
    try:
        return Decimal(digits).normalize()
    except InvalidOperation:
        return None


def _same_amount(said: Amount, written: int) -> bool:
    """만·천 단위로 말한 금액이 글의 원 단위 금액을 버림·반올림한 값과 같으면 같은 금액으로 본다.
    예: '약 311만'과 3,117,474원, '152만'과 1,525,000원, '36만 9천'과 369,000원. 차이가 10% 이상이면 다른 값."""
    u = said.unit
    if written == said.value:
        return True
    near = abs(written - said.value) < said.value * 0.1     # '1억'과 1.5억처럼 단위가 커서 크게 다른 값은 제외
    return near and (written // u * u == said.value or round(written / u) * u == said.value)


# 쇼츠 제목의 '30초 정리'·'30초 핵심 체크'는 영상 길이를 뜻하는 말이라 글과 비교하지 않는다(12-14, 33번 오탐).
VIDEO_LENGTH_PHRASE = re.compile(r"(?<![\d.,])\d{1,2}초\s*(?=(?:핵심\s*)?(?:정리|체크|요약))")

# 'N시 반' 뒤에 조사·시각 접미사('반까지', '반에' 등)가 붙으면 30분, '반드시'·'반납' 같은 다른 낱말이면 정각
_BAN_SUFFIX = (
    r"(?:까지(?:는|도|만)?|부터(?:는|도|만)?|에(?:서(?:는|도|만)?|는|도|만)?|"
    r"쯤(?:에|부터|까지|은|도|만)?|경(?:에|부터|까지|은|도|만)?|으로(?:는|도|만)?|"
    r"이(?:면|나|고|며|라(?:면|도|서)?|다|에요|야)?|입니다|엔|[은을도만과])?"
)

# 24시간으로 바꿀 수 있는 시각 표기: 앞말(오전·새벽·아침·낮·오후·저녁·밤)+N시(M분/반)/H:MM, 13~24시(M분/반), HH:MM
_TIME_RE = re.compile(
    r"(?P<pre>오전|새벽|아침|낮|오후|저녁|밤)\s*"
    r"(?:(?P<ph>1[0-2]|0?\d)(?!\d)\s*시(?!간)"
    r"(?:\s*(?P<pm>\d{1,2})\s*분|(?P<pban>\s*반" + _BAN_SUFFIX + r"(?![가-힣])))?"
    r"|(?P<pch>1[0-2]|0?\d):(?P<pcm>\d{2})(?![\d:]))"
    r"|(?<![\d.,:])(?P<h24>1[3-9]|2[0-4])\s*시(?!간)"
    r"(?:\s*(?P<m24>\d{1,2})\s*분|(?P<ban24>\s*반" + _BAN_SUFFIX + r"(?![가-힣])))?"
    r"|(?<![\d.,:])(?P<ch>\d{2}):(?P<cm>\d{2})(?![\d:])"
)


def _prefix_to_24h(prefix: str, hour: int, minute: int) -> frozenset[tuple[int, int]]:
    if not 0 <= minute <= 59:
        return frozenset()
    if prefix == "오전":
        if 0 <= hour <= 11:
            return frozenset({(hour, minute)})
        if hour == 12:
            return frozenset({(0, minute)})
    elif prefix in ("새벽", "아침"):
        if 0 <= hour <= 11:
            return frozenset({(hour, minute)})
    elif prefix == "낮":
        if hour == 12:
            return frozenset({(12, minute)})
        if 1 <= hour <= 5:
            return frozenset({(hour + 12, minute)})
    elif prefix == "오후":
        if 1 <= hour <= 11:
            return frozenset({(hour + 12, minute)})
        if hour == 12:
            return frozenset({(12, minute)})
    elif prefix == "저녁":
        if 1 <= hour <= 11:
            return frozenset({(hour + 12, minute)})
    elif prefix == "밤":
        if 6 <= hour <= 11:
            return frozenset({(hour + 12, minute)})
        if hour == 12:
            return frozenset({(24, 0), (0, 0)}) if minute == 0 else frozenset({(0, minute)})
    return frozenset()


def _time_spans(text: str) -> list[tuple[int, int, frozenset[tuple[int, int]]]]:
    """글자 위치와 함께 24시간 (시, 분)으로 바꿀 수 있는 시각 표기를 찾는다."""
    out: list[tuple[int, int, frozenset[tuple[int, int]]]] = []
    for m in _TIME_RE.finditer(text):
        pre = m.group("pre")
        if pre is not None:
            if m.group("ph") is not None:
                h = int(m.group("ph"))
                minute = 30 if m.group("pban") is not None else (int(m.group("pm")) if m.group("pm") is not None else 0)
            else:
                h, minute = int(m.group("pch")), int(m.group("pcm"))
            times = _prefix_to_24h(pre, h, minute)
        elif m.group("h24") is not None:
            h = int(m.group("h24"))
            minute = 30 if m.group("ban24") is not None else (int(m.group("m24")) if m.group("m24") is not None else 0)
            if (13 <= h <= 23 and 0 <= minute <= 59) or (h == 24 and minute == 0):
                times = frozenset({(h, minute)})
            else:
                times = frozenset()
        else:
            h, minute = int(m.group("ch")), int(m.group("cm"))
            if (0 <= h <= 23 and 0 <= minute <= 59) or (h == 24 and minute == 0):
                times = frozenset({(h, minute)})
            else:
                times = frozenset()
        if times:
            out.append((m.start(), m.end(), times))
    return out


def _matches_written_time(
    a: Amount,
    text_times: list[tuple[int, int, frozenset[tuple[int, int]]]],
    written_times: set[tuple[int, int]],
) -> bool:
    if not written_times or a.unit != 1 or "." in a.digits:
        return False
    for start, end, times in text_times:
        if start <= a.start and a.end <= end and (times & written_times):
            return True
    return False


def numbers_missing_from_post(content: MasterContent, post_html: str, all_digits: bool = False) -> list[str]:
    """쇼츠 영상(제목·대사)과 유튜브 설명에 쓰는 숫자 중 지금 글 본문에 없는 것을 '어디: 숫자'로 돌려준다.

    글을 직접 고친 뒤 쇼츠는 옛 내용 그대로인 경우, 또는 처음부터 쇼츠와 글이 어긋난 경우를 잡기 위한 것.
    억·만·천 단위 금액은 글의 원 단위 금액과 값으로 비교하고(버림·반올림 허용), 나머지 숫자는 표기로 비교한다.
    한 자리 정수(장면 번호·'3개월' 등)는 흔하고 판단에 도움이 안 돼 제외한다. 결과는 '확인 요청'으로만 쓴다.
    all_digits면 한 자리 정수도 비교한다(사람이 보지 않고 올리는 유튜브 자동 업로드 판단용: 3개월→6개월 같은 수정도 잡음).
    """
    plain = post_text(post_html)
    written = amounts(plain)
    written_digits = {a.digits for a in written}
    written_decimals = {_decimal(a.digits) for a in written} - {None}
    written_values = [a.value for a in written]
    written_times: set[tuple[int, int]] = set()
    for _, _, times in _time_spans(plain):
        written_times.update(times)
    places = [("쇼츠 제목", VIDEO_LENGTH_PHRASE.sub("", content.shorts.title))]
    places += [(f"장면 {i}", s.narration) for i, s in enumerate(content.shorts.scenes, 1)]
    # 화면에만 보이는 글자(위쪽 질문, 장면 카드)도 확인한다: 글을 고친 뒤 카드에 옛 숫자가 남을 수 있음
    places += [("쇼츠 위쪽 질문", content.shorts.hook)]
    places += [(f"장면 {i} 카드", f"{s.card.small} {s.card.big}")
               for i, s in enumerate(content.shorts.scenes, 1) if s.card]
    places += [("유튜브 설명", content.meta_description), ("정보 기준", content.reference_note)]
    missing: list[str] = []
    for where, text in places:
        text_times = _time_spans(text)
        for a in amounts(text):
            if a.unit > 1:
                found = any(_same_amount(a, w) for w in written_values)
            elif "." in a.digits:
                found = a.digits in written_digits or _decimal(a.digits) in written_decimals   # 4.5와 4.50은 같은 값
            else:   # 값으로만 비교: '369,000원'과 글의 '36만 9천 원'은 같고, '36원'과 '36만 원'은 다르다
                found = (len(a.digits) < 2 and not all_digits) or a.value in written_values
            if not found:
                found = _matches_written_time(a, text_times, written_times)
            item = f"{where}: {a.raw}"
            if not found and item not in missing:
                missing.append(item)
    return missing
