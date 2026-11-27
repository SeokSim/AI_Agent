# Windows에서 전용 Slack 봇 운영

앱과 봇의 표시 이름은 **Application_Writer**다. 전용 Slack 앱과 비공개 `#application-writer`를 사용한다. 작성·첨삭 기준은 Codex와 공유한다. [운영지침](OPERATIONS.md)

## 최초 설치와 자격 증명

1. 전용 앱 ID와 비공개 채널 ID를 로컬 `settings.toml`과 대조한다. **App Manifest**에서 앱과 봇 이름을 확인한다. 앱이 없을 때는 **Your Apps → Create New App → Paste a manifest**로 생성하고 설정의 앱 ID를 갱신한다. [매니페스트](slack-manifest.json) · [설정 예시](settings.example.toml)
2. **Install App → Install to Workspace → 허용**을 선택한다. **Request to Install**이 표시되면 관리자 승인을 받은 뒤 이어서 진행한다.
3. `#application-writer`에서 **채널 이름 → Integrations → Add apps → Application_Writer**를 선택한다.
4. **OAuth & Permissions → Bot User OAuth Token**의 `xoxb-` 값을 복사한다. **Basic Information → App-Level Tokens → Generate Token and Scopes**에서 이름과 `connections:write`를 지정해 `xapp-` 값을 발급한다. 아래 Windows PowerShell 명령의 숨김 프롬프트에 두 값을 순서대로 입력한다. [Slack Socket Mode](https://docs.slack.dev/apis/events-api/using-socket-mode/)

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
- Slack의 최상위 메시지마다 새 지원 건을 시작한다. 같은 메시지의 스레드에 멘션 없이 답글을 달면 같은 지원 건과 초안에 적용한다. 공고와 첨부에서 필요한 문구는 메시지 본문에 붙여넣는다. 제출용 본문은 일반 텍스트로 표시되며, 긴 답변은 같은 스레드의 연속 답글로 전달된다.
- 전송 응답을 잃으면 Slack 스레드에서 동일한 전송 식별자를 찾는다. 확인이 안 되면 상태를 `unknown`으로 유지한다. Slack에서 해당 답글을 확인한 뒤 중지 상태에서 `manage.ps1 -Action Resolve -OutboxId <번호> -SlackTs <초.마이크로초>`로 확인 처리한다. Slack에서 해당 답글이 발송되지 않은 사실을 확인했거나 거절 원인을 해결했으면 `manage.ps1 -Action Resolve -OutboxId <번호> -Absent`로 전송을 다시 대기시킨다.

## 실제 Slack 검증 순서

1. `Check` 결과를 기록한 후 `Start`를 실행한다.
2. 지정 사용자가 채널 새 메시지로 아래 가상 사례를 보내고 전용 봇의 초안을 확인한다.

   > 가상의 다온솔루션 고객운영 기획에 지원합니다. 문항은 ‘개선 경험과 역할’입니다. 저는 장비 반납 체크리스트의 필수 항목과 누락 기준을 설계하고 시험 데이터 24건을 직접 분류했습니다. 운영에서 120건을 접수한 것은 팀 전체입니다. 150~230자, 공백·줄바꿈 포함, 두 문단으로 작성해 주세요.

3. 같은 스레드에 멘션 없이 `둘째 문단만 팀 성과라는 점이 명확하게 고쳐 줘. 전체 반영본도 줘.`라고 답글을 보내고 첫째 문단이 유지되는지 확인한다.
4. 다른 최상위 메시지로 가상의 다른 회사·직무를 요청한다. 두 스레드의 본문과 근거가 섞이지 않는지 비교한다.
5. `Restart`를 실행한다. 준비 완료가 기록된 후 첫 번째 스레드에 멘션 없이 `앞 버전으로 돌아가자.`를 보내고 첫 번째 초안이 정확히 복구되는지 확인한다.

## 검증 기록

2026-11-27 KST에 가상 채용 자료와 테스트용 경험으로 확인했다.

| 구분 | 확인한 결과 |
| --- | --- |
| 실제 Codex 데스크톱 | 새 채팅 「지원서 작성·첨삭 에이전트 실제 호출 검증」에서 등록된 `application_writer`를 호출해 인계문과 문항으로 작성했다. 고객운영 기획 본문은 접수 기준을, 운영 데이터 분석 본문은 시험 데이터 분류를 앞에 배치했다. Python 실측은 공백·줄바꿈 포함 158자와 150자로 두 본문 모두 150~230자 제한을 충족했다. 한 문장 첨삭에서 앞뒤 문장의 문자열 일치를 확인했다. |
| 실제 Codex CLI | Slack 워커와 같은 구조화 작성 경로로 팀 접수 120건만 주고 실행했다. 55자 본문에서 팀 전체를 행동의 주어로 밝혔고, 검토 메모에서 개인 역할을 확인했다. |
| 로컬 모의 | 자동 테스트 8건을 통과했다. 스레드 격리, 멘션 없는 문단 수정, SQLite 재열기와 버전 복원, 이벤트 재전달 중복 제거, Slack 발송 응답 유실 후 조회, 전송 불명 상태, 긴 본문의 마지막 문장 보존, 글자·바이트 계산을 확인했다. |
| Windows 자격 증명 저장 | Windows PowerShell에서 가상 값으로 숨김 프롬프트 두 개, 같은 사용자 DPAPI 저장·읽기, Enter 입력 후 기존 값 유지를 확인했다. |
| 실제 Slack 앱 이름 | 기존 앱과 봇의 표시 이름을 `Application_Writer`로 저장하고 두 이름을 확인했다. |
| 실제 Slack 설치·채널 | 워크스페이스 설치를 확인했다. 전용 봇을 비공개 채널에 추가하고, 멤버를 다시 조회해 지정 사용자와 봇을 확인했다. 전용 토큰 두 개를 PowerShell에 입력하는 단계다. |
| 실제 연결과 왕복 | 전용 토큰 두 개는 등록 대기다. `Check`에서 실제 봇 ID·비공개 채널 멤버십·Socket Mode를 확인한 뒤 지정 사용자가 작성·후속 첨삭·스레드 격리·재시작을 시험한다. |

로컬 모의 테스트는 작업공간 루트에서 실행한다.

```powershell
$env:PYTHONPATH = (Resolve-Path .\Agent\Application_Writer).Path
& .\Agent\Application_Writer\.venv\Scripts\python.exe -m unittest discover -s Agent/Application_Writer/tests -v
```
