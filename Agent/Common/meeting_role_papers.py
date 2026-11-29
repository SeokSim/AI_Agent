"""Format and verify independent Notion papers written for a single meeting."""

from itertools import groupby
import re

from Agent.Common.slack_reply import inline_elements
from Agent.Records_Coordinator.contracts import Review
from Agent.Records_Coordinator.meetings import reader_text
from Agent.Records_Coordinator.notion import paragraph, rich_text, stored_text


TABLE_TOKENS = re.compile(r"<https?://[^\s<>|]+\|[^<>\n]+>|\\[\\|]|(?P<separator>\|)")


def source_text(value):
    return re.sub(r"slackMessage://app\.slack\.com/[^\s<>|)]+", "Slack 원문", reader_text(value))


def document_text(value):
    value = re.sub(r"(?m)^#{1,6}\s+", "", source_text(value))
    value = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", value)
    return re.sub(r"(?m)^[-*] ", "• ", value)


def is_role_page(entry):
    # Old submissions keep their already shared paragraph links.
    return entry.get("kind") == "material" and "project" in entry


def project_name(entry):
    return " ".join((entry.get("project") or "").split()) or "프로젝트 미지정"


def paper_title(entry):
    return f"{project_name(entry)} · {entry['role']} · {' '.join(entry['heading'].split())}"


def paper_content(entry, clean=document_text):
    body = clean(entry["body"])
    opinion, marker, references = body.rpartition("\n\n근거\n")
    if not marker:
        opinion = body
    missing = clean(entry.get("missing") or "")
    if missing:
        opinion = opinion.removesuffix("\n\n추가로 필요한 자료\n" + missing)
    return [
        ("프로젝트 : " + project_name(entry), f"안건 : {entry['topic']}\n담당 : {entry['role']}"),
        ("의견과 적용 방안", opinion),
        ("판단 근거와 참고 자료", references or "제출 자료에 별도 출처가 기재되지 않았습니다."),
        ("미확인 사항", missing or "이 검토에서 별도로 제기된 사항이 없습니다."),
    ]


def labelled_paragraph(label, detail):
    block = paragraph(detail)
    spans = block["paragraph"]["rich_text"]
    spans.insert(0, {"type": "text", "text": {"content": label + "\n"}, "annotations": {"bold": True}})
    if len(spans) > 100:
        raise Review("역할 자료가 한 문단의 저장 범위를 초과했습니다.")
    return block


def paper_spans(value):
    spans = []
    for part in inline_elements(value):
        label = part["text"]
        url = part.get("url")
        if url and (label == url or label == "Notion 문서"):
            label = "자료 원문"
        pieces = rich_text(label)
        for span in pieces:
            if url:
                span["text"]["link"] = {"url": url}
            if part.get("style"):
                span["annotations"] = part["style"]
        spans.extend(pieces)
    if len(spans) > 100:
        raise Review("역할 자료의 서식 구간이 Notion의 저장 범위를 초과했습니다.")
    return spans


def text_block(kind, value, children=None):
    data = {"rich_text": paper_spans(value)}
    if children:
        data["children"] = children
    return {"type": kind, kind: data}


def table_cells(line):
    cells = []
    start = 0
    for token in TABLE_TOKENS.finditer(line):
        if token["separator"]:
            cells.append(line[start:token.start()].replace(r"\|", "|").strip())
            start = token.end()
    cells.append(line[start:].replace(r"\|", "|").strip())
    return cells


def table_block(lines):
    if not 3 <= len(lines) <= 41 or not all(re.fullmatch(r"\|.+\|", line) for line in lines):
        return None
    rows = [table_cells(line[1:-1]) for line in lines]
    width = len(rows[0])
    if (not 2 <= width <= 4 or any(len(row) != width for row in rows)
            or not all(re.fullmatch(r":?-{3,}:?", cell) for cell in rows[1])):
        return None
    return {"type": "table", "table": {"table_width": width, "has_column_header": True,
            "children": [{"type": "table_row", "table_row": {"cells": [paper_spans(cell) for cell in row]}}
                         for row in [rows[0], *rows[2:]]]}}


