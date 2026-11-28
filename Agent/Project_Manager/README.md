# Project_Manager

역할과 기록 정책은 [운영지침](OPERATIONS.md), 확인 범위는 [검증 기록](VERIFICATION.md)에 있다.

Windows의 AI_Agent 폴더에서 Codex와 비공개 Slack 채널을 통해 프로젝트를 등록하고 조회합니다. 두 입구 모두 같은 Python 처리기를 쓰며 Codex를 호출할 때마다 [운영지침](OPERATIONS.md)을 읽습니다. Codex 이름 호출은 상위 세션의 모델·추론 설정을 따르고, Python 안의 ChatGPT 로그인 Codex CLI는 별도 모델·추론 값을 지정하지 않습니다. 확인된 Windows 버전은 Python 3.13.13과 Codex CLI 0.171.0-alpha.13.2입니다.

기존 프로젝트는 `Project/<기존 폴더명>`을 선택합니다. 저장할 때 `프로젝트정리.md`를 생성하거나 지정 항목만 갱신합니다. 새 프로젝트는 확정 시 폴더가 만들어집니다. 현재 대표 정리본과 대상 원본을 보고, 시트에는 ID·이름·상태·폴더 및 변경 이력을 기록합니다. 사용자가 저장 제안을 확인하고 `이 방향으로 확정`이라고 답하면 반영합니다.

## 1. 연결 준비

- 운영 시트에서 `프로젝트_목록`, `업데이트_이력`을 사용합니다. 탭 이름과 첫 행의 열 순서를 유지하세요.
- 비공개 Slack 채널은 `#project-manager`입니다. 새 환경에서 로컬 `settings.toml`이 없으면 [설정 예시](settings.example.toml)를 같은 폴더에 `settings.toml`로 복사합니다. `[slack]`에는 앱·봇·워크스페이스·채널·지정 사용자 ID를, `[google]`에는 운영 시트 ID를 넣습니다. 기존 설치는 저장된 설정을 사용합니다.

### Slack 앱 설치 및 토큰

