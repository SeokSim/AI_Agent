# Agent_Builder 운영

Slack의 `#agent-builder`에서 사용자의 업무 아이디어를 받아 설계안과 개발 채팅용 구축 요청문을 작성한다. 설계 판단과 출력 형식은 [설계실 기준](../에이전트_설계기준.md)을 읽는다. 이 Slack 실행기는 텍스트와 같은 스레드의 최근 대화를 사용한다. 첨부가 있으면 필요한 내용을 텍스트로 요청한다. 파일 변경이나 다른 개발 채팅에 전달하는 작업은 데스크톱 설계실에서 진행한다. Google Sheets는 사용하지 않는다.

## Slack에 연결하기

2026-11-27에 기존 앱 설치와 전용 채널의 봇 및 지정 사용자 멤버십을 확인했다. 현재 PC에서는 2단계의 PowerShell 숨김 입력부터 진행한다.

1. [Slack 앱 관리](https://api.slack.com/apps)에서 Agent_Builder의 **Install App**을 열어 대상 워크스페이스 설치를 승인한다. 비공개 `#agent-builder`의 통합 메뉴에서 앱을 추가한다. 앱·채널·지정 사용자 ID는 로컬 `settings.json`에 저장한다. [설정 예시](settings.example.json)
2. Slack 앱의 **OAuth & Permissions → Bot User OAuth Token**에서 `xoxb-`, **Basic Information → App-Level Tokens**에서 `connections:write` 권한의 `xapp-`를 준비한다. 아래 명령을 작업공간 루트의 Windows PowerShell에서 실행한 뒤 각 토큰을 숨김 입력한다. 이미 등록한 값은 Enter로 유지한다.

   ```powershell
   .\Agent\Agent_Builder\manage.ps1 -Action Secrets
   .\Agent\Agent_Builder\manage.ps1 -Action Check
   .\Agent\Agent_Builder\manage.ps1 -Action Start
   ```

3. `Check`는 앱 ID·봇 ID, 워크스페이스, 전용 채널의 두 멤버와 Socket Mode 응답의 앱 ID를 읽어 확인한다. `Start` 후 지정 사용자가 채널에 업무 아이디어를 보내고 같은 스레드에 멘션 없이 수정을 요청해 이전 조건이 이어지는지 확인한다.

## 로컬 운영

Windows의 현재 계정에서 ChatGPT로 로그인한 Codex CLI를 사용한다. 설계용 실행기는 Slack 이벤트·스레드 저장과 전송 처리를 Position_Analyst의 Python 모듈에서 가져오고, 토큰·상태 DB·업무 지침은 역할별로 분리한다. Python은 자체 가상환경을 우선 사용하고 현재 PC에서 설치된 Position_Analyst의 Slack SDK도 사용할 수 있다. 별도 환경을 준비하려면 `-Action Install`을 실행한다.

`-Action Status`에서 요청 상태와 전송 미확인 건을 조회한다. `Stop`, `Restart`는 현재 처리 중인 응답을 마친 뒤 정지한다. 로그는 `.runtime/builder.log`, 스레드 및 답글 기록은 `.runtime/slack.sqlite3`에 저장한다. Slack 전송 결과가 불분명하면 실제 스레드에서 확인 후 `-Action Resolve -PostId <번호> -SentTs <답글 시각>` 또는 `-ConfirmedAbsent`로 반영한다.
