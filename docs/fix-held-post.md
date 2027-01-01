# 보류 글(manual_publish)을 직접 고쳐 발행하는 방법 (2027-01-02, 98번에서 쓴 방식)
`redo`는 글 전체를 새로 쓰므로 쓰지 않는다. 바뀐 부분만 고친다.

1. 공식 자료 원문을 읽고 바뀐 값·적용 시점·예외를 확인한다.
2. `checkpoint.content`를 복사해 원고(제목·설명·대상·본문·FAQ·쇼츠 대본과 카드)와 `sources`를 고치고 `MasterContent.model_validate`, `check_content`로 점검한다(문제 0건).
3. 원고와 자료를 JSON으로 `data/`에 두고 `ask-ai 리뷰 … --to codex`로 문장별 대조. 지적을 반영하고, 마지막 수정본까지 PASS를 받는다.
4. 임시 글이 사람 손으로 고쳐지지 않았는지 `get_post_modified`로 본다. `data/backups/`에 작업 JSON·글 HTML·`data/jobs/<번호>`를 백업한다.
5. 쇼츠 배경을 눈으로 보고 안 맞으면 `media.scenes`의 그 장면만 바꾼다.
6. 상태를 `canceled`로 → 고친 `content`·`media` 저장 → `tts·video·audio_check·draft·approval·news_gate`를 `clear_checkpoint` → `kept_category`에 기존 분류 저장 → 제목 `update_fields` → `queued`. 실행기가 음성·영상·임시 글을 다시 만든다(`manual_publish`는 그대로 두어 아침 자동 발행을 막음).
7. `awaiting_approval`이 되면 받아쓰기(`audio_check.ok`), 영상 장면, 글 화면 캡처를 확인한다.
8. 발행: `Orchestrator.handle_decision(Decision(번호, "force", approval의 nonce, "claude", message_id))`. 유튜브·클립 대기열에도 자동으로 들어간다. 공개 주소 200과 새 숫자, 분류·태그를 확인한다.
