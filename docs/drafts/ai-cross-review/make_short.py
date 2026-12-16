"""AI 교차 검수 쇼츠 시험 영상(잘체크 작업 목록과 무관, 발행 안 함)."""
import json, logging, sys
from pathlib import Path
sys.path.insert(0, str(Path.home() / "auto-word-press"))
from src.config import load_settings
from src.gemini_tts import synthesize_gemini
from src.video_renderer import render_short
import src.shorts_style as S
from src.tts_engine import TTSResult
S.WATERMARK = ""  # 잘체크와 분리한 영상이라 사이트 표시를 뺌

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
st = load_settings()
out = Path.home() / "auto-word-press/data/tmp/ai-cross-review/short"
scenes = [
    ("AI가 짠 음성 코드가 '연 3.3 %'에서 퍼센트를 빼먹었어요.", {"kind": "warn", "small": "연 3.3 % 적용", "big": "연 삼 점 삼 적용"}),
    ("2월 10일은 소수로 보고 '이 점 일영'으로 읽었고요.", {"kind": "warn", "small": "2.10까지 신청", "big": "이 점 일영까지"}),
    ("클로드가 짠 이 코드를 Codex가 따로 읽고 두 오류를 잡았어요.", {"kind": "info", "small": "클로드가 짠 코드", "big": "Codex가 오류 2개 발견"}),
    ("반전도 있어요. 글을 쓴 AI와 같은 회사 AI가 검토하다 맞는 무주택 조건을 지웠거든요.", {"kind": "warn", "small": "같은 회사 AI 검토", "big": "맞는 조건을 삭제"}),
    ("자료에 없다며 지웠지만, 법에 있는 맞는 조건이었어요.", {"kind": "info", "small": "조세특례제한법 제95조의2", "big": "자료에 없음 ≠ 틀림"}),
    ("AI 검토로 오류를 잡아도, 마지막 확인은 직접 해야 해요.", {"kind": "info", "small": "AI 교차 검토 +", "big": "마지막은 원문 대조"}),
]
tl = out / "timeline.json"
class _R: timeline_path = tl; audio_path = out / "narration.wav"
tts = _R if tl.exists() else synthesize_gemini([s for s, _ in scenes], out, st.gemini_api_key, st.gemini_tts_model, st.gemini_tts_voice, st.ffmpeg_bin)
r = render_short(tts.timeline_path, tts.audio_path, [None] * len(scenes), out / "short.mp4", st.ffmpeg_bin,
                 st.ffprobe_bin, st.fonts_dir, title="'연 3.3 %' 퍼센트를 빼먹은 AI, 다른 AI가 잡았다",
                 cards=[c for _, c in scenes], hook="AI 코드, AI한테 검토시키면 될까?", topic="AI 교차 검토",
                 music=st.music_file)
print(json.dumps({"duration": r.duration, "taken": r.seconds_taken, "path": str(r.path)}, ensure_ascii=False))
