# Project_Lead 검증 기록

## 2026-11-28 · 회의 진행과 운영 기록

| 검증 항목 | 확인한 결과 |
| --- | --- |
| 상설 회의 | 전체 회의의 8개 앱과 정책·기준 회의의 4개 앱이 각 비공개 채널의 명단과 일치했다. 실제 Slack에서 멘션한 역할의 개별 답글과, 같은 스레드에서 사용자의 후속 의견을 받은 기록 담당의 답글을 확인했다. |
| 자료 확인 후 후속 보고 | 실제 회의 스레드에서 검토를 맡은 다섯 역할이 같은 Notion 안건에 근거와 의견을 작성하고 각각 자기 봇으로 요약과 제목 링크를 올렸다. Lead가 회의 내용을 같은 페이지에 정리한 뒤 저장된 본문과 Slack 완료 답글을 다시 확인했다. |
| 프로젝트 착수와 회의 복구 | 명단 수정·보류, 일괄 초대, 일부 실패 후 누락된 역할만 재초대, 기존 채널 재사용과 첫 안건의 중복 방지를 모의 Slack에서 검증했다. 자연어 종료·미완료 자료 대기·재시작·전송 중복·Notion 응답 유실도 모의 시험에 포함했다. |
| 서로 다른 프로젝트의 업무 배분 | 운영 모델은 좌석 공지에 작성 역할 한 명을 골랐다. 장비 대여 사례에서는 마감과 비용 조건이 바뀌자 설치·점검을 전제로 추천 업체를 바꿨다. 같은 스레드의 제약 변경과 7개 개발 채팅의 역할별 답변을 확인했다. |
| 회귀와 연결 | 당시 공용과 8개 역할 시험 193개가 통과했다. 재시작 후 여덟 역할 모두 워커 한 개와 새 Slack Socket Mode 연결이 확인됐다. |
| 변경 이력 | 기존 6건과 추가 승인된 22개 파일의 통지 7건을 기록했다. 검토 브랜치에서 각 변경 ID의 커밋 한 개, Sheets에서 같은 커밋을 가리키는 행 한 개, Slack에서 기록 담당이 원문에 남긴 ✅를 확인했다. 내부 주소가 포함된 기존 통지 두 건은 정리한 문서로 대체했다. |

이 PC에서 확인한 Slack 원문, 문서 링크 및 세부 검증 기록은 로컬 `Agent/Common/.runtime/document-sources/` 아래에 원래 문서 경로로 보관한다. 운영 지침과 파일별 역할은 [프로젝트 협업 기준](../Common/PROJECT_WORK.md)과 [회의 자료와 결과 공유](../Common/MEETING_WORKFLOW.md)를 따른다.

## 2026-11-28 · 전체 점검 중 실제 프로젝트 착수 보류

