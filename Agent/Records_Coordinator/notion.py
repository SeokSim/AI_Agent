"""Reconcile a per-thread Notion page and update its managed meeting record."""

from datetime import datetime, timedelta, timezone
import json
import logging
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


def record_source(key):
    channel, stamp = key.removeprefix("RC-").split("-", 1)
    return f"https://app.slack.com/archives/{channel}/p{stamp.replace('.', '')}"


def save_managed_page(notion, key, title, content, state, checkpoint):
    from .contracts import digest

    api = notion.notion if isinstance(notion, DiscussionPage) else notion
    bindings = getattr(api, "catalog_store", None)
    # Both queues are serviced under the same worker lock. Persist the shared creation
    # intent before POST so even a restart and an eventually consistent catalogue query
    # cannot cause the other queue to create a second page for this thread.
    source = notion.source if isinstance(notion, DiscussionPage) else record_source(key) if bindings else None
    binding = (bindings.get("meeting_original", source) or {}) if bindings else {}
    catalog = api.meeting_data_source_id if bindings else None
    team = getattr(api, "meeting_team", None) or binding.get("team")
    parent = api.parent if bindings else None
    if binding.get("team") not in (None, team):
        raise Review("회의 원문에 기록된 Slack 워크스페이스와 현재 연결이 다릅니다.")
    if not binding.get("page") and (binding.get("catalog", catalog) != catalog
                                    or binding.get("parent", parent) != parent):
        raise Review("처음 접수한 저장 위치에서 미완료 회의록을 먼저 복구하세요.")
    def remember(**values):
        bindings.put("meeting_original", source, {"catalog": catalog, "team": team, "parent": parent, **values})
    historical_page = None
    if bindings and not binding and getattr(api, "original_history", None):
        historical_page, creating = api.original_history(source)
        if creating and not historical_page:
            remember(creating=True)
            binding = bindings.get("meeting_original", source)
    saved = state.get("page") or binding.get("page")
    if saved and historical_page and saved != historical_page:
        raise Review("이전 작업자의 원본 페이지와 이번 작업의 저장 기록을 확인하세요.")
    saved = saved or historical_page
    if binding.get("page") and saved != binding["page"]:
        raise Review("같은 Slack 원문에 저장된 회의록 페이지 ID가 서로 다릅니다.")
    if bindings and saved and not binding.get("page"):
        # Old lane-specific state may predate the shared binding. An already-split
        # thread must be reconciled before pinning either page as the original.
        prior = (find_meeting_section(api, title, source, None) if isinstance(notion, DiscussionPage)
                 else notion.locate(key, title))
        if prior and prior[0] != saved:
            raise Review("같은 Slack 원문의 기존 기록과 저장된 페이지가 일치하지 않습니다.")
    page = notion.locate(key, title, saved)
    if page:
        page_id, _, block, current = page
        if saved and saved != page_id:
            raise Review("회의록 페이지 ID가 이전 기록과 달라 확인이 필요합니다.")
        if bindings and (binding.get("page") != page_id or binding.get("catalog") != catalog
                         or binding.get("team") != team or binding.get("parent") != parent):
            remember(page=page_id)
        if block is None:
            if state.get("written"):
                raise Review("기존 관리 문단이 이동하거나 수정됐습니다. 같은 회의의 다른 자료는 보존했습니다.")
            if (state.get("adding_managed") and not state.pop("absence_confirmed", None)
                    and state.get("retry_managed") != digest(content)):
                raise Uncertain("기존 회의록에 추가한 관리 문단의 저장 결과를 확인하고 있습니다.")
            state.update(page=page_id, adding_managed=True)
            state.pop("retry_managed", None)
            checkpoint()
            try:
                notion.add_managed(page_id, content)
            except (Review, RuntimeError) as error:
                if not isinstance(error, Uncertain):
                    state.pop("adding_managed", None)
                    checkpoint()
                raise
        elif current != content:
            if digest(current) not in {state.get("written"), state.get("attempted_update")}:
                raise Review("Notion의 관리 문단이 저장 이후 변경됐습니다. 기존 내용을 확인해 주세요.")
            state["attempted_update"] = digest(content)
            checkpoint()
            notion.update(block, content)
    else:
        if saved:
            raise Review("기존 Notion 회의록을 지정 위치에서 찾을 수 없습니다.")
        if (state.get("creating") or binding.get("creating")) and not (
                state.get("absence_confirmed") or binding.get("retry_authorized")):
            raise Uncertain("페이지 생성 결과를 확인 중입니다. Notion에 페이지가 없음을 확인한 뒤 재시도해 주세요.")
        state["creating"] = True
        state.pop("absence_confirmed", None)
        checkpoint()
        if bindings:
            remember(creating=True)
        try:
            created = notion.create(key, title, content)
            if created and created.get("id"):
                state["page"] = created["id"]
                if bindings:
                    remember(page=created["id"])
                checkpoint()
        except (Review, RuntimeError) as error:
            if not isinstance(error, Uncertain):
                state["creating"] = False
                if bindings:
                    remember()
                checkpoint()
            raise
    verified = notion.locate(key, title, state.get("page") or (page[0] if page else None))
    if not verified or verified[3] != content or (state.get("page") and state["page"] != verified[0]):
        raise Uncertain("Notion 저장 내용을 다시 확인해야 합니다.")
    if bindings and binding.get("page") != verified[0]:
        remember(page=verified[0])
    state.update(page=verified[0], url=verified[1], written=digest(content), creating=False)
    state.pop("adding_managed", None)
    state.pop("retry_managed", None)
    state.pop("attempted_update", None)
    checkpoint()


