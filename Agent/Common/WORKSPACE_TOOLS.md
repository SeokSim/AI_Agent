# Slack과 공용 문서 도구

Agent_Builder, Application_Writer, Policy_Manager, Position_Analyst, Project_Coach, Project_Lead, Project_Manager, Records_Coordinator가 같은 [공용 실행기](workspace_tools.py)를 사용한다. Google Drive·Docs·Sheets·Slides와 Notion은 Windows Codex CLI에 로그인된 계정의 기존 연결 권한으로 접근한다.

## 사용 방법

지정 사용자가 기록 담당 외 일곱 역할의 전용 비공개 채널에서 요청하면 해당 봇이 같은 스레드에 답한다. Records_Coordinator의 옛 전용 채널은 종료됐다. 기록 담당의 일반 문서 도구는 아래 로컬 명령으로 사용한다. 공식 변경은 `#code-history`, 프로젝트 회의록은 승인된 프로젝트 스레드에서 처리한다. [기록 담당 Slack 안내](../Records_Coordinator/SLACK.md#기존-기록-채널-종료)

역할이 사용자 요청을 접수하면 같은 스레드에 `[접수]`와 원래 입력으로 가는 링크를 남기고 무엇을 확인하거나 작성할지 한 문장으로 알린다. 예를 들어 자료 조회에서는 읽을 자료를, 원고 첨삭에서는 살펴볼 표현과 돌려줄 결과를 안내한다. 접수 메시지가 보이면 그 스레드에서 대화를 이어가면 된다. 즉시 끝난 작업의 결과가 먼저 올라왔으면 그 답글이 처리 확인을 겸한다. 보호 승인이 필요한 단계는 담당 봇이 별도로 알린다. 회의에서는 호출받은 역할이 자기 업무에 대해 답한다.

| Slack 명령 | 동작 |
| --- | --- |
| `대화 읽기` | 새 메시지에서는 같은 채널의 최근 10개 메시지, 답글에서는 같은 스레드의 이전 메시지를 조회한다. |
| 파일 첨부와 `자료 읽기` | 같은 메시지에 첨부된 TXT, MD, CSV, DOCX, 텍스트 PDF의 읽을 수 있는 부분을 확인한다. 한 번에 세 개, 파일당 최대 5 MiB를 처리한다. |
| `도구 읽기 Notion에서 <페이지 링크> 내용을 요약해줘` | 현재 연결에서 지정 자료를 읽는다. 필요한 경우 이 메시지의 첨부를 함께 참고한다. |
| `도구 쓰기 Google Docs에 이 첨부로 초안을 작성해줘` | 특정 작업에 필요한 생성·편집 도구를 연다. 기존 문서를 편집할 때는 문서 링크와 바꿀 부분을 지정한다. |

로컬에서 직접 호출할 때는 작업공간 루트에서 다음 형식을 사용한다.

```powershell
& .\Agent\Project_Manager\.venv\Scripts\python.exe -X utf8 -m Agent.Common.workspace_tools Project_Lead read --input-file 'C:\path\to\request.txt'
```

역할명은 위 8개 중 하나를 사용한다. 실제 생성·편집 요청은 `write`로 실행한다. 요청 파일은 UTF-8이다.

## 권한과 처리 상태

- Slack은 각 앱의 전용 토큰과 지정 사용자·채널을 사용한다. 첨부는 그 요청 이벤트에서 받은 파일 ID로 조회한다. 읽기 범위는 `groups:read`, `groups:history`, `files:read`다.
- 공통 앱 권한은 `metadata.message:read`, `reactions:read`, `reactions:write`, `app_mentions:read`, `chat:write`, `files:read`, `files:write`다. `groups:write`는 Project_Lead가 비공개 채널을 만들고 멤버를 초대할 때 사용한다. 기존 비공개 메시지 이벤트 `message.groups`와 함께 `message_metadata_posted`, `reaction_added`, `app_mention`을 구독한다.
- Slack 메시지에 메타데이터를 붙일 때는 `chat:write`로 `chat.postMessage`의 `metadata` 인자를 사용한다. 앱에서 새 OAuth 범위를 저장한 뒤에는 워크스페이스 재승인과 Windows에서 사용하는 실제 봇 토큰의 범위를 확인한다. [Slack 메시지 메타데이터](https://docs.slack.dev/messaging/message-metadata/) · [Slack 앱 재승인](https://docs.slack.dev/app-management/distribution/#when-is-a-reinstall-required)
- 메타데이터 구독은 매니페스트의 앱 ID·이벤트 유형 쌍을 사용한다. 역할별 기존 안건·기록 처리의 발신자·채널 검증을 적용한다. 새로운 반응·멘션에 따른 업무 자동화에는 담당 역할의 명시적인 처리 지침이 필요하다. [Slack 메타데이터 구독](https://docs.slack.dev/reference/events/message_metadata_posted/)
- 문서 읽기와 쓰기는 Google Drive와 Notion의 필요한 도구에 한해 제공한다. 쓰기 요청은 필요한 경우 Codex 자동 승인 검토를 거친다. 생성이나 편집 결과가 불명확하면 대상에서 확인한 뒤 재요청한다. 자동 재실행으로 같은 문서를 다시 생성하지 않는다.
- 프로젝트 기준본과 운영 Sheets 반영은 Project_Manager, 공식 회의록은 Records_Coordinator, 확정 정책은 Policy_Manager의 기존 절차를 사용한다. 공용 쓰기 요청에 Project_Manager 운영 시트 또는 Records_Coordinator 변경 이력의 실제 ID가 들어 있으면 도구를 열기 전에 담당 절차로 안내한다. 시트 이름이나 별칭만으로 간접 조회한 대상을 식별하는 검사는 별도로 남아 있다.
- 공용 요청은 작업자의 로컬 `workspace_tools.sqlite3`에 이벤트별로 기록한다. 재시작 뒤 이미 시작했거나 Slack 전송 결과가 불명확한 요청의 상태를 확인할 수 있다.

## 2026-11-28 · Slack 반응 범위 재승인

- 사용자가 승인한 범위대로 운영 워크스페이스의 기존 앱 8개에 `reactions:write`를 저장하고 워크스페이스에서 재승인했다. Windows에 등록된 8개 봇 토큰의 실제 범위에서 공통 권한을 확인했다. `groups:write`는 Project_Lead에서만 확인됐다.
- Slack 앱 설정의 봇 이벤트 목록에서 `message_metadata_posted`, `reaction_added`, `app_mention`을 여덟 앱 모두 대조했다. 공용 테스트 21개가 통과했고 기존 Slack 작업자 8개의 Socket Mode 로그와 실행 상태를 확인했다.

## 2026-11-28 · Windows 복구 명령 검증

- [Start-Workers.ps1](Start-Workers.ps1)에서 여덟 역할의 기존 `manage.ps1 -Action Start`를 사용한다. 작업공간의 파일 잠금으로 통합 명령을 직렬화하고, 가상환경 런처와 Python 자식을 한 작업자로 센다. 연결 확인에는 현재 프로세스의 시작 시각 이후 Socket Mode 로그를 사용한다.
- 작업자만 정상 종료해 무가동 상태를 만든 뒤 복구 명령을 동시에 두 번 실행했다. Codex와 Git이 없는 로그인 기본 PATH에서도 한 호출이 8개를 시작했고, 다른 호출은 같은 PID를 유지했다. 두 호출 모두 역할당 작업자 1개와 Socket Mode 8개를 확인했다. 다른 프로세스에 재사용된 PID가 있는 별도 시험에서도 Project_Lead 작업자가 정상 복구됐다.
- 작업공간 밖에서 Windows PowerShell 5.1로 절대 경로를 실행해 같은 8개 PID를 다시 확인했다. 여덟 실제 설정 TOML의 해시가 전후 일치했고 Records_Coordinator는 정식 모드로 실행됐다. [로그인 후 실행 방법](../../README.md#windows-재시작-후-slack-연결-복구)

## 2026-11-28 · 개발 채팅과 로컬 운영 대조

개발 채팅 00–07의 확정 지침과 검증 보고를 역할별 `OPERATIONS.md`, 프롬프트, 설정 TOML, 실행 코드, Slack 매니페스트에 대조했다. Python 구문과 매니페스트에서 공용 이벤트·권한 및 Project_Lead만의 `groups:write`를 확인했다. 공용 실행기의 공식 Sheets 직접 지정 검사를 적용한 뒤 여덟 Windows 작업자의 새 프로세스와 Socket Mode 시작 로그를 확인했다. 실제 설정의 공식 시트 두 ID가 담당 절차로 연결되는 것을 외부 쓰기 없이 확인했다.

| 역할 | 이번 Python 결과 | 후속 실서비스 검증 |
| --- | --- | --- |
| Agent_Builder | 2개 통과 | 실제 Notion 사전 자료를 사용한 구축 요청과 후속 답글 |
| Project_Lead | 24개 통과 | 착수 재승인 이후 실제 프로젝트 채널·기록 왕복과 여러 검토 봇의 이견 조율 |
| Project_Manager | 26개 통과 | 실제 회의 정정 인계에서 저장 제안 확정과 공식 운영 시트 반영까지 |
| Position_Analyst | 20개 통과 | 실제 분석에서 두 인계문의 버전 일치와 접근·버전 불일치 시 보류 |
| Project_Coach | 16개 통과 | 일반 코칭의 과제 선택·후속 결과물 검토와 별도 승인된 프로젝트에서의 적용 |
| Application_Writer | 10개 통과, 실연결용 1개 건너뜀 | 직접 Notion 첨삭과 같은 Slack 스레드 요약 및 공유 범위 |
| Policy_Manager | 11개 통과 | 일반 정책 질문·후속 답글, 실제 PDF 첨부, 공식 인계 |
| Records_Coordinator | 27개 통과 | 승인된 실제 프로젝트의 첫 회의 기록과 검토 브랜치 실제 푸시·원격 SHA |

공용 시험 17개를 포함해 153개가 통과했다. 기존 공식 Notion 회의록과 Sheets 이력의 시험 증거는 [기록 담당 검증](../Records_Coordinator/VERIFICATION.md)에 있다. `실제 착수 제안`의 착수는 보류되어 [기존 승인 코드의 무효화](../Project_Lead/VERIFICATION.md)를 확인했다.

## 2026-11-28 확인

아래는 최초 여섯 작업자의 점검과 뒤이어 수행한 여덟 역할의 점검을 시간순으로 기록한다. Policy_Manager와 Records_Coordinator의 Slack 인증 및 Notion 읽기는 [후속 운영 반영](#2026-11-28--로컬-감사-수정의-운영-반영)에서 확인했다. 공식 회의록 모드의 Notion·Sheets 저장은 [Records_Coordinator 검증 기록](../Records_Coordinator/VERIFICATION.md)을 따른다.

- Windows의 격리된 Codex CLI에서 Google Drive 계정과 Notion 연결 읽기에 성공했다. 비공개 Docs, Sheets, Slides, Notion 초안에서 가상 문구 작성과 재조회를 확인했다. Google 본문 편집은 승인 검토를 통과한 실행에서 성공했다.
- `#project-manager`에서 지정 사용자의 `도구 읽기 Notion …` 요청으로 Windows 작업자가 같은 비공개 시험 페이지를 열고 본문 문구와 링크를 원래 스레드에 답했다.
- 공용 및 역할별 Python 테스트 117개를 실행했다. 116개 통과, Application_Writer 기존 1개 건너뜀. Records_Coordinator의 로컬 Git 시험은 Windows 실행 권한에서 통과했다.
- 기존 실행 중인 Agent_Builder, Application_Writer, Position_Analyst, Project_Coach, Project_Lead, Project_Manager를 재시작하고 6개 작업자의 Socket Mode 재연결을 확인했다. Policy_Manager와 Records_Coordinator는 전용 Slack 자격 증명 등록과 작업자 시작이 남았다. Records_Coordinator의 공식 기록용 서비스 연결 상태는 [역할 검증 기록](../Records_Coordinator/VERIFICATION.md)에서 관리한다.
- 기존 5개 앱에 사용자가 `files:read` 재승인을 마친 뒤, 가동하는 6개 앱의 운영 토큰과 비공개 채널 멤버십을 대조했다. 6개 모두 `groups:read`, `groups:history`, `files:read`가 확인됐다. 이번 재승인 전 Lead 토큰에는 `groups:write`가 없었다.
- 6개 전용 채널에서 각각 Slack TXT 첨부와 Google Docs·Sheets·Slides·Notion의 비공개 시험본을 읽었다. 각 봇이 원래 스레드에 출처별 검증 문자열 5개를 반환했다.
- Policy_Manager와 Records_Coordinator 앱의 첫 `files:read` 승인 화면은 완료됐다. 두 앱의 앱 수준 토큰 목록과 Windows 역할 보관소는 비어 있다. Records_Coordinator는 전용 봇의 `#agent-records` 참여가 필요하다. 공용 도구 경로는 [Records_Coordinator 운영 안내](../Records_Coordinator/SLACK.md#공용-도구만-먼저-실행하는-경우)에 기록했다.
- 새 공통 권한과 이벤트를 8개 Slack 앱에 저장하고 다시 불러와 확인했다. OAuth 재승인 뒤 가동하는 6개 앱의 기존 Windows `xoxb`에서 공통 권한 전부, 기존 `xapp`에서 Socket Mode 인증을 확인했다. `groups:write`는 Project_Lead의 운영 토큰에서만 확인됐다. Policy_Manager와 Records_Coordinator는 Windows 전용 자격 증명 등록 후 운영 토큰을 확인한다.

## 2026-11-28 · 로컬 감사 수정의 운영 반영

- Agent_Builder의 역할 환경을 준비했고 Application_Writer, Policy_Manager, Project_Lead, Records_Coordinator 운영 가상환경에는 각 설치 목록의 PDF 의존성을 반영했다. 이미 설치된 Position_Analyst·Project_Coach·Project_Manager의 PDF 의존성을 확인했다.
- 가동 중인 여섯 역할을 기존 앱으로 재시작했다. 각 전용 채널에서 실제 Slack 메시지로 지정 Notion 시험 페이지를 요청하자 각 역할의 봇이 본문 검증 문구와 출처를 원래 스레드로 반환했다.
- 같은 운영 반영에서 Project_Lead와 Project_Coach가 승인된 비공개 시험 프로젝트의 같은 Notion 자료를 읽었다. 코치는 자기 앱으로 원래 스레드에 회신했고 Lead가 본문 근거와 버전을 검증한 뒤 결정 질문을 게시했다.  · [Project_Lead 검증](../Project_Lead/VERIFICATION.md)
- Policy_Manager와 Records_Coordinator의 기존 Slack 앱 토큰 발급을 확인했다. 기존 토큰으로 앱·봇·비공개 채널과 Socket Mode를 검증한 뒤 PowerShell 7로 역할별 Windows DPAPI에 저장했다. 사용자 승인 후 `#agent-records`에 기록 봇을 초대해 멤버십을 확인했다.
- 두 역할의 `Check`와 `Start`에 성공했다. Policy_Manager는 `#policy-manager`, Records_Coordinator는 공용 도구 전용 모드에서 `#agent-records`의 `도구 읽기` 요청을 받았다. 두 전용 봇이 지정 Notion 본문의 같은 검증 문구와 출처 링크를 각각 원래 스레드에 한 번씩 회신했다. 이번 운영 반영의 Slack→Notion→Slack 읽기 왕복을 8개 역할에서 확인했다.
