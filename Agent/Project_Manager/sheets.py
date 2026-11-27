import hashlib
from urllib.parse import quote


TABS = {
    "프로젝트_목록": ["프로젝트 ID", "프로젝트명", "진행 상태", "자료 정리 상태", "폴더 경로", "대표 원본 링크", "최종 정리일"],
    "업데이트_이력": ["변경일시(KST)", "프로젝트 ID", "변경 내용", "근거 파일 또는 링크"],
}
FIELDS = ("id", "name", "status", "material", "folder", "original", "updated")
SCOPE = "https://www.googleapis.com/auth/spreadsheets"
MARKER = "project_manager_operation_v1"


def values(row):
    return {"values": [{"userEnteredValue": {"stringValue": str(value)}} for value in row]}


def sheet_requests(key, data, tab_ids, listing, slot=0):
    project = data["project"]
    project_tab = tab_ids["프로젝트_목록"]
    history_tab = tab_ids["업데이트_이력"]
    matches = [index for index, row in enumerate(listing) if row and row[0] == project["id"]]
    if len(matches) > 1:
        raise ValueError("운영 시트에 중복 프로젝트 ID가 있습니다")
    seed = key if slot == 0 else f"{key}:{slot}"
    key_id = (int(hashlib.sha256(seed.encode()).hexdigest()[:8], 16) % 2147483647) + 1
    project_row = values([project.get(field, "") for field in FIELDS])
    if matches:
        listing_request = {"updateCells": {"start": {
            "sheetId": project_tab, "rowIndex": matches[0] + 1, "columnIndex": 0},
            "rows": [project_row], "fields": "userEnteredValue"}}
    else:
        listing_request = {"appendCells": {"sheetId": project_tab,
                                           "rows": [project_row], "fields": "userEnteredValue"}}
    history = [data["when"], project["id"], data["change"], data["evidence"]]
    return [
        {"createDeveloperMetadata": {"developerMetadata": {
            "metadataId": key_id, "metadataKey": MARKER, "metadataValue": key,
            "location": {"sheetId": history_tab}, "visibility": "DOCUMENT",
        }}},
        listing_request,
        {"appendCells": {"sheetId": history_tab, "rows": [values(history)], "fields": "userEnteredValue"}},
    ]


class SheetsHTTPError(RuntimeError):
    def __init__(self, status, reason=""):
        self.status = status
        self.reason = reason
        hints = {"SERVICE_DISABLED": "Google Cloud에서 Sheets API 활성화 필요",
                 "ACCESS_TOKEN_SCOPE_INSUFFICIENT": "ADC의 Google Sheets 권한 확인 필요",
                 "PERMISSION_DENIED": "운영 문서의 서비스 계정 공유 확인 필요"}
        hint = hints.get(reason)
        super().__init__(f"Google Sheets HTTP {status}" + (f" · {hint}" if hint else ""))


class Sheets:
    def __init__(self, spreadsheet):
        self.base = "https://sheets.googleapis.com/v4/spreadsheets/" + quote(spreadsheet, safe="")
        self.http = None

    def request(self, method, path="", data=None, params=None):
        if self.http is None:
            import google.auth
            from google.auth.transport.requests import AuthorizedSession

            credentials, _ = google.auth.default(scopes=[SCOPE])
            self.http = AuthorizedSession(credentials)
        response = self.http.request(method, self.base + path, json=data, params=params, timeout=18)
        if not response.ok:
            # Error bodies may contain input, credentials paths, or account information.
            reason = ""
            if response.status_code == 403:
                try:
                    error = response.json().get("error", {})
                    reason = next((detail["reason"] for detail in error.get("details", [])
                                   if detail.get("reason")), error.get("status", ""))
                except (ValueError, TypeError, AttributeError):
                    pass
            raise SheetsHTTPError(response.status_code, reason)
        return response.json()

    def _read_tab(self, title, header_only):
        last_column = chr(ord("A") + len(TABS[title]) - 1)
        cells = f"A1:{last_column}1" if header_only else f"A:{last_column}"
        target = quote(f"'{title}'!{cells}", safe="")
        rows = self.request("GET", "/values/" + target, params={"valueRenderOption": "UNFORMATTED_VALUE"}).get("values", [])
        if not rows or rows[0] != TABS[title]:
            raise ValueError(f"운영 시트의 {title} 헤더를 확인하세요")
        return rows[1:]

    def rows(self, title):
        return self._read_tab(title, header_only=False)

    def check_header(self, title):
        self._read_tab(title, header_only=True)

    def index(self):
        records = []
        ids, folders = set(), set()
        for row in self.rows("프로젝트_목록"):
            if not row or not row[0]:
                continue
            project = dict(zip(FIELDS, [str(value) for value in row], strict=False))
            folder = project.get("folder", "").replace("\\", "/").casefold()
            if project["id"] in ids or (folder and folder in folders):
                raise ValueError("운영 시트에 중복 프로젝트 ID 또는 폴더가 있습니다")
            ids.add(project["id"])
            if folder:
                folders.add(folder)
            records.append(project)
        return records

    def tab_ids(self):
        meta = self.request("GET", params={"fields": "sheets(properties(sheetId,title))"})
        result = {sheet["properties"]["title"]: sheet["properties"]["sheetId"] for sheet in meta["sheets"]}
        if not TABS.keys() <= result.keys():
            raise ValueError("운영 시트 탭을 확인하세요")
        return result

    def has_marker(self, key):
        matches = self.request("POST", "/developerMetadata:search", {"dataFilters": [{
            "developerMetadataLookup": {"metadataKey": MARKER, "metadataValue": key, "visibility": "DOCUMENT"}
        }]}).get("matchedDeveloperMetadata", [])
        return bool(matches)

    def apply(self, key, data):
        if self.has_marker(key):
            return
        tabs = self.tab_ids()
        self.check_header("업데이트_이력")
        listing = self.rows("프로젝트_목록")
        for slot in range(8):
            requests = sheet_requests(key, data, tabs, listing, slot)
            try:
                # The metadata ID and both row writes belong to the same atomic request.
                self.request("POST", ":batchUpdate", {"requests": requests})
                return
            except SheetsHTTPError as error:
                if error.status != 400:
                    raise
                marker = requests[0]["createDeveloperMetadata"]["developerMetadata"]
                try:
                    occupied = self.request("GET", f"/developerMetadata/{marker['metadataId']}")
                except SheetsHTTPError:
                    raise error from None
                if occupied.get("metadataKey") == MARKER and occupied.get("metadataValue") == key:
                    return
        raise RuntimeError("시트의 작업 식별자 충돌을 해결하지 못했습니다")
