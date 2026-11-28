# Records_Coordinator 검증 기록

## 2026-11-28 · 봇 토큰 교체 후 다른 역할의 변경 기록

- Slack `auth.revoke`로 기존 봇 토큰을 폐기하고 해당 토큰의 `auth.test`가 `account_inactive`를 반환하는지 확인했다. 같은 앱과 봇의 새 토큰을 확인한 뒤 PowerShell에서 Windows DPAPI로 저장했다. Project_Lead의 봇으로 기록 담당을 `#agent-records`와 `#code-history`에 다시 초대하고 실제 멤버십을 확인했다. 정식 모드의 Slack·Git·Sheets·Notion·Codex 점검과 기존 앱 수준 자격 증명을 사용한 Socket Mode 연결을 확인했다.
- `#code-history` 변경 통지는 등록된 다른 봇 7개가 발신한다. Agent_Builder가 기록 담당 변경의 인계 안내를 자기 봇으로 발신했다. 11:22 KST에 발신한 통지는 검토 브랜치와 Sheets 변경 이력 5행에 기록됐다. 원문에 Records_Coordinator가 남긴 ✅ 반응 1개와 같은 스레드의 완료 답글 1개를 각각 확인했다. [Git 검토 커밋](https://github.com/SeokSim/AI_Agent/commit/9390a0c8119581ff1afc030b9a24aa5e5414125c)

## 2026-11-28 · 원문 ✅ 반응 재개

- 사용자의 승인 후 Records_Coordinator를 포함한 기존 Slack 앱 8개를 재승인했다. Windows에 등록된 기존 기록 담당 봇 토큰에서 `reactions:read`와 `reactions:write`를 확인했고 정식 기록 모드의 기존 작업자와 Socket Mode 연결을 확인했다.
- 기존 완료 기록의 반응 재시도가 실행되어 상태에 `reaction_done`이 기록됐다. 같은 봇의 토큰으로 Slack 원문을 읽어 Records_Coordinator의 `white_check_mark` 1개를 확인하고 채널 점검 글의 상태를 갱신했다.

## 2026-11-28 · 운영 채널 8개 봇 발신·수신 재검증

- 비공개 `#code-history`에서 Agent_Builder, Project_Lead, Project_Manager, Position_Analyst, Project_Coach, Application_Writer, Policy_Manager, Records_Coordinator의 역할별 봇으로 통지를 발신했다. 8개 모두 등록된 신원으로 접수됐다. 검증에 사용한 통지는 경로 목록을 비워 변경 레코드와 Git·Sheets 쓰기 전에 차단되도록 했다.
- 한 Slack 원문의 메시지 이벤트와 메타데이터 이벤트가 각각 도착할 때 입력 확인 답글이 두 번 생성됐다. 변경 전용 채널의 검증 답글을 원문 메시지 시각으로 식별하도록 수정한 뒤 정식 작업자를 재시작했다. 8개 원문에서 이벤트가 각각 두 건 도착했고 Records_Coordinator는 원문당 답글 한 건을 남겼다. 새 회귀를 포함한 Python 테스트 31개가 통과했다.
- 원격 검토 브랜치 SHA와 Sheets 변경 이력 4행을 전후로 대조했다. 임시 발신과 답글 40건은 발신 봇과 메타데이터를 확인한 뒤 정리했다. Records_Coordinator의 원문 ✅ 반응은 Slack 앱의 `reactions:write` 적용을 기다린다.

## 2026-11-28 · 코드 변경 전용 채널 수신

- 변경 전용 채널의 발신 앱·봇 ID와 채널 구성원을 대조하는 경로를 추가했다. 로컬 설정을 읽어 여덟 발신 역할이 등록됐고 기존 기록·회의록 설정 식별자가 동일함을 확인했다.
- 모의 Slack·Sheets와 임시 로컬 Git에서 자기 앱 발신 확인, 다른 채널의 재시도 차단, 원격 Git과 시트 재조회 후 원문 반응, 권한 부족 시 완료 답글 보존, 재시작 뒤 반응 재시도를 확인했다. 기존 회의록 검증을 포함한 기록 담당 Python 테스트 30개가 통과했다. 실제 Slack 반응에는 기록 앱의 `reactions:write` 승인이 필요하다.
- 10:29 KST 실제 비공개 `#code-history`에서 Records_Coordinator 자기 앱의 운영 안내 추가 통지를 접수했다. [검토 브랜치 커밋](https://github.com/SeokSim/AI_Agent/commit/b84a707b3cd5269a7d12a3331b7b9242ec3ee41e)과 Sheets 변경 이력 4행을 대조하고 같은 스레드의 ✅ 기록 완료 답글을 확인했다. 원문 반응은 `missing_scope`로 재시도 대기 상태다.

## 2026-11-28 · 착수 승인에서 실제 프로젝트 자동 연결

- 로컬 `settings.toml`의 `[lead_approval]`에 승인 허브와 Project_Lead 신원을 고정했다. 정식 작업자가 Lead의 SQLite 승인 기록을 읽기 전용으로 대조해, 지정 사용자가 기록 역할을 승인하고 비공개 채널에서 해당 앱·봇 멤버십이 확인된 프로젝트만 연결한다. 저장 전 Slack의 실제 채널 상태·멤버십과 지정 사용자 결정 원문을 재확인한다.
- 테스트 DB에서 작업자 재시작 없이 승인 완료를 인식하는 경우, 같은 Notion 페이지의 v2 갱신과 버전별 Sheets 행, 기존 명시 연결의 호환성을 확인했다. 승인 없는 역할, 다른 승인자·봇, 승인 범위 밖 Slack 멤버의 쓰기도 차단했다. Windows 로컬 전체 Python 시험 27개가 통과했다.
- Windows 운영 `Check`에서 Slack·Git·Sheets·Notion·Codex가 통과했고 재시작 후 정식 모드와 Socket Mode를 확인했다. 새 연결 기준으로 실제 시험 채널의 멤버십 네 명과 기존 v2 결정·인계 원문을 읽기 전용으로 재검증했다. 현재 착수와 초대가 확인된 채널은 시험 채널 한 곳이며, 실제 프로젝트 채널의 첫 저장 결과는 해당 프로젝트 승인 및 사용자 확정 후 확인한다.

## 2026-11-28 · 프로젝트 회의의 정식 기록 연결

- `lead_records.py`와 `slack_runtime.py`에서 승인된 Project_Lead 인계, 결정 질문, 지정 사용자의 답변을 같은 Slack 스레드에서 대조한다. `contracts.py`와 `settings.example.toml`에 프로젝트별 승인 범위를 추가했다. `main.py`의 정식 연결 점검은 설정된 프로젝트 채널의 멤버십도 확인한다.
- `notion.py`와 `meetings.py`의 관리 문단 저장 절차를 공유한다. `storage.py`는 Git 변경과 회의 결정의 Sheets 예약 행이 충돌하지 않도록 관리한다. 모의 시험에서 v1과 v2의 Notion 페이지 ID가 같았고, Sheets의 변경 ID별 행이 한 개씩 남았다. 재시작, Notion 생성 응답 유실, Sheets 저장 응답 유실, 중복 이벤트와 사용자 원문 불일치를 시험했다. 기존 시험을 포함해 Python 23개가 통과했다.
- 사용자 승인에 따라 Records_Coordinator 봇을 기존 비공개 시험 채널에 초대하고 Slack 멤버 목록에서 확인했다. 로컬 `settings.toml`에 `비공개 시험 프로젝트`의 승인 채널과 Project_Lead 앱·봇·사용자 ID를 등록했다.
- 사용자 승인 후 Notion 기록 전용 내부 연결에 지정 회의록 상위 페이지 한 곳의 콘텐츠 읽기·삽입·편집을 연결했다. Sheets 전용 서비스 계정에는 Cloud 프로젝트 역할을 부여하지 않았고 지정 `변경 이력` 스프레드시트만 편집하도록 공유했다. Notion 토큰과 Sheets 자격 증명 경로는 Windows DPAPI로 등록하고 Sheets JSON은 역할 전용 접근 제한 폴더에 보관했다.
- 정식 `Check`에서 Slack·Git·Sheets·Notion·Codex를 확인했다. `Start` 뒤 `Status`에 `records`가 표시됐고 Slack Socket Mode 로그를 확인했다. 같은 자격 증명과 기록 어댑터로 합성 Notion 하위 페이지 생성과 같은 페이지 ID의 본문 갱신을 재조회했다. Sheets `변경 이력!H1`의 값을 써서 재조회했다. 합성 페이지는 휴지통으로 보내고 `H1`의 시험값만 비웠다.
- 비공개 시험 채널에 합성 안건을 게시했고 Project_Lead가 `질문-1`을 같은 스레드에 올렸다. 사용자의 첫 결정과 수정 확정, 두 버전의 동일 Notion 페이지와 Sheets 공식 이력은 사용자 답변 후 검증한다.
- 2026-11-28 07:10 KST 실서비스 재조회에서 시험 스레드의 안건과 Lead 답글 두 건을 확인했다. 사용자 결정 원문과 기록 인계는 조회되지 않았다. 전용 자격 증명으로 조회한 결과 이 스레드 식별자의 Notion 회의록은 0개, Sheets `변경 이력`에서 일치하는 변경 ID는 v1·v2 각각 0행이었다. 로컬에 해당 안건의 공식 회의록·변경 행·저장 회신 상태도 없었다.
- 후속 조회에서 지정 사용자의 스레드 답글 원문 `A`와 Project_Lead의 결정 형식 안내를 확인했다. 질문 ID가 포함된 확정 원문을 아직 받지 않아 해당 Notion 페이지와 Sheets v1 행은 모두 0건이었다.
- 2026-11-28 07:33 KST에 지정 사용자가 같은 스레드에서 질문 ID를 명시해 선택지 A를 확정했다. 인계 받은 Records_Coordinator가 동일 안건의 Notion 페이지에 v1 `합성 예시 1건`과 원문 링크를 저장했다. Sheets `변경 이력`에서 변경 ID v1 변경 ID가 2행에 한 번만 존재함을 재조회했다. 기록 봇이 같은 스레드에 페이지 링크와 2행을 회신했다. 수정 확정 후 같은 페이지 ID와 v2 행을 대조한다.
- v2 확정 전 재조회에서는 Slack의 새 질문과 B 확정 답글이 나타나기 전이었으며, Notion과 Sheets에는 v1만 있었다.
- 2026-11-28 08:23 KST에 지정 사용자가 수정 질문의 ID를 명시해 선택지 B를 스레드 댓글로 확정했다. Records_Coordinator는 v1과 동일한 Notion 페이지의 최신 결정을 `v2 · 합성 예시 2건`으로 갱신했다. API로 재조회해 같은 페이지의 v1·v2 이력과 두 Slack 결정 원문을 확인했다. 실제 Sheets A:F에서 해당 안건 변경 ID를 대조해 기존 v1이 2행에 그대로 있고 v2가 3행에 한 번 추가됐음을 확인했다. 기록 봇이 동일 Slack 스레드에 같은 Notion 링크와 3행을 회신했다.

## 2026-11-28 · Slack에서 Notion 읽기 왕복

- 사용자 승인 후 기록 봇의 `#agent-records` 멤버십을 확인했다. Slack에 발급돼 있던 두 전용 토큰을 PowerShell 7과 Windows DPAPI로 `.runtime/tokens.dpapi.json`에 등록했다. `Check -WorkspaceOnly`에서 Slack과 Codex를 확인했고 `Start -WorkspaceOnly` 및 `Status`로 공용 도구 작업자 가동을 확인했다.
- 실제 `#agent-records`의 `도구 읽기` 요청에서 Notion 시험 페이지 본문의 `가상 확인 문구`와 페이지 링크를 Records_Coordinator 봇으로 원래 스레드에 한 번 회신했다. 공식 회의록과 변경 이력 저장 검증은 해당 연결 범위에서 별도로 진행한다.

확인일은 2026-11-28(KST)이다. Windows, Python 3.13.13, Git for Windows 2.56.0, Codex CLI와 역할 전용 가상환경에서 검증했다.

## Windows 로컬 감사 재검증

- 버전 관리 대상 역할 파일 18개를 읽고 루트 라우팅, Codex 프로필, 파일·설계·회의 규격을 대조했다. `records_coordinator` 등록과 `Records_Coordinator` 앱·봇 이름이 일치한다. 역할 프로필의 모델과 추론 수준은 기본값을 상속한다. 새 Codex 채팅의 실제 이름 호출은 기존 검증 범위에 남아 있다.
- Python 3.13.13과 Windows Git에서 `python -B -X utf8 -m unittest discover -s Agent/Records_Coordinator/tests -v`를 실행해 19개가 통과했다. 격리된 로컬 Git·SQLite와 가상 서비스로 원격 확인 실패와 예전 미확인 SHA 재시도, 질문 삭제·답변 수정, 역할 지침의 Slack 프롬프트 반영, 공용 도구 전용 모드의 공식 저장 경로 격리를 확인했다.
- PowerShell 7.6.9에서 실행기 문법과 가상의 누락·빈 문자열·기존 환경값 정리 및 복원을 확인했다. Python 문법, Codex 프로필 TOML, 예시 설정의 스키마, 매니페스트 JSON, 역할 문서의 로컬 링크를 점검했다. 텍스트 PDF 파서에 필요한 `pypdf>=6,<7` 선언을 확인했다. 운영 가상환경 설치와 실제 PDF 읽기는 확인 대기다.
- 지정 채널의 수동 질문·답변과 별도 프로젝트 채널의 자동 회의록 인계 범위를 [Slack 운영 안내](SLACK.md#공식-기록이-처리되는-채널)에 대조해 기록했다. 프로젝트 채널 자동 수신·응답 구현과 원문·결정 버전 연결, 실제 Slack·Notion·Git·Sheets 왕복은 후속 검증 범위다.

## 변경 기록

| 시험 경로 | 확인 결과 |
| --- | --- |
| Windows Git과 로컬 bare 원격, 가상 Slack·Sheets | 정상 통지, 변경 경로만 검토 브랜치로 반영, 기본 브랜치 유지, 원래 스레드에 한 번 완료 답글, 기술 열의 변경 ID로 한 행 확인 |
| 중복·범위 조건 | 동일 이벤트와 동일 ID 중복 작업 차단, 같은 ID의 다른 버전 확인 요청, 다른 워크스페이스·채널·미등록 봇·자기 답글 무시, 추적 중인 `Project/` 파일 제외 |
| Git 안전 범위 | 원본 커밋 혼합, 같은 파일의 다른 스테이징 및 통지 후 수정 확인 요청, 기본 작업 공간의 스테이징·미추적 상태 보존, 민감 변경의 버전별 승인과 승인된 삭제 시험 |
| 실패·응답 끊김 | Git 완료 후 Sheets 장애, 재시작 후 시트만 재시도, 예약 행 보존, Git 및 Sheets 쓰기와 Slack 답글 응답이 끊긴 뒤 기존 결과 조회로 복구 |

## 회의록

| 시험 경로 | 확인 결과 |
| --- | --- |
| 가상 Slack→Notion 안건 3건 | 긴 의견·근거와 이견 보존, 미결과 확정 구분, 담당 및 기한, 사용자의 결정과 변경 이력, 같은 페이지·관리 문단 갱신 |
| 가상 Notion 저장 중 응답 유실 | 최초 생성 뒤 재조회로 같은 페이지를 찾고 중복 생성 방지. 갱신 응답 유실 뒤 이전 기록을 대조하고 같은 페이지에 최신 결정 반영 |
| 실제 Windows Codex 모델, 가상 원문 2건 | 각 15,731자에서 인용의 원문 일치, 주요 근거와 이견, 미결, 후속 담당과 기한, 사용자의 확정 문구 추출 확인. 별도 가상 변경에서 요약과 커밋 제목 형식 확인 |

최초 구축 때 Python 시험 14개가 통과했다. 통합 시험은 작업공간의 별도 임시 저장소·SQLite와 가상 서비스 포트를 사용한다. 기본 Windows 샌드박스는 Git Windows 셸의 로컬 전송을 차단하므로 동일 사용자 권한의 실제 Windows Git을 사용하여 실행했다.

```powershell
.\Agent\Records_Coordinator\.venv\Scripts\python.exe -X utf8 -m unittest discover -s Agent/Records_Coordinator/tests -v
```

## 초기 설치 단계의 연결 기록

아래 표의 대기 항목은 초기 설치 시점의 상태다. 후속 정식 모드와 동일 Notion 페이지·Sheets 2~3행의 실제 저장 결과는 위의 [프로젝트 회의 정식 기록](#2026-11-28--프로젝트-회의의-정식-기록-연결)에 있다. 실제 프로젝트 채널의 첫 기록과 Git 검토 브랜치의 시험 변경 푸시는 남아 있다.

| 구간 | 확인한 마지막 단계 | 남은 검증 |
| --- | --- | --- |
| Slack | 운영 워크스페이스에 비공개 `#agent-records` 생성, 지정 사용자와 Project_Lead 봇의 신원 대조 및 채널 초대, 시험 회의 스레드 게시, 관리자에서 매니페스트 검증과 전용 앱 생성. 공식 CLI 버전 명령 시간 초과로 공용 등록기가 `cli_unavailable` 반환. 이후 앱 관리자에 설치 완료가 표시됨 | 자격 증명 인계와 Records_Coordinator 봇의 채널 초대, 작업자 Socket Mode, 실제 등록 봇의 통지와 같은 스레드의 완료 답글 |
| GitHub와 Windows Git | SeokSim 연결에서 비공개 `SeokSim/AI_Agent`, 기본 브랜치 `main`과 연결 권한 확인. Windows에서 원격 HEAD 읽기와 `codex/records-review` 푸시 dry-run 통과 | 지정 브랜치로 시험 변경 푸시 후 실제 원격 SHA 조회 |
| Google Sheets | 전용 스프레드시트와 `변경 이력` 탭 생성. KST, 표제 행, 필터, 숨긴 변경 ID 기술 열을 커넥터 응답과 브라우저 화면에서 확인 | 전용 Windows 서비스 계정 권한과 실제 변경 행 1개 |
| Notion | 전용 회의록 상위 페이지를 비공개로 생성하고 연결된 계정에서 다시 읽음 | Windows 내부 연결 권한, 시험 하위 페이지 생성과 사용자 답변 뒤 같은 페이지 갱신 |
| Codex와 운영 도구 | Windows ChatGPT 로그인, 모델 호출, Python·PowerShell 구문, `Status`, Codex 에이전트 TOML 이름 키 확인 | 새 Codex 채팅의 이름 호출과 실서비스 인증 후 `Check`·`Start` |

초기 `Check`에서는 Git과 Codex를 먼저 확인했다. 역할별 기존 자격 증명과 운영 경로로 Slack·Sheets·Notion을 연결한 결과는 위의 정식 기록 검증에 있다.

작업자 잠금은 Policy_Manager의 파일 배치 검토 결과를 적용했다. Records_Coordinator는 역할 전용 SQLite 잠금을 사용하며 기존 다섯 역할의 작업자 잠금 공용화 검토는 별도 안건이다.

## 실서비스 완료 확인

1. [연결 안내](SLACK.md)에 따라 승인된 세 연결을 Windows 작업자에 바인딩하고 `Check`, `Start`를 확인한다.
2. 선정한 시험 역할과 허용 경로에 해당하는 가상 변경 한 건을 보내고 원격 SHA, 시트 한 행, Slack 원래 스레드 답글을 같은 ID로 대조한다. 실제 저장이 완료되면 그 ID와 증거 링크를 기록한다.
3. 시험 회의 스레드 2~3건에서 운영 계약 형식의 가상 결정 질문을 사용한다. Notion 링크와 원문을 대조한 다음 지정 사용자의 답변을 받고 같은 페이지의 결정과 변경 이력을 확인한다.
