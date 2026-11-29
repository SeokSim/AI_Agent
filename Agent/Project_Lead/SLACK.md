# Project_Lead Slack 운영 안내

`Project_Lead`는 Windows에서 Socket Mode로 전용 비공개 채널 `#project-lead`의 메시지를 받는다. 앱 설치·멤버십과 실제 연결 시험의 마지막 확인 단계는 [검증 기록](VERIFICATION.md)에 있다. 모델과 추론 수준은 [Codex 호출 설정](../../.codex/agents/project_lead.toml)에서 읽는다.

## 연결 준비

1. 작업공간 루트에서 `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Agent\Project_Lead\manage.ps1 Install`을 실행하면 Python 3.11 이상으로 역할 전용 가상환경을 준비한다. `Doctor-Codex`는 같은 Windows 계정의 ChatGPT 로그인과 실제 기획 답변을 확인한다.
2. Slack 앱을 다른 워크스페이스에 새로 배치할 때는 [앱 관리](https://api.slack.com/apps)에서 [매니페스트](slack-manifest.json)로 전용 앱을 만들고 설치한다. 설치한 앱을 비공개 `#project-lead`에 추가한다. 비공개 채널 이벤트 `message.groups`와 Socket Mode를 사용한다. [Slack Socket Mode 안내](https://docs.slack.dev/apis/events-api/using-socket-mode/)
3. 워크스페이스·앱·채널·사용자 ID는 로컬 `settings.toml`의 `[slack]`에서 관리한다. 새 환경은 [설정 예시](settings.example.toml)를 복사해 실제 ID를 채운다. 로컬 PowerShell의 `Secrets` 숨김 입력 두 칸에는 **OAuth & Permissions**의 Bot User OAuth Token(`xoxb-`)과 **Basic Information → App-Level Tokens**에서 `connections:write`로 발급한 토큰(`xapp-`)을 차례로 넣는다. Enter로 기존 값을 유지한다. 토큰은 해당 Windows 사용자의 DPAPI로 보호된다.
4. `Check`는 실제 앱·봇·워크스페이스·멤버십·Socket Mode와 Codex 로그인을 점검한다. 성공하면 `Start` 후 `Logs`에서 `Socket Mode 연결 완료`를 확인한다.

```powershell
.\Agent\Project_Lead\manage.ps1 Secrets
.\Agent\Project_Lead\manage.ps1 Check
.\Agent\Project_Lead\manage.ps1 Start
.\Agent\Project_Lead\manage.ps1 Logs
```

## 안건을 논의하는 방법

비공개 프로젝트의 참여 명단을 확정하면 리드가 연결을 확인하고 첫 업무를 배정한다. 사용자가 다시 역할을 멘션할 필요는 없다. 예를 들어 분석 결과를 바탕으로 문서를 작성하는 안건에서는 분석 담당이 근거와 의견을 Notion에 남긴 뒤 작성 담당이 해당 본문과 지정 원본을 읽는다. 회사 양식을 새 Google Docs로 작성할 때는 착수 요청에 사용할 Word 원본과 결과를 저장할 Drive 폴더를 명시한다. 작성 담당은 저장 위치와 본문을 다시 확인한 뒤 검토본 링크를 공유한다. 최종 검토와 제출은 사용자가 맡는다.

지정 사용자가 채널에 `이번 주 4시간으로 통근 데이터 발표와 가계부 중 무엇을 먼저 할지 추천해 줘.`라고 보낸다. 봇의 답장이 달린 같은 스레드에 `발표부터 시작할게. 가용 시간은 2시간으로 변경할게.`라고 답한다. 멘션 없이도 이어진다. `진행 상황`은 해당 스레드의 확정 결정 기록을 보여 준다. 새 안건은 새 채널 메시지로 시작한다.

전용 채널에서 `도구 읽기`로 자료를 읽은 뒤, 같은 스레드에서 멘션 없이 답하면 된다. 예를 들어 리드가 두 완료 기준을 비교했다면 “두 번째 기준으로 잡자”라고 이어갈 수 있다. 일반 기획 모델에는 같은 스레드의 최근 대화 최대 6회와 확정 결정이 전달된다. 첨부만 확인할 때는 파일과 함께 `자료 읽기`를 보낸다. [공용 문서 도구](../Common/WORKSPACE_TOOLS.md)

리드는 `도구 읽기`와 일반 기획 메시지를 받으면 해당 스레드에 `[접수]` 안내를 보낸다. 원래 입력으로 가는 링크와 함께, 자료 조회에서는 읽고 정리할 일, 상태 조회에서는 확인할 결정, 일반 기획에서는 기존 결정을 바탕으로 검토할 일을 한 문장으로 알린다. 검토 결과나 자료를 읽지 못한 이유는 별도 답글로 알린다. 같은 스레드의 앞선 답글이 전송 거절 또는 게시 확인 대기 상태이면 접수 안내에 대기 사유를 표시한다. Slack이 같은 이벤트를 다시 보내도 같은 요청으로 처리한다.

모델이 제안한 다른 역할의 인계문은 스레드 답글에서 검토한다. Windows의 `.runtime/state.sqlite3`는 스레드별 확정 결정과 중복 방지용 수신 ID를 유지한다. 게시가 확인된 전송 대기의 본문은 비우며, 최근 6회를 지난 대화 원문도 전송이 확인되면 비운다. 전송 결과를 확인해야 하는 답글은 복구할 수 있도록 보관한다.

## 재시작과 전송 복구

`Status`로 작업자와 답글 대기를 확인한다. `Stop`은 진행 중인 요청이 끝나면 작업자를 중지하고 `Restart`는 중지 후 다시 시작한다. `Status`의 `delivery_issues`에 항목이 있으면 실제 Slack 스레드를 먼저 확인한다. 이미 게시된 경우에는 게시된 답글의 타임스탬프를, 미게시를 확인한 경우에는 재전송 여부를 지정한다. 아래 `<번호>`와 `<타임스탬프>`는 실제 값으로 바꾼다.

```powershell
.\Agent\Project_Lead\manage.ps1 Stop
.\Agent\Project_Lead\manage.ps1 Resolve -PostId <번호> -SentTs <타임스탬프>
# 미게시를 확인한 경우 위 Resolve 명령 대신 사용
.\Agent\Project_Lead\manage.ps1 Resolve -PostId <번호> -ConfirmedAbsent
.\Agent\Project_Lead\manage.ps1 Start
```

### 여러 개발 채팅이 한 오류를 고칠 때

같은 파일을 두 채팅에서 수정하고 있다면 Project_Lead가 운영에 들어간 버전과 각 채팅의 수정 내용을 대조하고, 해당 파일을 합칠 담당자를 한 명 정한다. 승인 기능에서는 Records_Coordinator가 클릭·댓글 수신과 기록 복구를, Project_Lead가 배포 시 승인 증빙 대조를 맡는다. Agent_Builder는 두 역할이 사용할 동일한 버전에서 오류를 재현하고 수정 결과를 검토한다. 운영 폴더 반영과 재시작은 합의한 담당자 한 명이 수행한다.

오류를 알릴 때는 마지막으로 성공한 단계, 남은 작업과 담당, 자동 재시도 여부를 원래 스레드에 적는다. 사용자의 판단이나 실제 클릭이 필요하면 해당 버전의 안내로 바로 가는 링크와 필요한 행동을 함께 보낸다. 재개할 때는 기존 커밋·시트 행·Notion 이력을 조회해 미완료 단계부터 처리한다. 서로 의존하는 변경을 순서대로 기록할 때는 첫 변경만 적용된 상태에서도 기존 시험이 통과하는지 확인한다.

## 비공개 프로젝트 채널 착수

`#전체-회의`에서는 8개 역할 중 필요한 앱을 멘션한다. `#정책-기준`에서는 Project_Lead, Policy_Manager, Agent_Builder, Project_Manager가 같은 방식으로 논의한다. Slack에서 역할을 선택해 실제 멘션을 넣으면 해당 앱이 같은 스레드에 의견을 올린다. 새 안건은 채널에 새 메시지로 연다.

회의 중 자료 검토를 맡기면 담당 앱이 같은 스레드에 결과를 다시 올린다. Notion의 안건 페이지에서 전체 근거와 역할별 의견을 읽을 수 있다. “그럼 회의를 마치자”라고 하면 Project_Lead가 작성 중인 자료를 기다려 회의 정리를 갱신한다. [회의 자료와 결과 공유](../Common/MEETING_WORKFLOW.md)

새 프로젝트는 `#project-lead`에서 목표를 논의한 스레드에 “이제 회의를 시작하자”라고 요청한다. Lead가 제안한 최신 명단을 살펴보고 그 명단으로 진행하겠다고 답하면 된다. 승인 뒤 Lead가 채널과 초대를 처리한다. 새 명단에 대한 질문이나 수정 의견은 논의로 이어간다. 정식 결정과 변경 이력까지 기록할 때는 초대 제안에 Records_Coordinator를 포함한다.

상설 채널 설정은 Windows의 `Agent/Common/.runtime/meeting_channels.json`에 보관한다. `team_id`와 `user_id`는 워크스페이스와 지정 사용자를, `roles`는 영문 역할별 기존 앱의 `app_id`, `bot_id`, `bot_user_id`를 담는다. `channels`는 실제 비공개 채널 ID와 그 채널의 역할 명단을 연결한다. 다른 Windows 환경으로 복구할 때는 해당 설치의 앱·채널과 명단이 일치하는지 확인한다. 신규 프로젝트의 승인·참여 상태는 Lead의 기존 로컬 상태에 저장되며, 프로젝트마다 상설 채널 설정을 편집할 필요가 없다.

지정 사용자가 ChatGPT에서 보낸 회의 요청을 받는 설치에서는 같은 로컬 설정의 `chatgpt_review.channel_id`에 비공개 **#전체-회의**를, `chatgpt_review.app_id`에 Slack이 확인한 ChatGPT 설치의 앱 ID를 지정한다. 이 경로에서는 실제 Project_Lead 멘션이 있는 일반 회의 요청을 받는다. 담당 역할은 Lead의 호출을 받은 뒤 원래 스레드에서 결과를 공유한다. 승인된 과거 댓글을 이어서 처리할 때는 그 댓글의 원래 스레드와 게시 시각으로 접수 이력을 확인한다.

기존 구조화된 착수 형식도 지원한다. 예시 ID는 실제 프로젝트 ID로 바꾼다.

```text
프로젝트 제안 PRJ-42 project-demo
목적: 신규 입력 절차의 검증 범위를 결정한다.
범위: 이번 주에 가상 자료 한 건만 사용한다.
역할: Project_Coach, Policy_Manager, Records_Coordinator
```

기본 초대 사용자는 지정 사용자다. 추가로 승인할 사용자는 `사용자:` 줄에 Slack 멤버 ID를 넣는다. 이미 만든 채널을 연결하려면 `기존채널:` 줄에 ID를 넣는다. 같은 스레드에서 봇이 제시한 `프로젝트 승인 <프로젝트 ID> <승인 코드>`를 보내면 그 범위로 착수한다.

착수 승인 전에는 제안의 원래 스레드에 `프로젝트 보류 <프로젝트 ID>`를 보내 보류를 기록할 수 있다. 해당 프로젝트의 기존 제안에 발급된 승인 코드는 보류 이후 사용할 수 없다. 착수를 다시 논의할 때는 새 제안을 올린다.

채널과 역할의 기존 연결을 다시 쓰고, 중복 승인에서는 기존 채널을 안내한다. 일부 초대만 실패하면 권한이나 멤버 식별 문제를 해결한 뒤 원래 승인 스레드에 `프로젝트 재시도 <프로젝트 ID>`를 보낸다. 연결이 불명확하면 해당 채널의 소유와 멤버를 확인한 뒤 `프로젝트 채널 확인 <프로젝트 ID> <채널 ID>`로 지정한다. 생성 응답을 잃고 채널 목록에서도 연결을 확인하지 못한 경우에는 실제 미생성을 확인하고 `프로젝트 미생성 확인 <프로젝트 ID>`를 보낸다.

기존 Project_Lead 앱의 **OAuth & Permissions → Scopes → Bot Token Scopes**에서 비공개 채널 생성·초대 권한 `groups:write`를 확인한다. 권한이 빠져 있으면 해당 범위를 승인받아 기존 앱에 추가하고 **Reinstall to Workspace**에서 권한 변경을 승인한다. 기존 자격 증명에 권한이 반영됐는지 확인한 뒤 Windows 운영 명령을 사용한다. 이미 설치된 역할 앱은 앱·봇 ID를 검증해 채널에 초대한다. [비공개 채널 생성](https://docs.slack.dev/reference/methods/conversations.create/) · [멤버 초대](https://docs.slack.dev/reference/methods/conversations.invite/)

## 회의와 결정 명령

프로젝트 채널에서 `회의 <안건 제목>`으로 시작하는 새 메시지를 보내면 그 스레드에서 회의가 진행된다. `질문:`을 생략한 역할에는 목표와 결정 범위를 참고해 역할별 기본 질문을 사용한다. 질문을 직접 지정할 때는 마지막 열에 선행 역할을 쉼표로 지정할 수 있다.

```text
회의 첫 검증 범위
목표: 2시간에 가능한 검증 범위를 선택한다.
결정: 검증할 흐름 수
제약: 가용 2시간
자료: 같은 스레드의 가상 입력 비교표
사전자료: https://www.notion.so/example-page | DEMO-v1
역할: Project_Coach, Policy_Manager
질문: Project_Coach | 두 사례를 검증할 최소 시간은? | 가상 입력 비교표 | 2시간 | 실행안과 완료 기준
질문: Policy_Manager | 선택한 범위의 공용 예외는? | 코치 결과와 가상 입력 비교표 | 이번 회의 범위 | 적용 기준과 예외 | Project_Coach
선택지: 한 흐름 | 두 흐름 | 보류
```

- `회의 상태`에서 역할 호출·회신과 기록 인계 상태를 확인한다. 대기 중인 역할을 남겨 두고 현재 근거로 결정 질문을 받으려면 `회의 종합`을 보낸다.
- `사전자료:`는 선택 항목이다. Notion 페이지와 본문의 `자료 버전 · <버전>` 줄을 지정한다. 본문 접근 또는 버전 확인에 실패하면 해당 안건의 진행을 멈춘다. 권한이나 버전 표기를 확인한 뒤 지정 사용자가 `자료 재확인`을 보낸다. 같은 페이지의 자료 버전을 갱신했다면 기존 스레드에서 `수정 <질문 ID> <새 결정 항목>`과 새 줄의 `사전자료: <같은 Notion 페이지 링크> | <새 버전>`을 보낸다. Project_Lead는 새 본문과 버전을 확인한 뒤 새 질문을 올리고 이전 역할 회신에 사용한 버전을 표시한다. 다른 페이지로 바꿀 때는 새 안건을 연다.
- `결정 <질문 ID> A` 또는 `결정 <질문 ID> 직접 <구체적인 확정 내용>` 명령 전체를 같은 Slack 스레드의 일반 텍스트 댓글로 보낸다. 코드 서식이나 선택지 글자만 사용하면 봇이 형식을 다시 안내한다. `보류 <질문 ID>`, `재개 <질문 ID>`, `수정 <질문 ID> <새 결정 항목>`도 같은 스레드에서 처리한다. 수정 메시지의 새 줄에 `선택지:`를 넣으면 선택지를 바꿀 수 있다.
- 전송 결과를 알 수 없으면 실행기가 같은 스레드에서 역할의 발신 메타데이터를 다시 찾는다. 미게시임을 Slack에서 확인한 뒤 `회의 발신 미게시 확인 <전송 ID>`으로 해당 발신을 재시도할 수 있다.

## 참여 에이전트와 기록 담당 연동

현재 연동 상태는 [검증 기록](VERIFICATION.md)에 있다. 로컬 `settings.toml`의 `[meeting_roles.<영문 역할명>]`에 기존 설치의 `app_id`, `bot_id`, `bot_user_id`를 설정한다. 승인된 프로젝트로 제한할 때는 `projects`에 프로젝트 ID를 넣는다. Project_Coach에는 동일 프로젝트 ID와 채널 ID를 설정한다. 실제 발신과 인증된 답글을 기준으로 연결 시험 결과를 기록한다. [Project_Coach 수신 절차](../Project_Coach/SLACK.md#project_lead-회의에서-자동-회신)

Slack 메타데이터 수신은 `metadata.message:read`와 `message_metadata_posted` 이벤트를 사용한다. 매니페스트의 `metadata_subscriptions`에서 수신할 상대 앱 ID와 이벤트 이름만 지정한다. Lead는 채널 메시지와 메타데이터 이벤트 양쪽의 발신자를 검증한다. 메타데이터 이벤트로 수신할 때는 원문을 같은 채널·스레드에서 다시 확인한다. [Slack 메시지 메타데이터](https://docs.slack.dev/messaging/message-metadata/) · [이벤트 예시](https://docs.slack.dev/reference/events/message_metadata_posted/)

공용 사전 자료가 지정된 요청에는 `pre_read`의 `url`, `page_id`, `version`이 추가된다. 참여 역할은 지정 페이지의 본문과 버전을 읽은 뒤 회신에 `pre_read_version`, `pre_read_quote`를 넣는다. 인용에는 본문에 실제로 있는 8~500자의 근거를 사용한다. 이 필드나 근거가 틀린 회신은 근거 확인 대기로 남는다. 기록 인계에도 동일한 `pre_read` 식별자를 포함한다. [공통 회의 절차](../Common/MEETING_WORKFLOW.md)

### Project_Coach 개발 채팅에 전달할 요청문

```text
Project_Lead가 승인된 비공개 프로젝트 채널에서 회의에 Project_Coach를 호출할 수 있게 기존 Slack 실행기를 연결해 주세요. 기존 전용 앱과 토큰을 사용하고 기존 코칭 채널의 동작을 유지해 주세요. 승인된 팀·채널·참여자 목록과 등록된 Project_Lead의 app_id·bot_id를 대조하고, Slack 본문에 당사자 이름만 적힌 메시지는 호출로 사용하지 않습니다.

수신 이벤트 이름은 lead_meeting_role_request_v1입니다. Slack의 실제 발신 app_id와 bot_id, team_id, channel과 실제 원문 thread_ts를 확인합니다. 원문 메타데이터의 recipient_app_id가 자기 앱이고 role이 Project_Coach인 요청만 처리합니다. 비공개 채널에 양쪽 봇이 참가하고 스레드 접근이 확인된 상태에서만 켭니다.

요청 event_payload 예시
{"project_id":"PRJ-42","agenda_id":"M-CEXAMPLE-1800000000000001","request_id":"R-demo","thread_ts":"1800000000.000001","role":"Project_Coach","sender_role":"Project_Lead","recipient_app_id":"ACOACH","agenda_url":"<안건 원문의 Slack permalink>","question":"2시간에 할 수 있는 최소 검증은?","sources":"안건 스레드에 제시한 가상 비교표","constraints":"2시간, 가상 자료","expected":"실행안과 완료 기준","depends_on":[],"round":1}

기존 역할의 판단 규칙과 사용자 직접 실행 원칙을 따른 답글을 같은 스레드에 자기 봇으로 게시합니다. event_type은 lead_meeting_role_reply_v1입니다. project_id·agenda_id·request_id·thread_ts·role을 원 요청대로 쓰고 conclusion·evidence·disagreement·impact를 보냅니다. 해당 이견이 없으면 disagreement에 "없음"을 씁니다.

회신 event_payload 예시
{"project_id":"PRJ-42","agenda_id":"M-CEXAMPLE-1800000000000001","request_id":"R-demo","thread_ts":"1800000000.000001","role":"Project_Coach","conclusion":"한 흐름을 검증한다.","evidence":"가상 비교표 1행","disagreement":"없음","impact":"2시간 안에 실행과 결과 검토가 가능하다."}

처리는 팀·채널·스레드·안건·요청 ID를 영속 식별자로 삼습니다. 이벤트 재전달·재시작·답글 전송 응답 유실에서 중복 답글을 막고, 같은 역할의 별도 재질문은 새 request_id로 처리합니다. 실제 시험에서는 승인된 테스트 채널의 한 스레드에서 Lead가 보낸 요청과 Project_Coach 본인 봇의 회신을 한 번씩 확인합니다. 다른 발신자·수신 앱·스레드·중복 요청은 실행되지 않는지 모의 시험합니다. 검증한 발신·회신 링크와 권한 또는 운영 대기 항목을 Project_Lead 개발 채팅에 돌려주세요.
```

### Records_Coordinator 개발 채팅에 전달할 규격

현재 운영에서는 기록 봇이 초대된 프로젝트의 원래 안건 스레드로 `lead_meeting_record_request_v1`을 보낸다. 기록 봇이 그 스레드에서 질문과 지정 사용자의 결정을 대조한다. `회의록 <안건>`으로 먼저 시작하는 절차는 옛 전용 채널을 유지하는 환경의 수동 기록에만 적용한다. Lead의 논리 질문 규격은 `records.meeting.question/v1`이다. Slack에서 사용하는 이벤트 이름은 최신 기록 담당 규격과 동일한 `records_meeting_question_v1`이다. `event_payload.schema`에는 논리 규격 ID, `id`에는 질문 ID, `thread_ts`에는 상위 메시지 시각, `question`에는 실제 본문에 포함된 질문을 담는다. [기록 운영지침](../Records_Coordinator/OPERATIONS.md) · [기록 질문 검증](../Records_Coordinator/meetings.py) · [기록 채널과 시작 조건](../Records_Coordinator/slack_runtime.py)

같은 작업공간의 정식 기록 모드에서 `Records_Coordinator`를 착수 제안의 `역할:`에 포함한다. 지정 사용자의 승인과 기존 기록 봇의 비공개 채널 멤버십을 확인하면, 기록 담당은 그 프로젝트의 로컬 승인 상태를 읽어 연결한다. `meeting_roles.Records_Coordinator`는 이미 설치된 기록 봇의 신원을 고정하고, 프로젝트 지정 목록을 생략하면 해당 역할의 초대가 명시적으로 승인된 프로젝트에서 발신할 수 있다. 기존 프로젝트에 역할을 추가하려면 `프로젝트 제안`에 정확한 `기존채널:` ID와 기존·추가 역할 전체를 명시하여 새 승인 코드를 받는다.

`lead_meeting_record_request_v1`의 필드는 `role`, `sender_role`, `recipient_app_id`, `request_id`, `project_id`, `agenda_id`, `channel_id`, `thread_ts`, `thread_url`, `question_id`, `question_url`, `decision_url`, `decision_text`, `decision_version`이다. 기록 담당은 실제 발신 Lead 앱·봇, 채널·질문과 지정 사용자의 원문을 대조한다. 선택지 문자로 답했다면 해당 질문 당시 게시된 선택지와 비교한다.

회의록 식별에는 승인된 채널·스레드를 사용하고 결정 버전은 Sheets 변경 ID에 포함한다. 새 버전은 같은 Notion 페이지에 반영한다. 회신은 같은 원문 스레드에 기록 담당 봇으로 올린다. `lead_meeting_record_reply_v1`의 필드는 `role=Records_Coordinator`, `project_id`, `agenda_id`, `request_id`, `thread_ts`, `question_id`, `decision_version`, `status=saved|pending|needs_review`이며 저장을 확인하면 `notion_url`과 `sheet_row`를 포함한다.
