"""Reconcile a per-thread Notion page and update its managed meeting record."""

import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import UUID

from .contracts import Review, Uncertain


def rich_text(text):
    return [{"type": "text", "text": {"content": text[i:i + 1700]}} for i in range(0, len(text), 1700)]


NOTION_LINK = r"https://(?:[a-zA-Z0-9-]+\.)*notion\.(?:so|com)/[^\s<>|]+"


def stored_text(block):
    parts = []
    for part in block["paragraph"]["rich_text"]:
        label = part["plain_text"]
        url = (part.get("text", {}).get("link") or {}).get("url")
        if url and url != label and re.fullmatch(NOTION_LINK, url):
            parts.append(f"<{url}|{label}>")
        else:
            parts.append(label)
    return "".join(parts)


def paragraph(text):
    pattern = re.compile(rf"<(?P<url>{NOTION_LINK})\|(?P<label>[^<>|\n]{{1,240}})>|"
                         r"^(?:핵심 요약|안건|확정 결정|의견과 근거|주요 이견|미결 사항|후속 작업|"
                         r"회의 배경|역할별 의견|검토와 확정 기록|한 시간 적용 예시|추가로 필요한 자료|근거|"
                         r"회의 정리|역할별 검토 자료|회의 원문|결정 변경 이력|Slack 원문과 근거)$|"
                         r"https://(?:app\.slack\.com/archives/[CG][A-Z0-9]+/p[0-9]{16}|app\.notion\.com/p/[0-9a-f]{32})", re.MULTILINE)
    segments, offset = [], 0
    for match in pattern.finditer(text):
        segments.extend(rich_text(text[offset:match.start()]))
        segment = rich_text(match.group("label") or match.group())[0]
        if match.group("url") or match.group().startswith("https://"):
            segment["text"]["link"] = {"url": match.group("url") or match.group()}
        else:
            segment["annotations"] = {"bold": True}
        segments.append(segment)
        offset = match.end()
    segments.extend(rich_text(text[offset:]))
    if len(segments) > 100:
        segments = rich_text(text)
    if len(segments) > 100:
        raise Review("이 회의록이 관리 문단의 저장 범위를 초과했습니다.")
    return {"type": "paragraph", "paragraph": {"rich_text": segments}}


def save_managed_page(notion, key, title, content, state, checkpoint):
    from .contracts import digest

    page = notion.locate(key, title, state.get("page"))
    if page:
        page_id, _, block, current = page
        if state.get("page") and state["page"] != page_id:
            raise Review("회의록 페이지 ID가 이전 기록과 달라 확인이 필요합니다.")
        if current != content:
            if digest(current) not in {state.get("written"), state.get("attempted_update")}:
                raise Review("Notion의 관리 문단이 저장 이후 변경됐습니다. 기존 내용을 확인해 주세요.")
            state["attempted_update"] = digest(content)
            checkpoint()
            notion.update(block, content)
    else:
        if state.get("page"):
            raise Review("기존 Notion 회의록을 지정 위치에서 찾을 수 없습니다.")
        if state.get("creating") and not state.get("absence_confirmed"):
            raise Uncertain("페이지 생성 결과를 확인 중입니다. Notion에 페이지가 없음을 확인한 뒤 재시도해 주세요.")
        state["creating"] = True
        state.pop("absence_confirmed", None)
        checkpoint()
        try:
            created = notion.create(key, title, content)
            if created and created.get("id"):
                state["page"] = created["id"]
                checkpoint()
        except (Review, RuntimeError) as error:
            if not isinstance(error, Uncertain):
                state["creating"] = False
                checkpoint()
            raise
    verified = notion.locate(key, title, state.get("page"))
    if not verified or verified[3] != content or (state.get("page") and state["page"] != verified[0]):
        raise Uncertain("Notion 저장 내용을 다시 확인해야 합니다.")
    state.update(page=verified[0], url=verified[1], written=digest(content), creating=False)
    state.pop("attempted_update", None)
    checkpoint()


