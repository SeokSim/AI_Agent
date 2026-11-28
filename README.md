# AI_Agent

Windows와 Codex에서 쓰는 에이전트의 소스, 운영지침, Slack 매니페스트와 테스트를 관리한다. 역할과 작업 규칙은 [AGENTS.md](AGENTS.md)와 [에이전트 설계기준](Agent/에이전트_설계기준.md)에 있다. 공통 파일명과 필요한 파일은 [파일 운영 기준](파일_운영기준.md)을 따른다.

## 새 환경의 설정

| 역할 | 로컬 설정 |
| --- | --- |
| Agent_Builder | [예시 TOML](Agent/Agent_Builder/settings.example.toml)을 해당 폴더의 `settings.toml`로 복사하고 실제 Slack ID를 입력한다. |
| Project_Manager | [예시 TOML](Agent/Project_Manager/settings.example.toml)을 해당 폴더의 `settings.toml`로 복사한다. Slack ID와 운영 스프레드시트 ID를 입력한다. Codex 내 호출이 필요하면 [MCP 설정 예시](.codex/config.example.toml)를 `.codex/config.toml`로 복사하고 절대 경로 두 개를 현재 PC에 맞춘다. |
| Position_Analyst | [예시 TOML](Agent/Position_Analyst/settings.example.toml)과 [운영 안내](Agent/Position_Analyst/README.md)로 연결을 설정한다. |
| Application_Writer | [사용 안내](Agent/Application_Writer/README.md)에 따라 실제 Slack ID와 Windows 환경을 설정한다. |
| Project_Coach | [예시 TOML](Agent/Project_Coach/settings.example.toml)과 [사용 안내](Agent/Project_Coach/README.md)로 연결을 설정한다. |
| Project_Lead | [예시 TOML](Agent/Project_Lead/settings.example.toml)과 [Slack 운영 안내](Agent/Project_Lead/SLACK.md)로 연결을 설정한다. |
| Policy_Manager | [사용 안내](Agent/Policy_Manager/README.md)의 Codex 호출과 [Slack 운영 안내](Agent/Policy_Manager/SLACK.md)의 전용 채널 연결을 사용한다. |
| Records_Coordinator | [예시 TOML](Agent/Records_Coordinator/settings.example.toml)과 [Slack 운영 안내](Agent/Records_Coordinator/SLACK.md)에 따라 전용 Slack·Notion·Sheets와 Project_Lead 승인 연동을 설정한다. |

Slack 토큰은 역할별 `manage.ps1 -Action Secrets`의 숨김 입력으로 등록한다. 사용자가 관리하는 프로젝트 원본과 정리본은 로컬 `Project/`에, 실행 상태와 암호화된 자격 증명은 로컬 `.runtime/`에 보관한다. 테스트 데이터는 각 역할의 `tests/`에 있다.

## Windows 재시작 후 Slack 연결 복구

기존 자격 증명을 등록한 Windows 계정으로 로그인하고, PowerShell에서 작업공간 루트의 명령을 실행한다.

```powershell
& .\Agent\Common\Start-Workers.ps1
```

[공용 복구 명령](Agent/Common/Start-Workers.ps1)은 기존 역할별 실행기의 `Start`를 호출한다. 기본 Windows PowerShell에서는 설치된 PowerShell 7로 이어가며, Codex와 Git이 PATH에 없으면 현재 계정에 설치된 Codex 번들을 찾는다. 이미 실행 중인 작업자의 PID를 유지하고, 동시에 실행한 복구 명령은 순서대로 처리한다. 역할마다 작업자 수, PID, Socket Mode 확인 시각이 출력된다. `connected`는 해당 프로세스가 시작된 뒤의 Socket Mode 로그가 확인된 상태다. 일부 역할의 연결을 확인하지 못하면 해당 로그 경로를 안내하며, 다음 실행에서 시작된 역할은 그대로 사용한다.

## Slack 앱 매니페스트

저장소의 `slack-manifest.json`에는 메타데이터 발신 앱의 예시 ID가 들어 있다. 설치 대상 워크스페이스에서 이미 등록된 앱을 재사용한다. 새 앱을 등록할 때 필요한 발신 앱이 아직 없으면 해당 메타데이터 구독 항목을 뺀 사본으로 먼저 앱을 등록한다. 발신 앱이 준비되면 역할의 `.runtime/`에 로컬 사본을 두고, 아래 예시 ID를 실제 ID로 바꿔 Slack 앱 관리 화면에서 검증하고 적용한다. 승인된 발신자와 이벤트만 구독한다.

| 예시 ID | 발신 앱 |
| --- | --- |
| `A0000000001` | Agent_Builder |
| `A0000000002` | Application_Writer |
| `A0000000003` | Policy_Manager |
| `A0000000004` | Position_Analyst |
| `A0000000005` | Project_Coach |
| `A0000000006` | Project_Lead |
| `A0000000007` | Project_Manager |
| `A0000000008` | Records_Coordinator |

[Slack 매니페스트의 메타데이터 구독 규격](https://docs.slack.dev/reference/app-manifest/)
