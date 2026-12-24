# AGENTS 역할 정의

<!-- BEGIN AI-TEAM -->
## AI 팀 공통 규칙 (Claude·Codex·Gemini 공통)
> 자동 반영되는 블록이라 여기서 고치지 말 것. 프로젝트 전용 규칙은 블록 밖에.

- 사용자가 최종 결정. 담당 AI(블록 밖 `담당: Claude` 또는 `담당: Antigravity`, 없으면 Claude)가 계획·확인·커밋하고, 사용자가 시키면 바꿔 적음.
- 위임은 담당 AI만 `~/.claude/common-rules/ask-ai <조사|리뷰|분석|수정> "할 일" [--to codex|gemini|claude] [--files 경로]`로. 기본은 리뷰 Codex, 그 밖 Gemini.
- 위임받은 AI는 지시 범위만: 재위임·커밋·배포·서비스 재시작 금지. 테스트를 돌리고 변경 파일·실제 결과·남은 문제를 보고.
- 한 번에 한 AI만 코드 수정: HANDOFF.md 맨 위에 `작업 중: <AI> (<KST 시각>)`, 끝나면 지움. 다른 AI 표시가 있으면 기다리거나 사용자에게 물음.
- 로그인·권한·돈·DB·동기화·삭제·보안 변경은 운영 반영 전에 작성자와 다른 회사 AI가 검토(`리뷰 --save-review`, 결과 REVIEW.md: PASS / CHANGES_REQUESTED / BLOCKED). 호출 실패면 배포하지 않음.
- Claude 한도 소진으로 사용자가 직접 시키면 Codex·Gemini가 이어받되 커밋은 하지 않고 HANDOFF.md에 대행이라고 적음.
- `sudo`와 다른 AI의 규칙 파일(`~/.claude/`, `CLAUDE.md`, `~/.gemini/GEMINI.md`, `~/.codex/AGENTS.md`) 수정 금지(Claude의 sudo는 예외).
- 시작 때 AGENTS.md·PROJECT.md·Git 상태·HANDOFF.md 맨 위를 읽고, 끝나면 HANDOFF.md의 맨 위 "현재 상태" 칸은 고쳐 쓰고(남은 일은 `- 남은 일: …` 한 줄), 기록은 맨 끝에 `## YYYY-MM-DD 제목`과 3줄(작업자·변경 / 검증 / 한계)로 붙임. 기록이 5개를 넘으면 오래된 것부터 원문 그대로 HANDOFF-archive.md 끝으로 옮김(삭제 금지).
- 새 프로젝트는 담당을 사용자에게 한 번 물음.
<!-- END AI-TEAM -->
