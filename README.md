# AI_Agent

Windows와 Codex에서 쓰는 다섯 업무 에이전트의 소스, 운영지침, Slack 매니페스트와 테스트를 관리한다. 역할과 작업 규칙은 [AGENTS.md](AGENTS.md)와 [에이전트 설계기준](Agent/에이전트_설계기준.md)에 있다.

## 새 환경의 설정

| 역할 | 로컬 설정 |
| --- | --- |
| Agent_Builder | [예시 JSON](Agent/Agent_Builder/settings.example.json)을 해당 폴더의 `settings.json`으로 복사하고 실제 Slack ID를 입력한다. |
| Project_Manager | [예시 TOML](Agent/Project_Manager/settings.example.toml)을 해당 폴더의 `settings.toml`로 복사한다. Slack ID와 운영 스프레드시트 ID를 입력한다. Codex 내 호출이 필요하면 [MCP 설정 예시](.codex/config.example.toml)를 `.codex/config.toml`로 복사하고 절대 경로 두 개를 현재 PC에 맞춘다. |
| Position_Analyst | [운영 안내](Agent/Position_Analyst/README.md)에 따라 Windows PowerShell에서 `Secrets`를 실행한다. |
| Application_Writer | [예시 TOML](Agent/Application_Writer/settings.example.toml)을 해당 폴더의 `settings.toml`로 복사하고 실제 Slack ID를 입력한다. |
| Project_Coach | [Slack 실행 안내](Agent/Project_Coach/SLACK.md)에 따라 Windows PowerShell에서 `Secrets`를 실행한다. |

Slack 토큰은 역할별 `manage.ps1 -Action Secrets`의 숨김 입력으로 등록한다. 사용자가 관리하는 프로젝트 원본과 정리본은 로컬 `Project/`에, 실행 상태와 암호화된 자격 증명은 로컬 `.runtime/`에 보관한다. 테스트 데이터는 각 역할의 `tests/`에 있다.
