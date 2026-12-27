"""블로그 주제 후보를 찾는다 (네이버 검색 응답 + Gemini 짧은 호출 2번).

좋은 주제 = 사람들이 찾는다 + 지금 쓸 이유 + 공식 근거 + 아직 안 씀.

1. 후보 모으기: 기본 제도 목록(templates/topic_seeds.txt + 발행한 뉴스 제도가 쌓이는 data/topic_seeds_news.txt)
   + 최근 뉴스 제목에서 Gemini가 뽑은 새 제도(같은 호출로 이미 쓴 글과 같은 제도인지·광고성인지도 판단).
   뉴스 제도 범위(2026-11-23 사용자 결정): NEWS_FIELDS 분야만, 공공기관 운영, 신청 끝난 제도 제외,
   지역 제도 허용(전국 → 인구 많은 광역 → 검색 많은 시·군·구). 같은 종류의 다른 지역 제도는
   '지역별 비교' 후보 하나로 묶고 자동 등록하지 않는다(월요일 후보로만).
2. 걸러내기: 이미 쓴 글 장부와 비교(제도명 + 기준 연도). 공식 자료가 검색되지 않으면 제외
   - 안 쓴 제도 → 새 주제
   - 쓴 연도보다 새 연도 자료가 공식 사이트에 보이면 → 새 연도 글
   - 같은 연도인데 글 쓴 뒤 뉴스에 변경 소식 → 기존 글 고치기(확인 필요)
3. 순위: 검색어트렌드 관심도(기준어 대비) + 제철 + 새 제도 가점, 분야별 상한
4. 주제 문장: Gemini가 다듬고, 검사에 떨어지면 정해진 틀로 만든다

본문 크롤링·페이지 읽기는 하지 않는다(서버 부하·비용). 판단은 검색 결과 제목·요약만 쓴다.
검색 결과만으로는 마감·변경을 확정할 수 없어 '확인 필요'로만 표시한다.
"""
from __future__ import annotations

import logging
import math
import re
import time
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Literal, Sequence
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from src.config import ROOT
from src.source_finder import OFFICIAL_HOSTS, NaverSearch, SearchError, SearchHit, is_local, official_candidates

log = logging.getLogger(__name__)

SEEDS_PATH = ROOT / "templates" / "topic_seeds.txt"
CATEGORIES = ("지원금", "세금", "절약")
ANCHOR_QUERY = "자녀장려금"          # 관심도 비교 기준어(=100)
TREND_GROUP = 4                       # 검색어트렌드는 한 번에 5개까지: 후보 4 + 기준어 1
DEFAULT_LIMIT = 10
CATEGORY_CAP = 7
MAX_UPDATES = 3                       # 기존 글 고치기 후보 상한
MAX_DISCOVERED = 15
MAX_NEWS_TITLES = 120
MAX_OFFICIAL_TITLES = 40
OFFICIAL_QUERIES_PER_TURN = 6
NEWS_DAYS = 21
NEXT_YEAR_FROM_MONTH = 11             # 이 달부터는 새 주제 문장에서 연도를 뺀다
DISCOVERY_QUERIES = (
    "지원금 신청 시작", "신청 접수 시작 지원", "새로 생긴 지원 제도", "지원 대상 확대 신청",
    "세액공제 확대", "감면 신청 접수", "바우처 신청 시작",
)
# 분야별 순환 뉴스 검색어(기본·주거·연금 범위만. 건강·의료·정책금융 제외, 회차당 분야별 1개씩 총 10개 추가)
ROTATING_NEWS_QUERY_GROUPS: tuple[tuple[str, ...], ...] = (
    # 육아·출산
    ("출산 지원금 신청", "육아 수당 신청 접수", "보육료 양육 지원 확대", "다자녀 혜택 지원 신청"),
    # 청년
    ("청년 지원금 신청 접수", "청년 수당 모집 시작", "청년 월세 이사비 지원", "청년 문화 교통 바우처"),
    # 노년·연금
    ("기초연금 노인 지원 신청", "어르신 수당 바우처 신청", "국민연금 퇴직연금 개편", "고령자 복지 혜택 신청"),
    # 주거
    ("월세 지원금 신청 접수", "전세보증료 지원 신청", "주거비 이사비 지원 사업", "신혼부부 주거 지원 신청"),
    # 세금·연말정산
    ("연말정산 세액공제 신설", "소득공제 세금 감면 확대", "지방세 취득세 감면 신청", "세금 환급금 신청 안내"),
    # 교통
    ("교통비 환급 지원 신청", "대중교통 패스 지원 확대", "어린이 청소년 교통비 지원", "통근 통학 교통비 바우처"),
    # 에너지·통신요금
    ("전기요금 가스요금 감면 신청", "난방비 냉방비 지원 신청", "에너지 캐시백 바우처 신청", "통신비 요금 감면 지원"),
    # 장애·돌봄
    ("장애인 수당 바우처 신청", "돌봄 서비스 이용권 신청", "한부모 가족 양육비 지원", "긴급 돌봄 지원 신청"),
    # 일자리·교육
    ("구직촉진수당 취업 지원 신청", "교육비 장학금 신청 접수", "직업훈련 교육 바우처 신청", "평생교육 이용권 신청"),
    # 농어촌·소상공인 개인 대상
    ("농어민 수당 직불금 신청", "소상공인 공과금 배달비 지원", "자영업자 고용보험료 지원 신청", "영세 소상공인 바우처 지원"),
)
# 공식 사이트 웹검색 순환 질의(회차당 6개, 4회차=2일이면 전체 1바퀴. 건강·의료·정책금융 제외)
OFFICIAL_DISCOVERY_QUERIES: tuple[str, ...] = (
    "출산 육아 지원금 신청 안내",
    "청년 지원금 바우처 신청 안내",
    "노인 기초연금 복지 지원 안내",
    "월세 주거비 지원 신청 안내",
    "세액공제 소득공제 감면 안내",
    "교통비 환급 지원 신청 안내",
    "전기 가스 난방비 감면 신청 안내",
    "장애인 돌봄 서비스 지원 안내",
    "구직 취업 교육비 지원 신청 안내",
    "농어민 수당 소상공인 지원 안내",
    "다자녀 보육 양육 지원 사업",
    "청년 수당 이사비 지원 사업",
    "국민연금 퇴직연금 혜택 안내",
    "전세보증료 신혼부부 주거 지원",
    "지방세 취득세 감면 환급 안내",
    "대중교통 패스 청소년 교통비 지원",
    "통신비 에너지 바우처 감면 안내",
    "한부모 가족 양육비 돌봄 지원",
    "평생교육 바우처 장학금 신청 안내",
    "자영업자 소상공인 공과금 바우처 지원",
    "정부 지원금 바우처 신청 안내",
    "복지로 지원 제도 신청 안내",
    "생활요금 감면 혜택 신청 안내",
    "아이돌봄 방과후 돌봄 지원 안내",
)
CHANGE_WORDS = ("개편", "변경", "인상", "확대", "신설", "개정", "상향", "완화", "축소", "달라진", "바뀐", "바뀌")
END_WORDS = ("종료", "폐지", "중단", "마감")
# 주장·검토 단계 기사(실제 변경 아님)
TALK_WORDS = ("필요", "검토", "주장", "촉구", "논의", "발의", "요구", "저울질", "만지작", "가능성", "?", "추진")
MIN_CHANGE_NEWS = 2
# 지역 사업 기사(같은 이름의 지자체 사업은 전국 제도 변경 근거가 아님)
REGIONS = ("서울", "부산", "대구", "인천", "광주", "대전", "울산", "세종", "경기", "강원", "충북", "충남",
           "전북", "전남", "경북", "경남", "제주")
