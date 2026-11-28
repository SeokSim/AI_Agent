# 프로젝트 기획·실행 코치 Slack 실행 안내

대상은 비공개 `#project-coach`다. 운영지침은 [OPERATIONS.md](OPERATIONS.md)에 있다. 실행기는 지정한 회원, 워크스페이스, 전용 앱과 이 채널을 확인한다. 전용 봇 사용자는 Bot User OAuth Token으로 조회한 값을 사용한다.

## 설정과 복구

기존 앱과 정상 자격 증명은 재사용한다. 새 전용 앱 설치는 [공통 설치 기준](../../파일_운영기준.md#신규-slack-앱의-첫-설치와-토큰-등록)을 따른다. 아래는 수동 설정과 복구 절차다.

1. [Slack 앱 관리](https://api.slack.com/apps)의 **Your Apps**에서 대상 워크스페이스의 `Project_Coach`와 App ID를 대조한다. 설정을 갱신할 때는 해당 앱의 **App Manifest**에 [코치 매니페스트](slack-manifest.json)를 사용한다.
2. **OAuth & Permissions → Install to Workspace → Allow**로 앱을 설치한다. 설치 권한이 필요한 경우 같은 화면에서 워크스페이스 관리자에게 승인을 요청한다. 설치 후 **Bot User OAuth Token**을 로컬 숨김 입력에 사용할 수 있게 준비한다.
3. **Basic Information → App Credentials**에서 **App ID**를 확인한다. **App-Level Tokens**에 사용 가능한 토큰이 있으면 재사용한다. 새 토큰이 필요하면 **Generate Token and Scopes**에서 이름을 정하고 `connections:write`를 선택한다. **Socket Mode → Enable Socket Mode**와 **Event Subscriptions → Enable Events → Subscribe to bot events → message.groups**를 확인한다.
4. `#project-coach`의 **통합 → 앱 추가**에서 `Project_Coach`를 선택한다. 지정 사용자 ID는 Slack 프로필의 **더 보기 → 멤버 ID 복사**에서 확인한다.
5. Slack ID는 로컬 `settings.toml`의 `[slack]`에 넣는다. 새 환경에서는 [설정 예시](settings.example.toml)를 복사해 실제 ID를 채운다. `bot_user_id`를 지정하면 인증 결과와 대조한다. Windows PowerShell의 `-Action Secrets`에서는 `xoxb-`, `xapp-` 토큰을 순서대로 숨김 입력한다. Enter는 저장된 토큰을 유지한다. 토큰은 현재 Windows 사용자 DPAPI로 `.runtime/tokens.dpapi.json`에 저장한다.

```powershell
Set-Location 'C:\path\to\AI_Agent'
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Project_Coach\manage.ps1 -Action install
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Project_Coach\manage.ps1 -Action Secrets
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Project_Coach\manage.ps1 -Action Check
```

`settings.toml`이 있으면 `Secrets`는 토큰만 묻고, `configure`는 TOML의 앱·채널·회원 ID를 기본값으로 제시한 뒤 토큰을 묻는다. 이전 JSON은 TOML이 없는 환경에서 사용한다. `Check`(`doctor` 별칭)는 작업자를 중지한 상태에서 봇·채널 멤버십, Socket Mode App ID, Windows ChatGPT 로그인을 확인한다. `doctor-codex`는 코치 운영지침을 읽어 가상 코칭 응답을 받는다.

## 시작, 종료, 재시작

PowerShell은 `main.py`를 실행한다. 기존 `coach_slack.py serve` 작업자가 실행 중이면 같은 PID 파일로 감지하고 정상 종료할 수 있다. 재시작하면 새 진입점을 사용한다.

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Project_Coach\manage.ps1 start
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Project_Coach\manage.ps1 stop
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Project_Coach\manage.ps1 restart
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Project_Coach\manage.ps1 status
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Project_Coach\manage.ps1 logs
```

로그는 `Agent/Project_Coach/.runtime/project-coach.log`다. 시작 후 **Socket Mode 연결 완료**를 확인한 뒤 메시지를 보낸다. 실행 중인 코칭 요청은 저장한 뒤 프로세스를 종료한다. 안건과 답글 기록은 `.runtime/slack.sqlite3`에 저장한다. 런타임에는 사용자가 보낸 텍스트와 읽은 첨부 본문 일부가 남는다. 앱이나 채널을 교체할 때는 기존 구성에 묶인 DB를 별도 보관한 뒤 새 상태로 구성한다.

Slack이 답글을 받았는지 확인할 수 없는 경우, 같은 스레드 답글은 전송 여부를 확인할 때까지 대기한다. `status`의 `delivery_issues`에서 ID와 스레드를 확인하고 Slack 화면과 비교한다. 이미 게시된 경우 프로세스를 멈춘 뒤 `manage.ps1 resolve -PostId <번호> -SentTs <답글_타임스탬프>`를 실행한다. 게시되지 않았음을 확인한 경우에만 `manage.ps1 resolve -PostId <번호> -ConfirmedAbsent`로 재전송을 예약한다. 다른 스레드는 계속 처리한다.

## 지정 사용자 요청과 왕복 확인

1. 지정 회원으로 채널에 새 메시지를 보낸다. `@Project_Coach [연결 검증] 가상 QA 운영 포지션용으로 Python 입력 검증을 보여주고 싶어요. 합성 CSV를 쓸 수 있고 가용 시간은 4시간입니다. 자동 검증 경험은 없습니다. 기획부터 도와주세요.`
2. 봇이 같은 스레드에 제안하면 멘션 없이 **스레드에 답장**을 선택해 과제를 선택한다. 첫 작업을 받은 뒤, `[연결 검증] 이 파일의 기대 판정과 실제 출력을 대조해서 완료 범위와 다음 행동을 알려 주세요.`라고 쓰고 [qa_result.txt](tests/fixtures/qa_result.txt)를 첨부한다. 가상 파일에 있는 실행 1회가 확인 가능한 범위다.
3. 같은 스레드에 파일명, 행이나 항목, 판정, 다음 행동이 적힌 봇의 답장이 오는지 확인한다. 여러 첨부 형식을 시험할 때는 형식별로 같은 방식으로 성공 여부를 기록한다.

실행기가 읽는 형식은 TXT, MD, CSV, DOCX 본문·표 텍스트, 텍스트 PDF다. 파일 한 개당 5 MiB, PDF 앞 12쪽, 자료 한 건당 본문 9,000자, 메시지당 링크와 첨부 각각 3개까지 읽는다. 공개 HTTPS의 정적 HTML, 텍스트, PDF 링크도 처리한다. OCR이나 이미지·시트 레이아웃 검토가 필요하면 관련 부분을 텍스트로 보낸다. 이전 답글의 근거 요약과 위치는 상태에 남고, 지난 원문을 다시 대조해야 하면 해당 파일을 다시 보낼 수 있다.

같은 채널에서 `대화 읽기`, `자료 읽기`, `도구 읽기`, `도구 쓰기` 명령은 [공용 문서 도구](../Common/WORKSPACE_TOOLS.md)가 처리하며 별도 로컬 요청 기록을 사용한다. 공용 도구로 확인한 근거를 코칭에 쓸 때는 필요한 부분을 후속 코칭 요청에 인용한다.

## Project_Lead 회의에서 자동 회신

기존 전용 앱은 유지한다. 로컬 `settings.toml`의 `[lead_meetings]`에 기존 Project_Lead의 앱·봇 ID와 봇 사용자 ID를 두고, `[lead_meetings.projects]`에 승인된 프로젝트 ID와 비공개 채널 ID를 연결한다. 같은 프로젝트에 Project_Lead의 `meeting_roles.Project_Coach` 설정도 맞춘다. [설정 예시](settings.example.toml) · [Lead 연결 절차](../Project_Lead/SLACK.md#참여-에이전트와-기록-담당-연동)

실행기는 Slack 원문의 발신 앱·봇, 요청을 받을 앱, 워크스페이스·채널·스레드와 두 봇 및 지정 사용자의 멤버십을 점검한다. 같은 Notion 페이지 본문을 읽고 버전과 인용을 확인한 뒤 그 스레드에 Project_Coach로 회신한다. 프로젝트·요청 ID의 중복은 SQLite에서 차단하고 전송 결과를 모르면 자동 재게시하지 않는다. 본문 접근·버전·근거 확인에 실패하면 대기 메시지만 게시한다. [실서비스 시험](VERIFICATION.md)

환경별 확인 범위는 [검증 기록](VERIFICATION.md)에 있다.

참고 [Slack Socket Mode 안내](https://docs.slack.dev/apis/events-api/using-socket-mode/)