- `#project-lead`에서 실제 착수 제안 스레드에 `프로젝트 보류`를 처리하고 봇 답글을 확인했다. 로컬 승인 제안 한 건은 보류 상태이며 프로젝트 채널 바인딩은 0건이다. 기존 승인 코드가 재시작 후에도 거절되고 새 제안은 정상 승인되는 회귀 시험을 포함해 역할 Python 시험 24개가 통과했다.
- Windows 작업자를 재시작한 뒤 현재 프로세스와 Socket Mode 연결 로그를 확인했다. 전체 역할별 시험과 실서비스에서 남은 항목은 [공용 운영 대조](../Common/WORKSPACE_TOOLS.md#2026-11-28--개발-채팅과-로컬-운영-대조)에 있다.

## 2026-11-28 · 승인된 실제 프로젝트의 정식 기록 연결

- 실제 `lead_projects`와 `#project-lead`의 착수 승인 원문을 팀·채널·프로젝트 ID로 확인했다. 현재 연결된 프로젝트는 비공개 시험 프로젝트 한 건이며, 확인된 실제 프로젝트 승인·초대는 0건이다.
- 로컬 `settings.toml`에서 `Records_Coordinator`의 고정 시험 프로젝트 목록을 해제했다. 역할 발신에는 기존 착수 승인과 비공개 채널의 검증된 기록 봇 멤버십이 적용된다. `Project_Coach`의 승인 프로젝트 목록을 확인했다. `Check`의 Codex 로그인과 Slack Socket Mode가 통과했고 재시작 후 운영 연결을 확인했다. 회의와 발신 Python 시험 23개가 통과했다.
- 기존 시험 채널에서는 새 연결 기준으로 지정 사용자와 승인된 봇 멤버십, 등록된 Lead 신원과 v2 결정 및 인계 원문을 읽어 확인했다. 승인된 실제 프로젝트의 첫 Notion·Sheets 저장은 해당 채널의 사용자 확정 뒤 검증 범위다. [기록 담당 검증](../Records_Coordinator/VERIFICATION.md)

## 2026-11-28 · Records_Coordinator 정식 인계 준비

- `meetings.py`에서 참여 역할 추가 제안의 기존 비공개 채널 ID와 새 승인 코드를 대조한다. 기록 요청에 수신 앱 ID를 넣고, 기록 담당이 반환한 Notion 링크와 Sheets 번호를 회의 스레드에 알린다. 프로젝트 재사용·역할 추가 및 기존 회의 흐름의 Python 시험 23개가 통과했다.
- 로컬 `settings.toml`에서 비공개 시험 프로젝트에 기록 역할을 등록하고 Project_Lead를 재시작했다. 실제 Slack 착수 승인 스레드에서 기존 비공개 채널을 재사용했으며 Project_Lead가 지정 사용자와 Project_Coach·Records_Coordinator 두 봇을 확인했다.
- Records_Coordinator 정식 작업자 시작과 전용 자격 증명의 Notion·Sheets 시험 쓰기를 확인한 뒤, 합성 안건을 게시했다. Project_Lead가 같은 스레드에 질문 ID가 부여된 결정 질문과 두 선택지를 올렸다. 사용자 확정과 정식 저장 영수증은 대기 중이다.  · [기록 담당 검증](../Records_Coordinator/VERIFICATION.md)
- 2026-11-28 07:10 KST 재조회에서 Slack 답글은 Lead의 안건 안내와 첫 결정 질문 두 건이었다. 로컬 안건 상태는 첫 질문의 결정 대기였으며 결정 로그와 기록 인계는 각각 0건이었다.
- 2026-11-28 07:33 KST에 Project_Lead가 지정 사용자의 일반 텍스트 결정 답글을 `합성 예시 1건`으로 v1 확정하고 Records_Coordinator에 인계했다. 기록 담당 회신을 확인한 뒤 같은 스레드에 Notion 링크와 Sheets 2행을 안내했다.
- 2026-11-28 08:23 KST에 같은 스레드의 두 번째 질문에 대한 지정 사용자의 B 답글을 `합성 예시 2건`으로 v2 확정했다. v2 인계 후 기록 담당의 회신을 받아 동일한 Notion 페이지와 Sheets 3행을 스레드에 안내했다. 원본 서비스에서 v1·v2가 Notion 한 페이지, Sheets 두 행으로 확인됐다.

## 2026-11-28 · 운영 반영과 Project_Coach 실서비스 회의

Windows 운영 작업자를 기존 Slack 앱으로 재시작했다. 전용 채널에 실제 Slack 입력을 보냈고, Project_Lead가 Notion 시험 페이지 본문과 링크를 원래 스레드로 반환했다.

승인된 비공개 시험 채널을 만든 뒤 Slack의 `프로젝트 제안`과 같은 스레드의 승인 코드를 사용해 기존 채널을 비공개 시험 프로젝트에 연결했다. 지정 사용자와 두 봇의 멤버십을 확인했다. 실제 회의에서 Project_Lead가 본문과 자료 버전 v1을 확인하고 코치를 호출했다. Project_Coach 앱의 같은 스레드 회신에는 동일한 버전과 검증 가능한 본문 인용이 있었다. Lead 상태가 `answered` 및 결정 질문 대기로 전환됐고 코치 발신은 로컬과 Slack에서 한 건이었다. 사용자 결정 기록은 0건이다.

로컬 Python 시험 22개가 통과했다. 다른 프로젝트, 여러 역할의 이견 조율, Records_Coordinator의 공식 회의록 저장은 후속 실서비스 검증 범위다.

## 2026-11-28 · 로컬 에이전트 파일 재검토

- Project_Lead 폴더 파일 19개와 Codex 등록을 대조했다. Codex 호출과 Slack 일반 기획의 운영지침 경로, `gpt-6.2-sol`과 `xhigh`, PowerShell과 `main.py` 진입점을 확인했다. README와 Slack 안내에 실제 회의 시작 형식을 명시하고, 일반 기획 프롬프트와 운영지침에서 전용 채널의 공용 자료 읽기 명령을 안내하도록 맞췄다.
- [Windows 실행기](manage.ps1)에서 PowerShell 7.6.9의 빈 환경 변수 복원 문제를 기존 가상 DPAPI 시험으로 재현했다. 원래 없던 프로세스 환경 변수는 명시적 null로 제거하고 원래 값은 복원한다. 수정 후 같은 시험에서 가상 자격 증명, 숨김 실행, 중복 시작 방지와 재시작이 통과했다.
- [설치 목록](requirements.txt)에 공용 첨부 실행기가 사용하는 `pypdf>=6,<7`을 추가했다. 의존성이 설치된 로컬 시험 환경에서 가상 PDF 본문과 쪽 번호 추출을 확인했다. Project_Lead 운영 가상환경 적용과 실제 Slack PDF 시험은 남았다.
- Agent/Common과 Project_Lead 시험은 각각 16개, 22개가 통과했다. `main.py --help`를 확인했다. 이번 점검의 실행 범위는 Windows 로컬·모의 시험이다.

## 2026-11-28 · Notion 사전 자료와 역할별 적용

| 확인 항목 | 관찰 결과 |
| --- | --- |
| 협의와 전파 | Project_Lead가 Agent_Builder와 Policy_Manager의 개발 채팅에서 사전 자료 및 변경 적용 절차를 검토했다. 공용 절차 확정 후 다른 일곱 역할의 개발 채팅에 역할별 적용을 요청했다. 모두 같은 Notion 본문과 버전을 확인해 회신했고, 여덟 역할의 운영지침에 절차가 반영됐다. |
| 실제 Notion 읽기 | Project_Lead의 Windows Codex 경로에서 공용 페이지의 본문과 자료 버전 v1 표식을 확인했다. 역할별 Notion 페이지 8개를 다시 읽어 각 변경 ID를 한 건씩 확인했다. Project_Coach와 Application_Writer의 직접 Notion 쓰기는 자동 승인 검토로 거절됐다. 해당 역할의 운영 요약은 Project_Lead가 남겼다.  |
| 모의 회의 | 잘못된 버전이나 근거 인용을 회신으로 인정하지 않으며 같은 요청의 안내를 한 번만 보낸다. 본문 접근 실패·버전 불일치가 발생하면 호출을 보류하고, 재시작 뒤 `자료 재확인`으로 복구했다. 같은 버전 표식의 본문이 변경되면 결정 질문 생성을 보류했다. |
| 자동 시험과 운영 적용 | Project_Lead 시험 22개와 공용 시험 16개가 통과했다. 기존 Project_Lead Windows 작업자를 재시작하고 Socket Mode 연결 재수립을 확인했다. |
| 실제 Slack 게시 | 8개 역할의 적용 요약을 기존 `#project-lead`에 게시했다.  |
| 승인된 비공개 시험 채널 | Slack 연결 도구로 가상 프로젝트 제안을 게시했지만 같은 스레드에 Project_Lead 봇 응답이 없었다. 시험 채널 연결, 실제 안건과 지정 사용자 결정의 왕복은 확인하지 못했다.  |
| 연동 검증 대기 | 승인된 프로젝트 채널에서 Project_Coach 봇의 자동 회신, 여러 봇의 이견 조율, Records_Coordinator의 공식 회의록·변경 이력 저장과 동일 Notion 페이지 갱신은 실제 연동 검증이 남았다. |

## 2026-11-28 · 프로젝트 채널과 회의

| 확인 항목 | 마지막 확인 단계 |
| --- | --- |
| 모델 호출 | 고도화한 소스에서 Windows `Doctor-Codex`를 실제 실행했다. GPT-6.2 Sol · Extra High 설정으로 2시간 발표용 차트 제안이 반환됐고 확정 전 결정 목록은 비었다. |
| 회의 종합 모델 | 실제 Sol · Extra High에 모의 Project_Coach와 Policy_Manager 회신을 전달했다. 두 회신의 근거 위치를 구별해 요약하고 가용 2시간에 들어오는 선택지 B를 권고했다. |
| 기존 Socket Mode | 작업자 PID와 01:18 KST의 연결 완료 로그를 확인했다. 동일 봇이 02:40과 02:43에 같은 스레드로 답변한 전송 기록을 확인했다. |
| 기존 실제 대화 | Slack 사용자 입력으로 가상의 우선순위를 묻고 멘션 없이 같은 스레드에서 1순위와 2시간으로 바뀐 가용 시간을 확정했다. 실제 Project_Lead 봇의 추천과 확정 결정 기록을 확인했다. 앞서 연결 도구로 게시한 시험 메시지는 해당 작업자의 수신 기록에 없었다.  |
| 채널과 멤버십 모의 | 사용자와 원래 스레드의 최신 승인 코드 대조, 중복 승인, 기존 채널 재사용, 다른 프로젝트와의 채널 충돌, 생성 응답 유실 후 기존 채널 확인, 일부 초대 실패·재개, 승인 범위 밖 멤버에게 발신 방지를 시험했다. |
| 회의 모의 | 안건 분리, 독립 발신과 선행 답변 대기, 요청 ID 및 발신 앱·봇 확인, 실제 스레드 원문 대조, 한 차례 재질문, 모호한 결정·다른 스레드·다른 사용자의 결정 거부, 보류 후 재개, 재시작 및 중복 전송 방지를 시험했다. |
| 기록 인계 모의 | 결정 질문 메타데이터, 질문·결정 원문 위치와 변경 버전, 신원과 요청·버전에 맞는 모의 기록 회신, 유효한 Notion 링크를 원 스레드에 안내하는 동작을 시험했다. 저장 대기 중 결정이 수정됐을 때 이전 버전의 늦은 회신이 최신 기록 상태를 덮지 않는 점도 확인했다. |
| 자동 시험 | Python 19개가 통과했다. 새 회의 시험 11개와 기존 대화·모델 설정 시험 8개를 같은 역할 가상환경에서 실행했다. |
| 새 채널의 실제 검증 | 기존 앱의 `auth.test` 응답에 `groups:write`가 없어 앱 권한 변경 및 재승인을 요청했다. 새 채널·안건·결정의 실제 왕복과 변경된 작업자 재시작은 승인 대기다. |
| 참여 역할·실제 Notion | 현재 Project_Lead에서 실제 회의 수신과 자기 봇 회신까지 확인된 참여 역할은 없다. 확인한 Records_Coordinator 소스의 원문 조회는 지정 기록 채널에 한정되며 `회의록 <안건>`이 초기화 조건이다. 프로젝트 채널 인계와 실제 Notion 동일 페이지 갱신은 각 개발 채팅의 연결 시험에 남긴다. [인계 규격](SLACK.md#참여-에이전트와-기록-담당-연동) |

실제 회의 기능을 켤 때는 기존 앱에서 `groups:write`를 확인한다. 승인 범위, 권한 설정 위치와 채널 명령은 [Slack 운영 안내](SLACK.md#비공개-프로젝트-채널-착수)에 있다.

## 2026-11-28 · Sol 전환 및 협업 역할 점검

- [.codex/agents/project_lead.toml](../../.codex/agents/project_lead.toml)의 `model`을 `gpt-6.2-sol`로 바꿨다. 추론 수준은 `xhigh`다. Codex 등록과 Windows Slack 모델 실행기가 같은 TOML을 사용한다. [Slack 모델 실행기](codex_model.py)
- Windows PowerShell에서 `manage.ps1 Doctor-Codex`를 실행해 새 설정으로 실제 모델 답변을 받았다. 2시간 안에 가능한 발표용 차트를 우선 추천했고, 사용자 확정 전 결정 목록은 비어 있었다. [Project_Lead Python 시험](tests/test_project_lead.py) 8개가 통과했다. 이 점검에서 Slack 운영 작업자는 중지 상태였고, 실제 Slack 왕복과 모델 변경 후 데스크톱 이름 호출의 재실행은 미검증이다.
- 7개 역할의 운영지침, Codex 등록과 개발 채팅의 최근 실행 모델, 해당 역할의 Slack 또는 Codex·MCP 실행 경로, 프롬프트와 주요 입출력을 대조했다. 점검에서 확인한 수신 경로와 인계 입력·반환 항목을 [Project_Lead 운영지침](OPERATIONS.md#착수와-역할별-인계)에 추가했다. 실제 업무 수행과 연결 상태는 각 역할의 검증 기록을 따른다.
- 새 운영지침과 Sol · `xhigh`로 두 가상 인계 흐름을 시험했다. 채용 준비에서는 Position_Analyst의 분석, Project_Manager의 수치 확인, Project_Coach의 실행·검토, Application_Writer의 첨삭 순서를 제시했다. 공통 저장 기준에 의존한 기능은 Policy_Manager의 기준 검토 뒤 Agent_Builder의 설계로 이어지는 순서를 제시했다. 두 안건 모두 미확정 상태였으며 확정 결정 목록은 비어 있었다.

| 역할 | 저장소의 모델 설정 | 마지막 개발 채팅 실행 모델 | 확인한 실행 프롬프트·경로 |
| --- | --- | --- | --- |
| Project_Lead | Sol · `xhigh` 고정 | Sol · `xhigh` | [등록](../../.codex/agents/project_lead.toml)과 [Slack 모델 실행기](codex_model.py), 공통 운영지침, 최근 스레드와 확정 결정. |
| Agent_Builder | Slack CLI 기본값 | Astra · `xhigh` | 전용 Codex 설계 채팅과 Slack [실행기](../Agent_Builder/main.py), [설계 기준](../에이전트_설계기준.md)과 역할 운영지침. 독립 Codex 이름 등록은 없다. |
| Project_Manager | Codex 역할 상속, Python CLI 기본값 | Sol · `high` | [MCP](../Project_Manager/desktop_mcp.py), [대상 선택·자료 처리 프롬프트](../Project_Manager/codex_model.py), 저장 확정·Sheets 반영. |
| Position_Analyst | Codex 역할 상속, Slack CLI 기본값 | Sol · `high` | [Slack 모델 실행기](../Position_Analyst/codex_model.py)가 등록 프롬프트와 운영지침을 사용한다. 공고·경험 근거와 두 인계문을 반환한다. |
| Project_Coach | Codex 역할 상속, Slack CLI 기본값 | Sol · `high` | [코칭 모델 실행기](../Project_Coach/codex_model.py)의 운영지침, 시험 자료, 진행 상태와 검토 근거. |
| Application_Writer | Codex 역할 상속, Slack CLI 기본값 | Sol · `high` | [작성 모델 실행기](../Application_Writer/writer.py)의 운영지침, 같은 스레드 문항·버전·부분 첨삭, 본문 실측. |
| Policy_Manager | Sol · `high` 고정 | Sol · `high` | [등록 프롬프트](../../.codex/agents/policy_manager.toml)와 요청 시 [Python 검수기](../Policy_Manager/main.py). 공통 정책과 예외 승인 이력. |

표의 Sol과 Astra는 GPT-6.2 계열이다. 개발 채팅 열은 점검 시 읽은 각 채팅의 마지막 실행 로그이며, Slack CLI 기본값은 역할 실행기가 모델·추론 수준을 따로 지정하지 않는 경로를 뜻한다.

## 2026-11-28 · Slack 전용 앱과 실행기 초기 검증

| 단계 | 확인한 동작과 결과 |
| --- | --- |
| 앱 설치 | 운영 워크스페이스의 설치 전 앱 목록을 확인하고 `Project_Lead`를 생성했다. `chat:write`, `groups:history`, `groups:read`, `users:read`를 사용자가 승인한 뒤 설치했다. Slack 관리 화면에 `Installed App Settings`와 워크스페이스 재설치 버튼이 표시됐다. |
| 전용 채널 | 새 비공개 `#project-lead`에 전용 봇을 추가했다. Slack 멤버 API에서 채널 생성자와 전용 봇, 두 계정의 ID를 확인했다. 실제 앱·채널 링크와 봇 ID는 로컬 구축점검 파일에 기록했다. |
| Windows 실행 | 역할 전용 가상환경에 Python 3.13.13과 Slack SDK 3.48.0을 확인했다. PowerShell 5.1 가상 토큰 시험에서 DPAPI 저장·복구, Enter로 기존 값 유지, 숨김 실행, 중복 시작 방지, 중지·재시작과 다른 역할 PID 제외가 통과했다. |
| 모델 응답 | 실제 Windows Codex 로그인으로 `doctor-codex`를 실행했다. 역할 TOML의 `gpt-6.2-astra`·`xhigh`와 운영지침을 사용해 발표용 차트를 추천했고 사용자 확정 전 결정 목록은 비어 있었다. |
| 같은 스레드의 변경 결정 | 수신 이벤트와 Slack 전송을 모의 처리하고 실제 모델과 임시 SQLite를 연결했다. 첫 요청에서 통근 차트 1순위·사용자 직접 수행·4시간을 기록했다. 멘션 없는 후속 요청에서는 1순위와 담당을 유지하고 시간을 2시간으로 갱신했다. 가계부 후보는 두 회차 모두 확정 목록에서 제외됐다. |
| 자동 시험 | Project_Lead Python 시험 8개가 통과했다. 권한·중복·스레드 분리, 재시작과 모델 실패 후 확정 결정 유지, 오래된 일회성 본문 정리, 전송 결과 불명 시 복구를 확인했다. 최근 대화 범위를 지난 뒤에도 확정 결정과 중복 방지용 ID가 유지됐다. |
| 기존 역할 호환 | 공유 실행기의 잠금·Socket Mode 오류 문구를 실제 사용 역할에 맞게 일반화했다. 기존 Project_Coach 9개, Position_Analyst 17개, Agent_Builder 2개 Python 시험이 통과했다. |
| 실서비스 연결 | PowerShell 토큰 입력은 사용자 요청에 따라 보류했다. 운영 작업자는 중지 상태이고 실제 `Check`의 Socket Mode 인증, 운영 채널에서의 첫 요청·후속 답글 왕복은 미검증이다. |

### Slack 구축 파일

- [main.py](main.py), [slack_runtime.py](slack_runtime.py), [codex_model.py](codex_model.py), [storage.py](storage.py) — CLI 진입점, 앱·채널 식별과 스레드 처리, 모델 호출, 결정과 전송 상태 관리.
- [manage.ps1](manage.ps1), [requirements.txt](requirements.txt), [slack-manifest.json](slack-manifest.json) — Windows 운영, 전용 SDK 설치, Slack 앱 구성. `.runtime/slack-defaults.json`에는 `Secrets`에서 사용할 실제 설치 ID를 로컬 기본값으로 기록했다.
- [README.md](README.md), [OPERATIONS.md](OPERATIONS.md), [SLACK.md](SLACK.md), [VERIFICATION.md](VERIFICATION.md) — 두 대화 입구의 역할 지침, 설치·운영 및 검증 결과.
- [Python 시험](tests/test_project_lead.py), [PowerShell 시험](tests/test_manage.ps1) — 모의 Slack·모델 처리와 Windows 작업자·토큰 처리.
- [코치 Slack 실행기](../Project_Coach/slack_runtime.py), [포지션 분석 Slack 실행기](../Position_Analyst/slack_runtime.py) — 공유 함수의 역할별 오류 안내.

## 환경과 모델

2026-11-28 KST, Windows Codex 데스크톱의 로컬 작업공간 `AI_Agent`에서 확인했다.

- 등록 전 설치된 `codex-cli 0.171.0-alpha.13.2`에서 읽기 전용 새 세션을 실행했다. 실행 헤더에 `model: gpt-6.2-astra`, `reasoning effort: xhigh`가 표시됐고 요청한 `MODEL_OK`가 반환됐다.
- 등록 후 아래 데스크톱 채팅 두 개의 하위 세션 로그에서 `agent_role=project_lead`, `agent_nickname=Project_Lead`, 실행 모델 `gpt-6.2-astra`, 추론 수준 `xhigh`를 확인했다. 두 하위 세션이 운영지침을 읽고 답변했다.

## 이름 호출과 AI_Agent 기능 우선순위

- 새 채팅 `시험 페이지`에서 `project_lead`를 명시했다. 하위 세션 `시험 페이지`이 실행됐다.
- 2주간 12건 중 8건의 입력 누락, 가용 6시간, 비용 0원을 근거로 Codex 인계 흐름 한 개의 3시간 시험을 제안했다. 수요와 토큰이 미확정인 Slack 진입, 당장 경로 이동이 없고 최소 8시간이 필요한 구조 검사 자동화는 보류 권고했다.
- 사용자 직접 시험의 설계·검토는 Project_Coach, 새 기능이 필요해질 때 공용 필드·저장 위치는 Policy_Manager, 기준 결정 후 기능 설계는 Agent_Builder 순으로 제안했다.

## 자연어 라우팅과 개인 프로젝트 우선순위

- 별도 새 채팅 `시험 페이지`에서 에이전트 이름 없이 개인 프로젝트의 우선순위를 물었다. 하위 세션 `시험 페이지`가 실행됐다.
- 4일 뒤 발표, 가용 4시간, 기존 공개 자료를 근거로 통근시간 시각화에 구현 3시간과 시연 1시간을 제안했다. 마감이 없고 CSV 범위와 최소 8시간이 필요한 가계부 웹앱은 발표 이후 재검토로 제안했다. 사용자 직접 구현과 결과 검토를 지원할 Project_Coach를 후속 담당으로 선택했다.

## 같은 안건의 착수·제약 변경·인계·결과 검토

AI_Agent 기능 우선순위 채팅을 이어 갔다. Codex가 동일한 Project_Lead 하위 세션에 후속 안건을 전달한 기록을 확인했다.

- 착수 확정 후 기존 인계 흐름 한 개의 누락 입력과 완전 입력을 사용자가 직접 시험하는 계획, 사례별 통과 기준과 당장 할 일을 반환했다. 이 회차 답변의 결정 기록에 제안과 미결 사항도 들어가 있어 운영지침과 호출 설정에 확정 항목만 별도 기록하도록 명시했다. 상위 라우팅에는 해당 기록을 사용자 답변으로 전달하는 항목을 추가했다.
- 가용 시간 6시간에서 2시간으로 축소, 화면 녹화 제외, 작은 누락 항목 표시 기능의 필요성 확정을 전달했다. 기존 1순위와 한 흐름의 두 시험은 유지했다. Project_Coach에는 사용자 시험 절차와 결과 검토, Policy_Manager에는 필수 필드·판정·보관 위치와 예외, Agent_Builder에는 공통 기준 결정 후 구현할 동작과 두 예시를 담은 설계안을 요청하는 초안을 각각 반환했다. 세 초안은 읽을 자료와 반환 기준을 포함했다.
- 가상 회신을 전달하자 두 시험의 관찰이 끝났음을 확인하고, `근거 위치`를 특정하지 못한 누락본은 미통과, 질문 없이 착수한 완전본은 통과로 판단했다. 한 흐름·채팅 보관과 여러 흐름·공용 저장소의 근거와 추가 작업을 비교한 뒤 앞의 안을 추천했다. 적용 기준을 선택하는 질문은 하나였고, 확정 결정 기록에는 앞서 승인된 항목만 유지했다. 새 기능의 두 입력에 대한 검증은 구현 이후로 남겼다.

## 확정 결정 기록의 재시험

- 기록 형식을 지정하지 않은 새 데스크톱 채팅 `시험 페이지`에서 확정한 통근시간 차트와 검토 중인 가계부 앱을 함께 입력했다. 첫 답변에서 장기 후보도 `확정 결정 기록`에 들어갔다. 루트 라우팅과 호출 정의에 후보를 본문에 두도록 명시하고 운영지침에 확정 및 후보의 처리 예를 추가했다.
- 수정 후 동일 요청을 새 데스크톱 채팅에서 다시 실행했다. 하위 세션의 `project_lead`, `Project_Lead`, `gpt-6.2-astra`, `xhigh` 및 운영지침 읽기를 확인했다. 하위 세션과 사용자 답변의 `확정 결정 기록` 모두 승인된 통근시간 차트, 직접 실행, 2시간·0원만 담았고 가계부 앱은 본문에서 검토 중인 후보로 다뤘다.
- 보조 CLI 읽기 전용 시험에서 `--ephemeral` 사용 시 첫 하위 호출에 상위 세션의 저장 기록이 없다는 오류가 발생했다. 일반 CLI 세션에서는 이름 호출이 완료됐지만 두 CLI 시험 모두 해당 실행 환경에서 로컬 운영지침 읽기까지는 확인되지 않았다. 데스크톱 채팅에서 하위 세션이 로컬 운영지침을 읽은 결과를 검증에 사용했다.

## 검증 범위

- 실제 Codex 호출, 가상 안건의 인계 초안 및 회신 검토까지 시험했다. 운영 개발 채팅의 실제 인계 왕복, 운영 프로젝트 등록 및 실제 기능 구현은 미검증이다.
- 이 절은 Codex 채팅으로 시작한 초기 구축의 기록이다. Slack 추가 구축 결과는 문서 맨 위에 있다.

## 변경 경로

| 경로 | 변경 내용 |
| --- | --- |
| [AGENTS.md](../../AGENTS.md) | 프로젝트 방향, 우선순위 및 역할 간 조율의 새 라우팅을 추가했다. |
| [.codex/agents/project_lead.toml](../../.codex/agents/project_lead.toml) | 호출명, 표시 이름, 모델·추론 수준과 운영지침 진입점을 등록했다. |
| [Agent/Project_Lead/README.md](README.md) | 이름 호출·자연어·후속 요청 예시와 사용 범위를 안내한다. |
| [Agent/Project_Lead/OPERATIONS.md](OPERATIONS.md) | 비교와 결정, 역할별 인계, 결과 검토와 채팅 기록 범위를 정의한다. |
| [Agent/Project_Lead/VERIFICATION.md](VERIFICATION.md) | 실제 실행 증거, 가상 사례와 미검증 범위를 기록한다. |