_PROVINCE_LONG = ("충청북", "충청남", "전라북", "전라남", "경상북", "경상남")
_LOCAL_HEAD = re.compile(r"^\s*[\[(]?([가-힣]{1,8}(?:시|군|구|도))(?:청)?[\],)·\s]")
_ADMIN_SUFFIX = r"(?:특별자치시|특별자치도|특별시|광역시|시|군|구|도)"
_REGION_WORD = re.compile(
    r"(?:^|[\s\[(,·])([가-힣]{2,6}(?:특별시|광역시|특별자치시|특별자치도|시|군|구))(?:청)?(?:에서|에|의)?(?=[\s\]),·]|$)"
)
_METRO_WORD = re.compile(
    rf"(?:^|[\s\[(,·])((?:{'|'.join((*_PROVINCE_LONG, *REGIONS))})(?:{_ADMIN_SUFFIX})?)(?:청)?(?:에서|에|의)?(?=[\s\]),·]|$)"
)
_NON_REGION_SUFFIXES = (
    "도시", "일시", "한시", "수시", "상시", "임시", "즉시", "동시", "출시", "실시", "개시", "공시", "고시", "당시",
    "신청시", "발급시", "사용시", "이용시", "지급시", "접수시", "변경시", "가입시", "방문시", "조회시", "결제시", "구매시",
    "필요시", "해당시",
    "가구", "청구", "요구", "인구", "지구", "창구", "기구", "연구", "식구",
    "제도", "한도", "연도", "년도", "중도", "용도", "정도", "별도", "시도", "양도", "보도", "철도", "수도",
)
# 중앙부처·청 및 전국 단위 공공 서비스 .go.kr 도메인(시·도청 및 시·군·구청 누리집과 구분)
CENTRAL_GO_HOSTS = frozenset({
    "moef.go.kr", "moe.go.kr", "msit.go.kr", "mofa.go.kr", "unikorea.go.kr", "moj.go.kr",
    "mnd.go.kr", "mois.go.kr", "mpva.go.kr", "mcst.go.kr", "mafra.go.kr", "motie.go.kr",
    "mohw.go.kr", "me.go.kr", "moel.go.kr", "mogef.go.kr", "molit.go.kr", "mof.go.kr",
    "mss.go.kr", "opm.go.kr", "mfds.go.kr", "ftc.go.kr", "fsc.go.kr", "acrc.go.kr",
    "nts.go.kr", "kostat.go.kr", "rda.go.kr", "forest.go.kr",
    "bokjiro.go.kr", "foodvoucher.go.kr", "hometax.go.kr", "wetax.go.kr",
    "work24.go.kr", "work.go.kr", "ei.go.kr", "hrd.go.kr",
    "youthcenter.go.kr", "myhome.go.kr", "childcare.go.kr", "idolbom.go.kr",
    "ilovegohyang.go.kr", "socialservice.go.kr", "voucher.go.kr",
    "agrix.go.kr", "bizinfo.go.kr", "k-startup.go.kr",
    "law.go.kr", "easylaw.go.kr", "epeople.go.kr", "data.go.kr", "1365.go.kr",
})
_NATIONAL_HOSTS = OFFICIAL_HOSTS | CENTRAL_GO_HOSTS


# 뉴스 주제 범위(2026-11-23 사용자 결정): 단계적으로 넓힌다. 1단계 = 기존(복지 지원금·세금·절약) + 주거·연금.
# 2단계(건강·의료·정책 금융상품)로 넓힐 때는 NEWS_FIELDS에 LATER_FIELDS를 더한다.
# 새 분야(기본 밖) 뉴스 주제 글은 첫 3편을 자동 발행하지 않는다(news_gate.NEW_FIELD_MANUAL).
BASE_FIELD = "기본"
NEWS_FIELDS = (BASE_FIELD, "주거", "연금")
LATER_FIELDS = ("건강·의료", "정책금융")
# 지역 제도 우선순위(사용자 결정): 전국 → 인구 많은 광역 → 검색이 많거나 특색 있는 시·군·구
BIG_METROS = ("경기", "서울", "부산", "경남", "인천")
LOCAL_MIN_INTEREST = 5.0               # 시·군·구 제도는 관심도(기준어=100)가 이만큼 넘을 때만 후보
OPEN_WORDS = ("임박", "앞두", "앞둬", "연장", "추가 모집", "추가모집", "D-")   # '마감' 소식이라도 아직 신청 가능
_REGION_TAIL = re.compile(r"(특별자치시|특별자치도|특별시|광역시|도|시|군|구)$")


def region_core(region: str) -> str:
    """'서울특별시'→'서울', '성남시'→'성남'. 제목에 지역명이 나오는지 볼 때 쓴다."""
    r = (region or "").strip()
    core = _REGION_TAIL.sub("", r)
    return core if len(core) >= 2 else r


def is_local_news(title: str) -> bool:
    t = title.strip()
    m = _LOCAL_HEAD.match(t)
    if m and not m.group(1).endswith(_NON_REGION_SUFFIXES):
        return True
    return any(t.startswith(r) for r in REGIONS)


def is_national_official(url: str) -> bool:
    """중앙정부·전국 단위 공식 사이트인지(시·도청 및 시·군·구청 누리집 제외)."""
    if is_local(url):
        return False
    host = (urlparse(url).hostname or "").lower().removeprefix("www.")
    if not host:
        return False
    return any(host == h or host.endswith("." + h) for h in _NATIONAL_HOSTS)


def _region_prefixes(region: str) -> list[str]:
    """'서울특별시'→['서울특별시','서울시','서울'], '양산시'→['양산시','양산']."""
    r = (region or "").strip()
    if not r:
        return []
    core = region_core(r)
    forms = [r]
    if r.endswith(("특별시", "광역시", "특별자치시")):
        forms.append(f"{core}시")
    elif r.endswith("특별자치도"):
        forms.append(f"{core}도")
    if core != r:
        forms.append(core)
    return list(dict.fromkeys(forms))


def _strip_region_prefix(text: str, region: str) -> str:
    """앞에 붙은 해당 region 지역명만 뗀다(접미사 유무 양방향, '서울사랑상품권'처럼 붙어 쓴 일부는 유지)."""
    t = (text or "").strip()
    for p in _region_prefixes(region):
        allow_suffix = p in REGIONS or len(p) == 2 or not _REGION_TAIL.search(p)
        suffix = f"(?:{_ADMIN_SUFFIX}청?)?" if allow_suffix else "(?:청)?"
        m = re.match(rf"^{re.escape(p)}{suffix}(?:$|[\s·ㆍ\-_/:]+(.*)$)", t)
        if m:
            return (m.group(1) or "").strip()
    return t


def _title_regions(title: str) -> list[str]:
    """제목에 나온 시·군·구·도 지역명을 뽑는다(예: '[양산시 소식] …' → ['양산시'])."""
    t = (title or "").strip()
    found: list[str] = []
    m = _LOCAL_HEAD.match(t)
    if m and not m.group(1).endswith(_NON_REGION_SUFFIXES):
        found.append(m.group(1))
    for pat in (_METRO_WORD, _REGION_WORD):
        for m in pat.finditer(t):
            tok = m.group(1)
            if not tok.endswith(_NON_REGION_SUFFIXES):
                found.append(tok)
    return list(dict.fromkeys(found))

Kind = Literal["new", "new_year", "update"]
KIND_KO = {"new": "새 주제", "new_year": "새 연도 글", "update": "기존 글 고치기"}


def norm(text: str) -> str:
    """비교용: 공백·가운뎃점·하이픈을 빼고 소문자."""
    return re.sub(r"[\s·ㆍ\-_/]", "", text or "").lower()