def detail_blocks(detail, *, references=False):
    blocks = []
    for part in re.split(r"\n\s*\n", detail):
        for is_table, lines in groupby((line.strip() for line in part.splitlines()),
                                       key=lambda line: line.startswith("|")):
            lines = list(lines)
            if is_table and not references:
                blocks.append(table_block(lines) or text_block("paragraph", "\n".join(lines)))
            else:
                for line in lines:
                    if heading := re.fullmatch(r"#{1,6}\s+(.+)", line):
                        blocks.append(text_block("heading_3", heading[1]))
                    elif bullet := re.fullmatch(r"[-*•]\s+(.+)", line):
                        blocks.append(text_block("bulleted_list_item", bullet[1]))
                    elif line:
                        blocks.append(text_block("bulleted_list_item" if references else "paragraph", line))
    return blocks


def paper_blocks(entry):
    blocks = []
    for label, detail in paper_content(entry, source_text):
        blocks.append(text_block("heading_2", label))
        if label == "판단 근거와 참고 자료" and "\n" in detail:
            blocks.append(text_block("toggle", "근거와 참고 자료 펼치기", detail_blocks(detail, references=True)))
        else:
            blocks.extend(detail_blocks(detail))
    if len(blocks) > 100 or any(len(block[block["type"]].get("children", [])) > 100 for block in blocks):
        raise Review("역할 자료의 문단이 Notion의 한 번 저장 범위를 초과했습니다.")
    return blocks


def span_signature(spans):
    def style(span):
        link = (span.get("text", {}).get("link") or {}).get("url")
        annotations = span.get("annotations", {})
        return link, bool(annotations.get("bold")), bool(annotations.get("code"))
    return [(key, "".join(span.get("plain_text", span.get("text", {}).get("content", "")) for span in parts))
            for key, parts in groupby(spans, style)]


def paper_signature(blocks, notion=None):
    signature = []
    for block in blocks:
        kind = block["type"]
        payload = block[kind]
        if kind in ("table", "toggle"):
            children = notion.children(block["id"]) if notion else payload.get("children", [])
            detail = (payload.get("table_width"), payload.get("has_column_header")) if kind == "table" else None
            signature.append((kind, span_signature(payload.get("rich_text", [])), detail,
                              paper_signature(children, notion)))
        elif kind == "table_row":
            signature.append((kind, [span_signature(cell) for cell in payload["cells"]]))
        else:
            signature.append((kind, span_signature(payload.get("rich_text", []))))
    return signature


def blocks_match(notion, actual_blocks, expected_blocks):
    return paper_signature(actual_blocks, notion) == paper_signature(expected_blocks)


def create_paper(notion, parent, entry):
    return notion.request("POST", "pages", {
        "parent": {"type": "page_id", "page_id": parent},
        "properties": {"title": {"type": "title", "title": rich_text(paper_title(entry))}},
        "children": paper_blocks(entry)})


def verify_parent(notion, page_id, parent):
    page = notion.request("GET", f"pages/{page_id}")
    owner = page.get("parent", {}).get("page_id") or ""
    if (page["id"].replace("-", "") != page_id.replace("-", "") or page.get("in_trash") or page.get("archived")
            or owner.replace("-", "") != parent.replace("-", "")):
        raise Review("저장된 역할 페이지가 이동하거나 휴지통에 있습니다. 기존 링크를 확인해 주세요.")


def matching_papers(notion, parent, used, entry, returned_id=None):
    expected = [title + "\n" + detail for title, detail in paper_content(entry)]
    matches = []
    if returned_id:
        verify_parent(notion, returned_id, parent)
        candidates = [returned_id]
    else:
        candidates = [child["id"] for child in notion.children(parent)
                      if child["id"] not in used and child["type"] == "child_page"
                      and child["child_page"]["title"] == paper_title(entry)]
    for candidate in candidates:
        blocks = list(notion.children(candidate))
        legacy = (all(block["type"] == "paragraph" for block in blocks)
                  and [stored_text(block) for block in blocks] == expected)
        if not legacy and not blocks_match(notion, blocks, paper_blocks(entry)):
            raise Review("같은 제목의 역할 문서가 다른 내용을 담고 있습니다. 기존 문서를 확인해 주세요.")
        matches.append(candidate)
    return matches
