"""Durable role submissions and verified Notion publication for Slack meetings."""

from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import time

from Agent.Common.meeting_role_papers import (create_paper, document_text, is_role_page, labelled_paragraph,
                                             matching_papers, paper_title, verify_parent)
from Agent.Records_Coordinator.contracts import TS, Review, Uncertain, digest
from Agent.Records_Coordinator.meetings import permalink
from Agent.Records_Coordinator.notion import DiscussionPage, save_managed_page, stored_text


DEFAULT_QUEUE = Path(__file__).resolve().parent / ".runtime" / "meeting-documents.sqlite3"


def section_title(entry):
    return entry["role"] + " · " + " ".join(entry["heading"].split())


def section_matches(notion, state, entry):
    used = set(state.get("sections", {}).values())
    if is_role_page(entry):
        return matching_papers(notion, state["page"], used, entry, state.get("returning_paper"))
    content = section_title(entry) + "\n" + document_text(entry["body"])
    return [block["id"] for block in notion.children(state["page"])
            if block.get("type") == "paragraph" and block["id"] not in used and stored_text(block) == content]


def save_section(notion, state, key, entry, checkpoint):
    """A returned or reconciled block ID is the durable link to this submission."""
    anchors = state.setdefault("sections", {})
    if key in anchors:
        return
    if "revises_url" in entry:
        save_role_revision(notion, state, key, entry, checkpoint)
        return
    heading = section_title(entry)
    page_id = state["page"]
    pending = state.get("adding_section")
    if pending and pending != key:
        raise Uncertain("이전 역할 자료의 저장 결과를 확인하고 있습니다.")
    ids = section_matches(notion, state, entry)
    if ids and not pending:
        raise Review("같은 내용의 미등록 문단이 있습니다. 기존 역할 자료를 확인해 주세요.")
    if not ids:
        if pending and state.get("retry_section") != digest([key, entry]):
            raise Uncertain("Notion에서 제출한 역할 자료를 다시 확인해야 합니다.")
        # The full entry and intent are durable before a request can reach Notion.
        state["adding_section"] = key
        state.pop("retry_section", None)
        checkpoint()
        try:
            if is_role_page(entry):
                result = create_paper(notion, page_id, entry)
                if result.get("id"):
                    state["returning_paper"] = result["id"]
                    checkpoint()
            else:
                block = labelled_paragraph(heading, document_text(entry["body"]))
                notion.request("PATCH", f"blocks/{page_id}/children", {"children": [block]})
        except (Review, RuntimeError) as error:
            if not isinstance(error, Uncertain):
                state.pop("adding_section")
                checkpoint()
            raise
        ids = section_matches(notion, state, entry)
    if not ids:
        raise Uncertain("Notion에서 제출한 역할 자료를 다시 확인해야 합니다.")
    if len(ids) > 1:
        raise Review("동일한 역할 자료 문단이 여러 개입니다. 원본을 확인해 주세요.")
    anchors[key] = ids[0]
    state.pop("adding_section")
    state.pop("returning_paper", None)
    state.pop("retry_section", None)
    checkpoint()


def section_url(state, key):
    if is_role_page(state["entries"][key]):
        return "https://app.notion.com/p/" + state["sections"][key].replace("-", "")
    return state["url"].split("#", 1)[0] + "#" + state["sections"][key].replace("-", "")


