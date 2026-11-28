# Application_Writer 검증 기록

최초 검증은 2026-11-27 KST에 가상 채용 자료와 테스트용 경험으로 진행했다.

| 구분 | 확인한 결과 |
| --- | --- |
| 실제 Codex 데스크톱 | 새 채팅 「지원서 작성·첨삭 에이전트 실제 호출 검증」에서 등록된 `application_writer`를 호출해 인계문과 문항으로 작성했다. 고객운영 기획 본문은 접수 기준을, 운영 데이터 분석 본문은 시험 데이터 분류를 앞에 배치했다. Python 실측은 공백·줄바꿈 포함 158자와 150자로 두 본문 모두 150~230자 제한을 충족했다. 한 문장 첨삭에서 앞뒤 문장의 문자열 일치를 확인했다. |
| 실제 Codex CLI | Slack 워커와 같은 구조화 작성 경로로 팀 접수 120건만 주고 실행했다. 55자 본문에서 팀 전체를 행동의 주어로 밝혔고, 검토 메모에서 개인 역할을 확인했다. |
| 로컬 모의 | 자동 테스트 8건을 통과했다. 스레드 격리, 멘션 없는 문단 수정, SQLite 재열기와 버전 복원, 이벤트 재전달 중복 제거, Slack 발송 응답 유실 후 조회, 전송 불명 상태, 긴 본문의 마지막 문장 보존, 글자·바이트 계산을 확인했다. |
| Windows 자격 증명 저장 | Windows PowerShell에서 가상 값으로 숨김 프롬프트 두 개, 같은 사용자 DPAPI 저장·읽기, Enter 입력 후 기존 값 유지를 확인했다. |
| 실제 Slack 앱 이름 | 기존 앱과 봇의 표시 이름을 `Application_Writer`로 저장하고 두 이름을 확인했다. |
| 실제 Slack 설치·채널 | 최초 검증에서 워크스페이스 설치와 전용 비공개 채널의 지정 사용자·봇 멤버십을 확인했다. |
| 실제 Slack 재연결·자료 읽기 | 2026-11-28 공용 검증에서 이 역할의 Socket Mode 재연결과 전용 Slack 스레드의 TXT 첨부·Google Docs·Sheets·Slides·Notion 읽기 왕복을 기록했다. [공용 검증 기록](../Common/WORKSPACE_TOOLS.md#2026-11-28-확인) |
| 남은 실제 왕복 | 역할 작성 경로의 초안과 멘션 없는 후속 첨삭, 스레드 격리와 재시작 후 이어쓰기, 그리고 사용자 승인 범위의 Notion 편집과 Slack 요약을 실제 환경에서 확인할 항목으로 둔다. |
| Python 진입점 전환 | 격리 모드에서 `main.py --help`와 `main.py resolve --help`를 실행했다. 임시 역할 폴더에 미리 만든 `state.sqlite3`의 요청을 `main.py status`에서 확인했다. 이름 변경 후 로컬 모의 테스트 8건도 다시 통과했다. |
| Windows 실행 호환 | 모의 프로세스로 `Start`가 `main.py serve`를 실행하는지 확인했다. `Stop`은 같은 역할의 기존 `slack_bot.py serve`와 새 `main.py serve`를 인식했다. 다른 경로의 스크립트와 `main.py status`는 제외했다. |
| 후속 로컬 감사 | 역할 테스트 10건을 통과했고 실연결 전용 1건을 건너뛰었다. 지정한 이전 버전의 본문·분량 기준 사용, 다른 문항 버전과 앱·숨김 이벤트 제외, 두 실행 경로의 지침 로딩, 가상 PDF 첨부 경로를 확인했다. PowerShell 7.6.9와 Windows PowerShell 5.1에서 성공과 실패 뒤 원래 환경값이 복원됐다. |

로컬 모의 테스트는 작업공간 루트에서 실행한다.

```powershell
& .\Agent\Application_Writer\.venv\Scripts\python.exe -m unittest discover -s Agent/Application_Writer/tests -v
```