@dataclass(frozen=True)
class Seed:
    name: str
    query: str
    months: tuple[int, ...] = ()
    category: str = "지원금"
    aliases: tuple[str, ...] = ()
    discovered: bool = False          # 뉴스에서 새로 찾은 제도
    remembered: bool = False          # 뉴스에서 찾아 발행한 뒤 extra 목록에 더해진 제도(계속 뉴스 주제 조건 적용)
    news_titles: tuple[str, ...] = ()
    scope: str = "전국"                # 전국·광역·시군구
    region: str = ""                  # 광역·시군구일 때 지역명(제목·태그에 넣음)
    field: str = BASE_FIELD           # 범위 단계용 분야(기본·주거·연금…)
    agency: str = ""                  # 주관 기관(뉴스 주제: 광고성 기사 거르기·확인용)
    group: str = ""                   # 지역을 뺀 제도 종류 이름(지역별 비교 묶기용)
    compare_with: tuple[str, ...] = ()   # 같은 종류의 다른 지역 제도·글 → 지역별 비교 글 후보(자동 등록 안 함)
    discovered_from: str = ""         # 새 제도 발굴 출처("news" | "official", 기본 목록은 빈 문자열)
    national_from_local: bool = False # 지역 소식에서 전국 제도로 판별·승격됨(assess에서 중앙 공식 확인)
    source_regions: tuple[str, ...] = ()  # 전국으로 바꿀 때 떼어낸 원래 지역명(phrase 지역명 검사 보조)

    @property
    def is_regional(self) -> bool:
        return self.scope != "전국"

    @property
    def names(self) -> tuple[str, ...]:
        return (self.name, *self.aliases)

    def matches(self, text: str) -> bool:
        t = norm(text)
        return any(norm(n) and norm(n) in t for n in self.names)


def load_seeds(path: Path = SEEDS_PATH, extra: Path | None = None) -> list[Seed]:
    """기본 목록 + extra(뉴스에서 찾아 발행한 제도가 자동으로 쌓이는 파일, 없으면 무시).
    extra에서 기본 목록과 겹치는 줄은 건너뛴다(사람이 기본 목록에 옮겨 적었을 때)."""
    seeds = _read_seeds(path)
    if extra is not None and extra.exists():
        for s in _read_seeds(extra):
            if not any(o.matches(s.name) or s.matches(o.name) for o in seeds):
                seeds.append(replace(s, remembered=True))
    return seeds


def seed_line(seed: Seed) -> str:
    """extra 파일에 적을 한 줄(load_seeds가 다시 읽는 형식)."""
    clean = [" ".join(x.replace("|", " ").split()) for x in   # split(): \r·U+2028 등 splitlines가 자르는 문자도 없앰
             (seed.name, seed.query, ",".join(map(str, seed.months)), seed.category, ",".join(seed.aliases),
              seed.scope, seed.region, seed.field)]
    return " | ".join(clean)


def _read_seeds(path: Path) -> list[Seed]:
    return parse_seed_lines(path.read_text(encoding="utf-8").splitlines(), path.name)


def parse_seed_lines(lines: Sequence[str], label: str = "목록") -> list[Seed]:
    """목록 파일 줄들을 읽는다. 형식이 틀리면 ValueError."""
    seeds: list[Seed] = []
    for lineno, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        parts += [""] * (8 - len(parts))
        name, query, months, category, aliases, scope, region, fld = parts[:8]
        scope = scope or "전국"
        if not name or not query or category not in CATEGORIES or scope not in ("전국", "광역", "시군구") \
                or (scope != "전국" and not region):
            raise ValueError(f"{label} {lineno}번째 줄 형식이 틀렸습니다: {raw}")
        try:
            month_list = tuple(int(m) for m in months.split(",") if m.strip())
        except ValueError as exc:
            raise ValueError(f"{label} {lineno}번째 줄 달 형식이 틀렸습니다: {months}") from exc
        if any(not 1 <= m <= 12 for m in month_list):
            raise ValueError(f"{label} {lineno}번째 줄 달은 1~12: {months}")
        seeds.append(Seed(name, query, month_list, category,
                          tuple(a.strip() for a in aliases.split(",") if a.strip()),
                          scope=scope, region=region if scope != "전국" else "", field=fld or BASE_FIELD))
    return seeds


@dataclass(frozen=True)
class Written:
    """이미 쓴(또는 쓰는 중인) 글 한 편."""
    name: str
    year: int
    job_id: int
    post_id: int | None
    written_on: date
    status: str = ""


_YEAR = re.compile(r"(20\d\d)년")


def written_from_jobs(jobs: Iterable[dict[str, Any]], seeds: Sequence[Seed]) -> list[Written]:
    """작업 장부에서 제도별로 쓴 글을 뽑는다(취소된 작업 제외). 연도는 주제의 'YYYY년', 없으면 등록 연도."""
    out: list[Written] = []
    for job in jobs:
        if job.get("status") == "canceled":
            continue
        topic = job.get("topic") or ""
        created = _parse_date(job.get("created_at")) or date.today()
        m = _YEAR.search(topic)
        year = int(m.group(1)) if m else created.year
        for seed in seeds:
            if seed.matches(topic):
                out.append(Written(seed.name, year, int(job["id"]), job.get("post_id"), created,
                                   job.get("status") or ""))
    return out


def _parse_date(value: Any) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value)).date()
    except ValueError:
        return None


def _news_date(hit: SearchHit) -> date | None:
    try:
        return parsedate_to_datetime(hit.published).date()
    except (TypeError, ValueError):
        return None


@dataclass
class Candidate:
    seed: Seed
    kind: Kind
    year: int
    official_urls: list[str] = field(default_factory=list)
    interest: float | None = None      # 기준어(자녀장려금 평균) = 100
    in_season: bool = False            # 목록에 적힌 신청·납부 달(이번 달·다음 달)
    trend_season: bool = False         # 작년 이맘때 검색이 평소보다 30% 이상 많았음
    reform_soon: bool = False          # 다음 해 개편 예정 소식(공고 뒤에 쓰는 게 나음)
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    news_titles: list[str] = field(default_factory=list)
    written: Written | None = None     # 새 연도 글·고치기일 때 원래 글
    topic: str = ""
    score: float = 0.0

    @property
    def key(self) -> str:
        return f"{norm(self.seed.name)}:{self.year}:{self.kind}"

    @property
    def official_hosts(self) -> list[str]:
        hosts: list[str] = []
        for u in self.official_urls:
            h = (urlparse(u).hostname or "").removeprefix("www.")
            if h and h not in hosts:
                hosts.append(h)
        return hosts


@dataclass
class FindStats:
    """한 회차 주제 찾기의 단계별 집계와 탈락 이유."""
    news_titles: int = 0
    official_titles: int = 0
    ai_picked: int = 0
    validated: int = 0
    validate_drops: dict[str, list[str]] = field(default_factory=dict)
    assess_drops: dict[str, list[str]] = field(default_factory=dict)
    written_skipped: int = 0
    discover_skipped: int = 0
    unchecked: int = 0

    def _fmt_drops(self, drops: dict[str, list[str]], with_names: bool) -> str:
        total = sum(len(v) for v in drops.values())
        if not total:
            return "0"
        parts = []
        for reason, names in drops.items():
            if with_names:
                parts.append(f"{reason} {len(names)}[{', '.join(names)}]")
            else:
                parts.append(f"{reason} {len(names)}")
        return f"{total}({', '.join(parts)})"

    def log_line(self, final_count: int) -> str:
        v = self._fmt_drops(self.validate_drops, with_names=True)
        a = self._fmt_drops(self.assess_drops, with_names=True)
        extra = ""
        if self.discover_skipped:
            extra += f", 탐색생략 {self.discover_skipped}건"
        if self.unchecked:
            extra += f", 한도미확인 {self.unchecked}"
        return (
            f"주제 찾기 요약: 뉴스 {self.news_titles}건, 공식 {self.official_titles}건, "
            f"AI선별 {self.ai_picked}개, 검사통과 {self.validated}개, "
            f"검사탈락 {v}, 판정탈락 {a}, 기작성 {self.written_skipped}개{extra}, 최종 {final_count}개"
        )

    def short_summary(self) -> str:
        v = self._fmt_drops(self.validate_drops, with_names=False)
        a = self._fmt_drops(self.assess_drops, with_names=False)
        extra = ""
        if self.discover_skipped:
            extra += f" / 탐색생략 {self.discover_skipped}"
        if self.unchecked:
            extra += f" / 한도미확인 {self.unchecked}"
        return f"뉴스 {self.news_titles}·공식 {self.official_titles} / AI {self.ai_picked} / 검사탈락 {v} / 판정탈락 {a}{extra}"


