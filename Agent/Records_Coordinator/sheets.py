"""Write one verified RAW row for each change, at its persisted row number."""

from urllib.parse import quote

from .contracts import Review


HEADERS = ["변경일시(KST)", "담당 에이전트", "변경 내용", "기록 상태", "커밋 또는 Slack 원문", "변경 ID"]


class Sheets:
    def __init__(self, spreadsheet, tab, credentials_path):
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account

        credentials = service_account.Credentials.from_service_account_file(
            credentials_path, scopes=["https://www.googleapis.com/auth/spreadsheets"])
        self.session = AuthorizedSession(credentials)
        self.base = f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet}"
        self.title = tab
        self.tab = "'" + tab.replace("'", "''") + "'!"
        self.capacity = None

    def call(self, method, route, **options):
        response = self.session.request(method, self.base + route, timeout=20, **options)
        if response.status_code != 200:
            raise RuntimeError(f"Sheets HTTP {response.status_code}")
        return response.json()

    def request(self, method, cells, **options):
        return self.call(method, "/values/" + quote(self.tab + cells, safe=""), **options)

    def ensure_capacity(self, row):
        if self.capacity is not None and self.capacity >= row:
            return
        data = self.call("GET", "", params={"fields": "sheets(properties(sheetId,title,gridProperties(rowCount)))"})
        sheet = next((item["properties"] for item in data["sheets"] if item["properties"]["title"] == self.title), None)
        if not sheet:
            raise Review("설정에 지정한 Sheets 탭을 찾을 수 없습니다.")
        self.capacity = sheet["gridProperties"]["rowCount"]
        if row > self.capacity:
            extra = max(200, row - self.capacity)
            self.call("POST", ":batchUpdate", json={"requests": [
                {"appendDimension": {"sheetId": sheet["sheetId"], "dimension": "ROWS", "length": extra}}
            ]})
            self.capacity += extra

    def rows(self):
        rows = self.request("GET", "A:F").get("values", [])
        if not rows or rows[0] != HEADERS:
            raise Review("전용 Sheets 탭의 A1:F1 제목을 실행 안내와 일치시켜 주세요.")
        return rows

    def check(self):
        self.rows()

    def locate(self, values, planned=None, minimum=2):
        rows = self.rows()
        matches = [i for i, row in enumerate(rows[1:], 2) if len(row) >= 6 and row[5] == values[5]]
        if matches:
            if len(matches) != 1 or rows[matches[0] - 1] != values:
                raise Review("Sheets에 같은 ID의 다른 행이 있습니다. 전용 시트를 확인해 주세요.")
            return matches[0], True
        if planned is not None:
            if planned <= len(rows) and any(rows[planned - 1]):
                raise Review("예약한 Sheets 행을 다른 기록이 사용 중입니다. 시트를 확인해 주세요.")
            return planned, False
        return max(len(rows) + 1, minimum), False

    def write(self, row, values):
        self.ensure_capacity(row)
        self.request("PUT", f"A{row}:F{row}", params={"valueInputOption": "RAW"}, json={"values": [values]})
        verified, ready = self.locate(values, row)
        if not ready:
            raise RuntimeError("Sheets 행을 다시 확인해야 합니다.")
        return verified
