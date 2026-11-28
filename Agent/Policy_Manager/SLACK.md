# Policy_Manager Slack 운영 안내

지정 사용자는 전용 비공개 `#policy-manager`에서 질문한다. 앱을 설치하거나 설정을 확인할 때는 [Slack 앱 관리](https://api.slack.com/apps)에서 `Policy_Manager`를 찾는다.

## 연결 준비

1. 작업공간 루트에서 `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Policy_Manager\manage.ps1 -Action Install`을 실행한다. Python 3.11 이상과 같은 Windows 계정의 Codex 로그인을 사용한다.
2. 앱·워크스페이스·채널·지정 사용자 ID는 로컬 `settings.toml`의 `[slack]`에 둔다. 새 환경에서는 [설정 예시](settings.example.toml)를 `settings.toml`로 복사하고 예시 ID를 실제 ID로 바꾼다. 앱 설정은 [매니페스트](slack-manifest.json)를 따른다.
3. `Secrets`의 숨김 입력에는 **OAuth & Permissions**의 Bot User OAuth Token(`xoxb-`)과 **Basic Information → App-Level Tokens**에서 `connections:write`로 발급한 App-Level Token(`xapp-`)을 순서대로 넣는다. Enter는 저장된 값을 유지한다. 두 토큰은 Windows DPAPI가 보호한다.
4. `Check`에서 지정 사용자와 봇의 채널 멤버십, Slack App ID, Socket Mode와 Codex 로그인을 확인한 뒤 `Start`를 실행한다.

```powershell
.\Agent\Policy_Manager\manage.ps1 -Action Secrets
.\Agent\Policy_Manager\manage.ps1 -Action Check
.\Agent\Policy_Manager\manage.ps1 -Action Start
.\Agent\Policy_Manager\manage.ps1 -Action Logs
```

## 요청과 후속 질문

채널에 `Slack의 공통 설정 키와 역할별 예외를 알려줘.`처럼 새 메시지를 보내고, 관련 질문은 같은 스레드에 답한다. 비교에 필요한 코드나 문서는 관련 발췌와 경로를 메시지 본문에 넣는다. 앱은 현재 공통 정책 문서와 해당 스레드의 최근 대화로 상담한다. 실제 저장소 점검·정책 반영·개발 채팅 협의는 Codex에서 진행한다.

첨부 본문을 확인하려면 파일을 보낸 메시지에 `자료 읽기`를 적는다. Notion 회의 자료의 본문과 버전은 `도구 읽기 Notion <페이지 링크>에서 자료 버전과 지정 절을 확인해 줘`로 조회한다. 공용 도구 요청의 권한과 한도는 [공용 문서 도구](../Common/WORKSPACE_TOOLS.md)를 따른다. 공식 정책 변경이나 예외 승인, 회의록 등록은 각 담당의 절차를 사용한다.

## 실행 상태와 복구

`Status`로 프로세스와 정책 상담 답글 상태를 확인하고 `Stop` 또는 `Restart`로 작업자를 관리한다. Socket Mode 연결 결과는 `Logs`에서 확인한다. 정책 상담 답글의 전송 결과가 불명확하면 Slack에서 실제 게시 여부를 확인한 뒤 작업자를 중지하고 `Resolve -PostId <번호> -SentTs <게시 타임스탬프>` 또는 `Resolve -PostId <번호> -ConfirmedAbsent`를 실행한다. Slack 상담 스레드는 `.runtime/slack/state.sqlite3`, 공용 문서 도구 요청은 `.runtime/slack/workspace_tools.sqlite3`, 정책 점검·결정은 `.runtime/state.sqlite3`에 보관한다. [실제 검증 기록](VERIFICATION.md)
