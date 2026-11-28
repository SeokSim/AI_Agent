# Application_Writer

공고, 문항과 사용자의 확인된 경험을 바탕으로 지원서를 작성하고 첨삭한다. 입력과 산출물은 [운영지침](OPERATIONS.md), 검증 결과는 [검증 기록](VERIFICATION.md)에 있다.

- Codex에서는 `application_writer`를 호출하고 같은 지원 건의 회사·직무·문항과 수정할 버전을 전달한다.
- Windows의 Slack 실행과 공용 문서 도구는 [설치·운영 안내](SLACK.md)의 명령을 따른다. [예시 설정](settings.example.toml)을 같은 폴더에 `settings.toml`로 복사해 실제 워크스페이스·앱·채널·사용자 ID를 설정한다.
- Windows 관리 명령은 Python 진입점 `main.py`를 실행한다. CLI 인수는 작업공간 루트에서 아래 명령으로 확인한다. [Python 진입점](main.py)

```powershell
& .\Agent\Application_Writer\.venv\Scripts\python.exe .\Agent\Application_Writer\main.py --help
```
