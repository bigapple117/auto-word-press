"""환경변수(.env)와 경로 설정을 한곳에서 읽는다.

비밀값이 없어도 import는 되게 두고, 실제로 쓰는 기능에서 require()로 검사한다.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent

# 화면·로그에 값을 보여 주면 안 되는 항목
SECRET_FIELDS = frozenset({
    "wp_app_password",
    "gemini_api_key",
    "decision_api_key",
    "pexels_api_key",
    "pixabay_api_key",
    "naver_client_secret",
    "telegram_bot_token",
    "law_oc",
})


class MissingSettingError(RuntimeError):
    """필요한 설정값이 .env에 없을 때."""


def _env(name: str, default: str = "") -> str:
    """값이 없거나 비어 있으면 기본값."""
    return os.environ.get(name, "").strip() or default


def _env_bool(name: str, default: bool) -> bool:
    """비어 있으면 기본값, 0/false/off/no(대소문자 무관)는 끔, 그 밖은 켬."""
    raw = _env(name)
    if not raw:
        return default
    return raw.lower() not in ("0", "false", "off", "no")


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} 값은 숫자여야 합니다: {raw!r}") from exc


def _env_date(name: str) -> date | None:
    raw = _env(name)
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"{name} 값은 2026-12-24 같은 날짜여야 합니다: {raw!r}") from exc


def _env_float(name: str, default: float) -> float:
    raw = _env(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name}는 숫자여야 합니다: {raw!r}") from exc


def _env_path(name: str, default: Path) -> Path:
    raw = _env(name)
    if not raw:
        return default
    path = Path(raw).expanduser()
    return path if path.is_absolute() else ROOT / path


@dataclass(frozen=True)
class Settings:
    # 워드프레스 (응용 프로그램 비밀번호 사용)
    wp_base_url: str = "https://jalcheck.com"
    wp_username: str = ""
    wp_app_password: str = ""

    # 글·대본 생성
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.8-flash"          # 1순위
    gemini_second_model: str = "gemini-3.6-flash"   # 1순위가 한도 초과·혼잡일 때 블로그를 쓰는 차선
    gemini_flex: bool = True   # 뒤에서 도는 글 작업은 Flex 요금(절반 가격, 응답 몇 분 지연 가능)으로 먼저 요청
    gemini_cache: bool = False  # 글 한 편의 [자료]를 Gemini 캐시에 올려 초안·검토·사실 확인이 함께 읽음(시험 중, 기본 끔)
    # 무료 크레딧(월 10달러)이 바닥나면 Gemini 자동 작업을 멈추고 텔레그램으로 유료 사용 여부를 묻는다(src/credit_gate.py)
    credit_gate: bool = True
    gemini_monthly_credit_usd: float = 10.0
    # 대표 사진: 판별 전용 모델(gemini-decision-1)을 지금 판정기와 함께 돌려 기록만 남긴다(src/decision_judge.py, 2026-12-10 1주 시험)
    decision_shadow: bool = True
    decision_api_key: str = ""   # 판별 모델 전용 무료 키(결제 없는 별도 프로젝트). 없으면 판별을 건너뜀

    # 새 글 자동 등록을 이 날까지(한국 시간, 그날 포함) 쉼. 비우면 안 쉼. 아침 자동 발행·직접 등록은 그대로
    topic_auto_pause_until: date | None = None

    # 무료 스톡 이미지·영상
    pexels_api_key: str = ""
    pixabay_api_key: str = ""

    # 네이버 검색 (NAVER API HUB)
    naver_client_id: str = ""
    naver_client_secret: str = ""

    # 국가법령정보 OPEN API (open.law.go.kr 신청 시 정한 OC 값, 서버 IP 등록 필요). 비우면 법령 조회 안 함
    law_oc: str = ""

    # 텔레그램 알림·승인
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    # 구글 시트
    google_service_account_file: str = ""
    google_sheet_id: str = ""

    # AI 성우: Gemini 음성(기본, 무료 등급) → 실패·한도 초과 시 edge-tts(tts_voice)로 대체
    tts_engine: str = "gemini"                      # gemini 또는 edge
    gemini_tts_model: str = "gemini-3.8-flash-tts"
    gemini_tts_voice: str = "Erinome"
    tts_voice: str = "ko-KR-SunHiNeural"
    audio_check: bool = True  # 쇼츠 음성을 받아써 대본과 다른 부분을 승인 요청에 표시

    # 웹 대시보드 (기본은 서버 안에서만 접속)
    web_host: str = "127.0.0.1"
    web_port: int = 8000

    # 경로
    data_dir: Path = field(default=ROOT / "data")
    ffmpeg_bin: Path = field(default=ROOT / "tools" / "ffmpeg" / "ffmpeg")
    ffprobe_bin: Path = field(default=ROOT / "tools" / "ffmpeg" / "ffprobe")
    fonts_dir: Path = field(default=ROOT / "assets" / "fonts")
    music_file: Path = field(default=ROOT / "assets" / "music" / "daily-beetle.mp3")   # 출처 표기: youtube_kit

    # 유튜브 쇼츠 자동 업로드(src/youtube_upload.py). 2026-11-02부터 미심사 프로젝트도 공개 업로드 가능(기본 끔·하루 횟수 제한)
    youtube_auto_upload: bool = False
    youtube_category_id: str = ""     # 이미 올린 영상과 같게(scripts/youtube_auth.py inspect로 확인)
    youtube_ai_label: bool = False    # '변경되거나 합성된 콘텐츠' 표시
    youtube_daily_max: int = 2
    youtube_min_gap_hours: float = 4.0

    # 네이버 클립 자동 업로드(src/clip_upload.py, 에이서 크롬 원격 조종). 주 계정이라 기본 끔·하루 횟수 제한
    clip_auto_upload: bool = False
    clip_mode: str = "semi"           # semi: 설명까지 채워 임시저장(등록은 사람), full: 등록까지
    clip_category: str = "경제/경제"   # 1차/2차 카테고리
    clip_daily_max: int = 2
    clip_min_gap_hours: float = 4.0

    @property
    def db_path(self) -> Path:
        return self.data_dir / "jobs.sqlite3"

    def require(self, *names: str) -> None:
        """기능을 쓰기 전에 필요한 값이 모두 있는지 확인한다."""
        known = {f.name for f in fields(self)}
        unknown = [n for n in names if n not in known]
        if unknown:
            raise ValueError(f"알 수 없는 설정 이름: {', '.join(unknown)}")
        missing = [n for n in names if not str(getattr(self, n)).strip()]
        if missing:
            env_names = ", ".join(n.upper() for n in missing)
            raise MissingSettingError(f".env에 다음 값을 넣어 주세요: {env_names}")

    def __repr__(self) -> str:
        parts = []
        for f in fields(self):
            value = getattr(self, f.name)
            if f.name in SECRET_FIELDS:
                value = "***" if value else ""
            parts.append(f"{f.name}={value!r}")
        return f"Settings({', '.join(parts)})"

    __str__ = __repr__


def load_settings(env_file: Path | None = None) -> Settings:
    """.env를 읽어 Settings를 만든다. 이미 있는 환경변수가 .env보다 우선한다."""
    load_dotenv(env_file or ROOT / ".env", override=False)
    d = Settings()
    return Settings(
        wp_base_url=_env("WP_BASE_URL", d.wp_base_url).rstrip("/"),
        wp_username=_env("WP_USERNAME"),
        wp_app_password=_env("WP_APP_PASSWORD"),
        gemini_api_key=_env("GEMINI_API_KEY"),
        gemini_model=_env("GEMINI_MODEL", d.gemini_model),
        gemini_second_model=_env("GEMINI_SECOND_MODEL", d.gemini_second_model),
        gemini_flex=_env_bool("GEMINI_FLEX", d.gemini_flex),
        gemini_cache=_env_bool("GEMINI_CACHE", d.gemini_cache),
        credit_gate=_env_bool("CREDIT_GATE", d.credit_gate),
        decision_shadow=_env_bool("DECISION_SHADOW", d.decision_shadow),
        decision_api_key=_env("DECISION_API_KEY"),
        gemini_monthly_credit_usd=_env_float("GEMINI_MONTHLY_CREDIT_USD", d.gemini_monthly_credit_usd),
        topic_auto_pause_until=_env_date("TOPIC_AUTO_PAUSE_UNTIL"),
        pexels_api_key=_env("PEXELS_API_KEY"),
        pixabay_api_key=_env("PIXABAY_API_KEY"),
        naver_client_id=_env("NAVER_CLIENT_ID"),
        naver_client_secret=_env("NAVER_CLIENT_SECRET"),
        law_oc=_env("LAW_OC"),
        telegram_bot_token=_env("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=_env("TELEGRAM_CHAT_ID"),
        google_service_account_file=_env("GOOGLE_SERVICE_ACCOUNT_FILE"),
        google_sheet_id=_env("GOOGLE_SHEET_ID"),
        tts_engine=_env("TTS_ENGINE", d.tts_engine),
        gemini_tts_model=_env("GEMINI_TTS_MODEL", d.gemini_tts_model),
        gemini_tts_voice=_env("GEMINI_TTS_VOICE", d.gemini_tts_voice),
        tts_voice=_env("TTS_VOICE", d.tts_voice),
        audio_check=_env_bool("AUDIO_CHECK", d.audio_check),
        web_host=_env("WEB_HOST", d.web_host),
        web_port=_env_int("WEB_PORT", d.web_port),
        data_dir=_env_path("DATA_DIR", d.data_dir),
        ffmpeg_bin=_env_path("FFMPEG_BIN", d.ffmpeg_bin),
        ffprobe_bin=_env_path("FFPROBE_BIN", d.ffprobe_bin),
        fonts_dir=_env_path("FONTS_DIR", d.fonts_dir),
        music_file=_env_path("MUSIC_FILE", d.music_file),
        youtube_auto_upload=_env_bool("YOUTUBE_AUTO_UPLOAD", d.youtube_auto_upload),
        youtube_category_id=_env("YOUTUBE_CATEGORY_ID"),
        youtube_ai_label=_env_bool("YOUTUBE_AI_LABEL", d.youtube_ai_label),
        youtube_daily_max=_env_int("YOUTUBE_DAILY_MAX", d.youtube_daily_max),
        youtube_min_gap_hours=_env_float("YOUTUBE_MIN_GAP_HOURS", d.youtube_min_gap_hours),
        clip_auto_upload=_env_bool("CLIP_AUTO_UPLOAD", d.clip_auto_upload),
        clip_mode=_env("CLIP_MODE", d.clip_mode),
        clip_category=_env("CLIP_CATEGORY", d.clip_category),
        clip_daily_max=_env_int("CLIP_DAILY_MAX", d.clip_daily_max),
        clip_min_gap_hours=float(_env("CLIP_MIN_GAP_HOURS", str(d.clip_min_gap_hours))),
    )
