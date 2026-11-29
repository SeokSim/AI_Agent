"""Durable inbox and write checkpoints for a single Windows worker."""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import sqlite3
import time

from .contracts import Review, encode


@contextmanager
def worker_lock(path):
    """Hold an exclusive SQLite lock until the single worker exits."""
    db = sqlite3.connect(path, timeout=0)
    try:
        try:
            db.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError:
            raise Review("Records_Coordinator 작업자가 이미 실행 중이거나 잠금 파일을 열 수 없습니다.") from None
        yield
    finally:
        db.close()


class Store:
    def __init__(self, path):
        self.path = path
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS inbox(
                    sequence INTEGER PRIMARY KEY, id TEXT UNIQUE, scope TEXT NOT NULL,
                    received TEXT NOT NULL, payload TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS state(
                    kind TEXT NOT NULL, id TEXT NOT NULL, snapshot TEXT NOT NULL, PRIMARY KEY(kind,id));
                CREATE INDEX IF NOT EXISTS inbox_pending ON inbox(done,sequence);
                CREATE TABLE IF NOT EXISTS inbox_retry(id TEXT PRIMARY KEY, eligible REAL NOT NULL);
            """)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def receive(self, event_id, scope, event):
        payload = encode(event)
        with self.connection() as db:
            if db.execute("INSERT OR IGNORE INTO inbox(id,scope,received,payload) VALUES(?,?,?,?)",
                          (event_id, scope, datetime.now(timezone.utc).isoformat(), payload)).rowcount:
                return True
            return db.execute("SELECT 1 FROM inbox WHERE id=? AND scope=? AND payload=? AND done=0",
                              (event_id, scope, payload)).fetchone() is not None

    def receive_button(self, event_id, scope, event, complete, receipt_key, receipt, retry_failed=False):
        """Each genuine click has an audit row. The entire prompt gets one job and one thread receipt."""
        with self.connection() as db:
            db.execute("PRAGMA busy_timeout=800")
            db.execute("BEGIN IMMEDIATE")
            click_id = event_id + ":" + event["ts"]
            previous = db.execute("SELECT 1 FROM state WHERE kind='approval_click' AND id=?", (click_id,)).fetchone()
            if previous:
                return "duplicate"
            accepted = False
            resumed = False
            if not complete:
                accepted = db.execute(
                    "INSERT OR IGNORE INTO inbox(id,scope,received,payload) VALUES(?,?,?,?)",
                    (event_id, scope, datetime.now(timezone.utc).isoformat(), encode(event))).rowcount == 1
                if not accepted and retry_failed:
                    resumed = db.execute("UPDATE inbox SET done=0 WHERE id=? AND scope=? AND done=1",
                                         (event_id, scope)).rowcount == 1
            if accepted:
                db.execute("INSERT OR IGNORE INTO state(kind,id,snapshot) VALUES('reply',?,?)",
                           (receipt_key, encode(receipt)))
            if complete:
                status = "completed"
            elif accepted:
                status = "accepted"
            else:
                status = "resumed" if resumed else "duplicate"
            click = {"event": event_id, "ts": event["ts"], "status": status}
            db.execute("INSERT OR IGNORE INTO state(kind,id,snapshot) VALUES('approval_click',?,?)",
                       (click_id, encode(click)))
            return status

    def next(self):
        with self.connection() as db:
            return db.execute("""SELECT i.* FROM inbox i LEFT JOIN inbox_retry r ON i.id=r.id
                                 WHERE i.done=0 AND (r.eligible IS NULL OR r.eligible<=?)
                                 ORDER BY i.sequence LIMIT 1""", (time.time(),)).fetchone()

    def finished_event(self, event_id, scope):
        with self.connection() as db:
            row = db.execute("SELECT payload FROM inbox WHERE id=? AND scope=? AND done=1",
                             (event_id, scope)).fetchone()
        return json.loads(row[0]) if row else None

    def delay(self, event_id, eligible):
        with self.connection() as db:
            db.execute("INSERT OR REPLACE INTO inbox_retry VALUES(?,?)", (event_id, eligible))

    def finish(self, event_id):
        with self.connection() as db:
            db.execute("UPDATE inbox SET done=1 WHERE id=?", (event_id,))
            db.execute("DELETE FROM inbox_retry WHERE id=?", (event_id,))

    def get(self, kind, key):
        with self.connection() as db:
            row = db.execute("SELECT snapshot FROM state WHERE kind=? AND id=?", (kind, key)).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, kind, key, value):
        with self.connection() as db:
            db.execute("INSERT INTO state VALUES(?,?,?) ON CONFLICT(kind,id) DO UPDATE SET snapshot=excluded.snapshot",
                       (kind, key, encode(value)))

    def cancel_unsent_reply(self, key, scope):
        with self.connection() as db:
            db.execute("""UPDATE state SET snapshot=json_set(snapshot, '$.cancelled', json('true'))
                          WHERE kind='reply' AND id=? AND json_extract(snapshot, '$.scope')=?
                          AND json_extract(snapshot, '$.sent') IS NULL""", (key, scope))

    def states(self, kind):
        with self.connection() as db:
            return [(row["id"], json.loads(row["snapshot"]))
                    for row in db.execute("SELECT id,snapshot FROM state WHERE kind=?", (kind,))]

    def minimum_sheet_row(self, scope):
        rows = (item["row"] + 1 for kind in ("change", "decision_row") for _, item in self.states(kind)
                if item.get("row") and not item.get("completed") and item.get("scope") == scope)
        return max(rows, default=2)
