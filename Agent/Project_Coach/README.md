# Project_Coach

사용자가 직접 수행할 프로젝트를 기획하고, 진행 단계와 결과물을 검토한다. 역할과 인계 조건은 [운영지침](OPERATIONS.md), 확인 결과는 [검증 기록](VERIFICATION.md)에 있다.

- Codex에서는 `project_coach`를 호출하고 목표와 제약 또는 Position_Analyst의 인계문을 전달한다.
- Slack에서는 비공개 `#project-coach`에서 지정 사용자가 새 안건을 시작하고 같은 스레드로 이어 간다. Windows 설치와 복구는 [Slack 설치·운영 안내](SLACK.md)를 따르고, 연결 점검에는 `manage.ps1 -Action Check`, 시작에는 `-Action Start`를 쓴다. 회의 자동 회신 시범은 [운영지침의 검증 조건](OPERATIONS.md#회의-인계와-자동-회신-시범)을 따른다.
- Python CLI 진입점은 [main.py](main.py)다. 작업공간 루트에서 `.\Agent\Project_Coach\.venv\Scripts\python.exe -X utf8 .\Agent\Project_Coach\main.py --help`로 명령과 인수를 확인할 수 있다.