class Notion:
    def __init__(self, parent, token, meeting_data_source_id=None):
        self.parent = str(UUID(parent))
        self.token = token
        self.meeting_data_source_id = str(UUID(meeting_data_source_id)) if meeting_data_source_id else None
        # Set only from a page whose approved catalogue and source property were read back.
        self.catalog_page = None
        self.catalog_blocks = set()
        self.catalog_store = None
        self.meeting_team = None
        self.original_history = None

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
        if self.meeting_data_source_id:
            source = self.request("GET", f"data_sources/{self.meeting_data_source_id}")
            verify_catalog_schema(source["properties"])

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
        return find_meeting_section(self, title, record_source(key), page_id, key=key)

    def sync_meeting_properties(self, page_id, source, values, state, checkpoint):
        """Fill the verified catalogue row and update only text we previously wrote."""
        path = f"pages/{page_id}"

        def wait(reason):
            if state.get("catalog_issue") != reason:
                state["catalog_issue"] = reason
                checkpoint()
                logging.getLogger("records_coordinator").warning("%s", reason)
            raise Uncertain(reason)

        def read_properties(*, allow_legacy=False):
            page = self.request("GET", path)
            parent = page.get("parent", {})
            if page.get("id") != page_id or page.get("in_trash") or page.get("archived"):
                raise Review("홈 회의록의 페이지와 Slack 원문 연결을 확인해 주세요.")
            if allow_legacy and parent.get("page_id") == self.parent:
                return None
            props = page.get("properties", {})
            if (parent.get("data_source_id") != self.meeting_data_source_id
                    or props.get("원본 URL", {}).get("url") != source):
                raise Review("홈 회의록의 페이지와 Slack 원문 연결을 확인해 주세요.")
            invalid = [name for name in values if props.get(name, {}).get("type") != "rich_text"
                       or not isinstance(props[name].get("rich_text"), list)]
            if invalid:
                wait("홈 회의록에 텍스트 속성을 복구해야 합니다. " + ", ".join(invalid))
            return props

        props = read_properties(allow_legacy=True)
        if props is None:
            return
        managed = state.setdefault("catalog_text", {})
        pending = state.get("pending_catalog_text", {})
        to_write = {}
        for name, value in values.items():
            spans = props[name]["rich_text"]
            # Keep a reader's formatting, links and mentions even if the letters match.
            if any(span.get("type") != "text" or span.get("text", {}).get("link")
                   or any(flag for key, flag in span.get("annotations", {}).items()
                          if key != "color" or flag != "default") for span in spans):
                continue
            current = "".join(span["plain_text"] for span in spans)
            if name in pending and current == pending[name]:
                managed[name] = current
            if (name in managed and current != managed[name]) or (name not in managed and current):
                continue
            if current != value:
                to_write[name] = value
        if not to_write:
            previous_pending = state.pop("pending_catalog_text", None)
            if state.pop("catalog_issue", None) or previous_pending:
                checkpoint()
            return
        # A Notion page PATCH has no revision precondition. Read the candidate fields
        # again just before writing; other properties never enter our PATCH.
        latest = read_properties()
        if any(latest[name] != props[name] for name in to_write):
            wait("홈 회의록 속성을 편집 중이어서 최신 값을 다시 대조합니다.")
        if pending != to_write:
            state["pending_catalog_text"] = to_write
            checkpoint()
        self.request("PATCH", path, {"properties": {
            name: {"rich_text": rich_text(value)} for name, value in to_write.items()}})
        verified = read_properties()
        if any("".join(s["plain_text"] for s in verified[name]["rich_text"]) != value
               for name, value in to_write.items()):
            wait("홈 회의록의 번호와 결정 요약을 다시 확인합니다.")
        managed.update(to_write)
        state.pop("pending_catalog_text", None)
        state.pop("catalog_issue", None)
        checkpoint()

    def create(self, key, title, content):
        return create_meeting_page(self, title, content)

    def update(self, block, content):
        if block in self.catalog_blocks:
            content = catalog_body(content)
        self.request("PATCH", f"blocks/{block}", paragraph(content))

    def add_managed(self, page, content):
        if page == self.catalog_page:
            content = catalog_body(content)
        self.request("PATCH", f"blocks/{page}/children", {"children": [paragraph(content)]})