def save_role_revision(notion, state, key, entry, checkpoint):
    """Append a verified edition to the role's original page without disturbing reader edits."""
    from Agent.Common.meeting_role_papers import blocks_match, paper_blocks
    from Agent.Records_Coordinator.notion import rich_text

    anchors, entries = state["sections"], state["entries"]
    originals = [k for k in anchors if is_role_page(entries[k]) and "revises_url" not in entries[k]
                 and all(entries[k].get(f) == entry.get(f) for f in ("role", "project", "topic"))
                 and section_url(state, k) == entry["revises_url"]]
    if len(originals) != 1 or not is_role_page(entry) or not entry.get("revision_instruction"):
        raise Review("같은 안건에서 이 역할이 작성하고 저장을 확인한 원본 자료를 지정해 주세요.")
    page_id = anchors[originals[0]]
    verify_parent(notion, page_id, state["page"])
    attempts = state.setdefault("paper_revisions", {})
    if any(other != key and entries[other].get("revises_url") == entry["revises_url"] for other in attempts):
        raise Uncertain("같은 역할 문서의 앞선 수정본을 먼저 확인해야 합니다.")
    pending = attempts.get(key)
    actual = list(notion.children(page_id))
    editions = sum(1 for k in anchors if entries[k].get("revises_url") == entry["revises_url"])
    label = f"수정본 {editions + 1} · {entry['heading']}"
    expected = [{"type": "heading_2", "heading_2": {"rich_text": rich_text(label)}}, *paper_blocks(entry)]
    if len(expected) > 100:
        raise Review("수정본이 한 번에 게시할 수 있는 100개 블록을 넘습니다. 내용을 나눠 주세요.")
    if not pending:
        pending = {"prior": [b["id"] for b in actual], "label": label}
        attempts[key] = pending
        checkpoint()
        try:
            notion.request("PATCH", f"blocks/{page_id}/children", {"children": expected})
        except Review:
            attempts.pop(key)
            checkpoint()
            raise
        actual = list(notion.children(page_id))
    else:
        expected[0]["heading_2"]["rich_text"] = rich_text(pending["label"])
    prior = set(pending["prior"])
    groups = []
    for i, block in enumerate(actual):
        if block["id"] in prior or block["type"] != "heading_2":
            continue
        group = actual[i:i + len(expected)]
        if len(group) == len(expected) and all(b["id"] not in prior for b in group) and blocks_match(notion, group, expected):
            groups.append(group)
    if len(groups) > 1:
        raise Review("같은 자료에 동일한 수정본이 여러 개 있습니다. 원본 블록을 확인해 주세요.")
    if not groups:
        raise Uncertain("Notion에서 수정본의 본문과 링크를 다시 확인해야 합니다.")
    anchors[key] = page_id
    attempts.pop(key)
    checkpoint()


def first_recorded_decision(records, row, page_id):
    if records is None:
        return None
    saved = records.get("lead_meeting", f"RC-{row['channel']}-{row['thread']}") or {}
    if saved.get("page") != page_id or saved.get("written") != digest(saved.get("content")):
        return None
    stamps = (decision.get("decision_ts") for decision in saved.get("versions", {}).values())
    return min((stamp for stamp in stamps if isinstance(stamp, str) and TS.fullmatch(stamp)), default=None)


