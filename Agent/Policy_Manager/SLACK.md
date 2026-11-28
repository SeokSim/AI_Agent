# Policy_Manager Slack 운영 안내

지정 사용자는 전용 비공개 `#policy-manager`에서 질문한다. 앱을 설치하거나 설정을 확인할 때는 [Slack 앱 관리](https://api.slack.com/apps)에서 `Policy_Manager`를 찾는다.

## 연결 준비

1. 작업공간 루트에서 `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Policy_Manager\manage.ps1 -Action Install`을 실행한다. Python 3.11 이상과 같은 Windows 계정의 Codex 로그인을 사용한다.
2. 앱·워크스페이스·채널·지정 사용자 ID는 로컬 `settings.toml`의 `[slack]`에 둔다. 새 환경에서는 [설정 예시](settings.example.toml)를 `settings.toml`로 복사하고 예시 ID를 실제 ID로 바꾼다. 앱 설정은 [매니페스트](slack-manifest.json)를 따른다.
3. 워크스페이스에 설치된 `Policy_Manager` 앱과 자격 증명을 먼저 확인한다. 새 전용 앱을 요청받았고 같은 앱이 없을 때만 [공통 첫 설치 절차](../../파일_운영기준.md#신규-slack-앱의-첫-설치와-토큰-등록)에 따라 공식 Slack CLI와 공용 등록기를 사용한다. Policy_Manager의 저장 대상은 역할 폴더의 `.runtime/slack/tokens.dpapi.json`이고 키 이름은 `POLICY_SLACK_BOT_TOKEN`과 `POLICY_SLACK_APP_TOKEN`이다.
4. 기존 설치 또는 공용 등록기의 `ready` 확인 후 `Check`에서 채널 멤버십, 앱 ID, Socket Mode와 Codex 로그인을 확인하고 `Start`를 실행한다. 수동 복구가 필요할 때는 `manage.ps1 -Action Secrets`의 숨김 입력에 봇 토큰과 앱 수준 토큰을 차례로 넣는다. Enter는 저장된 값을 유지한다.

```powershell
.\Agent\Policy_Manager\manage.ps1 -Action Check
.\Agent\Policy_Manager\manage.ps1 -Action Start
.\Agent\Policy_Manager\manage.ps1 -Action Logs
```

## 요청과 후속 질문

채널에 `Slack의 공통 설정 키와 역할별 예외를 알려줘.`처럼 새 메시지를 보내고, 관련 질문은 같은 스레드에 답한다. 비교에 필요한 코드나 문서는 관련 발췌와 경로를 메시지 본문에 넣는다. 앱은 현재 공통 정책 문서와 해당 스레드의 최근 대화로 상담한다. 실제 저장소 점검·정책 반영·개발 채팅 협의는 Codex에서 진행한다.

`#전체-회의`와 `#정책-기준`에서는 Policy_Manager를 멘션해 정책 의견을 요청한다. 여러 역할이 자료를 검토하는 안건이면 역할별 Notion 본문에서 적용 대상·예외와 근거를 대조하고, 같은 Slack 스레드에 의견과 문서 링크를 회신한다. [상설 회의 운영 기준](../Common/MEETING_WORKFLOW.md#상설-채널에서-의견-나누기)

첨부 본문을 확인하려면 파일을 보낸 메시지에 `자료 읽기`를 적는다. Notion 회의 자료의 본문과 버전은 `도구 읽기 Notion <페이지 링크>에서 자료 버전과 지정 절을 확인해 줘`로 조회한다. 공용 도구 요청의 권한과 한도는 [공용 문서 도구](../Common/WORKSPACE_TOOLS.md)를 따른다. 공식 정책 변경이나 예외 승인, 회의록 등록은 각 담당의 절차를 사용한다.

## 실행 상태와 복구

`Status`로 프로세스와 정책 상담 답글 상태를 확인하고 `Stop` 또는 `Restart`로 작업자를 관리한다. Socket Mode 연결 결과는 `Logs`에서 확인한다. 정책 상담 답글의 전송 결과가 불명확하면 Slack에서 실제 게시 여부를 확인한 뒤 작업자를 중지하고 `Resolve -PostId <번호> -SentTs <게시 타임스탬프>` 또는 `Resolve -PostId <번호> -ConfirmedAbsent`를 실행한다. Slack 상담 스레드는 `.runtime/slack/state.sqlite3`, 공용 문서 도구 요청은 `.runtime/slack/workspace_tools.sqlite3`, 정책 점검·결정은 `.runtime/state.sqlite3`에 보관한다. [실제 검증 기록](VERIFICATION.md)
