"""Restricted local handoffs and verified Notion rows for code-history notices."""

from contextlib import closing
from pathlib import Path
import json
import re
import sqlite3

from .contracts import Review, Uncertain, digest, encode, excluded, repo_path
from .history_body import save_body
from .notion import rich_text


def private_journal(root):
    return Path(root) / "Agent/Common/.runtime/code-history-private.sqlite3"


def permitted_file(path, sender):
    # Tabular business artifacts can be recorded by fingerprint, never as Git payloads.
    restricted_table = path.lower().endswith((".csv", ".tsv"))
    probe = path.rsplit(".", 1)[0] + ".txt" if restricted_table else path
    return sender.permits(path) and not excluded(probe)


def prepare_private(root, sender, items, summary, verification):
    journal = private_journal(root)
    journal.parent.mkdir(exist_ok=True, parents=True)
    with closing(sqlite3.connect(journal, timeout=15)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS private_notices (id TEXT PRIMARY KEY, role TEXT, manifest TEXT)")
        db.execute("BEGIN IMMEDIATE")
        old = {}
        for row, in db.execute("SELECT manifest FROM private_notices WHERE role=? ORDER BY rowid DESC", (sender.role,)):
            for entry in json.loads(row)["entries"]:
                old.setdefault(entry["path"], entry)
        entries = []
        for item in sorted(items, key=lambda entry: entry["path"]):
            prior = old.get(item["path"])
            fingerprint = item["fingerprint"]
            if prior and fingerprint == prior["fingerprint"]:
                entries.append(prior)
                continue
            tracked = item["tracked"]
            if not fingerprint and not (tracked or prior):
                raise Review("삭제된 제한 자료의 이전 기록 또는 Git 기준 파일이 필요합니다.")
            kind = "D" if fingerprint is None else "M" if (tracked or (prior and prior["kind"] != "D")) else "A"
            entries.append({"path": item["path"], "kind": kind, "fingerprint": fingerprint,
                            "revision": prior["revision"] + 1 if prior else 1, "links": item["links"]})
        manifest = {"role": sender.role, "entries": entries}
        key = digest(manifest)
        notice_id = f"{sender.role}-{key[:24]}"
        db.execute("INSERT OR IGNORE INTO private_notices VALUES (?,?,?)", (notice_id, sender.role, encode(manifest)))
    return {"id": notice_id, "role": sender.role, "destination": "restricted", "manifest_hash": key,
            "summary": summary, "verification": verification, "reviewed_for_private_data": True}


def read_private(root, sender, change):
    journal = private_journal(root)
    if not journal.is_file():
        raise Review("해당 역할의 제한 자료 인계 기록을 로컬에서 확인하세요.")
    with closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT manifest FROM private_notices WHERE id=? AND role=?", (change.id, sender.role)).fetchone()
    data = json.loads(row[0]) if row else {}
    if data.get("role") != sender.role or digest(data) != change.manifest_hash:
        raise Review("제한 자료 지문과 로컬 인계 기록이 일치하지 않습니다.")
    entries = data["entries"]
    for entry in entries:
        path = repo_path(entry["path"])
        if not permitted_file(path, sender):
            raise Review("제한 자료 경로가 현재 역할의 승인 범위를 벗어났습니다.")
    return entries


ROLES = {"Project_Lead", "Project_Manager", "Project_Coach", "Position_Analyst", "Application_Writer",
         "Policy_Manager", "Records_Coordinator", "Agent_Builder"}


def history_row(change, stamp, paths):
    roles = {parts[1] for path in paths if len(parts := path.split("/")) > 2 and parts[0] == "Agent"
             and parts[1] in ROLES}
    if any(path.startswith("Agent/Common/") or "/" not in path for path in paths):
        roles.add("공통")
    roles = sorted(roles or {change.role})
    date = stamp[:10]
    return {"제목": {"title": rich_text(f"{' · '.join(roles)} - {date.replace('-', '')}")},
            "변경 ID": {"rich_text": rich_text(change.id)},
            "담당 역할": {"multi_select": [{"name": role} for role in roles]},
            "적용일": {"date": {"start": date}},
            "변경 내용": {"rich_text": rich_text(brief(change.summary))},
            "검증 결과": {"rich_text": rich_text(brief(change.verification))}}


def brief(text):
    text = " ".join(text.split())
    return text if len(text) <= 120 else text[:119].rstrip() + "…"


def read_properties(properties, expected):
    values = []
    for field, prop in expected.items():
        kind = next(iter(prop))
        value = properties.get(field, {}).get(kind)
        if kind in ("title", "rich_text"):
            values.append("".join(part.get("plain_text", part.get("text", {}).get("content", "")) for part in value or []))
        elif kind == "multi_select":
            values.append(sorted(option["name"] for option in value or []))
        else:
            values.append((value or {}).get("start"))
    return values


def save_notion_row(notion, source, change_id, properties, state, checkpoint, *, body, legacy_details, verification):
    endpoint = f"data_sources/{source}/query"
    def find():
        result = notion.request("POST", endpoint, {
            "filter": {"property": "변경 ID", "rich_text": {"equals": change_id}}, "page_size": 2})
        rows = result["results"]
        if len(rows) > 1 or result.get("has_more"):
            raise Review("같은 변경 번호의 Notion 이력이 여러 행입니다. 원본을 확인하세요.")
        return rows[0] if rows else None

    row = find()
    if not state.get("notion_title"):
        if row:
            state["notion_title"] = read_properties(row["properties"], {"제목": properties["제목"]})[0]
        else:
            base = read_properties(properties, {"제목": properties["제목"]})[0]
            params = {"filter": {"property": "제목", "title": {"starts_with": base}}, "page_size": 100}
            latest = 0
            while True:
                result = notion.request("POST", endpoint, params)
                for page in result["results"]:
                    title = read_properties(page["properties"], {"제목": properties["제목"]})[0]
                    if match := re.fullmatch(re.escape(base) + r"(?: - (\d+))?", title):
                        latest = max(latest, int(match[1] or 1))
                if not result.get("has_more"):
                    break
                cursor = result.get("next_cursor")
                if not cursor or cursor == params.get("start_cursor"):
                    raise Review("Notion 변경 이력의 다음 페이지를 확인하세요.")
                params["start_cursor"] = cursor
            state["notion_title"] = base if latest == 0 else f"{base} - {latest + 1:02d}"
        checkpoint()
    properties["제목"] = {"title": rich_text(state["notion_title"])}
    if not row:
        if state.get("notion_creating") or state.get("notion_page"):
            raise Uncertain("Notion 생성 결과를 확인하고 있습니다. 같은 변경을 새로 쓰지 않습니다.")
        state["notion_creating"] = True
        checkpoint()
        try:
            result = notion.request("POST", "pages", {
                "parent": {"type": "data_source_id", "data_source_id": source}, "properties": properties})
        except Uncertain:
            raise
        except (RuntimeError, Review):
            state.pop("notion_creating", None)
            checkpoint()
            raise
        state["notion_page"] = result["id"]
        checkpoint()
        row = find()
    if not row or (state.get("notion_page") and state["notion_page"] != row["id"]):
        raise Uncertain("지정한 Notion 이력 원본에서 저장된 행을 확인하세요.")
    current = read_properties(row["properties"], properties)
    desired = read_properties(properties, properties)
    legacy = dict(properties, **{"변경 내용": {"rich_text": rich_text(legacy_details)},
                                "검증 결과": {"rich_text": rich_text(verification)}})
    if current not in (desired, read_properties(legacy, properties)):
        raise Review("기존 Notion 변경 이력의 값이 승인된 기록과 다릅니다.")
    save_body(notion, row["id"], body, state, checkpoint)
    if current != desired:
        fresh = find()
        if not fresh or fresh["id"] != row["id"]:
            raise Review("이력 본문 작성 중 페이지가 바뀌었습니다.")
        latest = read_properties(fresh["properties"], properties)
        if latest not in (current, desired):
            raise Review("이력 본문 작성 중 사람이 편집한 속성을 확인하세요.")
        if latest != desired:
            notion.request("PATCH", "pages/" + row["id"], {"properties": {
                field: properties[field] for field in ("변경 내용", "검증 결과")}})
        updated = find()
        if not updated or updated["id"] != row["id"] or read_properties(updated["properties"], properties) != desired:
            raise Uncertain("이력 본문에 연결된 요약 속성의 반영을 다시 확인하세요.")
    state.update(notion_page=row["id"], notion_verified=True)
    state.pop("notion_creating", None)
    checkpoint()
