# YouTube API 심사 신청서 답변 (2026-12-08 작성)

신청 주소: https://support.google.com/youtube/contact/yt_api_form
("YouTube API Services - Audit and Quota Extension Form". 할당량은 늘리지 않고 업로드 공개 잠금 해제만 요청)

이 문서에서 쓰는 이유: 2020-07-28 이후 만든 미심사 프로젝트는 API로 올린 영상이 비공개로 잠김.
지금은 시험 업로드만 가능(2026-12-08 비공개 시험 성공: Fd3wU75OzHQ).

## 칸별 답변 (영어로 입력)

- Organization / Company name: jalcheck (individual creator)
- Website: https://jalcheck.com
- Privacy policy: https://jalcheck.com/privacy-policy/
- Google Cloud project ID: jalcheck / project number: 914364912522
- OAuth client: Desktop app "jalcheck-uploader"
- API client name: jalcheck uploader (internal tool, not public)
- Which API: YouTube Data API v3
- Request type: Audit for public uploads (videos.insert private lock removal). No quota increase needed (about 2-3 uploads/day, ~300 units/day).

### Describe your API client / use case
This is a private, single-user internal tool. I run a Korean information blog (https://jalcheck.com) about public benefits and personal finance. For each new article, my own server renders a short vertical video (YouTube Shorts) summarizing the article. The tool uploads that video to my own YouTube channel "jalcheck" using videos.insert, with the title, description and hashtags I prepared. It is used only by me, on my own channel, through OAuth with my own Google account. No other users can sign in, and the tool has no public interface.

### How does the API client use YouTube data?
- youtube.upload: upload my own Shorts videos to my own channel (videos.insert, resumable upload).
- youtube.readonly: read my own channel's recent uploads (channels.list mine=true, playlistItems.list, videos.list) only to keep the same category and language settings as my existing videos.
- No data from other channels or users is collected, stored, shared, or displayed. The OAuth token is stored only on my private server with owner-only file permissions.

### Do you display / store / share YouTube data?
No. Only my own uploaded video's ID is stored to avoid duplicate uploads and to send myself the Shorts link.

### Before each upload (if asked about content quality / policy)
Every video is generated from my own article, a fact check compares the numbers in the video against the published article before upload, and if anything differs the upload is skipped for manual review. Made-for-kids is set to false.

### Screenshots / screencast (if required)
Provide: (1) the Telegram message my server sends me with the uploaded Shorts link, (2) the OAuth consent screen, (3) the YouTube Studio view of an uploaded video. No public UI exists because it is an internal tool.

## 신청 뒤
- 결과는 메일로 옴(보통 몇 주). 추가 질문이 오면 Claude에게 메일 내용을 보여 주기.
- 통과 후: `.env` `YOUTUBE_AUTO_UPLOAD=1` + 실행기 재시작(사용자 확인 후).
