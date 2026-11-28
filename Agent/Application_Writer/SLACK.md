# Windows에서 전용 Slack 봇 운영

앱과 봇의 표시 이름은 **Application_Writer**다. 전용 Slack 앱과 비공개 `#application-writer`를 사용한다. 작성·첨삭 기준은 Codex와 공유한다. [운영지침](OPERATIONS.md)

## 최초 설치와 자격 증명

1. 워크스페이스·전용 앱·비공개 채널·지정 사용자 ID를 로컬 `settings.toml`과 대조하고 앱과 봇의 이름을 확인한다. 기존 앱과 설치를 우선 사용한다. 사용자가 새 전용 앱 설치를 요청했고 동일 앱이 없으면 공용 신규 설치 기준을 확인한다. [매니페스트](slack-manifest.json) · [설정 예시](settings.example.toml) · [신규 Slack 앱 기준](../../파일_운영기준.md#신규-slack-앱의-첫-설치와-토큰-등록)
2. 미설치 앱은 **Install App → Install to Workspace → 허용**을 선택한다. **Request to Install**이 표시되면 관리자 승인 후 재개한다.
3. 봇 초대가 필요한 경우 `#application-writer`에서 **채널 이름 → Integrations → Add apps → Application_Writer**를 선택한다.
4. Windows 자격 증명 등록이나 복구가 필요하면 **OAuth & Permissions → Bot User OAuth Token**의 `xoxb-`와 **Basic Information → App-Level Tokens**의 `xapp-`를 준비한다. 앱 수준 토큰을 새로 발급할 때는 **Generate Token and Scopes**에서 `connections:write`를 선택한다. 아래 숨김 프롬프트에 두 값을 순서대로 입력한다. [Slack Socket Mode](https://docs.slack.dev/apis/events-api/using-socket-mode/)

```powershell
Set-Location 'C:\path\to\AI_Agent'
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Application_Writer\manage.ps1 -Action Secrets
```

`Secrets`는 Windows DPAPI로 두 토큰을 현재 사용자·PC에 묶어 전용 `.runtime`에 저장한다. Enter는 기존 값을 유지한다. 최초 실행에서는 두 토큰을 입력하면 된다. 토큰 입력 위치는 이 명령이 여는 프롬프트다. 새 PC에 설치할 때는 `python -m venv Agent/Application_Writer/.venv`와 `& .\Agent\Application_Writer\.venv\Scripts\python.exe -m pip install -r Agent/Application_Writer/requirements.txt`를 먼저 실행한다. 작성 모델은 Windows에서 ChatGPT에 로그인된 Codex CLI를 사용한다.

## 실행·종료·재시작

작업공간 루트에서 원하는 명령 하나를 실행한다.

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Application_Writer\manage.ps1 -Action Check
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Application_Writer\manage.ps1 -Action Start
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Application_Writer\manage.ps1 -Action Status
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Application_Writer\manage.ps1 -Action Stop
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Application_Writer\manage.ps1 -Action Restart
```

- `Check`는 봇이 정지된 상태에서 실제 봇 사용자 ID, 전용 앱 ID, 지정 사용자의 비공개 채널 멤버십, 앱 수준 토큰의 Socket Mode 연결과 Codex 로그인을 확인한다. 출력의 `bot_user_id`가 검증된 Slack 봇 사용자 ID다. [Slack auth.test](https://docs.slack.dev/reference/methods/auth.test/) · [Slack bots.info](https://docs.slack.dev/reference/methods/bots.info/)
- `Start`는 숨겨진 Windows 프로세스를 실행한다. `.runtime/application_writer.log`에서 **Socket Mode 준비 완료**를 확인한다. `Status`는 실행 PID, 요청 및 전송 대기 건수와 확인이 필요한 Slack 답글 번호를 표시한다.
- `Stop`은 처리 중인 작성이나 전송을 마치고 종료하도록 신호를 보낸다. `Restart`는 종료한 뒤 다시 실행하며 `.runtime/state.sqlite3`의 지원 건과 버전을 사용한다. SQLite에는 지원서 텍스트와 대화 이력이 저장된다.
- 일반 작성 요청은 최상위 메시지마다 새 지원 건을 시작한다. 같은 스레드에 멘션 없이 답글을 달면 같은 지원 건의 초안에 적용한다. 공유가 허용된 공고·첨부의 필요한 문구를 작성 요청과 함께 제공한다. 전용 스레드에서 직접 요청한 초안과 첨삭은 허용된 범위에서 일반 텍스트로 전달하며, 긴 답변은 같은 스레드에서 나눠 보낸다.
- 전송 응답을 잃으면 Slack 스레드에서 동일한 전송 식별자를 찾는다. 확인이 안 되면 상태를 `unknown`으로 유지한다. Slack에서 해당 답글을 확인한 뒤 중지 상태에서 `manage.ps1 -Action Resolve -OutboxId <번호> -SlackTs <초.마이크로초>`로 확인 처리한다. Slack에서 해당 답글이 발송되지 않은 사실을 확인했거나 거절 원인을 해결했으면 `manage.ps1 -Action Resolve -OutboxId <번호> -Absent`로 전송을 다시 대기시킨다.

## 공용 문서 도구

첨부와 연결 문서는 `자료 읽기`, `도구 읽기`, `도구 쓰기`의 해당 경로를 사용한다. 기존 Notion 문서를 수정하는 `도구 쓰기` 요청에는 문서 제목과 독자·목적을 적는다. 채용 제출 문서라면 대상 회사·직무·문항도 명시한다. 어느 경우든 기준 문서 링크와 개정판, 사용자가 승인한 수정 범위, 결과를 공유할 범위를 함께 적는다. 원문을 Notion에만 보관하는 경우에는 Slack에서 공유가 허용된 링크와 대상 버전, 검토할 범위를 전달한다. 공용 도구의 요청과 응답은 로컬 작업 이력에 저장된다. [공용 문서 도구와 승인](../Common/WORKSPACE_TOOLS.md) · [작성·공유 범위](OPERATIONS.md#지원-건과-수정-이력)

## 실제 Slack 검증 순서

1. `Check` 결과를 기록한 후 `Start`를 실행한다.
2. 지정 사용자가 채널 새 메시지로 아래 가상 사례를 보내고 전용 봇의 초안을 확인한다.

   > 가상의 다온솔루션 고객운영 기획에 지원합니다. 문항은 ‘개선 경험과 역할’입니다. 저는 장비 반납 체크리스트의 필수 항목과 누락 기준을 설계하고 시험 데이터 24건을 직접 분류했습니다. 운영에서 120건을 접수한 것은 팀 전체입니다. 150~230자, 공백·줄바꿈 포함, 두 문단으로 작성해 주세요.

3. 같은 스레드에 멘션 없이 `둘째 문단만 팀 성과라는 점이 명확하게 고쳐 줘. 전체 반영본도 줘.`라고 답글을 보내고 첫째 문단이 유지되는지 확인한다.
4. 다른 최상위 메시지로 가상의 다른 회사·직무를 요청한다. 두 스레드의 본문과 근거가 섞이지 않는지 비교한다.
5. `Restart`를 실행한다. 준비 완료가 기록된 후 첫 번째 스레드에 멘션 없이 `앞 버전으로 돌아가자.`를 보내고 첫 번째 초안이 정확히 복구되는지 확인한다.

## 검증 기록

확인 환경과 관찰 결과는 [VERIFICATION.md](VERIFICATION.md)에 기록한다.
