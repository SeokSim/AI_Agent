"""Publish the approved versions of operating guides into their existing Notion role cards."""

from collections import defaultdict
from pathlib import PurePosixPath
import re
from urllib.parse import quote

from Agent.Project_Lead.meeting_protocol import ROLE_NAMES

from .contracts import COMMIT_URL, SHA, Review, Uncertain, excluded, fits, repo_path
from .git_records import GitRecords, MAX_FILE_BYTES, WORKSPACE_URL, internal_links, safe_text
from .notion import rich_text


ROLE_CARDS = ROLE_NAMES | {"Project_Lead"}
COMMON = "공통 작성 기준"
LABELS = {"OPERATIONS.md": "운영지침", "README.md": "시작 안내", "SLACK.md": "Slack 운영 안내",
          "VERIFICATION.md": "검증 기록", "settings.example.toml": "설정 예시",
          "requirements.txt": "Python 의존성", "slack-manifest.json": "Slack 앱 구성"}
BLOB_URL = COMMIT_URL.replace("/commit/", "/blob/")
MARKER = "승인된 Git 원본"
REMOVED = "이 버전에서 삭제됨 · Git 변경 보기"
PERSONAL_DIR = re.compile(r"(?i)\b[A-Z]:[\\/]+Users[\\/]+[^\\/\s`\x22<>]+")
SLACK_ID = re.compile(r"(?<![a-zA-Z0-9])[ABCGTUW][0-9][A-Z0-9]{8,}(?![a-zA-Z0-9])")
UUID_TEXT = re.compile(r"(?i)(?<![\da-f])(?:[\da-f]{8}-[\da-f]{4}-[\da-f]{4}-[\da-f]{4}-[\da-f]{12}|[\da-f]{32})(?![\da-f])")


def guide_card(path):
    parts = PurePosixPath(repo_path(path)).parts
    name = parts[-1]
    if excluded(path) or name.startswith("."):
        return None
    if name.endswith(".md") and (len(parts) == 1 or parts[:-1] in {("Agent",), ("Agent", "Common")}):
        return COMMON
    if len(parts) == 3 and parts[0] == "Agent" and parts[1] in ROLE_CARDS:
        return parts[1] if name.endswith(".md") or name in LABELS else None
    if parts[:2] == (".codex", "agents") and len(parts) == 3:
        return next((role for role in ROLE_CARDS if name == role.lower() + ".toml"), None)
    return None


def display_source(git, revision, path):
    entry = git.tree(git.shared, revision, path)
    if entry is None:
        return None
    if int(git.run(git.shared, "cat-file", "-s", entry[1], read=True)) > MAX_FILE_BYTES:
        raise Review("역할 카드에 넣을 파일 크기를 확인하세요.")
    data = git.run(git.shared, "cat-file", "blob", entry[1], read=True)
    if b"\0" in data:
        raise Review("역할 카드에는 UTF-8 텍스트 원본이 필요합니다.")
    text = data.decode("utf-8-sig")
    text = WORKSPACE_URL.sub(lambda m: "[로컬 내부 링크]" if internal_links(m[0]) else m[0], text)
    text = PERSONAL_DIR.sub("%USERPROFILE%", text)
    text = SLACK_ID.sub("[로컬 Slack ID]", text)
    def share_uuid(match):
        value = match[0]
        example_number = path.endswith("/settings.example.toml") and re.fullmatch(
            r"00000000-0000-0000-0000-0000000000[0-9]{2}", value)
        return value if set(value) <= {"0", "-"} or example_number else "[로컬 식별자]"
    text = UUID_TEXT.sub(share_uuid, text)
    safe_text(text)
    return text


def plain(parts):
    return "".join(p.get("plain_text", p.get("text", {}).get("content", "")) for p in parts)


def linked(label, href):
    parts = rich_text(label)
    parts[0]["text"]["link"] = {"url": href}
    return parts[0]


def file_marker(path):
    return BLOB_URL + "codex/records-review/" + quote(path, safe="/")


def markdown_text(text):
    # Keep every source character copyable and make the headings stand out when expanded.
    result, start = [], 0
    for heading in re.finditer(r"(?m)^#{1,6} [^\n]+", text):
        result.extend(rich_text(text[start:heading.start()]))
        bold = rich_text(heading[0])
        for part in bold:
            part["annotations"] = {"bold": True}
        result.extend(bold)
        start = heading.end()
    result.extend(rich_text(text[start:]))
    return result if len(result) < 96 else rich_text(text)


def file_content(path, revision, text):
    marker = linked(REMOVED, COMMIT_URL + revision) if text is None else linked(
        MARKER, BLOB_URL + revision + "/" + quote(path, safe="/"))
    visible = text if text is not None else "이 파일은 이 버전부터 사용하지 않습니다."
    if path.endswith(".md"):
        parts = markdown_text(visible) + rich_text("\n\n") + [marker]
        payload = {"type": "paragraph", "paragraph": {"rich_text": parts}}
    else:
        language = {".toml": "toml", ".json": "json"}.get(PurePosixPath(path).suffix, "plain text")
        parts = rich_text(visible)
        payload = {"type": "code", "code": {"language": language, "rich_text": parts, "caption": [marker]}}
    if len(parts) > 100:
        raise Review("파일 전체를 한 번에 검증할 수 있는 Notion 본문 크기를 초과했습니다.")
    return payload


def owned_revision(item, path):
    kind = item["type"]
    if kind not in {"paragraph", "code"}:
        return None
    parts = item[kind].get("caption" if kind == "code" else "rich_text", [])
    if not parts:
        return None
    last = parts[-1]
    label = plain([last])
    url = (last.get("text", {}).get("link") or {}).get("url", "")
    if label == REMOVED:
        match = re.fullmatch(re.escape(COMMIT_URL) + r"([a-f0-9]{40})", url)
    elif label == MARKER:
        match = re.fullmatch(re.escape(BLOB_URL) + r"([a-f0-9]{40})/" + re.escape(quote(path, safe="/")), url)
    else:
        return None
    return match[1] if match else None