@dataclass
class FindResult:
    candidates: list[Candidate]
    notes: list[str]                   # 사람에게 보여 줄 진행 안내(부족 이유 등)
    api_calls: int = 0
    summary: str = ""                  # 회차 짧은 요약(장부 기록·0편 알림용)
    stats: FindStats | None = None


# ---- Gemini (짧은 호출 2번) ----

class Discovered(BaseModel):
    ids: list[int] = Field(description="근거가 된 제목 번호")
    name: str = Field(description="제도 정식 이름(제목에 나온 그대로)")
    query: str = Field(description="사람들이 검색할 짧은 말(15자 이내)")
    category: Literal["지원금", "세금", "절약"]
    field: Literal["기본", "주거", "연금", "건강·의료", "정책금융", "기타"] = Field(
        description="기본=복지 지원금·세금 공제·요금 할인, 주거=월세·전세·주택, 연금=국민·기초·퇴직·개인연금, "
                    "건강·의료=의료비·검진·간병, 정책금융=정부 지원 대출·적금, 기타=그 밖")
    scope: Literal["전국", "광역", "시군구"] = Field(description="제도가 적용되는 범위")
    region: str = Field(description="광역·시군구면 지역명(예: 서울시, 성남시). 전국이면 빈 문자열")
    agency: str = Field(description="제도를 운영하는 정부·지자체·공공기관 이름. 모르면 빈 문자열")
    public: bool = Field(description="정부·지자체·공공기관이 운영하는 제도면 true. 은행·카드사·기업 상품이나 홍보성 기사면 false")
    group: str = Field(description="지역 이름을 뺀 제도 종류(예: '청년 월세 지원'). 전국 제도면 name과 같게")
    duplicate_of: str = Field(description="'이미 쓴 글 주제' 중 같은 제도를 다룬 주제가 있으면 그 문장 그대로, 없으면 빈 문자열")
    similar_existing: str = Field(
        description="광역·시군구 제도일 때, '이미 쓴 글 주제' 중 다른 지역의 같은 종류 제도 주제가 있으면 그 문장 그대로, 없으면 빈 문자열")
    national_scheme: bool = Field(
        default=False,
        description=(
            "광역·시군구 소식에 나왔더라도 중앙정부가 정한 같은 전국 제도를 여러 지역이 접수만 하는 경우 true"
            "(예: 농식품바우처, 평생교육이용권, 기초연금). 지자체가 자체 예산·조례로 만든 제도나 "
            "지역마다 금액·대상이 다른 제도는 false. 확실하지 않으면 false"
        ),
    )


class DiscoveredList(BaseModel):
    items: list[Discovered]


class Phrased(BaseModel):
    key: str
    topic: str


class PhrasedList(BaseModel):
    items: list[Phrased]


DISCOVER_SYSTEM = (
    "너는 한국 생활 돈 정보 블로그(지원금·세금·절약·주거·연금 제도)의 편집자다. "
    "주어진 제목(뉴스·공식 사이트)에 실제로 나온 제도만 고른다. 제목에 없는 제도명·금액·날짜·지역을 지어내지 않는다."
)
PHRASE_SYSTEM = (
    "너는 한국 생활 돈 정보 블로그의 편집자다. 검색하는 사람이 바로 알아볼 블로그 주제 문장을 만든다. "
    "주어진 정보에 없는 금액·날짜·숫자는 넣지 않는다(연도는 주어진 것만). 과장·낚시 표현, 이모지는 쓰지 않는다."
)


def build_discover_prompt(
    titles: Sequence[str],
    known: Sequence[str],
    existing: Sequence[str] = (),
    official_titles: Sequence[str] = (),
) -> str:
    news_lines = "\n".join(f"{i}. {t}" for i, t in enumerate(titles)) or "(없음)"
    done = "\n".join(f"- {t}" for t in existing) or "- (없음)"
    sections = f"뉴스 제목:\n{news_lines}"
    if official_titles:
        offset = len(titles)
        off_lines = "\n".join(f"{offset + i}. {t}" for i, t in enumerate(official_titles))
        sections += f"\n\n공식 사이트 제목:\n{off_lines}"
    return (
        "아래 최근 뉴스 제목과 공식 사이트 제목에서, 일반 국민이 신청하거나 혜택을 받는 "
        "'지원금·세금 공제·요금 할인·주거·연금' 제도를 "
        f"최대 {MAX_DISCOVERED}개 골라라. 전국 제도를 먼저, 그다음 광역 시·도, 시·군·구 제도 순으로.\n"
        "- 이미 아는 제도 목록에 있는 것은 빼라.\n"
        "- 기업 대상 사업, 정치·사건 기사, 은행·카드사·기업의 상품 홍보(광고성 기사)는 빼라.\n"
        "- 신청이 끝났거나 종료·폐지된 제도, 아직 검토·논의 단계인 제도는 빼라.\n"
        "- 공식 사이트 제목에는 오래된 공고가 섞여 있을 수 있다. 지난 연도 사업이나 마감된 공고는 빼라.\n"
        "- name은 제목에 나온 표기 그대로, ids는 그 제도가 나온 제목 번호.\n"
        "- 광역·시군구 제도는 region에 제목에 나온 지역명을 적어라.\n"
        "- 지자체 소식에 나왔더라도 중앙정부가 정한 같은 전국 제도를 여러 지역이 접수만 하는 경우"
        "(예: 농식품바우처, 평생교육이용권, 기초연금)는 national_scheme=true로 두고 "
        "scope=전국, region은 빈칸, name에 지역명을 넣지 마라. "
        "지자체 자체 예산·조례 제도나 지역마다 금액·대상이 다르면 false, 확실하지 않으면 false.\n"
        "- '이미 쓴 글 주제'와 같은 제도면 duplicate_of에, 다른 지역의 같은 종류 제도면 similar_existing에 "
        "그 주제 문장을 그대로 옮겨 적어라.\n\n"
        f"이미 아는 제도: {', '.join(known)}\n\n이미 쓴 글 주제:\n{done}\n\n{sections}"
    )


def build_phrase_prompt(items: Sequence[Candidate]) -> str:
    rows = []
    for c in items:
        ref_label = "참고 공식 제목" if c.seed.discovered_from == "official" else "참고 뉴스"
        extra = f" / {ref_label}: {' | '.join(c.news_titles[:3])}" if c.news_titles else ""
        scope_label = "지역별 비교" if c.seed.compare_with else (
            f"{c.seed.scope}({c.seed.region})" if c.seed.is_regional else "전국"
        )
        rows.append(f"- key={c.key} / 제도={c.seed.name} / 범위={scope_label} / 기준 연도={c.year} / "
                    f"종류={KIND_KO[c.kind]} / 분야={c.seed.category} / 이유={', '.join(c.reasons) or '-'}{extra}")
    return (
        "각 항목마다 블로그 글 주제 문장을 하나씩 만들어라.\n"
        "- 15~40자. 제도 이름을 그대로 넣고, 독자가 궁금한 것(대상·금액·신청 방법·기한·계산법 중 1~2개)을 붙인다.\n"
        "- 예: '고향사랑기부제 연말 세액공제 한도와 답례품 받는 방법', '2026년 자녀장려금 신청 자격과 지급액'\n"
        "- 연도는 꼭 필요할 때만 넣고, 넣는다면 기준 연도만. 신청이 다음 해에 열리는 제도에는 연도를 넣지 않는다.\n"
        "- 범위=전국인 제도는 참고 제목에 시·도·군·구 지역명이 나와도 주제 문장에 지역명을 넣지 않는다.\n"
        "- 그 밖의 숫자·금액·날짜는 넣지 않는다.\n"
        "- key는 그대로 돌려준다.\n\n" + "\n".join(rows)
    )


