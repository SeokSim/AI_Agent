# Records_Coordinator

Records_Coordinator는 다른 역할의 코드 변경 통지를 `#code-history`에서 받고, 프로젝트 결정은 승인된 원래 회의 스레드에서 받습니다. 변경은 격리된 Git 공간에서 검토 브랜치에 반영하고 전용 Google Sheets에 기록합니다. 회의록은 역할별 문서와 Slack의 논의·사용자 결정을 대조해 Notion에 작성하며, 수정 결정도 같은 페이지에 갱신합니다.

전용 채널 `#agent-records`는 현재 작업자의 시작 검사와 전용 조회 명령에 연결돼 있습니다. 이 채널을 보관하려면 시작 검사를 새 경로에 맞춘 후 코드 변경과 회의 기록이 모두 재연결되는지 확인합니다.

- 운영 및 승인 기준과 발신 계약은 [OPERATIONS.md](OPERATIONS.md)에 있습니다.
- Slack 앱 등록과 Windows 작업자 연결은 [SLACK.md](SLACK.md)를 따릅니다.
- 실제 연결과 시험 결과는 [VERIFICATION.md](VERIFICATION.md)에 있습니다.
- Codex 호출명은 `records_coordinator`입니다. Codex 호출 지침과 Slack 기록용 모델은 [OPERATIONS.md](OPERATIONS.md)를 읽습니다. 연결·호출 검증 범위는 [VERIFICATION.md](VERIFICATION.md)를 확인합니다.

## Windows 실행

모든 명령은 AI_Agent 루트에서 실행합니다. Python 3.11 이상, Git for Windows, ChatGPT로 로그인한 Codex CLI가 필요합니다.

```powershell
.\Agent\Records_Coordinator\manage.ps1 -Action Install
# 첫 배치에서 settings.toml이 없으면 settings.example.toml을 복사해 연결 대상을 채웁니다.
.\Agent\Records_Coordinator\manage.ps1 -Action Secrets
.\Agent\Records_Coordinator\manage.ps1 -Action Check
.\Agent\Records_Coordinator\manage.ps1 -Action Start
.\Agent\Records_Coordinator\manage.ps1 -Action Status
```

`Logs`에서 최근 진단, `Stop`에서 진행 중 요청이 끝난 뒤 종료, `Restart`에서 종료 후 다시 시작을 요청합니다. DB와 회전 로그는 역할 폴더의 `.runtime/state.sqlite3`와 `.runtime/agent.log`에 있습니다. 시작 후 로그의 Socket Mode 확인과 Slack 실사용을 함께 점검합니다.

전용 비공개 채널에서 공용 읽기·문서 도구만 먼저 실행할 때는 [공용 도구 모드](SLACK.md#공용-도구만-먼저-실행하는-경우)를 사용합니다. `Install`은 `requirements.txt`에서 텍스트 PDF 읽기에 필요한 `pypdf`도 설치합니다.

전용 시트의 `변경 이력` 탭 A1:F1은 `변경일시(KST)`, `담당 에이전트`, `변경 내용`, `기록 상태`, `커밋 또는 Slack 원문`, `변경 ID`입니다. F열은 재조회에 쓰며 숨겨도 됩니다. 행 이동과 내용 편집은 작업자가 멈춘 상태에서 진행합니다.

## Slack 사용

아래 기록 명령은 공식 기록 모드의 지정 비공개 채널에서 사용합니다. 기본 채널명은 `#agent-records`입니다. `회의록 <안건>`으로 먼저 시작한 스레드에서 등록된 Project_Lead의 질문과 지정 사용자의 답변을 기록합니다. 별도 프로젝트 채널의 자동 회의록 인계는 [현재 지원 범위](SLACK.md#공식-기록이-처리되는-채널)를 확인합니다.

| 입력 | 작동 |
| --- | --- |
| `상태 <변경 ID>` | 등록한 안건의 마지막 상태 조회 |
| `재시도 <변경 ID>` | 원래 스레드에서 대기 단계 이어가기 |
| `승인 <변경 ID> <코드>` | 원래 스레드에서 표시된 변경 버전 승인 |
| `회의록 <안건>` | 요청한 스레드의 첫 회의록 작성. 시험 안건은 제목에 `[시험]` 포함 |
| `회의록 갱신`, `회의록 상태`, `회의록 재시도` | 같은 안건의 원문 다시 대조, 상태 확인, 대기 단계 재개 |
| `결정 <질문 ID> <답변>` | 복수 질문 중 답할 대상 지정 또는 이미 확정한 결정 변경 |

열린 결정 질문이 하나면 지정 사용자의 보통 답글도 처리합니다. 전송 응답이 유실된 경우 스레드에 해당 답글이 없음을 확인하고 `답글 미전송 확인`을 보내면 답글을 다시 조회한 뒤 재개합니다. Notion 생성 응답이 유실된 경우 지정 영역에 페이지가 없음을 확인한 뒤 `회의록 미생성 확인`을 보냅니다.

```powershell
.\Agent\Records_Coordinator\.venv\Scripts\python.exe -X utf8 -m unittest discover -s Agent/Records_Coordinator/tests -v
```
