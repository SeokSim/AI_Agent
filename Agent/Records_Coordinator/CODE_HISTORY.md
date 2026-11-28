# 에이전트 코드 변경 이력

업무 중 에이전트의 로컬 소스·운영 지침·예시 설정을 수정했다면 변경 단위별로 확인한 파일, 변경 이유, 검증 결과를 남긴다. 발신은 [비공개 #code-history](https://app.slack.com/archives/C0CMJE9877Y)의 해당 역할 봇을 사용한다.

Records_Coordinator의 변경은 Agent_Builder가 원본 파일과 검증 결과를 확인한 뒤 자신의 봇으로 게시한다. Records_Coordinator는 다른 에이전트가 게시한 통지를 기준으로 기록하고, 검토 브랜치와 Sheets 행이 확인되면 원문에 ✅를 남긴다.

1. 이번 작업의 실제 수정 경로를 확인한다. 운영 설정, 자격 증명, 사용자 자료, 업무용 상태 파일과 다른 작업의 변경을 제외한다.
2. 변경 요약과 실제로 통과한 검증을 적는다. 같은 변경을 확인할 때는 최초의 요약과 검증 결과를 재사용한다.
3. Records_Coordinator가 적힌 경로와 원본 Git 내용을 대조한다. 별도 검토 브랜치에 기록하고 원격 커밋을 확인한 뒤 Sheets에서 변경 ID의 행을 재조회한다. 확인이 필요한 건의 안내와 조회·재시도는 원래 스레드에서 이어간다. 완료 확인은 같은 스레드에 표시된다.

PowerShell에서 현재 작업 경로를 명시해 변경 통지를 보낸다. 아래 경로는 명령 사용 예시다.

```powershell
& .\Agent\Common\Publish-CodeChange.ps1 -Role Project_Lead `
  -Paths @('Agent/Project_Lead/README.md') `
  -Summary '운영 안내에 코드 변경 기록 절차를 연결했습니다.' `
  -Verification '링크의 파일 경로와 문서 흐름을 확인했습니다.' -Reviewed
```

이미 분리된 원본 커밋이 있으면 `-Source <40자리 SHA>`를 쓴다. 파일 경로로 접수하면 공용 명령이 별도 인덱스에 해당 파일의 원본 스냅샷을 준비한다. 원본의 기준이 현재 Git HEAD와 다르면 같은 변경 단위에 해당하는 전체 기준 SHA를 `-Base`로 지정한다. 발신 성공 시 변경 ID와 Slack 원문 링크를 돌려준다.
