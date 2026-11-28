"""Format and verify independent Notion papers written for a single meeting."""

import re

from Agent.Records_Coordinator.contracts import Review
from Agent.Records_Coordinator.meetings import reader_text
from Agent.Records_Coordinator.notion import paragraph, rich_text, stored_text


def document_text(value):
    value = re.sub(r"(?m)^#{1,6}\s+", "", reader_text(value))
    value = re.sub(r"slackMessage://app\.slack\.com/[^\s<>|)]+", "Slack 원문", value)
    value = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", value)
    return re.sub(r"(?m)^[-*] ", "• ", value)


def is_role_page(entry):
    # Old submissions keep their already shared paragraph links.
    return entry.get("kind") == "material" and "project" in entry


def project_name(entry):
    return " ".join((entry.get("project") or "").split()) or "프로젝트 미지정"


def paper_title(entry):
    return f"{project_name(entry)} · {entry['role']} · {' '.join(entry['heading'].split())}"


def paper_content(entry):
    body = document_text(entry["body"])
    opinion, marker, references = body.rpartition("\n\n근거\n")
    if not marker:
        opinion = body
    missing = document_text(entry.get("missing") or "")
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


def create_paper(notion, parent, entry):
    return notion.request("POST", "pages", {
        "parent": {"type": "page_id", "page_id": parent},
        "properties": {"title": {"type": "title", "title": rich_text(paper_title(entry))}},
        "children": [labelled_paragraph(label, detail) for label, detail in paper_content(entry)]})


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
        if (not all(block["type"] == "paragraph" for block in blocks)
                or [stored_text(block) for block in blocks] != expected):
            raise Review("같은 제목의 역할 문서가 다른 내용을 담고 있습니다. 기존 문서를 확인해 주세요.")
        matches.append(candidate)
    return matches
