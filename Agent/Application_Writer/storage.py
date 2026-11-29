import json
import sqlite3
from contextlib import contextmanager


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class Store:
    def __init__(self, path):
        self.path = path
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS scope (id INTEGER PRIMARY KEY CHECK (id=1), value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS requests (
                    id INTEGER PRIMARY KEY, event_id TEXT UNIQUE NOT NULL, ts TEXT UNIQUE NOT NULL,
                    thread TEXT NOT NULL, text TEXT NOT NULL, attachments INTEGER NOT NULL,
                    state TEXT NOT NULL DEFAULT 'queued', memo TEXT
                );
                CREATE INDEX IF NOT EXISTS request_thread ON requests(thread, ts);
                CREATE TABLE IF NOT EXISTS documents (
                    id INTEGER PRIMARY KEY, thread TEXT NOT NULL, case_info TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS documents_thread ON documents(thread, id);
                CREATE TABLE IF NOT EXISTS revisions (
                    id INTEGER PRIMARY KEY, document_id INTEGER NOT NULL REFERENCES documents(id),
                    request_id INTEGER NOT NULL REFERENCES requests(id), body TEXT NOT NULL, limits TEXT,
                    UNIQUE(document_id, request_id)
                );
                CREATE TABLE IF NOT EXISTS outbox (
                    id INTEGER PRIMARY KEY, request_id INTEGER NOT NULL REFERENCES requests(id),
                    part INTEGER NOT NULL, text TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
                    due REAL NOT NULL DEFAULT 0, slack_ts TEXT, UNIQUE(request_id, part)
                );
            """)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=8)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def bind(self, identity):
        value = encode(identity)
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO scope VALUES (1, ?)", (value,))
            if db.execute("SELECT value FROM scope WHERE id=1").fetchone()[0] != value:
                raise ValueError("저장된 작업공간·앱·채널·사용자·봇 ID와 현재 설정이 다릅니다.")

    def accept(self, event_id, ts, thread, text, attachments):
        with self.db() as db:
            return bool(db.execute("""INSERT OR IGNORE INTO requests (event_id, ts, thread, text, attachments)
                VALUES (?, ?, ?, ?, ?)""", (event_id, ts, thread, text, attachments)).rowcount)

    def recover(self):
        with self.db() as db:
            db.execute("UPDATE outbox SET state='unknown', due=0 WHERE state='sending'")

    def is_queued(self, ts, thread):
        with self.db() as db:
            return db.execute("SELECT 1 FROM requests WHERE ts=? AND thread=? AND state='queued'",
                              (ts, thread)).fetchone() is not None

    def next_request(self):
        with self.db() as db:
            row = db.execute("SELECT * FROM requests WHERE state='queued' ORDER BY CAST(ts AS REAL), id LIMIT 1").fetchone()
        return dict(row) if row else None

    def context(self, request):
        with self.db() as db:
            history = db.execute("""SELECT text, memo FROM requests
                WHERE thread=? AND state='ready' AND CAST(ts AS REAL)<CAST(? AS REAL)
                ORDER BY CAST(ts AS REAL) DESC, id DESC LIMIT 12""",
                (request["thread"], request["ts"])).fetchall()
            docs = db.execute("SELECT * FROM documents WHERE thread=? ORDER BY id", (request["thread"],)).fetchall()
            documents = []
            for doc in docs:
                revisions = db.execute("SELECT id FROM revisions WHERE document_id=? ORDER BY id DESC",
                                       (doc["id"],)).fetchall()
                latest = db.execute("SELECT body, limits FROM revisions WHERE id=?", (revisions[0]["id"],)).fetchone()
                documents.append({"id": doc["id"], "case": json.loads(doc["case_info"]), "body": latest["body"],
                                  "limits": json.loads(latest["limits"]),
                                  "revision_ids_latest_first": [row["id"] for row in revisions]})
        return {"history": [dict(row) for row in reversed(history)], "documents": documents}

    def revision(self, document_id, revision_id):
        with self.db() as db:
            row = db.execute("SELECT body, limits FROM revisions WHERE document_id=? AND id=?",
                             (document_id, revision_id)).fetchone()
        return {"body": row["body"], "limits": json.loads(row["limits"])} if row else None

    def finish(self, request, memo, revisions, messages):
        with self.db() as db:
            if not db.execute("UPDATE requests SET state='ready', memo=? WHERE id=? AND state='queued'",
                              (memo, request["id"])).rowcount:
                return
            parts = list(messages)
            for item in revisions:
                existing_id, case, body, limits, visible = item
                doc_id = existing_id or db.execute("INSERT INTO documents(thread, case_info) VALUES (?, ?)",
                                                   (request["thread"], encode(case))).lastrowid
                if existing_id:
                    db.execute("UPDATE documents SET case_info=? WHERE id=? AND thread=?",
                               (encode(case), doc_id, request["thread"]))
                rev_id = db.execute("INSERT INTO revisions(document_id, request_id, body, limits) VALUES (?, ?, ?, ?)",
                                    (doc_id, request["id"], body, encode(limits))).lastrowid
                parts.extend(visible(rev_id))
            db.executemany("INSERT INTO outbox(request_id, part, text) VALUES (?, ?, ?)",
                           ((request["id"], part, message) for part, message in enumerate(parts)))

    def next_outbox(self, state, now):
        with self.db() as db:
            if state == "pending":
                db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT o.*, r.thread, r.ts FROM outbox o JOIN requests r ON r.id=o.request_id
                WHERE o.state=? AND o.due<=? AND NOT EXISTS (
                    SELECT 1 FROM outbox p JOIN requests prior ON prior.id=p.request_id
                    WHERE prior.thread=r.thread AND (p.request_id<o.request_id OR
                        (p.request_id=o.request_id AND p.part<o.part)) AND p.state!='sent')
                ORDER BY o.id LIMIT 1""", (state, now)).fetchone()
            if row and state == "pending":
                db.execute("UPDATE outbox SET state='sending' WHERE id=?", (row["id"],))
        return dict(row) if row else None

    def delivery(self, outbox_id, state, slack_ts=None, due=0):
        with self.db() as db:
            db.execute("UPDATE outbox SET state=?, slack_ts=?, due=? WHERE id=?", (state, slack_ts, due, outbox_id))

    def resolve(self, outbox_id, slack_ts):
        with self.db() as db:
            row = db.execute("""SELECT o.state, r.thread FROM outbox o JOIN requests r ON r.id=o.request_id
                                WHERE o.id=?""", (outbox_id,)).fetchone()
        if not row or row["state"] not in {"unknown", "rejected"}:
            raise ValueError("Status에 표시된 확인 또는 재전송 대상 번호를 사용하세요.")
        self.delivery(outbox_id, "sent" if slack_ts else "pending", slack_ts)

    def status(self):
        with self.db() as db:
            queued = db.execute("SELECT count(*) FROM requests WHERE state='queued'").fetchone()[0]
            recent = db.execute("SELECT id, thread, ts, state FROM requests ORDER BY id DESC LIMIT 10").fetchall()
            issues = db.execute("""SELECT o.id, o.part, o.state, r.thread, r.ts FROM outbox o
                JOIN requests r ON r.id=o.request_id WHERE o.state IN ('unknown','rejected','sending')
                ORDER BY o.id""").fetchall()
            pending = db.execute("SELECT count(*) FROM outbox WHERE state='pending'").fetchone()[0]
        return {"queued_requests": queued, "pending_messages": pending,
                "recent_requests": [dict(row) for row in recent], "delivery_issues": [dict(row) for row in issues]}