def fallback_topic(c: Candidate) -> str:
    if c.seed.compare_with:
        return f"{c.seed.name}: 지역마다 대상과 금액 정리"
    prefix = f"{c.year}년 " if c.kind == "new_year" else ""
    if c.seed.is_regional and region_core(c.seed.region) not in c.seed.name:
        prefix += f"{c.seed.region} "
    if c.seed.category == "세금":
        return f"{prefix}{c.seed.name} 대상과 신청 방법 정리"
    return f"{prefix}{c.seed.name} 신청 자격과 받는 방법"


def _needs_national_check(seed: Seed) -> bool:
    """지역 소식에서 전국 제도로 판별·승격됐거나 근거 제목이 모두 지역 소식인 전국 후보."""
    if not seed.discovered or seed.is_regional:
        return False
    return seed.national_from_local or (bool(seed.news_titles) and all(is_local_news(t) for t in seed.news_titles))


def _has_unwanted_region(text: str, c: Candidate) -> bool:
    """전국으로 바꾼 주제 문장에 참고 지역명이 다시 섞여 들어왔는지 본다."""
    if c.seed.is_regional:
        return False
    all_evidence = (*c.seed.news_titles, *c.news_titles)
    if not (c.seed.national_from_local or any(is_local_news(t) for t in all_evidence)):
        return False
    without_year = re.sub(r"^\s*20\d\d년\s*", "", text)
    if any(tok not in c.seed.name for tok in _title_regions(without_year)):
        return True
    tokens: list[str] = [*REGIONS, *_PROVINCE_LONG]
    for r in (*c.seed.source_regions, *(x for t in all_evidence for x in _title_regions(t))):
        tokens.extend(_region_prefixes(r))
    return any(tok and tok not in c.seed.name and tok in text for tok in dict.fromkeys(tokens))


def valid_topic(text: str, c: Candidate) -> bool:
    t = (text or "").strip()
    if not 12 <= len(t) <= 45:
        return False
    if not c.seed.matches(t):
        return False
    if c.seed.is_regional and not c.seed.compare_with and region_core(c.seed.region) not in t:
        return False                                   # 지역 제도는 제목에 지역명(사용자 결정)
    if _has_unwanted_region(t, c):
        return False                                   # 전국으로 바꾼 주제는 지역명 제외
    numbers = re.findall(r"\d+", t)
    return all(n == str(c.year) for n in numbers)


def validate_discovered(
    items: Sequence[Discovered],
    titles: Sequence[str],
    seeds: Sequence[Seed],
    fields: Sequence[str] = NEWS_FIELDS,
    official_titles: Sequence[str] = (),
    drops: dict[str, list[str]] | None = None,
) -> list[Seed]:
    """제목에 실제로 나온 공공 제도만, 지금 범위(fields) 안에서, 기본 목록·이미 쓴 글과 겹치지 않게.
    지역 제도는 지역명이 근거 제목에 실제로 나와야 한다. 같은 종류의 다른 지역 제도(이미 쓴 글 또는 이번에 찾은
    다른 지역)가 있으면 지역별 비교 글 후보 하나로 묶는다(지역마다 따로 찍어내지 않음, 사용자 결정)."""
    all_titles = [*titles, *official_titles]
    news_count = len(titles)
    out: list[Seed] = []

    def drop(reason: str, label: str) -> None:
        if drops is not None:
            drops.setdefault(reason, []).append(label)

    for d in items:
        orig_name = d.name.strip()
        name, query = orig_name, d.query.strip()
        raw_region = d.region.strip()
        promoted = bool(d.national_scheme)
        scope = "전국" if promoted else d.scope
        ref_pairs = [(i, all_titles[i]) for i in d.ids if 0 <= i < len(all_titles)]
        strip_regions: list[str] = []
        source_regions: list[str] = []
        if promoted:
            if raw_region:
                strip_regions.append(raw_region)
                source_regions.append(raw_region)
            strip_regions.extend(r for _i, t in ref_pairs for r in _title_regions(t))
        elif scope == "전국" and ref_pairs and all(is_local_news(t) for _i, t in ref_pairs):
            strip_regions.extend(r for _i, t in ref_pairs for r in _title_regions(t))
        for r in dict.fromkeys(strip_regions):
            new_name = _strip_region_prefix(name, r)
            new_query = _strip_region_prefix(query, r)
            if new_name != name or new_query != query:
                name, query = new_name, new_query
                source_regions.append(r)
        label = name or orig_name or "(이름없음)"
        region = "" if scope == "전국" else raw_region
        if not name or not query or len(query) > 20 or len(name) > 30:
            drop("형식", label)
            continue
        if not d.public:
            drop("광고", name)
            continue
        if d.field not in fields:
            drop("범위밖", name)
            continue
        if d.duplicate_of.strip():
            drop("중복", name)
            continue
        matched = [(i, t) for i, t in ref_pairs if norm(name) in norm(t)]
        if not matched:
            drop("제목없음", name)
            continue                                   # 제목에 없는 제도명(지어냄)
        if scope != "전국":
            if not region:
                drop("지역없음", name)
                continue
            matched = [(i, t) for i, t in matched if region_core(region) in t]
            if not matched:
                drop("지역없음", name)
                continue                               # 제도명이 나온 제목에 해당 지역이 없음
        if any(_is_ended_title(t) for _i, t in matched):
            drop("종료", name)
            continue                                   # 맞은 근거 제목 중 하나라도 종료·마감이면 제외
        if any(s.matches(name) or norm(s.name) in norm(name) or norm(name) in norm(s.name)
               for s in [*seeds, *out]):
            drop("중복", name)
            continue
        if len(out) >= MAX_DISCOVERED:
            drop("상한", name)
            continue
        group = (d.group or "").strip() if scope != "전국" else ""
        if scope != "전국" and (not group or len(group) > 25):
            group = name
        similar = (d.similar_existing or "").strip() if scope != "전국" else ""
        news_matched = [t for i, t in matched if i < news_count]
        if news_matched:
            discovered_from = "news"
            evidence = tuple(dict.fromkeys(news_matched))[:3]
        else:
            discovered_from = "official"
            evidence = tuple(dict.fromkeys(t for _i, t in matched))[:3]
        out.append(Seed(name, query, (), d.category, (), discovered=True, news_titles=evidence,
                        scope=scope, region=region, field=d.field, agency=d.agency.strip()[:40],
                        group=group, compare_with=(similar,) if similar else (),
                        discovered_from=discovered_from,
                        national_from_local=promoted,
                        source_regions=tuple(dict.fromkeys(source_regions))))
    return _group_regional(out)


def _group_regional(found: list[Seed]) -> list[Seed]:
    """같은 종류(group)의 지역 제도가 둘 이상이면 하나의 '지역별 비교' 후보로 묶는다.
    이미 쓴 다른 지역 글과 같은 종류인 것도 비교 후보로 바꾼다. 비교 후보는 자동 등록하지 않는다."""
    out: list[Seed] = []
    groups: dict[str, list[Seed]] = {}
    for s in found:
        if s.is_regional:
            groups.setdefault(norm(s.group), []).append(s)
        else:
            out.append(s)
    for members in groups.values():
        regions = list(dict.fromkeys(m.region for m in members))
        existing = [e for m in members for e in m.compare_with]
        if len(regions) < 2 and not existing:
            out.append(members[0])
            continue
        first = members[0]
        names = tuple(dict.fromkeys(m.name for m in members))
        src = "official" if all(m.discovered_from == "official" for m in members) else "news"
        src_members = members if src == "official" else [m for m in members if m.discovered_from != "official"]
        evidence = tuple(dict.fromkeys(t for m in src_members for t in m.news_titles))[:3]
        out.append(Seed(f"{first.group} 지역별 비교", first.group, (), first.category, names, discovered=True,
                        news_titles=evidence,
                        scope=first.scope, region=", ".join(regions), field=first.field,
                        agency=", ".join(dict.fromkeys(m.agency for m in members if m.agency)),
                        group=first.group, compare_with=tuple(dict.fromkeys([*regions, *existing])),
                        discovered_from=src))
    return out