def content_matches(item, desired):
    kind = desired["type"]
    if item["type"] != kind:
        return False
    def spans(parts):
        # Notion may split or merge adjacent text with the same formatting.
        result = []
        for p in parts:
            styles = {key: val for key, val in p.get("annotations", {}).items() if val and val != "default"}
            style = (styles, (p.get("text", {}).get("link") or {}).get("url"))
            if result and result[-1][0] == style:
                result[-1][1] += plain([p])
            else:
                result.append([style, plain([p])])
        return result
    actual, target = item[kind], desired[kind]
    return (actual.get("language") == target.get("language") and
            all(spans(actual.get(key, [])) == spans(target.get(key, [])) for key in ("rich_text", "caption")))


def role_pages(notion, source, roles):
    result, payload = {}, {"page_size": 100}
    while True:
        response = notion.request("POST", f"data_sources/{source}/query", payload)
        for page in response["results"]:
            name = plain(page["properties"]["역할·기준"]["title"])
            if name in roles and not page.get("in_trash"):
                if name in result:
                    raise Review("같은 이름의 역할 카드가 여러 개여서 원본을 확인해야 합니다.")
                result[name] = page["id"]
        if not response.get("has_more"):
            break
        cursor = response.get("next_cursor")
        if not cursor or cursor == payload.get("start_cursor"):
            raise Review("역할 보드의 다음 페이지를 확인하세요.")
        payload["start_cursor"] = cursor
    if result.keys() != roles:
        raise Review("권한 또는 역할 보드의 카드 제목을 확인하세요.")
    return result


def managed_toggle(blocks, path):
    matches = [b for b in blocks if b["type"] == "toggle" and any(
        (p.get("text", {}).get("link") or {}).get("url") == file_marker(path)
        for p in b["toggle"]["rich_text"])]
    if len(matches) > 1:
        raise Review("한 파일의 운영 원문이 여러 개입니다. 역할 카드를 확인하세요.")
    return matches[0] if matches else None


def save_existing(notion, git, toggle, path, revision, desired):
    rows = [(b, old) for b in notion.children(toggle["id"]) if (old := owned_revision(b, path))]
    if len(rows) != 1:
        raise Review("역할 카드의 원본 문단이 편집되거나 여러 개여서 확인이 필요합니다.")
    item, old = rows[0]
    previous = file_content(path, old, display_source(git, old, path))
    if not content_matches(item, previous):
        raise Review("Notion에서 파일 원문이 편집됐습니다. 기존 편집을 보존했습니다.")
    if old == revision or git.run(git.shared, "merge-base", "--is-ancestor", revision, old, allow=(1,)) == 0:
        return
    if git.run(git.shared, "merge-base", "--is-ancestor", old, revision, allow=(1,)) != 0:
        raise Review("운영 원문의 두 Git 버전이 같은 검토 이력에 있는지 확인하세요.")
    notion.request("PATCH", f"blocks/{item['id']}", {desired["type"]: desired[desired["type"]]})
    if not content_matches(notion.request("GET", f"blocks/{item['id']}"), desired):
        raise Uncertain("역할 카드 본문을 저장한 후 다시 읽은 값이 다릅니다.")


def sync_changed_guides(notion, data_source_id, shared_git_path, source_commit, paths):
    """Write only approved Git files. Existing handwritten notes and linked views stay in place."""
    if not fits(SHA, source_commit):
        raise Review("역할 원문에 사용할 승인된 Git 커밋을 확인하세요.")
    git = GitRecords(shared_git_path, shared_git_path, "codex/records-review")
    grouped = defaultdict(dict)
    for path, kind in paths.items():
        if not (role := guide_card(path)):
            continue
        text = display_source(git, source_commit, path)
        if kind not in {"A", "M", "D"} or (text is None) != (kind == "D"):
            raise Review("역할 지침의 변경 종류가 Git 원본과 다릅니다.")
        grouped[role][path] = file_content(path, source_commit, text)
    pages = role_pages(notion, data_source_id, grouped.keys()) if grouped else {}
    for role, guides in grouped.items():
        page = pages[role]
        blocks = list(notion.children(page))
        new = []
        for path, content in guides.items():
            toggle = managed_toggle(blocks, path)
            if toggle:
                save_existing(notion, git, toggle, path, source_commit, content)
            else:
                name = PurePosixPath(path).name
                label = "Codex 호출 설정" if path.startswith(".codex/agents/") else LABELS.get(name, "운영 자료")
                new.append((path, {"type": "toggle", "toggle": {
                    "rich_text": rich_text(label + " · ") + [linked(path, file_marker(path))], "children": [content]}}))
        for n in range(0, len(new), 3):
            batch = new[n:n + 3]
            data = {"children": [item for _, item in batch]}
            history = next((i for i, b in enumerate(blocks) if b["type"].startswith("heading_")
                            and plain(b[b["type"]]["rich_text"]) == "정책·지침 변경 이력"), None)
            if history:
                data["after"] = blocks[history-1]["id"]
            notion.request("PATCH", f"blocks/{page}/children", data)
            blocks = list(notion.children(page))
            for path, _ in batch:
                toggle = managed_toggle(blocks, path)
                if toggle is None:
                    raise Uncertain("역할 카드에 추가된 파일 원문의 위치를 다시 확인하세요.")
                save_existing(notion, git, toggle, path, source_commit, guides[path])
    return {name: len(guides) for name, guides in grouped.items()}