CATALOG_SELECTIONS = {"분류": ("회의록",), "일정 구분": ("회의",),
                      "표시": ("운영 자료", "시험 자료"), "담당 에이전트": ("Records_Coordinator",)}


def verify_catalog_schema(properties):
    expected = {"자료명": "title", "회의·마감일": "date", "원본 URL": "url",
                **dict.fromkeys(CATALOG_SELECTIONS, "select")}
    for name, kind in expected.items():
        prop = properties.get(name, {})
        if prop.get("type") != kind:
            raise Review(f"홈 자료 목록의 {name} 속성({kind})을 확인해 주세요.")
        if kind == "select":
            options = {item["name"] for item in prop[kind]["options"]}
            if not options.issuperset(CATALOG_SELECTIONS[name]):
                raise Review(f"홈 자료 목록의 {name} 선택 항목을 확인해 주세요.")


def meeting_location(api, page):
    if page.get("in_trash") or page.get("archived"):
        return False
    parent = page.get("parent", {})
    catalog = getattr(api, "meeting_data_source_id", None)
    return parent.get("page_id") == api.parent or bool(catalog and parent.get("data_source_id") == catalog)


def meeting_candidates(api, title, source, legacy_key=None):
    catalog = getattr(api, "meeting_data_source_id", None)
    suffix = f" [{legacy_key}]" if legacy_key else None
    for block in api.children(api.parent):
        if block["type"] != "child_page":
            continue
        label = block["child_page"]["title"]
        legacy = bool(suffix and label.endswith(suffix))
        # The role's agenda title and the user's decision title can differ in either
        # storage location. Only the exact source in a managed block identifies an original.
        yield block["id"], legacy
    if not catalog:
        return
    filters = [{"property": "원본 URL", "url": {"equals": source}}]
    if title:
        filters.append({"property": "자료명", "title": {"equals": title}})
    if suffix:
        filters.append({"property": "자료명", "title": {"ends_with": suffix}})
    payload = {"page_size": 100, "filter": {"or": filters}}
    while True:
        response = api.request("POST", f"data_sources/{catalog}/query", payload)
        for candidate in response["results"]:
            if meeting_location(api, candidate):
                yield candidate["id"], candidate["properties"].get("원본 URL", {}).get("url") == source
        if not response.get("has_more"):
            return
        cursor = response.get("next_cursor")
        if not cursor or cursor == payload.get("start_cursor"):
            raise Review("홈 회의록 목록의 다음 페이지를 확인해 주세요.")
        payload["start_cursor"] = cursor


