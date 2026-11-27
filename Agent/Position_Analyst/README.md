# Windows에서 포지션 분석 Slack 봇 실행하기

매니페스트의 앱·봇 표시 이름은 **Position_Analyst**, 기본 채널은 비공개 **#position-analyst**다. 해당 채널에서 설정한 Slack 사용자만 분석을 요청할 수 있다. 앱과 채널은 각 ID로 식별한다. 분석 규칙은 [운영지침](OPERATIONS.md)을 사용한다.

## Slack 앱과 채널 준비

1. [Slack Your Apps](https://api.slack.com/apps)에서 대상 워크스페이스의 **Position_Analyst**를 찾는다. 이전 표시 이름 **포지션 분석 에이전트**로 생성된 앱도 확인한다. 기존 앱은 **Basic Information → App Credentials → App ID**로 식별하고 **App Manifest**에서 [전용 매니페스트](slack-manifest.json)와 Bot Scopes, `message.groups`, Socket Mode를 대조한다. 갱신할 때는 같은 App ID를 사용한다. 앱이 없으면 **Create New App → Paste a manifest → Continue**에서 `slack-manifest.json`의 JSON을 붙여 넣고 워크스페이스를 선택한 뒤 **Next → Create**로 등록한다.
2. **Install App → Install to [워크스페이스] → Allow**에서 승인한다. 워크스페이스 정책상 관리자 승인이 표시되면 앱 승인 화면에서 설치를 요청한다. 기존 앱에 새 권한을 추가한 경우 **Reinstall to Workspace**를 실행한다. 설치 후 **OAuth & Permissions → Bot User OAuth Token**에서 `xoxb-` 토큰을 확인한다.
3. **Basic Information → App-Level Tokens → Generate Token and Scopes**에서 이름을 정하고 `connections:write`를 추가해 `xapp-` 토큰을 발급한다. 두 토큰은 같은 앱에서 발급한다. [Slack Socket Mode 설정](https://docs.slack.dev/apis/events-api/using-socket-mode/)
4. Slack에서 기존 비공개 `#position-analyst`를 열거나 먼저 비공개 채널을 만든다. 채널 제목 → **Integrations → Add apps**에서 **Position_Analyst**를 추가한다. 채널 제목 → **About** 아래의 **Channel ID**를 복사한다. 본인 프로필 → `⋯` 메뉴에서 **Copy member ID**로 지정 사용자 ID를 복사한다.

`doctor`는 Slack의 실제 워크스페이스 ID, App ID, Bot ID, 봇 사용자 ID, 채널 ID와 지정 사용자 ID를 출력한다. `auth.test`, `bots.info`, 채널 정보·멤버십, Socket Mode의 `hello` 메시지에서 앱 ID를 확인한다. 앱 연결을 확인할 때 채널에 메시지를 보내지 않는다. [Slack `bots.info`](https://docs.slack.dev/reference/methods/bots.info/)

## 설치와 숨김 입력

Windows에서 Codex에 로그인한 동일 계정으로 로컬 PowerShell을 열고 다음을 실행한다.

```powershell
Set-Location 'C:\path\to\AI_Agent'
$paManage = '.\Agent\Position_Analyst\manage.ps1'
powershell -NoProfile -ExecutionPolicy Bypass -File $paManage install
codex login status
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Position_Analyst\manage.ps1 -Action Secrets
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Position_Analyst\manage.ps1 -Action Check
```

`Secrets`는 App ID, 비공개 채널 ID, 지정 사용자 ID를 차례로 받는다. 이어지는 `xoxb-`, `xapp-` 입력은 화면과 명령 이력에 표시되지 않는다. 두 토큰은 현재 Windows 계정의 DPAPI로 암호화되어 `Agent/Position_Analyst/.runtime/tokens.dpapi.json`에 저장된다. 기존 입력이 있으면 `Enter`로 해당 값을 유지한다. `configure`도 같은 설정 파일을 사용하는 기존 호환 명령이다. Position_Analyst는 Sheets를 사용하지 않아 Google 서비스 계정 항목 없이 설정을 완료할 수 있다.

설치, 로그인, 구성은 같은 Windows 계정에서 수행한다. `codex login status`가 ChatGPT 로그인을 표시하지 않으면 Windows PowerShell에서 `codex login`을 실행한다. `doctor-codex`는 가상의 제안을 사용해 Slack 토큰 없이 실제 모델의 네 항목 응답을 확인한다. [Codex CLI 명령](https://learn.chatgpt.com/docs/developer-commands?surface=cli)

## 시작, 종료, 재시작 및 상태

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File $paManage start
powershell -NoProfile -ExecutionPolicy Bypass -File $paManage stop
powershell -NoProfile -ExecutionPolicy Bypass -File $paManage restart
powershell -NoProfile -ExecutionPolicy Bypass -File $paManage status
powershell -NoProfile -ExecutionPolicy Bypass -File $paManage logs
```

`start`는 Windows 백그라운드에서 실행한다. `logs`에 **Socket Mode 연결 완료**가 기록되면 메시지를 보낼 수 있다. `stop`은 진행 중인 분석 결과가 저장될 때까지 기다린다. `restart`는 종료 후 같은 저장소에서 다시 실행한다. `status`는 실행 여부, 최근 요청의 기록 단계·시각, 결과 확인이 필요한 답글 번호를 표시한다. 로그는 `Agent/Position_Analyst/.runtime/position-analyst.log`에 남는다. 채용 메시지 본문, 인계문, 추출된 자료는 상태 DB인 `slack.sqlite3`에 저장된다. 앱·채널·지정 사용자 변경 시 봇 정지 후 운영 자료를 보존하고 빈 상태 DB에서 구성한다. 같은 앱의 토큰 갱신은 `stop → Secrets → doctor → start` 순서로 하고 기존 이력을 사용한다.

Slack 스레드에서 `지금 어디까지 됐어?`라고 보내면 마지막 기록 단계와 KST 시각을 확인할 수 있다. 연결이 끊긴 순간 보냈는지 알 수 없는 답글은 중복을 막도록 자동 재게시를 보류한다. `status`의 답글 번호를 확인하고 해당 스레드에서 발송 여부를 대조한 뒤 아래 명령 중 해당하는 것을 실행한다. `-SentTs`에는 해당 답글의 Slack 타임스탬프를 넣는다. 메시지 링크의 `p` 다음 숫자에서 끝 여섯 자리 앞에 점을 넣으면 된다.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File $paManage resolve -PostId 3 -SentTs '1900000000.000003'
powershell -NoProfile -ExecutionPolicy Bypass -File $paManage resolve -PostId 3 -ConfirmedAbsent
```

## Slack에서 요청하기

- 지정 사용자가 `#position-analyst`에 제안·공고·경험을 새 메시지로 올리면 새 지원 안건이다. 같은 메시지의 스레드에 멘션 없이 답글을 쓰면 그 안건을 이어 간다. 한 스레드에 여러 직무가 있을 때는 회사, 직무와 공고 번호를 지정한다.
- 긴 분석은 `[1/3]` 같은 순서와 함께 같은 스레드에 올라온다. 네 항목은 Slack에서 복사할 수 있는 일반 텍스트로 제공한다.
- 공개 HTTPS의 정적 HTML·텍스트·PDF 링크와 Slack의 TXT·MD·CSV·DOCX·텍스트 PDF 첨부를 처리한다. 한 메시지에서 링크와 첨부가 각각 세 개까지이며, 파일별 5 MiB와 추출 텍스트 9,000자까지 사용한다. PDF는 앞 12쪽에서 텍스트를 추출한 쪽을 표시한다. DOCX는 본문과 표의 텍스트를 읽는다. 로그인·자바스크립트가 필요한 페이지, OCR이 필요한 스캔, 제한을 넘는 자료는 분석에 필요한 본문이나 해당 쪽을 요청할 수 있다.
- 프로젝트 원본 확인이나 기록 정정이 필요하면 분석에 제공된 요청 문구를 AI_Agent Codex 채팅의 `project_manager`에 전달한다. 원본 확인 결과가 나왔으면 해당 Slack 스레드에 근거를 추가한다.

## 실제 Slack 왕복 확인

1. 지정 사용자가 `#position-analyst`에 가상의 회사·직무·제안과 경험을 새 메시지로 보낸다. 접수·처리 안내가 올라오고 같은 스레드에 네 항목이 끝까지 도착하는지 확인한다.
2. 같은 스레드에서 멘션 없이 개인 기여나 요건 근거를 추가한다. 달라진 판단과 두 인계문을 확인한다. 별도의 최상위 메시지로 다른 직무·경험을 보낸 뒤 근거가 섞이지 않는지 확인한다.
3. `restart` 후 첫 스레드에 멘션 없는 새 근거를 보낸다. 기존 판단과 연결되는지 확인한다. `status`에서 각 요청의 전송 상태를 확인한다. 테스트 첨부와 공개 HTTPS 공고를 보낼 경우 실제로 읽은 쪽이나 문단·본문의 범위를 답변에서 확인한다.
