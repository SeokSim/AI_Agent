# Records_Coordinator

Records_Coordinator는 다른 역할의 코드 변경 통지를 `#code-history`에서 받고, 프로젝트 결정은 승인된 원래 회의 스레드에서 받습니다. 변경은 격리된 Git 공간에서 검토 브랜치에 반영하고 전용 Google Sheets에 기록합니다. 회의록은 역할별 문서와 Slack의 논의·사용자 결정을 대조해 Notion에 작성하며, 수정 결정도 같은 페이지에 갱신합니다.

기존 전용 채널 `#agent-records`는 삭제했습니다. 현재 작업자는 시작할 때 비공개 `#code-history`의 발신 앱과 멤버를 확인합니다. 옛 채널 ID는 기존 로컬 기록을 식별하는 데 사용합니다.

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

현재 운영은 공식 기록 모드입니다. 별도 환경에서 전용 채널을 유지하며 문서 도구만 실행할 때의 절차는 [공용 도구 모드](SLACK.md#공용-도구만-먼저-실행하는-경우)에 있습니다.

전용 시트의 `변경 이력` 탭 A1:F1은 `변경일시(KST)`, `담당 에이전트`, `변경 내용`, `기록 상태`, `커밋 또는 Slack 원문`, `변경 ID`입니다. F열은 재조회에 쓰며 숨겨도 됩니다. 행 이동과 내용 편집은 작업자가 멈춘 상태에서 진행합니다.

## Slack 사용

`#code-history`에서는 해당 변경을 올린 봇의 **원래 통지 스레드**에서 아래 세 명령을 사용합니다.

| 입력 | 작동 |
| --- | --- |
| `상태 <변경 ID>` | 등록한 안건의 마지막 상태 조회 |
| `재시도 <변경 ID>` | 원래 스레드에서 대기 단계 이어가기 |
| `승인 <변경 ID> <코드>` | 원래 스레드에서 표시된 변경 버전 승인 |

프로젝트 회의록은 기록 봇이 초대된 승인된 프로젝트 채널에서 작성합니다. 사용자가 Project_Lead의 질문에 답하면, 기록 봇은 인계에 지정된 같은 스레드의 질문과 결정 원문을 읽고 Notion 회의록과 버전별 Sheets 이력을 갱신합니다. [프로젝트 회의 인계와 저장 복구](SLACK.md#공식-기록이-처리되는-채널)

```powershell
.\Agent\Records_Coordinator\.venv\Scripts\python.exe -X utf8 -m unittest discover -s Agent/Records_Coordinator/tests -v
```