def find_meeting_section(api, title, source, page_id, *, key=None):
    """A thread owns one page. Its role documents and decisions have independent managed blocks."""
    footer = "\n회의 원문\n" + source
    channel, digits = source.rsplit("/", 2)[-2:]
    legacy_key = f"RC-{channel}-{digits[1:11]}.{digits[11:]}"
    candidates = [(page_id, True)] if page_id else meeting_candidates(api, title, source, legacy_key)
    if getattr(api, "meeting_data_source_id", None):
        api.catalog_page = None
        api.catalog_blocks.clear()
    matches = []
    for candidate, expected in candidates:
        page = api.request("GET", f"pages/{candidate}")
        if not meeting_location(api, page):
            raise Review("회의록이 지정된 홈 자료 목록 또는 기존 보관 페이지에 있는지 확인해 주세요.")
        in_catalog = (page.get("parent", {}).get("type") == "data_source_id" and
                      page.get("properties", {}).get("원본 URL", {}).get("url") == source)
        if in_catalog:
            api.catalog_page = candidate
        owned = []
        sibling = False
        for block in api.children(candidate):
            if block["type"] != "paragraph":
                continue
            body = stored_text(block)
            legacy = body.startswith(f"회의록 식별자 {legacy_key}\n")
            is_paper = body.partition("\n")[0].endswith(" — 회의 자료와 회의록")
            if not (legacy or is_paper or body.startswith(("핵심 요약\n", "확정 결정\n"))):
                continue
            if in_catalog and not legacy and "\n회의 원문\n" not in body:
                # Keep the canonical wire representation for the existing digest and external-edit check.
                body += "\n" + footer
            if not legacy and not body.endswith(footer):
                continue
            if in_catalog:
                api.catalog_blocks.add(block["id"])
            if is_paper == (key is None):
                owned.append((candidate, page["url"], block["id"], body))
            else:
                sibling = True
        if len(owned) > 1:
            raise Review("같은 회의록의 관리 문단이 여러 개여서 원본을 확인해야 합니다.")
        if owned:
            matches.extend(owned)
        elif sibling:
            matches.append((candidate, page["url"], None, None))
        elif expected:
            raise Review("회의록의 원문 또는 관리 문단이 변경됐습니다. 기존 페이지를 확인해 주세요.")
    if len(matches) > 1:
        raise Review("같은 Slack 원문에 연결된 회의록이 여러 개여서 원본을 확인해야 합니다.")
    return next(iter(matches), None)


def catalog_body(content):
    # The source is already a clickable property. Restore it when reading to preserve existing signatures.
    body, separator, _ = content.rpartition("\n\n회의 원문\n")
    return body if separator else content


def create_meeting_page(api, title, content):
    parent = {"type": "page_id", "page_id": api.parent}
    title_property = {"type": "title", "title": rich_text(title)}
    properties = {"title": title_property}
    catalog = getattr(api, "meeting_data_source_id", None)
    if catalog:
        # Every managed source ends with the Slack root permalink. Use its meeting time, not the save time.
        stamp = re.search(r"\n회의 원문\nhttps://app\.slack\.com/archives/[CG][A-Z0-9]+/p([0-9]{10})[0-9]{6}\Z", content)
        if not stamp:
            raise Review("홈 회의록의 날짜를 정할 Slack 회의 원문을 확인해 주세요.")
        when = datetime.fromtimestamp(int(stamp[1]), timezone(timedelta(hours=9)))
        display = "시험 자료" if title.startswith(("[시험]", "[테스트]")) else "운영 자료"
        parent = {"type": "data_source_id", "data_source_id": catalog}
        properties = {"자료명": title_property, "회의·마감일": {"date": {"start": when.isoformat()}},
                      "원본 URL": {"url": content.rsplit("\n", 1)[-1]},
                      "분류": {"select": {"name": "회의록"}}, "표시": {"select": {"name": display}},
                      "일정 구분": {"select": {"name": "회의"}}, "담당 에이전트": {"select": {"name": "Records_Coordinator"}}}
        content = catalog_body(content)
    return api.request("POST", "pages", {"parent": parent, "properties": properties, "children": [paragraph(content)]})


class DiscussionPage:
    """A human-titled page. Its source permalink identifies our single managed block."""

    def __init__(self, notion, title, source, state):
        self.notion, self.title, self.source, self.state = notion, title, source, state

    def locate(self, key, title=None, page_id=None):
        return find_meeting_section(self.notion, self.title, self.source, page_id or self.state.get("page"))

    def create(self, key, title, content):
        return create_meeting_page(self.notion, title, content)

    def update(self, block, content):
        self.notion.update(block, content)

    def add_managed(self, page, content):
        self.notion.add_managed(page, content)