class TopicWriter:
    """Gemini 호출부. ContentGenerator의 재시도·모델 순서를 그대로 쓴다.
    텔레그램에서 사용자가 바로 결과를 기다리는 일이라 Flex(몇 분 지연 가능)를 쓰지 않는다(호출이 작아 비용 차이도 작음)."""

    def __init__(self, generator: Any) -> None:
        self.gen = generator

    def discover(
        self,
        titles: Sequence[str],
        seeds: Sequence[Seed],
        existing: Sequence[str] = (),
        official_titles: Sequence[str] = (),
        stats: FindStats | None = None,
    ) -> list[Seed]:
        """existing: 이미 쓴(쓰는 중인) 글 주제. 이름이 달라도 같은 제도인지 AI가 함께 본다(같은 호출)."""
        if not titles and not official_titles:
            return []
        raw, _model = self.gen._call_with_retry(
            build_discover_prompt(titles, [s.name for s in seeds], existing, official_titles),
            schema=DiscoveredList, system=DISCOVER_SYSTEM, flex=False)
        items = DiscoveredList.model_validate_json(raw).items
        if stats is not None:
            stats.ai_picked = len(items)
        found = validate_discovered(
            items, titles, seeds, official_titles=official_titles,
            drops=stats.validate_drops if stats is not None else None,
        )
        if stats is not None:
            stats.validated = len(found)
        return found

    def phrase(self, items: Sequence[Candidate]) -> dict[str, str]:
        if not items:
            return {}
        raw, _model = self.gen._call_with_retry(build_phrase_prompt(items), schema=PhrasedList,
                                                system=PHRASE_SYSTEM, flex=False)
        return {p.key: p.topic.strip() for p in PhrasedList.model_validate_json(raw).items}


# ---- 검색 ----

class _Budget:
    """호출 수·시간 제한. 넘으면 남은 후보는 건너뛴다."""

    def __init__(self, max_calls: int, seconds: float, clock: Callable[[], float]) -> None:
        self.max_calls, self.clock = max_calls, clock
        self.start = clock()
        self.deadline = self.start + seconds
        self.calls = 0

    def ok(self, deadline: float | None = None) -> bool:
        limit = self.deadline if deadline is None else min(self.deadline, deadline)
        return self.calls < self.max_calls and self.clock() < limit

    def use(self) -> None:
        self.calls += 1


def _months_back(today: date, n: int) -> date:
    y, m = today.year, today.month - n
    while m <= 0:
        y, m = y - 1, m + 12
    return date(y, m, 1)


def measure_interest(search: NaverSearch, queries: Sequence[str], today: date,
                     budget: _Budget | None = None) -> dict[str, tuple[float | None, bool]]:
    """{검색어: (관심도, 작년 이맘때 올랐는지)}. 관심도는 같은 기간 기준어 평균을 100으로 환산.

    기준어 자체가 계절을 타므로 달마다 나누지 않고 기간 평균으로 한 번만 나눈다(계절 모양 유지).
    """
    start, end = _months_back(today, 13), today - timedelta(days=1)
    out: dict[str, tuple[float | None, bool]] = {}
    uniq = [q for q in dict.fromkeys(queries) if q != ANCHOR_QUERY]
    this_m = {f"{today.year - 1}-{today.month:02d}-01",
              _months_back(today, 11).isoformat()}   # 작년 이번 달, 작년 다음 달
    groups = [uniq[i:i + TREND_GROUP] for i in range(0, len(uniq), TREND_GROUP)] or [[]]
    for group in groups:
        if budget is not None:
            if not budget.ok():
                break
            budget.use()
        try:
            data = search.trend([ANCHOR_QUERY, *group], start, end)
        except SearchError as exc:
            log.warning("검색어트렌드 실패: %s", exc)
            continue
        anchor = [r for _p, r in data.get(ANCHOR_QUERY, [])]
        base = sum(anchor) / len(anchor) if anchor else 0
        if base <= 0:
            continue                                  # 기준어가 0이면 이 묶음은 비교 불가
        for q in [ANCHOR_QUERY, *group]:
            series = data.get(q, [])
            if not series:
                out.setdefault(q, (None, False))
                continue
            scaled = [(p, r * 100 / base) for p, r in series]
            recent = [v for _p, v in scaled[-3:]]
            mean_all = sum(v for _p, v in scaled) / len(scaled)
            season_vals = [v for p, v in scaled if p in this_m]
            seasonal = bool(season_vals) and mean_all > 0 and max(season_vals) >= mean_all * 1.3
            out[q] = (round(sum(recent) / len(recent), 1), seasonal)
    return out


def _search(budget: _Budget, fn: Callable[..., list[SearchHit]], *args,
            deadline: float | None = None, **kw) -> list[SearchHit] | None:
    if not budget.ok(deadline):
        return None
    budget.use()
    try:
        return fn(*args, **kw)
    except SearchError as exc:
        log.warning("검색 실패(%s): %s", args[:1], exc)
        return []


def _official(hits: Sequence[SearchHit]) -> list[SearchHit]:
    keep = set(official_candidates(hits, limit=10))
    return [h for h in hits if h.url in keep]


# 붙어 쓴 수량(2000만원·2020명·2020개)과 띄어 쓴 단독 단위(2020 개)만 제외('2025 개인사업자'는 연도로 인식)
_UNIT_ATTACHED = r"(?:원|만|억|천|명|가구|세대|건|개|호|회|%|km|m(?![A-Za-z])|\d)"
_UNIT_SPACED = r"(?:원|만\s*원|억\s*원|천\s*원|명|가구|세대|건|개|호|회|%|km|m)(?![가-힣A-Za-z0-9])"
_TITLE_YEAR = re.compile(rf"(?<!\d)(19\d{{2}}|20\d{{2}})(?!{_UNIT_ATTACHED}|\s+{_UNIT_SPACED})", re.IGNORECASE)


def is_past_year_only(title: str, current_year: int) -> bool:
    """제목에 연도가 있는데 모두 지난 연도뿐이면 True(연도가 없으면 False)."""
    years = [int(y) for y in _TITLE_YEAR.findall(title or "")]
    return bool(years) and all(y < current_year for y in years)


def _turn_index(today: date, slot: int = 0) -> int:
    """날짜와 오전(0)/오후(1) 회차로 결정적 순번을 만든다."""
    return today.toordinal() * 2 + (slot % 2)


def news_discovery_queries(today: date, slot: int = 0) -> list[str]:
    """기본 7개 + 분야별 순환 10개(날짜·회차별 결정적 회전)."""
    turn = _turn_index(today, slot)
    extra = [group[turn % len(group)] for group in ROTATING_NEWS_QUERY_GROUPS]
    return [*DISCOVERY_QUERIES, *extra]


def official_discovery_queries(today: date, slot: int = 0) -> list[str]:
    """공식 사이트 웹검색 질의 6개(날짜·회차별 결정적 회전)."""
    turn = _turn_index(today, slot)
    n = len(OFFICIAL_DISCOVERY_QUERIES)
    start = (turn * OFFICIAL_QUERIES_PER_TURN) % n
    return [OFFICIAL_DISCOVERY_QUERIES[(start + i) % n] for i in range(OFFICIAL_QUERIES_PER_TURN)]


