# AGENTS 역할 정의

<!-- BEGIN AI-TEAM -->
## AI 팀 공통 규칙 (Claude·Codex·Gemini 공통)

> 공통 규칙 저장소 `AI-TEAM.md`에서 5분마다 자동 반영(여기서 고치면 반영이 멈춤). 변경은 그램·오라클1 Claude가 원본에서. 프로젝트 전용 규칙은 이 블록 **밖**에.

### 지휘 체계와 담당 AI
- 사용자가 최종 결정. 각 프로젝트는 **담당 AI**가 계획·작성·커밋하고, 다른 AI는 맡긴 일만 함.
- 담당은 블록 밖 한 줄 `담당: Claude` 또는 `담당: Antigravity`(없으면 Claude). 사용자가 "이 프로젝트는 안티그래비티로(클로드로)"라고 하면 그 대화의 AI가 이 줄을 고치고 커밋.
- 사용자가 담당이 아닌 AI에게 직접 맡기면 작업하되, 먼저 HANDOFF.md를 읽고 끝나면 기록.

### Claude 담당 프로젝트 (기본)
- Claude: 계획, 지시서, 결과 확인(`git diff`·실행), 커밋, 최종 판단. Claude 한도가 가장 빨리 닳으므로 큰 작성·조사·테스트는 기본으로 Gemini·Codex에 맡김(2026-12-09). 로그인·권한·결제/금액·DB·동기화·삭제·보안 코드는 직접 작성(화면 상태 코드는 예외 상황을 지시서에 적어 Gemini에 맡김).
- Gemini: 조사·요약(경로:줄 포함), 단순·일반 수정 우선 담당(모델은 ask-ai가 고름, `--mode accept-edits`), 단순·일반 리뷰·분석.
- Codex: 위험·난제 리뷰·분석, Gemini가 쓴 코드 리뷰, 테스트 작성·실행, 위험·난제 수정(Gemini 아낌이면 일반 수정도).
- Gemini·Codex는 커밋·배포하지 않음.

### Antigravity 담당 프로젝트
- 사용자가 Antigravity에서 직접 지시하고 Gemini가 계획·작성·확인·커밋·푸시까지. Claude는 사용자가 시킬 때만 참여.
- Gemini의 ask-ai 호출: 리뷰·테스트 실행·원인 불명 버그는 `--to codex`. `--to claude`(Antigravity 안의 Claude, 읽기 전용)는 Codex가 한도로 막혔거나 같은 문제로 2번 이상 막혔을 때(`난제`)만.

### 위임 명령 ask-ai (모든 AI 공통)
- 실행(프로젝트 폴더에서, 한 줄 명령): `~/.claude/common-rules/ask-ai <조사|리뷰|분석|수정> <단순|일반|위험|난제> "할 일·범위·완료 조건" [--to codex|gemini|claude] [--files 경로,…]`. 모델·강도·사용량·한도 대체를 자동 적용.
- 난이도: 단순=이름 변경·간단 확인 / 일반=조사·기능 리뷰·테스트·버그 분석 / 위험=여러 모듈·원인 불명·로그인·권한·결제·DB·삭제·보안 / 난제=2번 이상 막힘·운영 데이터 최종 검토.
- 맥락은 요약 대신 파일 위치(`--files HANDOFF.md,…`)로. 결과는 그대로 믿지 말고 실제 코드·실행과 대조.
- 위임은 담당 AI만 함. 누가 누구를 불렀는지(종류·난이도·이유) HANDOFF.md에 한 줄.

### 함께 지킬 것
- 위임받은 일(`[지시: Claude]`, `[지시: Gemini]` 등)은 지시 범위만: 다른 AI에게 다시 넘기지 않고(ask-ai가 막음), 범위 밖 변경·배포·서비스 재시작 없이, 변경 파일·실제 검증(출력은 마지막 몇 줄)·남은 문제를 보고. 수정 작업은 프로젝트에 테스트·빌드 명령이 있으면 돌려 통과시키고, 통과 못 하면 실패 출력과 이유를 보고.
- 한 프로젝트에선 한 번에 한 AI만 코드 수정. 시작 시 HANDOFF.md 맨 위에 `작업 중: <AI> (<시작 시각 KST>)`, 끝나면 지움. 다른 AI 표시가 있으면 기다리거나 사용자에게 묻고, 검토 중엔 대상 코드를 고치지 않음.
- 로그인·권한·결제/금액·DB 구조/이전·동기화·삭제·보안 변경은 운영 반영 전에 작성자와 다른 AI의 독립 검토(기본 Codex: ask-ai `리뷰 위험 --to codex` 또는 `python3 ~/.codex/scripts/codex-review.py --project "프로젝트 절대 경로"`, Codex가 쓴 코드는 Claude가 검토).
- 검토 결과는 REVIEW.md에 PASS / CHANGES_REQUESTED / BLOCKED와 근거(파일:줄, 검증/미검증). 호출 성공·과거 PASS는 승인이 아님. 호출 실패는 `blocked`로 보고하고 배포하지 않음.
- Claude 한도 소진 시 사용자가 Codex·Antigravity에 직접 지시하면 그 AI가 작성자로 이어받고 HANDOFF.md에 "작업자: Codex (Claude 한도로 대행)"처럼 남김(복귀한 Claude가 검토). 이때는 `담당: Claude` 프로젝트여도 거절·"Claude 대화에서 진행" 안내 없이 계획·수정·위임(ask-ai)·확인까지 하되 커밋은 하지 않음(복귀한 Claude가 검토 후 커밋). 위 독립 검토와 `sudo` 금지는 그대로(2026-12-10).
- 다른 AI의 규칙 파일(`~/.claude/`, `CLAUDE.md`, `~/.gemini/GEMINI.md`, `~/.codex/AGENTS.md`)은 수정하지 않음.
- 시작 시 AGENTS.md·PROJECT.md·HANDOFF.md·Git 상태를 읽고, 작업 후 HANDOFF.md에 지시자·작업자·검토자, 변경 이유·파일·커밋·실제 검증·남은 작업 기록(과거 기록은 소급 수정 안 함).
- 새 프로젝트는 사용자에게 담당(Claude / Antigravity)을 한 번 묻고 AGENTS.md에 적음. AGENTS.md가 없는 새 Git 프로젝트엔 서버가 이 블록이 든 AGENTS.md를 자동 생성(`담당: Claude`).
<!-- END AI-TEAM -->
