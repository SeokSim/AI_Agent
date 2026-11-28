import hashlib
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4


KST = timezone(timedelta(hours=9), "KST")


def pack(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def describe_request_status(status):
    if not status:
        return "이 스레드에서 확인할 작업 요청을 찾지 못했습니다. 원래 요청의 스레드에서 진행 상황을 물어봐 주세요."
    lines = [f"마지막 확인 단계 · {status['stage']}"]
    if status["updated_at"]:
        when = datetime.fromisoformat(status["updated_at"])
        lines.append(f"기록 시각 · {when:%Y-%m-%d %H:%M:%S} KST")
    if status["held"] and status["stage"] != "이 안건을 보류했습니다.":
        lines.append("안건 상태 · 보류")
    if status["source"] == "slack" and status["answered"]:
        delivery = {"sent": "전송 확인", "pending": "전송 대기", "sending": "전송 시도 중",
                    "failed": "Slack에서 전송 거절", "unknown": "전송 결과 미확인"}
        lines.append(f"Slack 답변 · {delivery[status['delivery']]}")
    if status["local_done"] is not None:
        lines.append("로컬 저장 · " + ("완료" if status["local_done"] else "대기"))
        lines.append("Google Sheets 반영 · " + ("완료" if status["sheet_done"] else "대기"))
    return "\n".join(lines)


def atomic_write(path, content):
    temp = path.with_name(f".{path.name}.{uuid4().hex}.pm-tmp")
    try:
        with temp.open("x", encoding="utf-8", newline="") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def file_lock(path, wait=True):
    import msvcrt

    with path.open("a+b", buffering=0) as lock:
        while True:
            try:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except PermissionError:
                if not wait:
                    raise RuntimeError("잠금 사용 중")
                time.sleep(0.15)
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


class Store:
    def __init__(self, path, initialize=True):
        self.path = Path(path)
        if not initialize:
            return
        with self.connection() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS threads (
                    session TEXT PRIMARY KEY, state TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS inbox (
                    event_key TEXT PRIMARY KEY, session TEXT NOT NULL,
                    source TEXT NOT NULL, channel TEXT NOT NULL, thread_ts TEXT NOT NULL,
                    message TEXT NOT NULL, reply TEXT,
                    delivery TEXT NOT NULL DEFAULT 'pending'
                );
                CREATE TABLE IF NOT EXISTS slack_progress (
                    event_key TEXT PRIMARY KEY, ts TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS slack_attachments (
                    event_key TEXT PRIMARY KEY, file_ids TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS request_progress (
                    event_key TEXT PRIMARY KEY, stage TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY, folder TEXT UNIQUE COLLATE NOCASE, record TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sheet_index (
                    id TEXT PRIMARY KEY, record TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS operations (
                    event_key TEXT PRIMARY KEY, data TEXT NOT NULL,
                    local_done INTEGER NOT NULL DEFAULT 0,
                    sheet_done INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS inbox_by_session ON inbox(session, source, event_key);
                CREATE INDEX IF NOT EXISTS inbox_waiting_by_source ON inbox(source, event_key)
                    WHERE reply IS NULL OR delivery='pending';
                CREATE INDEX IF NOT EXISTS operations_pending_sheet ON operations(sheet_done, local_done)
                    WHERE sheet_done=0;
            """)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def enqueue(self, key, session, source, channel, ts, message, file_ids=()):
        with self.connection() as db:
            added = db.execute(
                "INSERT OR IGNORE INTO inbox VALUES (?,?,?,?,?,?,NULL,'pending')",
                (key, session, source, channel, ts, message)
            ).rowcount == 1
            if added and file_ids:
                db.execute("INSERT INTO slack_attachments VALUES (?,?)", (key, pack(file_ids)))
            return added

    def attachment_ids(self, key):
        with self.connection() as db:
            row = db.execute("SELECT file_ids FROM slack_attachments WHERE event_key=?", (key,)).fetchone()
        return json.loads(row["file_ids"]) if row else []

    def event(self, key):
        with self.connection() as db:
            return db.execute("SELECT * FROM inbox WHERE event_key=?", (key,)).fetchone()

    def waiting(self, source="slack"):
        with self.connection() as db:
            return db.execute("""
                SELECT i.* FROM inbox i WHERE i.source=? AND
                (i.reply IS NULL OR i.delivery='pending') AND
                (i.event_key=i.session OR EXISTS (
                    SELECT 1 FROM inbox parent WHERE parent.event_key=i.session
                    AND (i.source='slack-status' OR parent.reply IS NOT NULL)
                )) ORDER BY i.event_key LIMIT 1
            """, (source,)).fetchone()

    def recover_deliveries(self):
        with self.connection() as db:
            db.execute("""UPDATE inbox SET delivery='pending' WHERE delivery='sending'
                AND event_key IN (SELECT event_key FROM slack_progress WHERE ts <> '')""")
            return db.execute("UPDATE inbox SET delivery='unknown' WHERE delivery='sending'").rowcount

    def progress_ts(self, key):
        with self.connection() as db:
            row = db.execute("SELECT ts FROM slack_progress WHERE event_key=?", (key,)).fetchone()
            return row["ts"] if row else ""

    def claim_progress(self, key):
        with self.connection() as db:
            return db.execute("INSERT OR IGNORE INTO slack_progress (event_key) VALUES (?)", (key,)).rowcount == 1

    def save_progress(self, key, ts):
        with self.connection() as db:
            db.execute("UPDATE slack_progress SET ts=? WHERE event_key=?", (ts, key))

    def delivery(self, key, status):
        with self.connection() as db:
            db.execute("UPDATE inbox SET delivery=? WHERE event_key=?", (status, key))

    def state(self, session):
        with self.connection() as db:
            row = db.execute("SELECT state FROM threads WHERE session=?", (session,)).fetchone()
        return json.loads(row["state"]) if row else {"history": []}

    def save_request_stage(self, key, stage, *, state=None):
        with self.connection() as db:
            if state is not None:
                db.execute("""INSERT INTO threads
                    SELECT session, ? FROM inbox WHERE event_key=?
                    ON CONFLICT(session) DO UPDATE SET state=excluded.state""", (pack(state), key))
            db.execute("INSERT OR REPLACE INTO request_progress VALUES (?,?,?)",
                       (key, stage, datetime.now(KST).isoformat(timespec="seconds")))

    def request_status(self, session, before=None):
        with self.connection() as db:
            row = db.execute("""
                SELECT i.event_key, i.source, i.reply IS NOT NULL AS answered, i.delivery,
                       p.stage, p.updated_at, o.local_done, o.sheet_done,
                       t.state AS thread_state
                FROM inbox i
                LEFT JOIN request_progress p USING (event_key)
                LEFT JOIN operations o USING (event_key)
                LEFT JOIN threads t USING (session)
                WHERE i.session=? AND i.source IN ('slack','desktop')
                AND (? IS NULL OR i.event_key < ?)
                ORDER BY CASE WHEN i.source='slack' THEN i.event_key END DESC, i.rowid DESC
                LIMIT 1
            """, (session, before, before)).fetchone()
        if row is None:
            return None
        result = dict(row)
        thread = result.pop("thread_state")
        result["held"] = bool(thread and json.loads(thread).get("held"))
        if result["stage"] is None:
            if result["answered"]:
                result["stage"] = "답변 작성까지 확인했습니다. 이전 세부 단계는 기록돼 있지 않습니다."
            else:
                result["stage"] = "요청 접수까지 확인했습니다. 이후 단계는 기록돼 있지 않습니다."
        return result

    def finish(self, event, state, reply, stage="요청에 대한 답변을 작성했습니다."):
        with self.connection() as db:
            db.execute("INSERT INTO threads VALUES (?,?) ON CONFLICT(session) DO UPDATE SET state=excluded.state",
                       (event["session"], pack(state)))
            db.execute("UPDATE inbox SET reply=? WHERE event_key=?", (reply, event["event_key"]))
            db.execute("INSERT OR REPLACE INTO request_progress VALUES (?,?,?)",
                       (event["event_key"], stage, datetime.now(KST).isoformat(timespec="seconds")))

    def finish_status_query(self, key, reply):
        with self.connection() as db:
            db.execute("UPDATE inbox SET reply=? WHERE event_key=?", (reply, key))

    def index(self):
        with self.connection() as db:
            rows = db.execute("""
                SELECT record FROM sheet_index
                UNION ALL
                SELECT record FROM projects
                WHERE id NOT IN (SELECT id FROM sheet_index)
                   OR id IN (SELECT json_extract(data,'$.project.id') FROM operations WHERE sheet_done=0)
            """)
            return {record["id"]: record for row in rows if (record := json.loads(row["record"]))}

    def cache(self, records):
        with self.connection() as db:
            db.execute("DELETE FROM sheet_index")
            db.executemany("INSERT INTO sheet_index VALUES (?,?)",
                           ((item["id"], pack(item)) for item in records))

    def unpublished(self):
        with self.connection() as db:
            rows = db.execute("""
                SELECT record FROM projects WHERE id IN (
                    SELECT json_extract(data,'$.project.id') FROM operations WHERE sheet_done=0
                )
            """)
            return {record["id"]: record for row in rows if (record := json.loads(row["record"]))}

    def stage(self, key, data):
        with self.connection() as db:
            db.execute("INSERT INTO operations(event_key,data) VALUES (?,?)", (key, pack(data)))

    def operation(self, key):
        with self.connection() as db:
            return db.execute("SELECT * FROM operations WHERE event_key=?", (key,)).fetchone()

    def pending(self, local):
        condition = "local_done=0" if local else "local_done=1 AND sheet_done=0"
        with self.connection() as db:
            return db.execute(f"SELECT * FROM operations WHERE {condition} ORDER BY rowid").fetchall()

    def local_done(self, key, project):
        with self.connection() as db:
            db.execute("""INSERT INTO projects VALUES (?,?,?) ON CONFLICT(id)
                DO UPDATE SET folder=excluded.folder, record=excluded.record""",
                       (project["id"], project["folder"], pack(project)))
            db.execute("UPDATE operations SET local_done=1 WHERE event_key=?", (key,))

    def sheet_done(self, key, project):
        with self.connection() as db:
            db.execute("INSERT OR REPLACE INTO sheet_index VALUES (?,?)", (project["id"], pack(project)))
            db.execute("UPDATE operations SET sheet_done=1 WHERE event_key=?", (key,))