def publication_time(entry, decision):
    submitted = entry.get("submitted_at")
    stamp = submitted or entry["ts"]
    if not isinstance(stamp, str) or not TS.fullmatch(stamp):
        return ""
    when = datetime.fromtimestamp(int(stamp[:10]), timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M:%S")
    purpose = "제출" if submitted else "자료 요청"
    if decision and stamp > decision and entry["kind"] == "material":
        purpose = "후속 검토 " + purpose
    return f"{when} KST {purpose} · "


class MeetingDocuments:
    def __init__(self, path=DEFAULT_QUEUE):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS submissions (
                    id TEXT PRIMARY KEY, team TEXT, channel TEXT, thread TEXT, ts TEXT, role TEXT, stamp TEXT,
                    document TEXT NOT NULL, state TEXT DEFAULT 'pending', due REAL DEFAULT 0,
                    error TEXT DEFAULT '', attempts INTEGER DEFAULT 0, url TEXT DEFAULT '', title TEXT DEFAULT '');
                CREATE INDEX IF NOT EXISTS pending_submissions ON submissions(team,state,due);
                -- Capture the first enqueue time even for roles already running the previous publisher.
                CREATE TRIGGER IF NOT EXISTS stamp_meeting_submission AFTER INSERT ON submissions BEGIN
                    UPDATE submissions SET document=json_set(NEW.document, '$.submitted_at',
                        strftime('%s','now') || '.' || substr(strftime('%f','now'),4) || '000') WHERE id=NEW.id;
                END;
                CREATE TABLE IF NOT EXISTS pages (
                    team TEXT, channel TEXT, thread TEXT, data TEXT NOT NULL, PRIMARY KEY(team,channel,thread));
                CREATE TABLE IF NOT EXISTS assignments (
                    team TEXT, channel TEXT, thread TEXT, ts TEXT, role TEXT,
                    PRIMARY KEY(team,channel,thread,ts,role));
            """)

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    @staticmethod
    def identifier(team, channel, thread, ts, role):
        return sha256("|".join((team, channel, thread, ts, role)).encode()).hexdigest()

    def submit(self, team, channel, thread, ts, role, stamp, document):
        key = self.identifier(team, channel, thread, ts, role)
        with self.db() as db:
            db.execute("""INSERT OR IGNORE INTO submissions(id,team,channel,thread,ts,role,stamp,document)
                          VALUES(?,?,?,?,?,?,?,?)""", (key, team, channel, thread, ts, role, stamp,
                                                      json.dumps(document, ensure_ascii=False)))
        return key

    def receipt(self, key):
        with self.db() as db:
            return db.execute("SELECT state,error,url,title FROM submissions WHERE id=?", (key,)).fetchone()

    def saved_papers(self, team, channel, thread):
        """Verified standalone role papers in this meeting, ordered by the request."""
        with self.db() as db:
            rows = db.execute("""SELECT id,role,ts,title,url,document FROM submissions
                                WHERE team=? AND channel=? AND thread=? AND state='saved' ORDER BY ts,role""",
                              (team, channel, thread)).fetchall()
        papers = []
        for row in rows:
            doc = json.loads(row["document"])
            if not is_role_page(doc) or "#" in row["url"]:
                continue
            papers.append({**{field: row[field] for field in ("id", "role", "ts", "title", "url")},
                           "summary": doc.get("summary", ""), "topic": doc["topic"], "project": doc["project"]})
        return papers

    def source_page(self, team, channel, thread):
        with self.db() as db:
            row = db.execute("SELECT data FROM pages WHERE team=? AND channel=? AND thread=?",
                             (team, channel, thread)).fetchone()
        state = json.loads(row[0]) if row else {}
        return state.get("page") if state.get("written") else None

    def track(self, row, role, active):
        key = (row["team"], row["channel"], row["thread"], row["ts"], role)
        with self.db() as db:
            if active:
                db.execute("INSERT OR IGNORE INTO assignments VALUES(?,?,?,?,?)", key)
            else:
                db.execute("DELETE FROM assignments WHERE team=? AND channel=? AND thread=? AND ts=? AND role=?", key)

    def pending_roles(self, row):
        with self.db() as db:
            return [r[0] for r in db.execute("""SELECT DISTINCT role FROM assignments
                    WHERE team=? AND channel=? AND thread=? AND ts<? ORDER BY role""",
                    (row["team"], row["channel"], row["thread"], row["ts"]))]

    def publish(self, team, notion, authorized, *, records=None):
        # The Records worker's existing process lock provides a single writer across restarts.
        with self.db() as db:
            row = db.execute("""SELECT * FROM submissions WHERE team=? AND state='pending' AND due<=?
                                ORDER BY rowid LIMIT 1""", (team, time.time())).fetchone()
            if row is None:
                return False
            page_key = (team, row["channel"], row["thread"])
            saved = db.execute("SELECT data FROM pages WHERE team=? AND channel=? AND thread=?", page_key).fetchone()
        state = json.loads(saved[0]) if saved else {}
        def checkpoint():
            with self.db() as db:
                db.execute("INSERT OR REPLACE INTO pages VALUES(?,?,?,?)",
                           (*page_key, json.dumps(state, ensure_ascii=False)))
        try:
            if not authorized(row):
                raise Review("자료를 맡긴 역할 또는 회의의 승인 범위가 변경됐습니다.")
            doc = json.loads(row["document"])
            title = state.setdefault("title", doc["topic"] + " — 회의 자료와 회의록")
            source = permalink(row["channel"], row["thread"])
            page = DiscussionPage(notion, title, source, state)
            def save():
                save_managed_page(page, source, title, state["content"], state, checkpoint)
            initial = title + "\n\n회의 원문\n" + source
            if state.get("written") and not state.get("entries") and state.get("content") != initial:
                raise Review("기존 회의 본문과 제출 내역을 대조할 수 없습니다. 원문을 확인해 주세요.")
            state.setdefault("content", initial)
            # Verify the previous managed text before migrating or appending role blocks.
            save()
            entries = state.setdefault("entries", {})
            current_entry = {**doc, "role": row["role"], "ts": row["ts"]}
            entries[row["id"]] = current_entry
            ordered = sorted(entries, key=lambda key: (entries[key]["ts"], entries[key]["role"]))
            pending = state.get("adding_section")
            if pending:
                save_section(notion, state, pending, entries[pending], checkpoint)
            for key in ordered:
                if "revises_url" not in entries[key] or key == row["id"]:
                    save_section(notion, state, key, entries[key], checkpoint)
            ordered = [key for key in ordered if key in state["sections"]]
            block_ids = {block["id"] for block in notion.children(state["page"])}
            for key, target in state["sections"].items():
                if target not in block_ids:
                    if not is_role_page(entries[key]):
                        raise Review("기존 역할 자료 문단을 찾지 못했습니다. 이동 또는 삭제 여부를 확인해 주세요.")
                    verify_parent(notion, target, state["page"])
            minutes = [key for key in ordered if entries[key]["kind"] == "minutes"]
            sections = [title]
            if minutes:
                latest = entries[minutes[-1]]
                sections.extend(["회의 정리", document_text(latest.get("summary") or latest["heading"])])
            sections.append("역할별 검토 자료")
            first_decision = first_recorded_decision(records, row, state["page"])
            latest_papers = {state["sections"][key]: key for key in ordered if is_role_page(entries[key])}
            for key in ordered:
                entry = entries[key]
                if is_role_page(entry) and latest_papers[state["sections"][key]] != key:
                    continue
                label = section_title(entry).translate(str.maketrans({"|": "·", "<": "〈", ">": "〉"}))[:230]
                link = publication_time(entry, first_decision) + f"<{section_url(state, key)}|{label}>"
                if (is_role_page(entry) or entry["kind"] == "peer_review") and entry.get("summary"):
                    link += "\n" + document_text(entry["summary"])
                sections.append(link)
            state["content"] = "\n\n".join(sections) + "\n\n회의 원문\n" + source
            save()
            with self.db() as db:
                db.execute("UPDATE submissions SET state='saved',url=?,title=?,error='' WHERE id=?",
                           (section_url(state, row["id"]),
                            paper_title(current_entry) if is_role_page(current_entry) else section_title(current_entry),
                            row["id"]))
        except Review as error:
            with self.db() as db:
                db.execute("UPDATE submissions SET state='blocked',error=? WHERE id=?", (str(error), row["id"]))
        except (RuntimeError, OSError) as error:
            delay = min(900, 15 * 2 ** min(6, row["attempts"]))
            message = ("Notion의 저장 결과를 확인하고 있습니다." if isinstance(error, Uncertain)
                       else "Notion 연결이 지연되어 저장을 다시 확인합니다.")
            with self.db() as db:
                if (isinstance(error, Uncertain) and row["attempts"] >= 5
                        and (row["id"] in state.get("paper_revisions", {}) or
                             any(state.get(key) for key in ("creating", "adding_managed", "adding_section")))):
                    message = "Notion의 회의 페이지 또는 역할 자료 생성 여부를 확인해야 합니다."
                    db.execute("UPDATE submissions SET state='blocked',error=? WHERE id=?", (message, row["id"]))
                else:
                    db.execute("UPDATE submissions SET attempts=attempts+1,due=?,error=? WHERE id=?",
                               (time.time() + delay, message, row["id"]))
        return True
