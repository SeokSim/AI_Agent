# Agent_Builder 운영

역할과 권한은 [운영지침](OPERATIONS.md), 실제·모의 확인 범위는 [검증 기록](VERIFICATION.md)에 있다.

Codex에서는 `00_Agent_Builder 에이전트 구축` 설계실 채팅을 직접 사용한다. 프로젝트 작업공간을 열고 [역할 운영지침](OPERATIONS.md)과 [설계실 기준](../에이전트_설계기준.md)을 적용한다. 전용 Codex 호출명 항목은 `해당 없음`으로 관리한다.

Slack의 `#agent-builder`에서는 사용자의 업무 아이디어와 같은 스레드의 최근 설계 대화로 설계안과 구축 요청문을 작성한다. 첨부나 Notion·Sheets 등의 원문이 필요하면 [공용 문서 도구](../Common/WORKSPACE_TOOLS.md)의 `자료 읽기` 또는 `도구 읽기`를 사용한다. 확인한 발췌를 설계 요청에 넣으면 그 내용을 근거로 쓴다. 공용 문서 편집은 지정 대상에 대한 사용자의 `도구 쓰기` 요청으로 처리한다. 저장소 파일 변경과 개발 채팅 조정은 Codex 설계실에서 진행한다.

## Slack에 연결하기

앱 설치와 전용 채널의 봇·지정 사용자 멤버십을 확인했다. 이 PC에서 등록한 앱의 실행 상태는 `-Action Status`로 조회할 수 있다. 새 전용 앱은 [공용 설치와 토큰 등록 기준](../../파일_운영기준.md#신규-slack-앱의-첫-설치와-토큰-등록)을 우선 적용한다. 아래는 수동 연결과 토큰 복구 절차다.

1. [Slack 앱 관리](https://api.slack.com/apps)에서 Agent_Builder의 **Install App**을 열어 대상 워크스페이스 설치를 승인한다. 비공개 `#agent-builder`의 통합 메뉴에서 앱을 추가한다. 앱·채널·지정 사용자 ID는 로컬 `settings.toml`의 `[slack]`에 저장한다. [설정 예시](settings.example.toml)
2. Slack 앱의 **OAuth & Permissions → Bot User OAuth Token**에서 `xoxb-`, **Basic Information → App-Level Tokens**에서 `connections:write` 권한의 `xapp-`를 준비한다. 아래 명령을 작업공간 루트의 Windows PowerShell에서 실행한 뒤 각 토큰을 숨김 입력한다. 이미 등록한 값은 Enter로 유지한다.

   ```powershell
   .\Agent\Agent_Builder\manage.ps1 -Action Secrets
   .\Agent\Agent_Builder\manage.ps1 -Action Check
   .\Agent\Agent_Builder\manage.ps1 -Action Start
   ```

3. `Check`는 앱 ID·봇 ID, 워크스페이스, 지정 사용자와 봇의 전용 채널 멤버십, Socket Mode 응답의 앱 ID를 확인한다. 실행 중이면 `Stop` 후 `Check`를 사용한다. `Start` 후 지정 사용자가 채널에 업무 아이디어를 보내고 같은 스레드에 멘션 없이 수정을 요청해 이전 조건이 이어지는지 확인한다.

## 로컬 운영

Windows의 현재 계정에서 ChatGPT로 로그인한 Codex CLI를 사용한다. [Python 진입점](main.py)은 Slack 일반 설계 답변에 GPT-6.2 Sol(`gpt-6.2-sol`)과 Extra High(`xhigh`)를 지정한다. 명시적 문서 도구 요청은 공용 실행기의 모델 기본값을 사용한다. `manage.ps1`은 역할 전용 가상환경을 우선 사용하며, 전용 환경이 없으면 Position_Analyst 가상환경에서 실행한다. 전용 환경은 `-Action Install`로 준비한다.

`-Action Status`에서 요청 상태와 전송 미확인 건을 조회한다. `Stop`, `Restart`는 현재 처리 중인 응답을 마친 뒤 정지한다. 로그는 `.runtime/builder.log`, 스레드 및 답글 기록은 `.runtime/slack.sqlite3`에 저장한다. Slack 전송 결과가 불분명하면 실제 스레드에서 확인 후 `-Action Resolve -PostId <번호> -SentTs <답글 시각>` 또는 `-ConfirmedAbsent`로 반영한다.
