# Slack 앱과 Windows 연결

## 기존 기록 채널 종료

기존 `#agent-records`를 종료한 운영 환경은 로컬 설정의 `[records]`에 `legacy_channel_retired = true`를 지정합니다. 기록 봇은 승인된 비공개 `#code-history`의 발신 앱과 멤버를 확인한 뒤 연결합니다. 변경 통지와 보호 승인은 그 원래 스레드에서 처리하고, 프로젝트 회의록은 승인된 프로젝트 채널에서 받습니다.

이전 채널 ID는 과거 기록 조회에 사용합니다. 채널 삭제 전에는 미처리 입력, 미전송 답글, 원문이 필요한 회의가 남았는지 확인합니다. 운영 설정 적용 후 기록 봇을 재시작하고, `#code-history` 원문의 처리 결과와 Slack 재연결을 확인합니다.

## 앱 등록과 앱 수준 토큰 인계

아래 전용 채널 예시는 별도 설치의 최초 등록용입니다. 현재 운영에서는 기존 앱과 인증을 재사용하며, `#agent-records`를 다시 만들거나 시작 검사에 연결할 필요가 없습니다.

1. 대상 워크스페이스의 [Slack 앱 목록](https://api.slack.com/apps)에서 **Records_Coordinator** 앱을 찾습니다. 기존 앱을 찾으면 그 설치와 앱 ID를 확인합니다. 새 앱이면 [공용 Slack 등록기](../Common/slack_bootstrap.py)가 이 역할의 [매니페스트](slack-manifest.json)를 사용합니다.
2. [공식 Windows CLI](https://docs.slack.dev/tools/slack-cli/guides/installing-the-slack-cli-for-windows/)의 실행 경로를 확인합니다. 필요한 경우 같은 Windows 계정의 PowerShell에서 `slack login`으로 대상 워크스페이스를 승인합니다. `slack.exe`와 `slackcli.exe` 어느 이름이든 실제 CLI 경로를 지정할 수 있습니다.
3. 아래 명령의 가상 ID를 로컬 설정의 값으로 바꿉니다. `--token-file`은 역할 폴더 기준입니다. `--new-app`은 같은 앱이 없음을 확인한 첫 등록에 사용합니다.

```powershell
.\Agent\Records_Coordinator\.venv\Scripts\python.exe .\Agent\Common\slack_bootstrap.py .\Agent\Records_Coordinator --team-id TEXAMPLE --channel-id CEXAMPLE --channel-name agent-records --user-id UEXAMPLE --token-file .runtime/tokens.dpapi.json --bot-key RECORDS_SLACK_BOT_TOKEN --app-key RECORDS_SLACK_APP_TOKEN --slack-cli 'C:\path\to\slack.exe' --new-app
```

4. `saved` 또는 `existing_credentials`가 준비 완료입니다. `cli_unavailable`이면 같은 PowerShell에서 CLI 버전 출력과 경로를, `login_required`이면 대상 워크스페이스 로그인을 확인합니다. `approval_required`나 `approval_pending`이면 Slack 설치 요청 또는 관리자 승인을 마칩니다. 비공개 채널에 전용 봇과 테스트 발신 봇을 초대한 뒤 같은 인수로 재실행합니다.
5. 공용 등록 경로에서 기존 앱의 토큰을 수동으로 복구해야 할 경우 해당 앱의 **OAuth & Permissions**에서 Bot User OAuth Token을, **Basic Information → App-Level Tokens**에서 `connections:write`가 있는 앱 수준 토큰을 확인합니다. 두 값은 같은 Windows 계정의 `manage.ps1 -Action Secrets`에서 숨김 입력합니다. 자동 인계가 완료됐으면 Slack 입력은 Enter로 유지합니다.

CLI가 실행되지 않아 앱 목록에서 매니페스트를 붙여넣어 앱을 만든 경우, 그 앱의 **Install App → Install to Workspace**에서 설치하거나 승인 요청을 보냅니다. 승인이 끝나면 5단계의 숨김 입력과 지정 채널 초대로 이어갑니다.

앱은 지정 비공개 채널에서 작업합니다. [공용 Slack 권한](../Common/WORKSPACE_TOOLS.md#권한과-처리-상태)과 봇 확인용 `users:read`를 사용합니다. 앱 설치 후 등록된 발신 봇과 사용자·전용 봇을 같은 채널의 구성원으로 확인합니다. 앱 수준 토큰은 Socket Mode 연결에 씁니다.

## 공용 도구만 먼저 실행하는 경우

이 절은 전용 비공개 채널을 유지하는 별도 환경에서만 적용합니다. 현재처럼 `legacy_channel_retired = true`이면 전용 채널의 `WorkspaceTools` 수신기는 비활성입니다. 로컬에서 일반 문서를 다루려면 [공용 문서 도구](../Common/WORKSPACE_TOOLS.md#사용-방법)를 사용합니다.

`settings.toml`은 설정 예시에 맞추고, 연결 범위를 승인한 뒤 시작할 때는 `[records] approved = true`를 설정합니다. 공용 도구 모드에서는 지정 사용자와 설정된 발신 봇의 채널 멤버십, Slack 연결, Codex 로그인을 확인합니다. 문서 도구는 그 Windows 계정의 Codex 연결을 사용하며 공식 기록용 Git·Sheets·Notion 연결 검사는 공식 기록 모드에서 수행합니다.

```powershell
.\Agent\Records_Coordinator\manage.ps1 -Action Check -WorkspaceOnly
.\Agent\Records_Coordinator\manage.ps1 -Action Start -WorkspaceOnly
```

`Status`에 `workspace tools`가 표시됩니다. 공식 회의록과 변경 이력은 아래 서비스가 준비된 뒤 `-WorkspaceOnly`를 생략한 `Check`와 `Start`로 실행합니다.

## 공식 기록이 처리되는 채널

현재 운영 앱의 Slack 앱 관리 화면에서 Socket Mode와 Interactivity가 켜져 있는지 확인합니다. 설정 예시의 Interactivity는 승인 버튼 클릭을 받는 데 사용합니다. Socket Mode에서는 버튼 전용 공개 Request URL 없이 수신합니다. [Slack Socket Mode](https://docs.slack.dev/apis/events-api/using-socket-mode/)

- 옛 전용 채널을 유지하는 별도 환경(`legacy_channel_retired = false`)에서는 `[slack].channel_id`로 지정한 비공개 채널에서 수동 회의록도 처리합니다. 지정 사용자가 `회의록 <안건>`으로 먼저 연 스레드에서 등록된 Project_Lead의 `records_meeting_question_v1` 질문과 사용자 답변을 대조합니다.
- 새 코드 변경 전용 채널을 연결할 때는 `[change_history]`에 비공개 채널 이름과 ID, `[change_history.senders.<봇 ID>]`에 기록 담당 외 각 발신 역할의 검증된 앱 ID와 허용 경로를 적습니다. 작업자는 지정 사용자·기록 봇·등록된 발신 봇의 멤버십을 대조합니다. Agent_Builder가 원본과 검증 결과를 확인한 기록 담당 변경은 Agent_Builder 봇으로 발신합니다. 기존 완료 건은 원래 스레드에서 조회할 수 있습니다. 미완료 건의 승인과 재시도는 저장된 범위와 현재 범위가 일치할 때 이어집니다. 전용 채널 설정이 없는 환경은 기존 코드 변경 경로도 사용합니다. [설정 예시](settings.example.toml)
- 원격 Git과 Sheets 행 재조회가 끝나면 원래 통지에 ✅ 반응을 추가합니다. Slack의 `reactions:write` 권한은 Records_Coordinator 앱의 봇 토큰에 필요합니다. 반응 권한을 승인하기 전에는 같은 스레드의 `✅ 기록 완료` 답글로 완료 상태를 확인할 수 있습니다. [Slack 반응 추가](https://docs.slack.dev/reference/methods/reactions.add/)
- 같은 작업공간에서 정식 모드로 실행할 때 `[lead_approval]`에 Project_Lead의 승인 채널과 앱·봇·봇 사용자 ID를 설정합니다. 지정 사용자의 착수 승인에 `Records_Coordinator`가 포함되고 Project_Lead가 비공개 채널의 실제 봇 멤버십을 확인하면, 기록 작업자가 로컬 승인 상태를 읽어 새 프로젝트에 자동으로 연결합니다. 프로젝트마다 설정을 편집하거나 작업자를 재시작할 필요가 없습니다. 기존 채널에 기록 봇을 추가할 때는 같은 채널과 기존 역할을 명시해 새 참여 범위를 승인합니다. [설정 예시](settings.example.toml) · [Project_Lead 운영 안내](../Project_Lead/SLACK.md#참여-에이전트와-기록-담당-연동)
- `[lead_approval]`이 없는 환경에서는 승인된 비공개 채널을 `[lead_projects.<프로젝트 ID>]`에 명시합니다. 두 설정을 함께 쓰는 프로젝트는 채널 ID와 Project_Lead 신원이 일치해야 합니다. 자동 연결은 저장 전에 채널의 비공개 상태, 지정 사용자와 봇, 승인 범위 밖 멤버 유입 여부를 Slack에서 다시 확인합니다.
- 정식 모드에서 `lead_meeting_record_request_v1`과 일치하는 Project_Lead 인계의 Slack 원문을 조회합니다. 같은 스레드의 결정 질문, 지정 사용자의 명시적 답변과 인계한 확정 내용이 일치해야 저장합니다. 스레드별 Notion 페이지 한 곳에 최신 결정과 버전 이력을 두고, Sheets `변경 이력`에 결정 버전별 행 하나를 기록합니다. 두 결과를 다시 읽어 확인하면 `lead_meeting_record_reply_v1`으로 Notion 주소와 행 번호를 직접 회신합니다.

## Sheets·Notion·Git

- Sheets API를 사용하는 전용 서비스 계정을 준비하고 변경 이력 스프레드시트 한 파일에만 편집자로 추가합니다. 그 계정의 JSON 키는 AI_Agent 외부의 접근 제한된 폴더에 둡니다. `Secrets`에는 파일 경로를 숨김 입력합니다. [Google 서비스 계정 안내](https://cloud.google.com/iam/docs/service-account-overview)
- [Notion 연결 관리](https://www.notion.so/my-integrations)에서 내부 연결을 만들고 콘텐츠 읽기·삽입·업데이트 권한을 줍니다. 지정된 회의록 상위 페이지의 **더보기 → 연결**에 그 연결을 추가합니다. 토큰은 같은 `Secrets` 절차에서 숨김 입력합니다. [Notion 연결 권한](https://developers.notion.com/reference/capabilities)
- Windows 작업자 계정의 Git Credential Manager에서 비공개 `SeokSim/AI_Agent` 읽기·지정 검토 브랜치 쓰기 권한을 확인합니다. 작업자는 승인된 HTTPS 원격에 비대화식으로 접속합니다. GitHub 연결에서 선택한 계정과 Windows의 Git 인증은 따로 확인합니다.
- `settings.toml`에 확인한 연결 ID와 허용 경로를 채우고 운영 범위를 승인한 후 `[records] approved = true`로 둡니다. `Check`를 통해 Slack 앱/워크스페이스/채널/멤버십/Socket Mode, Git 원격 조회, Sheets 제목 읽기, Notion 상위 페이지와 목록 읽기, Codex 로그인 상태를 확인합니다. 실제 쓰기 권한은 운영 시험의 각 저장 결과로 확인합니다.
### 홈의 회의록 표에 원본 연결

1. 운영자의 로컬 `settings.toml`에서 `[records].meeting_data_source_id`에 홈 회의록 보기의 **프로젝트·자료 목록 데이터 원본 ID**를 지정한다. 기존 `notion_parent_id`는 유지한다. 기록 담당의 Notion 연결에는 자료 목록 읽기·페이지 생성·본문 편집 권한이 필요하다.
2. 새 회의록은 이 자료 목록의 행으로 만든다. 홈에 표시하는 값은 `일정 구분=회의`, `표시=운영 자료`이다. 제목이 `[시험]` 또는 `[테스트]`로 시작하면 `시험 자료`로 분류한다. 회의 일시는 Slack 스레드의 시작 시각이며 `원본 URL`은 그 스레드의 공식 permalink다.
3. 기존 원본은 기록 담당이 이미 알고 있는 페이지를 **같은 ID로 이동**한다. 기존 홈 안내 행에만 있는 본문·프로젝트 번호·일시·상태 등은 먼저 대조해 보존한다. 이동한 원본에 분류·표시·일정 구분과 동일한 Slack 원문 URL을 입력한다. 이전 안내 행은 보관 여부와 링크를 확인한 뒤 홈 보기에서 제외한다. 설정값만으로 기존 자료를 이동하지 않는다.
4. 같은 회의의 역할 근거 문단, 사용자 결정 문단, 사람의 편집 문단을 구분해 저장한다. 저장 전후 같은 페이지와 본문을 대조한다. 원문을 공유하는 여러 페이지나 관리 문단이 있으면 기존 원본을 확인한다. 연결 설정이 없는 환경은 종전의 보관 페이지를 사용한다.

**저장 대상 승인과 이관.** 운영자가 승인한 자료 목록 ID를 설정한 뒤, 작업자를 중지하고 `manage.ps1 ApproveMeetingCatalog -DataSourceId <승인한 자료 목록 ID>`를 실행한다. 기록 담당은 Notion으로 대상 스키마를 읽고 승인한 ID를 로컬 기록 저장소에 고정한다. `Check`와 `Start`는 같은 대상의 승인을 재사용한다. 실제 이관은 이전 대상에서 미완료 결정·자료 제출·생성 응답 유실을 정리하고 운영자가 새 위치를 승인한 후 진행한다. 새 설정에서 같은 명령에 `-PreviousDataSourceId <이전 승인 ID>`를 추가한다. 지정한 기존 보관 페이지 방식으로 이관할 때에는 새 대상 값으로 `legacy`를 쓴다. 기존 원본의 페이지 ID와 Sheets 행은 유지한다.

**생성 응답이 끊겼을 때.** 먼저 기록 담당이 원본을 다시 찾아 이어가도록 둔다. 생성 의도만 남고 페이지가 실제로 없다고 확인한 경우, 운영자는 작업자를 중지하고 `manage.ps1 RecoverMeeting -ThreadUrl <첫 메시지의 Slack 링크> -ConfirmAbsent`를 실행한 뒤 다시 시작한다. 이 명령은 승인한 자료 목록과 이전 보관 위치를 다시 읽는다. 원본이 있으면 기존 페이지를 연결하고, 없으면 두 수신 경로가 함께 쓸 생성 시도 한 번을 허용한다. 해당 스레드의 이전 입력만 재개하며 별도 사용자 결정이나 Slack 메시지를 만들지 않는다.

처음 홈 표를 연결할 때도 이전 보관 위치의 결정·역할 제출 대기를 먼저 처리한다. 표가 이미 승인돼 있으면 같은 대상으로 재시작할 때 다시 확인할 항목은 없다.

페이지가 보이는데 관리 문단 추가만 멈춘 경우에도 같은 복구 명령을 사용한다. 기록 담당은 결정 본문, 역할 검토 목차, 개별 역할 자료 중 해당 스레드에서 추가를 시도한 문단을 원문과 대조한다. 이미 저장됐으면 그 문단을 채택한다. 실제로 없는 문단은 `-ConfirmAbsent`로 직접 확인한 뒤 해당 내용 한 번만 추가할 수 있다. 내용이 달라지거나 같은 자료가 여러 곳에 있으면 원본을 확인한다.