def _round_robin(buckets: Sequence[Sequence[str]], limit: int) -> list[str]:
    """질의별 결과를 번갈아 담아 뒤쪽 질의도 몫을 갖게 한다(중복 제거)."""
    out: list[str] = []
    seen: set[str] = set()
    iters = [iter(b) for b in buckets]
    while iters and len(out) < limit:
        next_iters = []
        for it in iters:
            if len(out) >= limit:
                break
            for title in it:
                if title not in seen:
                    seen.add(title)
                    out.append(title)
                    next_iters.append(it)
                    break
        iters = next_iters
    return out


def recent_headlines(
    search: NaverSearch,
    today: date,
    budget: _Budget,
    slot: int = 0,
    deadline: float | None = None,
    skipped: list[int] | None = None,
) -> list[str]:
    buckets: list[list[str]] = []
    since = today - timedelta(days=NEWS_DAYS)
    queries = news_discovery_queries(today, slot)
    for idx, q in enumerate(queries):
        hits = _search(budget, search.news, q, display=20, deadline=deadline)
        if hits is None:
            if skipped is not None:
                skipped[0] += len(queries) - idx
            break
        bucket: list[str] = []
        for h in hits:
            d = _news_date(h)
            if d is not None and d < since:
                continue
            if h.title and h.title not in bucket:
                bucket.append(h.title)
        buckets.append(bucket)
    return _round_robin(buckets, MAX_NEWS_TITLES)


def recent_official_titles(
    search: NaverSearch,
    today: date,
    budget: _Budget,
    slot: int = 0,
    deadline: float | None = None,
    skipped: list[int] | None = None,
) -> list[str]:
    """공식 사이트 웹검색 결과에서 지난 연도 전용 공고를 뺀 제목을 고르게 모은다."""
    buckets: list[list[str]] = []
    queries = official_discovery_queries(today, slot)
    for idx, q in enumerate(queries):
        hits = _search(budget, search.web, q, display=30, deadline=deadline)
        if hits is None:
            if skipped is not None:
                skipped[0] += len(queries) - idx
            break
        bucket: list[str] = []
        for h in _official(hits):
            if not h.title or is_past_year_only(h.title, today.year):
                continue
            if h.title not in bucket:
                bucket.append(h.title)
        buckets.append(bucket)
    return _round_robin(buckets, MAX_OFFICIAL_TITLES)


def assess(seed: Seed, written: Sequence[Written], search: NaverSearch, today: date,
           budget: _Budget, drops: dict[str, list[str]] | None = None) -> Candidate | None | Literal[False]:
    """후보 하나를 판정한다. None=제외, False=시간·호출 한도로 확인 못 함."""
    mine = [w for w in written if norm(w.name) == norm(seed.name)]
    latest = max(mine, key=lambda w: (w.year, w.written_on)) if mine else None

    news = _search(budget, search.news, seed.query, display=10)
    if news is None:
        return False
    if latest is None:
        kind: Kind = "new"
        year = today.year
    else:
        # 새 연도 자료가 공식 사이트에 보이는가. 해가 실제로 바뀐 뒤에만 본다
        # (연말엔 다음 해 계획 기사가 많아 막 쓴 글에 새 연도 후보가 붙는 것을 막음)
        next_year = latest.year + 1
        kind, year = "update", latest.year
        if next_year <= today.year:
            hits = _search(budget, search.web, f"{next_year}년 {seed.name}", display=30)
            if hits is None:
                return False
            fresh = [h for h in _official(hits) if str(next_year) in h.title and seed.matches(h.title)]
            if fresh and _needs_national_check(seed):
                national = [h for h in fresh if is_national_official(h.url)]
                if not national:
                    if drops is not None:
                        drops.setdefault("전국확인안됨", []).append(seed.name)
                    return None
                fresh = national + [h for h in fresh if h not in national]
            if fresh:
                c = Candidate(seed, "new_year", next_year, [h.url for h in fresh[:5]], written=latest)
                c.reasons.append(f"공식 자료에 {next_year}년 내용이 올라옴({latest.year}년 글 있음)")
                _news_flags(c, news)
                return c
        changed = [h for h in news
                   if seed.matches(h.title) and any(w in h.title for w in CHANGE_WORDS)
                   and not any(w in h.title for w in TALK_WORDS) and not is_local_news(h.title)
                   and (_news_date(h) or date.min) > latest.written_on]
        if len(changed) < MIN_CHANGE_NEWS or latest.post_id is None:
            if drops is not None:
                drops.setdefault("기작성", []).append(seed.name)
            return None
        c = Candidate(seed, kind, year, written=latest, news_titles=[h.title for h in changed[:3]])
        c.reasons.append("글 쓴 뒤 변경 소식이 뉴스에 나옴(바뀌었는지 확인 필요)")
        return c

    if seed.discovered and (ended_news(seed, news) or any(_is_ended_title(t) for t in seed.news_titles)):
        if drops is not None:
            drops.setdefault("종료", []).append(seed.name)
        return None                                    # 신청 기간이 끝난 제도는 제외(사용자 결정)
    look = seed.group if seed.compare_with else seed.name      # 비교 후보는 제도 종류로 찾는다
    hits = _search(budget, search.web, f"{year}년 {look}", display=30)
    if hits is None:
        return False
    official = _official(hits)
    if _needs_national_check(seed):
        national = [h for h in official if is_national_official(h.url)]
        if not national:
            if drops is not None:
                drops.setdefault("전국확인안됨", []).append(seed.name)
            return None
        official = national + [h for h in official if h not in national]
    elif not official:
        if drops is not None:
            drops.setdefault("공식근거없음", []).append(seed.name)
        return None                                    # 공식 근거 없음
    c = Candidate(seed, kind, year, [h.url for h in official[:5]],
                  news_titles=list(seed.news_titles))
    _news_flags(c, news)
    return c


REFORM_WORDS = ("개편", "변경", "바뀌", "바뀐", "바뀔", "달라", "개정", "전환")


def is_reform_news(text: str, year: int) -> bool:
    """다음 해 개편 소식인가: '다음 해(2027년·2027학년도·내년)'와 '개편·변경' 말이 함께 있어야 한다."""
    nxt = year + 1
    when = (f"{nxt}년", f"{nxt}학년도", "내년")
    return any(w in text for w in when) and any(r in text for r in REFORM_WORDS)


def _is_ended_title(title: str) -> bool:
    """제목에 종료·마감 표현이 있고 '마감 임박·연장' 등 아직 신청 가능한 표현이 없으면 True."""
    return any(w in title for w in END_WORDS) and not any(w in title for w in OPEN_WORDS)


def ended_news(seed: Seed, news: Sequence[SearchHit]) -> bool:
    """최근 뉴스 제목에 이 제도의 종료·마감 소식이 있나('마감 임박'·'연장'처럼 아직 신청 가능한 표현은 뺀다)."""
    return any(seed.matches(h.title) and _is_ended_title(h.title) for h in news)


def _news_flags(c: Candidate, news: Sequence[SearchHit]) -> None:
    ends = [h.title for h in news if c.seed.matches(h.title) and any(w in h.title for w in END_WORDS)]
    if ends:
        c.warnings.append(f"확인 필요: 최근 뉴스에 종료·마감 언급('{ends[0][:40]}')")
    # 다음 해 개편 예정: 제목·요약 모두 본다(국가장학금 5구간 개편처럼 요약에만 나오는 경우가 많음)
    reform = [h.title for h in news
              if c.seed.matches(h.title + h.description) and is_reform_news(h.title + " " + h.description, c.year)]
    if reform:
        c.reform_soon = True
        c.warnings.append(f"다음 해 개편 예정 소식 있음: 새 공고가 나온 뒤 쓰기 권장('{reform[0][:40]}')")


