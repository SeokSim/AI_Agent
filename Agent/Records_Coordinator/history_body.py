"""Build human-readable Notion change records from the exact approved Git objects."""

import json
import re
from pathlib import PurePosixPath
from urllib.parse import quote

from .contracts import COMMIT_URL, Review, Uncertain, digest
from .git_records import safe_text
from .notion import rich_text


def block(kind, text, url=None):
    parts = rich_text(text)
    if url:
        for part in parts:
            part["text"]["link"] = {"url": url}
    return {"type": kind, kind: {"rich_text": parts}}


def paragraphs(text):
    # Keep long additions inside the per-request byte and rich-text segment limits.
    while len(text) > 6000:
        cut = text.rfind("\n", 0, 6000)
        cut = cut + 1 if cut >= 0 else 6000
        yield block("paragraph", text[:cut])
        text = text[cut:]
    if text:
        yield block("paragraph", text)


def signature(item):
    kind = item["type"]
    parts = item.get(kind, {}).get("rich_text", [])
    # Notion adds default annotations and may re-segment text when returning blocks.
    text, links = "", []
    for part in parts:
        value = part.get("plain_text", part.get("text", {}).get("content", ""))
        link = (part.get("text", {}).get("link") or {}).get("url")
        if link:
            links.append((len(text), value, link))
        text += value
    return kind, text, links


