# 기록 담당 변경의 발신 인계

Records_Coordinator의 코드와 운영 문서를 변경한 경우 Agent_Builder가 변경 범위와 검증 결과를 대조하고 비공개 [#code-history](https://app.slack.com/archives/C0CMJE9877Y)에 자기 Slack 봇으로 통지한다. 구현한 역할이 정리한 실제 수정 경로와 관련 시험의 결과를 근거로 사용한다.

1. 이번에 바뀐 코드·운영 문서·예시 설정과 변경 이유를 확인한다. 사용자 자료와 실제 Windows 설정 및 인증 파일은 해당 역할의 로컬 보관 경로로 관리한다.
2. [공용 변경 통지](../Common/Publish-CodeChange.ps1)를 Agent_Builder 역할로 호출하고 승인된 변경 경로만 지정한다. 같은 사안의 확인과 재시도에는 최초 변경 ID를 사용한다.
3. Records_Coordinator의 같은 스레드 완료 답글에서 검토 브랜치 커밋과 Sheets 행을 확인한다. 확인이 필요한 변경은 해당 스레드의 승인 절차로 이어간다. 완료 표시 ✅는 원문에서 확인할 수 있다.

다른 역할의 등록·검토 경로와 통지 양식은 [코드 변경 이력 운영 안내](../Records_Coordinator/CODE_HISTORY.md)를 따른다.