1. 대상 워크스페이스의 앱 ID와 영문 이름 `Project_Manager`를 확인하고 기존 설치와 자격 증명을 재사용합니다. 새 전용 앱 설치를 요청받았고 같은 앱이 없을 때만 [공통 첫 설치 기준](../../파일_운영기준.md#신규-slack-앱의-첫-설치와-토큰-등록)과 [역할 매니페스트](slack-manifest.json)를 사용합니다. Project_Manager의 토큰은 역할 관리기가 Windows DPAPI로 보호하는 두 CLIXML 파일에 저장합니다.
2. 미설치 상태이면 **Install App → Install to Workspace → Allow**를 선택합니다. 봇이 채널 멤버가 아니면 `#project-manager` 상단 채널 이름 → **Integrations → Apps → Add apps → Project_Manager → Add**를 선택합니다.
3. 새 토큰이 필요한 경우 **OAuth & Permissions → Bot User OAuth Token**에서 `xoxb-` 토큰을 확인합니다. 앱 수준 토큰이 필요하면 **Basic Information → App-Level Tokens → Generate Token and Scopes → connections:write → Generate**에서 `xapp-` 토큰을 발급합니다. 아래 **Secrets** 명령의 첫째와 둘째 숨김 입력에 각각 붙여넣습니다. 이미 저장된 값은 Enter로 유지합니다.
4. **Check**를 실행해 설치된 봇 멤버십과 Sheets 읽기를 확인한 뒤 **Start** 또는 **Restart**로 봇을 실행합니다. 지정 사용자가 비공개 채널에서 `자료 없이 프로젝트 등록 시작`을 새 메시지로 보내고, 봇 답변 아래 같은 스레드에 멘션 없이 이어서 답하면 실제 왕복을 확인할 수 있습니다.

기존 설치에서 `자료 보관`을 활성화하려면 같은 앱의 **OAuth & Permissions → Scopes → Bot Token Scopes**에 `files:read`를 추가하고 **Reinstall to Workspace**에서 승인합니다. `Check`에서 현재 봇 토큰의 권한을 확인합니다. Slack이 봇 토큰을 바꾼 경우에는 그 값만 `Secrets`의 첫 입력으로 갱신합니다. [Slack 권한 변경과 재설치](https://docs.slack.dev/app-management/distribution/#when-is-a-reinstall-required)

공식 프로젝트 등록·정정은 지정 사용자가 `#project-manager`에서 요청하고 같은 스레드에서 저장 제안을 확정하면 로컬 정리본과 운영 시트에 반영합니다. Notion 홈 자료 표의 상태·마감은 [공용 문서 도구](../Common/WORKSPACE_TOOLS.md)에 기존 행과 바꿀 항목을 지정해 갱신합니다. `#전체-회의`와 `#정책-기준`에서 Project_Manager를 멘션하면 같은 회의 스레드에서 자료를 검토하고 의견을 돌려줍니다. 회의에서 공식 기록을 정정하기로 했다면 프로젝트와 근거 자료, 확정 항목을 정정 요청에 담습니다. [회의 인계 절차](../Common/MEETING_WORKFLOW.md)

### Windows Python의 Google 인증

Codex에서 연결한 Google Drive 계정과 Windows Python의 자격 증명은 별개입니다. 프로그램은 Google Application Default Credentials(ADC)를 사용합니다. 기존 ADC가 있고 운영 시트를 편집할 수 있다면 그대로 사용하세요. `GOOGLE_APPLICATION_CREDENTIALS`에 파일 경로가 지정되어 있으면 그 경로를 먼저 사용합니다.

1. [Google Cloud Console](https://console.cloud.google.com/) 상단에서 사용할 프로젝트를 선택합니다. **APIs & Services → Library → Google Sheets API → Enable**을 선택합니다.
2. **IAM & Admin → Service Accounts → Create service account**에서 계정을 생성합니다. Cloud 프로젝트 내 IAM 역할은 비워 둡니다. 조직에서 키 생성을 제한하면 조직에서 허용한 ADC로 연결해야 합니다.
3. 서비스 계정의 **Keys → Add key → Create new key → JSON**을 선택합니다. 다운로드한 JSON은 작업 폴더 밖에 저장하고 아래 **Secrets** 명령의 마지막 숨김 입력에는 **전체 파일 경로**만 넣습니다. 현재 인증을 유지하거나 ADC를 쓰는 경우에는 Enter로 건너뜁니다.
4. 운영 시트의 **공유 → 사용자, 그룹 추가**에 서비스 계정 이메일을 넣고 **편집자**로 공유합니다.

Slack 토큰과 새로 입력한 Google 키 경로는 Windows 현재 사용자 DPAPI로 보호해 역할 전용 `.runtime`에 저장합니다. Google 인증은 `GOOGLE_APPLICATION_CREDENTIALS` → 보호된 경로 → 기존 경로 설정 → ADC 순서로 확인합니다. 토큰이나 서비스 계정 JSON 본문은 채팅에 붙여넣지 마세요.

## 2. Windows PowerShell 명령

아래 명령은 AI_Agent 폴더에서 실행합니다. 가상 환경은 이 컴퓨터에 이미 설치되어 있습니다. 새 컴퓨터에서 옮겨 쓰는 경우에만 다음 두 명령으로 설치하고, `.codex/config.toml`의 MCP 실행 경로를 바꿉니다.

```powershell
Set-Location 'C:\path\to\AI_Agent'
python -m venv .\Agent\Project_Manager\.venv
& .\Agent\Project_Manager\.venv\Scripts\python.exe -m pip install -r .\Agent\Project_Manager\requirements.txt
```

Codex 로그인이 만료되면 같은 PowerShell에서 `codex login`을 실행하고 브라우저에서 **Sign in with ChatGPT**를 완료합니다. 연결 점검과 프로세스 제어는 아래 명령으로 실행합니다.

```powershell
Set-Location 'C:\path\to\AI_Agent'
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Project_Manager\manage.ps1 -Action Secrets
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Project_Manager\manage.ps1 -Action SlackIdentity
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Project_Manager\manage.ps1 -Action Check
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Project_Manager\manage.ps1 -Action Start
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Project_Manager\manage.ps1 -Action Status
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Project_Manager\manage.ps1 -Action Stop
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Project_Manager\manage.ps1 -Action Restart
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Project_Manager\manage.ps1 -Action Sync
Get-Content -LiteralPath .\Agent\Project_Manager\.runtime\project_manager.log -Tail 40 -Wait
```

로그는 `Agent\Project_Manager\.runtime\project_manager.log`에 있습니다. 1,000,000바이트 단위로 회전하고 이전 파일을 최대 3개 보관합니다. `Ctrl+C`는 로그 보기를 닫습니다. 봇은 **Stop**으로 종료합니다. 진행 중인 처리가 끝날 때까지 최대 10분 기다립니다. 프로세스가 종료되어도 `.runtime\state.sqlite3`에는 안건, 세션, 미반영 변경이 남습니다. 시트 연결이 복구되면 실행 중 자동으로 재시도하며 **Sync**로 즉시 시도할 수 있습니다.

`.venv`에는 실행에 필요한 Python 패키지가 들어 있습니다. `.runtime`에는 요청 상태와 전송 기록, 암호화된 Slack 토큰, Google 키 경로와 프로세스 제어 파일이 남습니다. `__pycache__`는 Python이 다시 만드는 캐시입니다.

## 3. 호출 예시

- **Codex 데스크톱**에서 AI_Agent를 연 새 채팅에 `project_manager를 호출해서 프로젝트 목록과 진행 상태를 알려 줘`라고 입력합니다. 프로젝트 등록과 업데이트에서 Codex가 도구 실행 승인을 표시하면, 현재 요청에 해당하는 `project_manager_local`의 `project_manager_request`인지 확인하고 그 카드에서 승인합니다. 같은 채팅에서 이어지는 안건은 처음 받은 PM 세션 ID를 재사용합니다.
- **Slack**에서 `#project-manager`에 `자료 없이 프로젝트 등록 시작`을 새 메시지로 보냅니다. 봇 답변 아래 같은 스레드에서 프로젝트 이름, 해결한 문제, 직접 한 일, 진행과 결과를 답합니다. 멘션은 필요 없습니다. 독립 안건은 새 최상위 메시지로 올립니다.
- **Slack 첨부 보관**은 파일을 첨부한 메시지에 `자료 보관 <정확한 프로젝트명 또는 ID>`를 적습니다. 기존 프로젝트 폴더의 `Slack_원본/<파일 ID>/<파일명>`에 원본을 보관합니다. 프로젝트 확인을 요청받으면 같은 스레드에 프로젝트명 또는 ID를 넣어 `자료 보관`을 다시 보냅니다.
- 원본이 없어도 첫 메시지에 프로젝트 이름, 목적, 직접 한 일, 진행 또는 결과를 적으면 바로 초안을 받을 수 있습니다. 이미 설명한 내용은 [사용자 설명]으로 초안에 들어갑니다.
- 작업을 시작하면 봇이 스레드에 접수 상태를 표시합니다. 대상 확인, 원본 읽기, 답변 작성 등 실제로 거치는 단계에서 같은 메시지를 갱신하고 작업이 끝나면 최종 답변으로 바꿉니다.
- 진행 중에 같은 스레드에서 `지금 어디까지 됐어?`라고 보내면 마지막으로 기록된 단계와 시각을 별도 답변으로 확인할 수 있습니다. 세부 단계가 저장되지 않은 이전 요청은 확인 가능한 범위만 표시합니다.
- 여러 프로젝트를 자동으로 순회하며 정리하는 기능은 지원하지 않습니다. 각 프로젝트 정리는 프로젝트를 하나씩 지정해 진행합니다.
- Python을 직접 실행할 수도 있습니다. 한국어 PowerShell 파이프의 문자 인코딩 차이를 피하려면 UTF-8 파일과 `--input-file`을 사용합니다.

```powershell
$pmRequest = Join-Path $env:TEMP 'project-manager-request.txt'
Set-Content -LiteralPath $pmRequest -Encoding utf8 -Value '프로젝트 목록과 진행 상태를 알려 줘'
& .\Agent\Project_Manager\.venv\Scripts\python.exe .\Agent\Project_Manager\main.py desktop --input-file $pmRequest
# 후속: 요청 파일을 바꾼 다음 위 명령에 --session <앞에서 받은 PM 세션 ID>를 추가합니다.
```

## 4. 처리와 테스트 범위

- 시트에서 등록 프로젝트를 찾고, 인증이 끊기면 마지막으로 읽은 시트 색인과 로컬 폴더를 사용합니다. 원본은 대상 폴더의 관련 파일을 선택해 읽습니다. PDF와 Office 문서는 일부 페이지나 행을 추출하며, HWP5는 가능한 텍스트를 읽습니다. 영상은 파일 위치까지만 확인합니다.
- 프로젝트 폴더의 PNG, JPG, JPEG, WebP 중 관련 사진을 한 번에 최대 3장, 장당 10MB까지 Codex에 전달할 수 있습니다. 영상 분석에는 필요한 장면의 캡처나 자막·대본을 해당 프로젝트 폴더에 넣어 사용합니다.
- Windows에서 한 번에 한 요청을 처리하여 같은 프로젝트의 변경 순서를 지킵니다. 서로 다른 항목의 변경을 보존하고, 같은 항목이 이미 바뀌었으면 두 번째 안건에서 다시 확인합니다. 시트 목록과 이력은 한 배치로 쓰고 작업 ID로 재반영을 막습니다.
- 저장 전 미리보기에는 기존 초안에 합쳐진 항목까지 모두 표시합니다. 초안을 작성하는 도중 수정 대상 항목이 원본에서 바뀌면 확정 시 충돌을 알립니다. 긴 정리본에서 항목을 지정하면 해당 항목의 원문을 따로 확인합니다.
- 파일에 근거한 정정은 해당 변경의 근거를 `업데이트_이력`에 남깁니다. `프로젝트_목록`의 대표 원본 링크는 신규 등록이나 대표 원본을 바꾸는 요청에서 관리합니다.
- Slack 답글 발송 결과가 네트워크 장애로 불명확한 경우 로그에 남깁니다. 사용자가 같은 스레드에 다시 문의하면 이미 저장된 프로젝트 상태를 조회할 수 있습니다.
- Windows 단위 테스트 명령은 다음과 같습니다. Slack 이벤트와 Google API 응답을 모의하여 스레드 분리, 동시 수정의 보존, 재시작, 중복, Google 응답 유실을 확인합니다.

```powershell
& .\Agent\Project_Manager\.venv\Scripts\python.exe -m unittest discover -s .\Agent\Project_Manager\tests -v
```
