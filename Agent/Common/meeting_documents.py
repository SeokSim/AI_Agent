"""Durable role submissions and verified Notion publication for Slack meetings."""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import time

from Agent.Records_Coordinator.contracts import Review, Uncertain
from Agent.Records_Coordinator.meetings import permalink
from Agent.Records_Coordinator.notion import DiscussionPage, save_managed_page


DEFAULT_QUEUE = Path(__file__).resolve().parent / ".runtime" / "meeting-documents.sqlite3"


def document_text(value):
    value = re.sub(r"(?m)^#{1,6}\s+", "", value)
    value = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", value)
    return re.sub(r"(?m)^[-*] ", "• ", value)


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
            if state.get("creating") or state.get("attempted_update"):
                save()
            entries = state.setdefault("entries", {})
            entries[row["id"]] = {"role": row["role"], "ts": row["ts"], **doc}
            ordered = sorted(entries.values(), key=lambda entry: (entry["ts"], entry["role"]))
            minutes = [entry for entry in ordered if entry["kind"] == "minutes"]
            sections = [title]
            if minutes:
                sections.extend(["회의 정리", document_text(minutes[-1]["body"])])
            notes = [entry for entry in ordered if entry["kind"] != "minutes"]
            if notes:
                sections.append("역할별 검토 자료")
            for note in notes:
                sections.append(f"{note['role']} · {note['heading']}\n{document_text(note['body'])}")
            state["content"] = "\n\n".join(sections) + "\n\n회의 원문\n" + source
            save()
            with self.db() as db:
                db.execute("UPDATE submissions SET state='saved',url=?,title=?,error='' WHERE id=?",
                           (state["url"], title, row["id"]))
        except Review as error:
            with self.db() as db:
                db.execute("UPDATE submissions SET state='blocked',error=? WHERE id=?", (str(error), row["id"]))
        except (RuntimeError, OSError) as error:
            delay = min(900, 15 * 2 ** min(6, row["attempts"]))
            message = ("Notion의 저장 결과를 확인하고 있습니다." if isinstance(error, Uncertain)
                       else "Notion 연결이 지연되어 저장을 다시 확인합니다.")
            with self.db() as db:
                if isinstance(error, Uncertain) and state.get("creating") and row["attempts"] >= 5:
                    message = "Notion에서 동명의 페이지 생성 여부를 확인해야 합니다. 회의록 상위 페이지에서 제목을 확인해 주세요."
                    db.execute("UPDATE submissions SET state='blocked',error=? WHERE id=?", (message, row["id"]))
                else:
                    db.execute("UPDATE submissions SET attempts=attempts+1,due=?,error=? WHERE id=?",
                               (time.time() + delay, message, row["id"]))
        return True
