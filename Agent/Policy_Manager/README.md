# Policy_Manager

프로젝트 착수와 에이전트 업무에서 생기는 파일·자료를 분석해 공통 파일, 인계, 검증 기준을 정한다. 차이는 담당 에이전트와 개발 채팅에서 이유를 확인하고 조율한다. Codex 호출명은 `policy_manager`이며 모델은 GPT-6.2 Sol, 추론 수준은 높음이다. 등록은 [.codex/agents의 역할 정의](../../.codex/agents/policy_manager.toml)에 있다.

## 실행

사용자가 요청할 때 Windows 작업 폴더를 점검한다. 작업공간 루트에서 Git과 Python 3.11 이상을 사용한다. 검토와 승인 절차는 [운영지침](OPERATIONS.md), 실제 실행 범위는 [검증 기록](VERIFICATION.md)에 있다.

Slack 상담은 [전용 채널과 연결 안내](SLACK.md)를 사용한다. 재사용할 정책·코드·문서 공통 기준과 역할 고유 예외의 판단은 운영지침을 따른다.

```powershell
python .\Agent\Policy_Manager\main.py scan --source manual
python .\Agent\Policy_Manager\main.py status
python .\Agent\Policy_Manager\main.py cases --scope Project_Manager
python -m unittest discover -s .\Agent\Policy_Manager\tests -v
```

`scan`은 현재 상태를 수집하고 미검토 안건을 출력한다. 정책 판단까지 요청하려면 Codex에서 `policy_manager로 AI_Agent 공통 파일 기준을 점검해 줘`라고 호출한다. `.runtime/state.sqlite3`에 파일 지문, 실행, 판단, 결정 이력을 보관한다. Slack 전용 자격 증명의 등록과 실제 Notion 읽기 왕복은 [검증 기록](VERIFICATION.md)을 참조한다.
