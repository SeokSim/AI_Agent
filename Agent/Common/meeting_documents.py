"""Durable role submissions and verified Notion publication for Slack meetings."""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import time

from Agent.Records_Coordinator.contracts import Review, Uncertain
from Agent.Records_Coordinator.meetings import permalink, reader_text
from Agent.Records_Coordinator.notion import DiscussionPage, paragraph, save_managed_page, stored_text


DEFAULT_QUEUE = Path(__file__).resolve().parent / ".runtime" / "meeting-documents.sqlite3"


def document_text(value):
    value = re.sub(r"(?m)^#{1,6}\s+", "", reader_text(value))
    value = re.sub(r"slackMessage://app\.slack\.com/[^\s<>|)]+", "Slack 원문", value)
    value = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", value)
    return re.sub(r"(?m)^[-*] ", "• ", value)


def section_title(entry):
    return entry["role"] + " · " + " ".join(entry["heading"].split())


def save_section(notion, state, key, entry, checkpoint):
    """A returned or reconciled block ID is the durable link to this submission."""
    anchors = state.setdefault("sections", {})
    if key in anchors:
        return
    heading = section_title(entry)
    content = heading + "\n" + document_text(entry["body"])
    page_id = state["page"]

    def matches():
        used = set(anchors.values())
        return [block["id"] for block in notion.children(page_id)
                if block.get("type") == "paragraph" and block["id"] not in used and stored_text(block) == content]

    if not state.get("adding_section"):
        if matches():
            raise Review("같은 내용의 미등록 문단이 있습니다. 기존 역할 자료를 확인해 주세요.")
        block = paragraph(document_text(entry["body"]))
        block["paragraph"]["rich_text"].insert(0, {"type": "text", "text": {"content": heading + "\n"},
                                                  "annotations": {"bold": True}})
        if len(block["paragraph"]["rich_text"]) > 100:
            raise Review("역할 자료가 한 문단의 저장 범위를 초과했습니다.")
        # The full entry and intent are durable before a request can reach Notion.
        state["adding_section"] = key
        checkpoint()
        try:
            notion.request("PATCH", f"blocks/{page_id}/children", {"children": [block]})
        except (Review, RuntimeError) as error:
            if not isinstance(error, Uncertain):
                state.pop("adding_section")
                checkpoint()
            raise
    if state["adding_section"] != key:
        raise Uncertain("이전 역할 자료의 저장 결과를 확인하고 있습니다.")
    ids = matches()
    if not ids:
        raise Uncertain("Notion에서 제출한 역할 자료를 다시 확인해야 합니다.")
    if len(ids) > 1:
        raise Review("동일한 역할 자료 문단이 여러 개입니다. 원본을 확인해 주세요.")
    anchors[key] = ids[0]
    state.pop("adding_section")
    checkpoint()


def section_url(state, key):
    return state["url"].split("#", 1)[0] + "#" + state["sections"][key].replace("-", "")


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

    def publish(self, team, notion, authorized):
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
            entries[row["id"]] = {"role": row["role"], "ts": row["ts"], **doc}
            ordered = sorted(entries, key=lambda key: (entries[key]["ts"], entries[key]["role"]))
            pending = state.get("adding_section")
            if pending:
                save_section(notion, state, pending, entries[pending], checkpoint)
            for key in ordered:
                save_section(notion, state, key, entries[key], checkpoint)
            block_ids = {block["id"] for block in notion.children(state["page"])}
            if not set(state["sections"].values()) <= block_ids:
                raise Review("기존 역할 자료 문단을 찾지 못했습니다. 이동 또는 삭제 여부를 확인해 주세요.")
            minutes = [key for key in ordered if entries[key]["kind"] == "minutes"]
            sections = [title]
            if minutes:
                latest = entries[minutes[-1]]
                sections.extend(["회의 정리", document_text(latest.get("summary") or latest["heading"])])
            sections.append("역할별 검토 자료")
            for key in ordered:
                entry = entries[key]
                label = section_title(entry).translate(str.maketrans({"|": "·", "<": "〈", ">": "〉"}))[:230]
                sections.append(f"<{section_url(state, key)}|{label}>")
            state["content"] = "\n\n".join(sections) + "\n\n회의 원문\n" + source
            save()
            with self.db() as db:
                db.execute("UPDATE submissions SET state='saved',url=?,title=?,error='' WHERE id=?",
                           (section_url(state, row["id"]), section_title(entries[row["id"]]), row["id"]))
        except Review as error:
            with self.db() as db:
                db.execute("UPDATE submissions SET state='blocked',error=? WHERE id=?", (str(error), row["id"]))
        except (RuntimeError, OSError) as error:
            delay = min(900, 15 * 2 ** min(6, row["attempts"]))
            message = ("Notion의 저장 결과를 확인하고 있습니다." if isinstance(error, Uncertain)
                       else "Notion 연결이 지연되어 저장을 다시 확인합니다.")
            with self.db() as db:
                if isinstance(error, Uncertain) and (state.get("creating") or state.get("adding_section")) and row["attempts"] >= 5:
                    message = "Notion의 회의 페이지 또는 역할 자료 생성 여부를 확인해야 합니다."
                    db.execute("UPDATE submissions SET state='blocked',error=? WHERE id=?", (message, row["id"]))
                else:
                    db.execute("UPDATE submissions SET attempts=attempts+1,due=?,error=? WHERE id=?",
                               (time.time() + delay, message, row["id"]))
        return True