def diff_hunks(git, change, path):
    raw = git.run(git.shared, "diff", "--no-ext-diff", "--no-textconv", "--unified=0", "--no-renames",
                  change.base, change.source, "--", path, read=True).decode("utf-8-sig")
    hunks = []
    for line in raw.splitlines():
        if line.startswith("@@ "):
            header = re.fullmatch(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@\s*(.*)", line)
            if not header:
                raise Review("승인된 원본의 변경 줄 범위를 확인하세요.")
            hunks.append((int(header[1]), int(header[2]), header[3], [], []))
        elif hunks and line[:1] in {"-", "+"}:
            hunks[-1][3 if line[0] == "-" else 4].append(line[1:])
    return hunks


def safe_source_text(text):
    try:
        safe_text(text)
    except Review:
        return "민감한 값이 포함된 이전 내용은 로컬 원본에서 확인하세요."
    return text


def file_blocks(git, change, path, kind, sha):
    label = {"A": "추가", "M": "수정", "D": "삭제"}[kind]
    yield block("heading_3", f"{path} · {label}")
    hunks = diff_hunks(git, change, path)
    if PurePosixPath(path).suffix.lower() in {".md", ".rst", ".txt"}:
        for _, _, _, before, after in hunks:
            for title, lines in (("이전 문구", before), ("적용 문구", after)):
                content = "\n".join(lines).strip()
                if content:
                    yield block("bulleted_list_item", title)
                    yield from paragraphs(safe_source_text(content))
    else:
        added = sum(len(h[4]) for h in hunks)
        removed = sum(len(h[3]) for h in hunks)
        yield block("paragraph", f"추가 {added}줄 · 삭제 {removed}줄")
        # Git supplies hunk context; include new declarations in wholly added files too.
        symbols = []
        for _, _, context, _, after in hunks:
            for line in [context, *after]:
                match = re.match(r"\s*(?:(?:async\s+)?def|class|function)\s+([\w-]+)", line)
                if match and match[1] not in symbols:
                    symbols.append(match[1])
        if symbols:
            yield from paragraphs("관련 함수·클래스\n" + ", ".join(symbols))
        excerpt = next((h[4] for h in hunks if any(line.strip() for line in h[4])), [])
        if excerpt:
            sample = "\n".join(excerpt[:8]).strip()[:1000]
            yield block("quote", safe_source_text(sample))
    revision = change.base if kind == "D" else sha
    url = COMMIT_URL.replace("/commit/", "/blob/") + revision + "/" + quote(path, safe="/")
    yield block("paragraph", "삭제 전 원본 보기" if kind == "D" else "이 버전의 전체 파일 보기", url)


def change_body(git, change, sha, entries=None):
    blocks = [block("heading_2", "변경 취지와 적용 내용"), block("paragraph", change.summary),
              block("heading_3", "검증 결과"), block("paragraph", change.verification)]
    if entries is not None:
        for entry in entries:
            kind = {"A": "추가", "M": "수정", "D": "삭제"}[entry["kind"]]
            blocks.append(block("heading_3", f"{entry['path']} · {kind}"))
            blocks.append(block("paragraph", f"제한 자료의 {entry['revision']}번째 개정입니다."))
            blocks.extend(block("paragraph", "등록된 근거 자료 보기", link) for link in entry["links"])
    else:
        # Source and parent must still be the exact, privacy-reviewed notice even after a restart.
        git.verify_source(git.shared, change)
        for path, kind in change.paths.items():
            blocks.extend(file_blocks(git, change, path, kind, sha))
    return blocks


def save_body(notion, page, blocks, state, checkpoint):
    """Append each batch once, leaving every unrelated block in its original position."""
    expected = [signature(item) for item in blocks]
    body_hash = digest(expected)
    if state.get("body_hash", body_hash) != body_hash:
        raise Review("이력 본문의 원본 버전이 달라 기존 내용을 확인하세요.")
    first_inspection = "body_hash" not in state
    state["body_hash"] = body_hash
    saved_ids = state.setdefault("body_blocks", [])

    def read():
        current = list(notion.children(page))
        by_id = {item["id"]: item for item in current}
        for index, block_id in enumerate(saved_ids):
            if block_id not in by_id or signature(by_id[block_id]) != expected[index]:
                raise Review("작성된 이력 본문이 수정되거나 이동했습니다. 편집 내용을 확인하세요.")
        return current

    current = read()
    if first_inspection:
        heads = [i for i, item in enumerate(current) if signature(item) == expected[0]]
        if heads:
            old = current[heads[0]:heads[0] + len(blocks)]
            if len(heads) != 1 or [signature(b) for b in old] != expected[:len(old)]:
                state.pop("body_hash", None)
                raise Review("이름이 같은 기존 이력 본문을 확인하세요. 수정된 문단을 보존했습니다.")
            saved_ids.extend(item["id"] for item in old)
            checkpoint()
    while len(saved_ids) < len(blocks):
        start = len(saved_ids)
        batch = blocks[start:start + 80]
        while len(json.dumps(batch, ensure_ascii=False).encode("utf-8")) > 400_000:
            batch = batch[:(len(batch) + 1) // 2]
        stop = start + len(batch)
        if state.get("body_pending"):
            # Only adopt the batch that follows the page's observed pre-write tail.
            previous = state["body_pending"]["after"]
            ids = [item["id"] for item in current]
            if previous and previous not in ids:
                raise Review("본문 저장 직전 확인한 문단 위치를 확인하세요.")
            offset = ids.index(previous) + 1 if previous else 0
            candidates = [current[i:i + len(batch)] for i in range(offset, len(current))
                          if [signature(b) for b in current[i:i + len(batch)]] == expected[start:stop]]
            if not candidates and state.pop("body_absence_confirmed", False) and len(current) == offset:
                state.pop("body_pending")
                checkpoint()
                continue
            if len(candidates) != 1:
                raise Uncertain("이력 본문 작성 응답을 확인 중입니다. 기존 문단을 다시 읽어야 합니다.")
            saved_ids.extend(item["id"] for item in candidates[0])
            state.pop("body_pending")
            state.pop("body_absence_confirmed", None)
            checkpoint()
            continue
        state["body_pending"] = {"after": current[-1]["id"] if current else None}
        checkpoint()
        try:
            notion.request("PATCH", f"blocks/{page}/children", {"children": batch})
        except (RuntimeError, Review) as error:
            if not isinstance(error, Uncertain):
                state.pop("body_pending", None)
                checkpoint()
            raise
        current = read()
    read()