class Notion:
    def __init__(self, parent, token):
        self.parent = str(UUID(parent))
        self.token = token

    def request(self, method, path, data=None):
        headers = {"Authorization": f"Bearer {self.token}", "Notion-Version": "2025-09-03",
                   "Content-Type": "application/json"}
        body = json.dumps(data, ensure_ascii=False).encode() if data is not None else None
        if body is not None and len(body) > 450_000:
            raise Review("이 회의록이 한 페이지의 자동 갱신 한도를 넘었습니다. 회의 범위를 확인해 주세요.")
        request = Request("https://api.notion.com/v1/" + path, data=body, headers=headers, method=method)
        try:
            with urlopen(request, timeout=20) as response:
                try:
                    return json.load(response)
                except (ValueError, OSError):
                    raise Uncertain("Notion 응답을 다시 확인해야 합니다.") from None
        except HTTPError as error:
            if error.code >= 500 or error.code == 408:
                raise Uncertain(f"Notion HTTP {error.code}") from None
            if error.code in {400, 401, 403, 404}:
                raise Review(f"Notion 대상, 콘텐츠 또는 읽기·쓰기 권한을 확인해 주세요 (HTTP {error.code}).") from None
            raise RuntimeError(f"Notion HTTP {error.code}") from None
        except (URLError, TimeoutError, OSError):
            raise Uncertain("Notion 연결 응답을 다시 확인해야 합니다.") from None

    def check(self):
        self.request("GET", f"pages/{self.parent}")
        next(self.children(self.parent), None)

    def children(self, block_id):
        cursor = None
        while True:
            query = {"page_size": 100}
            if cursor:
                query["start_cursor"] = cursor
            response = self.request("GET", f"blocks/{block_id}/children?{urlencode(query)}")
            yield from response["results"]
            current = response.get("next_cursor")
            if not response.get("has_more"):
                return
            if not current or current == cursor:
                raise RuntimeError("Notion 목록의 다음 페이지를 확인할 수 없습니다.")
            cursor = current

    def locate(self, key, title=None, page_id=None):
        if page_id:
            candidates = [(page_id, True)]
        else:
            candidates = [(block["id"], block["child_page"]["title"].endswith(f" [{key}]"))
                          for block in self.children(self.parent) if block["type"] == "child_page"
                          and (block["child_page"]["title"] == title or block["child_page"]["title"].endswith(f" [{key}]"))]
        channel, stamp = key.removeprefix("RC-").split("-", 1)
        footer = f"\n회의 원문\nhttps://app.slack.com/archives/{channel}/p{stamp.replace('.', '')}"
        matches = []
        for candidate, expected in candidates:
            page = self.request("GET", f"pages/{candidate}")
            if page.get("parent", {}).get("page_id") != self.parent or page.get("in_trash") or page.get("archived"):
                raise Review("회의록 페이지가 지정된 상위 페이지 아래에 있는지 확인해 주세요.")
            managed = []
            for block in self.children(page["id"]):
                if block["type"] == "paragraph":
                    content = stored_text(block)
                    if content.startswith(f"회의록 식별자 {key}\n") or content.endswith(footer):
                        managed.append((page["id"], page["url"], block["id"], content))
            if expected and not managed:
                raise Review("회의록의 관리 문단이 이동하거나 수정되었습니다. 운영자가 확인해 주세요.")
            matches.extend(managed)
        if len(matches) > 1:
            raise Review("같은 Slack 안건의 관리 본문이 여러 개입니다. 운영자가 확인해 주세요.")
        return next(iter(matches), None)

    def create(self, key, title, content):
        return self.request("POST", "pages", {
            "parent": {"type": "page_id", "page_id": self.parent},
            "properties": {"title": {"type": "title", "title": rich_text(title)}},
            "children": [paragraph(content)],
        })

    def update(self, block, content):
        self.request("PATCH", f"blocks/{block}", paragraph(content))


class DiscussionPage:
    """A human-titled page. Its source permalink identifies our single managed block."""

    def __init__(self, notion, title, source, state):
        self.notion, self.title, self.source, self.state = notion, title, source, state

    def locate(self, key, title=None, page_id=None):
        api = self.notion
        candidates = [self.state["page"]] if self.state.get("page") else [
            block["id"] for block in api.children(api.parent)
            if block["type"] == "child_page" and block["child_page"]["title"] == self.title]
        found = []
        for page_id in candidates:
            page = api.request("GET", f"pages/{page_id}")
            if page.get("parent", {}).get("page_id") != api.parent or page.get("in_trash") or page.get("archived"):
                continue
            for block in api.children(page_id):
                if "paragraph" not in block:
                    continue
                body = stored_text(block)
                if body.endswith("\n회의 원문\n" + self.source):
                    found.append((page_id, page["url"], block["id"], body))
        if len(found) > 1:
            raise Review("같은 회의 원문에 연결된 관리 본문이 여러 개입니다.")
        return next(iter(found), None)

    def create(self, key, title, content):
        result = self.notion.request("POST", "pages", {
            "parent": {"type": "page_id", "page_id": self.notion.parent},
            "properties": {"title": {"type": "title", "title": rich_text(title)}},
            "children": [paragraph(content)]})
        self.state["page"] = result["id"]

    def update(self, block, content):
        self.notion.update(block, content)
