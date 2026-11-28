"""Render Slack replies while retaining the original text and delivery metadata."""

from html import escape, unescape
import re
from urllib.parse import urlsplit


FIELDS = set((
    "안건|목표|목적|필요한 결정|결정|범위|제약|비공개 채널|초대 사용자|참여 역할|사전 자료|"
    "확인한 사전 자료|자료|자료 버전|질문|기대 답변|선행 결론|결론|결과|실행안|근거|이견|"
    "이견과 영향|영향|권고|확정 결정|확정 내용|후속 작업|다음 단계|완료 기준|검증 결과|"
    "미확인 항목|회의록|회의록 인계|회의록 반영 상태|회의 원문|질문 원문|사용자 원문|"
    "사용자 결정 원문|다음 행동|미완료 이유|Notion|Sheets"
).split("|"))
FIELD = re.compile(r"^([ \t]*)(?:[-*•]\s+)?(\*{0,2})([^:：·*\n]{1,28})\s*(.*)$")
FIELD_SEPARATOR = re.compile(r"^[:：·]\s*(.*)$")
LIST = re.compile(r"^([ \t]*)(?:[-*•]|\d+[.)])\s+")
HEADING = re.compile(r"^#{1,6}\s+(.+)$")
MEETING_HEADING = re.compile(r"^(?:(?:✅ )?\[(?:승인 대기건|기록 완료)\]|회의 |착수 제안 |[A-Za-z_]+ (?:검토 요청|인계 초안|회의록 인계)|[A-Za-z_]+ · 자료 )")
INLINE = re.compile(
    r"`(?P<code>[^`\n]+)`|\*\*(?P<bold>[^*\n]+)\*\*"
    r"|\[(?P<label>[^\]\n]+)\]\((?P<markdown>https?://[^\s<>()]+)\)"
    r"|<(?P<slack>https?://[^\s<>|]+)(?:\|(?P<name>[^<>\n]+))?>"
    r"|(?P<bare>https?://[^\s<>\[\]{}|`]+)"
)


def valid_url(value):
    if any(char.isspace() or ord(char) < 32 or char in '<>\\|' for char in value):
        return False
    try:
        url = urlsplit(value)
        return url.scheme in {"http", "https"} and bool(url.hostname) and url.username is None
    except ValueError:
        return False


def title_link(title, url):
    """Encode a known document title for the outbound Slack renderer."""
    if not valid_url(url):
        return url
    label = escape(" ".join(title.split()), quote=False).replace("|", "&#124;")
    return f"<{escape(url, quote=False)}|{label}>" if label else url


def text_element(value, style=None):
    element = {"type": "text", "text": value}
    if style:
        element["style"] = {style: True}
    return element


def inline_elements(value):
    offset = 0
    for match in INLINE.finditer(value):
        if match.start() > offset:
            yield text_element(value[offset:match.start()])
        offset = match.end()
        if match["code"] or match["bold"]:
            style = "code" if match["code"] else "bold"
            yield text_element(match[style], style)
            continue
        original = match["markdown"] or match["slack"] or match["bare"]
        url_text = original.rstrip(".,;!?。…)") if match["bare"] else original
        url = unescape(url_text)
        if not valid_url(url):
            yield text_element(match[0])
            continue
        label = match["label"] or match["name"]
        host = urlsplit(url).hostname
        if not label and (host in {"notion.so", "www.notion.so", "app.notion.com", "notion.site"}
                          or host.endswith(".notion.site")):
            label = "Notion 문서"
        yield {"type": "link", "url": url, "text": unescape(label) if label else url}
        if url_text != original:
            yield text_element(original[len(url_text):])
    if offset < len(value):
        yield text_element(value[offset:])


def labeled_line(line):
    field = FIELD.fullmatch(line)
    if not field:
        return None
    indent, emphasis, label, rest = field.groups()
    label = label.strip()
    if label not in FIELDS and not re.fullmatch(r"[A-Z]", label):
        return None
    separator = FIELD_SEPARATOR.fullmatch(rest.removeprefix(emphasis).lstrip())
    if not separator:
        return None
    value = separator[1]
    if emphasis and not rest.lstrip().startswith(emphasis):
        value = value.removeprefix(emphasis).lstrip()
    return indent, label, value


def slack_reply(text):
    """Return chat.postMessage/chat.update fields without altering the source text."""
    elements = []
    changed = False
    in_code = False
    for number, line in enumerate(text.splitlines(keepends=True)):
        body = line.rstrip("\r\n")
        end = line[len(body):]
        if body.lstrip().startswith("```"):
            in_code = not in_code
            elements.append(text_element(line))
            continue
        if in_code:
            elements.append(text_element(line))
            continue
        if field := labeled_line(body):
            indent, label, value = field
            elements.extend((text_element(indent + "• "), text_element(f"{label} :", "bold")))
            body = " " + value if value else ""
            changed = True
        elif heading := HEADING.fullmatch(body):
            elements.append(text_element(heading[1], "bold"))
            body = ""
            changed = True
        elif number == 0 and MEETING_HEADING.match(body) and not INLINE.search(body):
            elements.append(text_element(body, "bold"))
            body = ""
            changed = True
        elif body.startswith("• ") or LIST.match(body):
            changed = True
        parts = list(inline_elements(body + end))
        changed |= any(part["type"] == "link" or "style" in part for part in parts)
        elements.extend(parts)
    blocks = [{"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": elements}]}] if changed else []
    return {"text": text, "mrkdwn": False, "parse": "none", "blocks": blocks}
