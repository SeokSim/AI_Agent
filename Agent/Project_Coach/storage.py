import json
import sqlite3
from contextlib import contextmanager


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


class Store:
    def __init__(self, path):
        self.path = path
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS identity (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS threads (
                    root TEXT PRIMARY KEY, paused INTEGER NOT NULL DEFAULT 0, control_ts TEXT,
                    checkpoint TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS requests (
                    ts TEXT PRIMARY KEY, event_id TEXT UNIQUE NOT NULL, thread TEXT NOT NULL,
                    kind TEXT NOT NULL, text TEXT NOT NULL, files TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'queued', materials TEXT, reply TEXT
                );
                CREATE INDEX IF NOT EXISTS request_thread ON requests(thread, state, ts);
                CREATE TABLE IF NOT EXISTS outbox (
                    id INTEGER PRIMARY KEY, request_ts TEXT NOT NULL REFERENCES requests(ts),
                    thread TEXT NOT NULL REFERENCES threads(root), part INTEGER NOT NULL, body TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending', due REAL NOT NULL DEFAULT 0, slack_ts TEXT,
                    UNIQUE(request_ts, part)
                );
                CREATE INDEX IF NOT EXISTS outbox_thread ON outbox(thread, id);
            """)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=2)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def bind(self, scope):
        value = encode(scope)
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO identity VALUES (1, ?)", (value,))
            if db.execute("SELECT value FROM identity WHERE id=1").fetchone()[0] != value:
                raise ValueError("기존 상태의 Slack 앱·워크스페이스·채널·사용자·봇 구성이 현재와 다릅니다.")

    def accept(self, event):
        with self.db() as db:
            inserted = db.execute("""INSERT OR IGNORE INTO requests(ts, event_id, thread, kind, text, files)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (event["ts"], event["event_id"], event["thread"], event["kind"],
                 event["text"], encode(event["files"]))).rowcount
            if inserted and event["ts"] == event["thread"]:
                db.execute("INSERT OR IGNORE INTO threads(root) VALUES (?)", (event["thread"],))
        return bool(inserted)

    def is_queued(self, ts, thread):
        with self.db() as db:
            return db.execute("SELECT 1 FROM requests WHERE ts=? AND thread=? AND state='queued'",
                              (ts, thread)).fetchone() is not None

    def next_request(self):
        with self.db() as db:
            row = db.execute("""SELECT r.*, t.paused, t.control_ts, t.checkpoint FROM requests r
                JOIN threads t ON t.root=r.thread WHERE r.state='queued'
                ORDER BY CAST(r.ts AS REAL), r.ts LIMIT 1""").fetchone()
        return dict(row) if row else None

    def history(self, request):
        with self.db() as db:
            rows = db.execute("""SELECT r.ts, r.text, r.materials, r.reply FROM requests r
                WHERE r.thread=? AND r.ts<>? AND r.state='done' AND r.kind='coach'
                ORDER BY (SELECT MAX(o.id) FROM outbox o WHERE o.request_ts=r.ts) DESC LIMIT 6""",
                (request["thread"], request["ts"])).fetchall()
        history = []
        for index, row in enumerate(rows):
            materials = json.loads(row["materials"] or "[]")
            if index:
                materials = [{k: v for k, v in item.items() if k != "text"} for item in materials]
            history.append({"ts": row["ts"], "text": row["text"][:6000], "reply": row["reply"][:4200],
                            "materials": materials})
        return list(reversed(history))

    def save_materials(self, ts, materials):
        with self.db() as db:
            db.execute("UPDATE requests SET materials=? WHERE ts=? AND state='queued'", (encode(materials), ts))

    def finish(self, request, reply, parts, *, state="done", checkpoint=None, paused=None):
        ts, thread = request["ts"], request["thread"]
        with self.db() as db:
            if not db.execute("UPDATE requests SET state=?, reply=? WHERE ts=? AND state='queued'",
                              (state, reply, ts)).rowcount:
                return
            if checkpoint is not None:
                db.execute("UPDATE threads SET checkpoint=? WHERE root=?", (encode(checkpoint), thread))
            if paused is not None:
                db.execute("UPDATE threads SET paused=?, control_ts=? WHERE root=?", (paused, ts, thread))
                if not paused:
                    db.execute("UPDATE requests SET state='queued' WHERE thread=? AND state='deferred'", (thread,))
            start = db.execute("SELECT COALESCE(MAX(part), 0) + 1 FROM outbox WHERE request_ts=?", (ts,)).fetchone()[0]
            db.executemany("INSERT INTO outbox(request_ts, thread, part, body) VALUES (?, ?, ?, ?)",
                           ((ts, thread, part, body) for part, body in enumerate(parts, start)))

    def recover(self):
        with self.db() as db:
            db.execute("UPDATE outbox SET state='unknown' WHERE state='sending'")

    def next_post(self, now):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT o.* FROM outbox o WHERE o.state='pending' AND o.due<=?
                AND NOT EXISTS (SELECT 1 FROM outbox p WHERE p.thread=o.thread AND p.id<o.id AND p.state<>'sent')
                ORDER BY o.id LIMIT 1""", (now,)).fetchone()
            if row:
                db.execute("UPDATE outbox SET state='sending' WHERE id=?", (row["id"],))
        return dict(row) if row else None

    def posted(self, key, state, slack_ts=None, due=0):
        with self.db() as db:
            db.execute("UPDATE outbox SET state=?, slack_ts=?, due=? WHERE id=? AND state='sending'",
                       (state, slack_ts, due, key))

    def resolve(self, key, slack_ts):
        with self.db() as db:
            if not db.execute("""UPDATE outbox SET state=?, slack_ts=?, due=0
                WHERE id=? AND state IN ('unknown','rejected')""",
                ("sent" if slack_ts else "pending", slack_ts, key)).rowcount:
                raise ValueError("status에 표시된 전송 확인 대상 번호를 사용하세요.")

    def report(self):
        with self.db() as db:
            threads = db.execute("""SELECT root, paused, checkpoint FROM threads
                ORDER BY CAST(root AS REAL) DESC LIMIT 10""").fetchall()
            pending = db.execute("SELECT count(*) FROM outbox WHERE state='pending'").fetchone()[0]
            requests = db.execute("SELECT state, count(*) FROM requests GROUP BY state").fetchall()
            orphaned = db.execute("""SELECT count(*) FROM requests r WHERE r.state='queued'
                AND NOT EXISTS(SELECT 1 FROM threads t WHERE t.root=r.thread)""").fetchone()[0]
            issues = db.execute("""SELECT id, thread, request_ts, part, state FROM outbox
                WHERE state IN ('unknown','rejected','sending') ORDER BY id""").fetchall()
        return {"requests": dict(requests), "waiting_for_root": orphaned, "pending_replies": pending,
                "delivery_issues": [dict(row) for row in issues],
                "threads": [{"root": row["root"], "paused": bool(row["paused"]),
                             "stage": json.loads(row["checkpoint"]).get("stage")} for row in threads]}
