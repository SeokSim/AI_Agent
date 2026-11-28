"""Read a peer's Slack review against the role papers saved for that meeting turn."""

from html import unescape
import re

from .contracts import TS, fits
from .meetings import reader_text
from .notion import NOTION_LINK


def paper_link(paper):
    label = " ".join(paper["title"].split()).translate(str.maketrans({"|": "·", "<": "〈", ">": "〉"}))
    return f"<{paper['url']}|{label[:230]}>"


def formal_paper_note(role, fields, request, request_ts, verified, note, papers, initial_requests, peer_receipt):
    """Reconcile a structured Lead handoff with the original requests and published role papers."""
    waiting = "자료 확인 대기 · 이 검토 요청의 발행 자료와 리드가 접수한 회신을 대조할 수 없습니다."
    if (type(request.get("paper_workflow")) is not int or request["paper_workflow"] != 1
            or type(fields.get("paper_workflow")) is not int or fields["paper_workflow"] != 1
            or not isinstance(fields.get("paper_url"), str)
            or (verified and fields["paper_url"] != verified.get("paper_url"))):
        return waiting
    peers = request.get("paper_phase") == "peers"
    if (fields.get("paper_phase") == "peers") != peers:
        return waiting
    references = request.get("peer_papers") if peers else {role: {"url": fields["paper_url"], "ts": request_ts}}
    if not isinstance(references, dict) or role not in references:
        return waiting
    matched = {}
    for name, reference in references.items():
        if not isinstance(reference, dict) or not fits(TS, reference.get("ts")):
            return waiting
        first = initial_requests.get((name, reference["ts"]))
        rows = [p for p in papers if p["role"] == name and p["ts"] == reference["ts"]]
        if (not first or len(rows) != 1 or rows[0]["url"] != reference.get("url")
                or not re.fullmatch(NOTION_LINK, rows[0]["url"]) or "#" in rows[0]["url"]
                or (first.get("project_name"), first.get("agenda_title")) != (rows[0]["project"], rows[0]["topic"])):
            return waiting
        matched[name] = rows[0]
    if matched[role]["url"] != fields["paper_url"] or len({p["url"] for p in matched.values()}) != len(matched):
        return waiting
    links = ["역할 검토 자료 · " + paper_link(matched[role])]
    if not verified:
        return "발행한 역할 자료를 확인했습니다. 리드의 원문 회신 대조는 대기 중입니다.\n" + links[0]
    if verified.get("request_ts") != references[role]["ts"]:
        return waiting
    if peers:
        others = set(matched) - {role}
        reviewed = fields.get("peer_roles")
        if (not others or not isinstance(reviewed, list) or not all(isinstance(v, str) for v in reviewed)
                or len(reviewed) != len(others) or set(reviewed) != others
                or verified.get("peer_roles") != reviewed):
            return waiting
        links.append("상호 검토한 자료 · " + ", ".join(paper_link(matched[name]) for name in sorted(others)))
        if review_url := fields.get("peer_review_url"):
            if not peer_receipt or peer_receipt["state"] != "saved" or peer_receipt["url"] != review_url:
                return waiting
            links.append("상호 검토 근거 · " + paper_link(peer_receipt))
    return note + "\n" + "\n".join(links)


def peer_review_note(message, fields, *, role, thread, papers):
    """Caller authenticates the Slack bot. Papers come from the worker's scoped receipts."""
    group = fields.get("trigger")
    stamp = message.get("ts")
    if (fields.get("stage") != "peer_review" or fields.get("thread") != thread
            or message.get("thread_ts") != thread or fields.get("origin") != group
            or not fits(TS, group) or not fits(TS, stamp) or not thread <= group < stamp):
        return None
    documents = {}
    for paper in papers:
        if paper["ts"] != group:
            continue
        author = paper["role"]
        if author in documents:
            return None
        documents[author] = paper
    sources = fields.get("sources")
    if role not in documents or not isinstance(sources, dict):
        return None
    peers = set(documents) - {role}
    if not peers or set(sources) - {role} != peers:
        return None
    for name, url in sources.items():
        if documents[name]["url"] != url or not isinstance(url, str) or not re.fullmatch(NOTION_LINK, url):
            return None

    text = message.get("text")
    if not isinstance(text, str):
        return None
    # Slack's fallback text and rich text use different emphasis but the same line headings.
    rich = ["".join(f"<{part['url']}|{part.get('text', part['url'])}>" if part.get("type") == "link"
                    else part.get("text", "") for part in section.get("elements", []))
            for block in message.get("blocks") or [] if block.get("type") == "rich_text"
            for section in block.get("elements", []) if section.get("type") == "rich_text_section"]
    if rich:
        text = "\n".join(rich)
    lines = text.strip().splitlines()
    if not lines or lines[0].strip("* ") != f"[상호 검토] {role}":
        return None
    end = next((i for i, line in enumerate(lines[1:], 1) if line.strip("* ") == "확인한 자료"), len(lines))
    opinion = reader_text("\n".join(lines[1:end]))
    if not opinion:
        return None
    if end == len(lines):
        return None
    authors = {sources[name]: name for name in peers}
    evidence = {}
    for item in re.split(r"(?m)^\s*•\s+", "\n".join(lines[end + 1:])):
        if not item.strip():
            continue
        match = re.fullmatch(r"<([^<>|\s]+)\|[^<>\n]*>\s*(?:—\s*(.+))?", item.strip(), re.DOTALL)
        name = authors.get(unescape(match[1])) if match else None
        if name is None or name in evidence:
            return None
        evidence[name] = reader_text(unescape(match[2] or ""))
    if evidence.keys() != peers:
        return None
    references = []
    for name, impact in evidence.items():
        reference = paper_link(documents[name])
        references.append(reference + (" — " + impact if impact else ""))
    return "상호 검토 · " + unescape(opinion) + "\n참고한 역할 자료 · " + "\n".join(references)