def score(c: Candidate, today: date) -> float:
    s = math.log10(1 + (c.interest or 0))             # 0~약 4
    nxt = today.month % 12 + 1
    if c.seed.months and (today.month in c.seed.months or nxt in c.seed.months):
        s += 1.0
        c.in_season = True
    if c.trend_season:
        s += 0.5
    if c.seed.discovered:
        s += 1.0                                       # 새 제도는 작년 검색 자료가 없어도 불리하지 않게
    if c.seed.scope == "광역" and not c.seed.compare_with:
        # 우선순위: 전국 → 인구 많은 광역 → 시·군·구
        s -= 0.3 if any(c.seed.region.startswith(m) for m in BIG_METROS) else 0.6
    elif c.seed.scope == "시군구" and not c.seed.compare_with:
        s -= 0.9
    if c.kind == "new_year":
        s += 1.0
    if c.reform_soon:
        s -= 1.0                                       # 곧 바뀔 내용이라 지금 쓰면 금방 낡음
    return round(s, 2)


def pick(cands: Sequence[Candidate], limit: int, cap: int = CATEGORY_CAP,
         max_updates: int = MAX_UPDATES) -> list[Candidate]:
    out: list[Candidate] = []
    per_cat: dict[str, int] = {}
    updates = 0
    for c in sorted(cands, key=lambda c: c.score, reverse=True):
        if len(out) >= limit:
            break
        if per_cat.get(c.seed.category, 0) >= cap:
            continue
        if c.kind == "update":
            if updates >= max_updates:
                continue
            updates += 1
        per_cat[c.seed.category] = per_cat.get(c.seed.category, 0) + 1
        out.append(c)
    return out


def find_candidates(
    search: NaverSearch,
    writer: TopicWriter | None,
    seeds: Sequence[Seed],
    written: Sequence[Written],
    today: date | None = None,
    limit: int = DEFAULT_LIMIT,
    skip_keys: Iterable[str] = (),
    max_calls: int = 400,
    seconds: float = 300,
    clock: Callable[[], float] = time.monotonic,
    discover: bool = True,
    existing: Sequence[str] = (),
    slot: int = 0,
) -> FindResult:
    """주제 후보를 고른다. skip_keys: 최근에 보냈지만 안 고른 후보 key(잠시 쉼).
    discover=False: 뉴스·공식 사이트에서 새 제도 찾기를 건너뛰고 기본 목록만 본다."""
    today = today or date.today()
    budget = _Budget(max_calls, seconds, clock)
    notes: list[str] = []
    stats = FindStats()
    skip = set(skip_keys)

    pool = list(seeds)
    if writer is not None and discover:
        # 탐색 검색은 전체 시간의 1/3까지만 써서 기본 목록 판정 시간을 남긴다
        discover_deadline = budget.start + seconds / 3
        skipped = [0]
        titles = recent_headlines(search, today, budget, slot=slot, deadline=discover_deadline, skipped=skipped)
        news_set = set(titles)
        official_titles = [
            t for t in recent_official_titles(search, today, budget, slot=slot,
                                              deadline=discover_deadline, skipped=skipped)
            if t not in news_set
        ]
        stats.news_titles = len(titles)
        stats.official_titles = len(official_titles)
        stats.discover_skipped = skipped[0]
        try:
            found = writer.discover(titles, seeds, existing, official_titles=official_titles, stats=stats)
            pool += found
            if found:
                n_off = sum(s.discovered_from == "official" for s in found)
                n_news = len(found) - n_off
                if n_off and n_news:
                    notes.append(f"뉴스·공식 사이트에서 새 제도 {len(found)}개 발견(뉴스 {n_news}, 공식 {n_off})")
                elif n_off:
                    notes.append(f"공식 사이트에서 새 제도 {n_off}개 발견")
                else:
                    notes.append(f"뉴스에서 새 제도 {n_news}개 발견")
        except Exception as exc:  # noqa: BLE001 - 새 제도 찾기 실패해도 기본 목록으로 계속
            log.warning("새 제도 찾기 실패: %s", exc)
            notes.append("뉴스에서 새 제도 찾기는 실패해 기본 목록만 봄")

    nxt = today.month % 12 + 1
    pool.sort(key=lambda s: (not s.discovered, not (today.month in s.months or nxt in s.months)))

    cands: list[Candidate] = []
    unchecked = 0
    for seed in pool:
        drop_buf: dict[str, list[str]] = {}
        got = assess(seed, written, search, today, budget, drops=drop_buf)
        if got is False:
            unchecked += 1
            if seed.discovered:
                stats.assess_drops.setdefault("한도초과", []).append(seed.name)
            continue
        if got is None:
            for reason, names in drop_buf.items():
                if reason == "기작성" and not seed.discovered:
                    stats.written_skipped += len(names)
                else:
                    stats.assess_drops.setdefault(reason, []).extend(names)
            continue
        if got.key in skip:
            stats.assess_drops.setdefault("쉬는후보", []).append(seed.name)
            continue
        cands.append(got)
    stats.unchecked = unchecked
    if unchecked:
        notes.append(f"시간·호출 한도로 {unchecked}개 제도는 확인 못 함")

    interest = measure_interest(search, [c.seed.query for c in cands], today, budget)
    for c in list(cands):
        val, seasonal = interest.get(c.seed.query, (None, False))
        if c.seed.scope == "시군구" and not c.seed.compare_with and (val or 0) < LOCAL_MIN_INTEREST:
            cands.remove(c)                            # 시·군·구 제도는 검색이 어느 정도 있을 때만
            stats.assess_drops.setdefault("관심도부족", []).append(c.seed.name)
            continue
        c.interest = val
        c.trend_season = seasonal
        if seasonal:
            c.reasons.append("작년 이맘때 검색 증가")
        if val is None and c.kind != "update":
            c.warnings.append("관심도 확인 못 함")
        c.score = score(c, today)
        if c.in_season:
            c.reasons.insert(0, "신청·납부 시기")
        if c.seed.discovered:
            label = "공식 사이트에서 찾은 제도" if c.seed.discovered_from == "official" else "최근 뉴스에 나온 제도"
            c.reasons.insert(0, label + (f"({c.seed.region})" if c.seed.is_regional else ""))
        if c.seed.compare_with:
            c.warnings.insert(0, f"지역별 비교 글 후보(같은 종류: {', '.join(c.seed.compare_with)[:80]}) — "
                                 "자동 등록하지 않음. 지역마다 따로 쓰지 말고 이 한 편으로 묶기")

    chosen = pick(cands, limit)
    if len(chosen) < limit:
        notes.append(f"기준을 넘은 후보가 {len(chosen)}개뿐이라 그만큼만 추천")

    need_topic = [c for c in chosen if c.kind != "update"]
    phrased: dict[str, str] = {}
    if writer is not None and need_topic:
        try:
            phrased = writer.phrase(need_topic)
        except Exception as exc:  # noqa: BLE001 - 문장 다듬기 실패해도 틀 문장으로 계속
            log.warning("주제 문장 다듬기 실패: %s", exc)
            notes.append("주제 문장 다듬기에 실패해 기본 틀 문장을 씀")
    for c in chosen:
        if c.kind == "update":
            c.topic = f"{c.year}년 {c.seed.name} 글 내용 확인"
            continue
        t = phrased.get(c.key, "")
        c.topic = t if valid_topic(t, c) else fallback_topic(c)
        if c.kind == "new" and today.month >= NEXT_YEAR_FROM_MONTH:
            # 연말엔 다음 해 신청분이 섞여 '올해 연도'가 오해를 부름(국가장학금 사례) → 연도를 뺀다
            c.topic = re.sub(r"\s*20\d\d년\s*", " ", c.topic).strip()
    log.info("%s", stats.log_line(len(chosen)))
    return FindResult(chosen, notes, budget.calls, summary=stats.short_summary(), stats=stats)
