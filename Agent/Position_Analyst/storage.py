import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone


KST = timezone(timedelta(hours=9))


def now():
    return datetime.now(KST).isoformat(timespec="seconds")


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class Store:
    def __init__(self, path):
        self.path = path
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS scope (value TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS requests (
                    id INTEGER PRIMARY KEY, event_id TEXT UNIQUE NOT NULL,
                    channel TEXT NOT NULL, thread TEXT NOT NULL, ts TEXT NOT NULL,
                    kind TEXT NOT NULL, text TEXT NOT NULL, files TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'queued', stage TEXT NOT NULL,
                    stage_at TEXT NOT NULL, materials TEXT, answer TEXT,
                    UNIQUE(channel, ts)
                );
                CREATE INDEX IF NOT EXISTS request_thread ON requests(channel, thread, ts);
                CREATE TABLE IF NOT EXISTS outbox (
                    id INTEGER PRIMARY KEY, request_id INTEGER NOT NULL REFERENCES requests(id),
                    part INTEGER NOT NULL, body TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
                    due REAL NOT NULL DEFAULT 0, slack_ts TEXT,
                    UNIQUE(request_id, part)
                );
            """)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def bind(self, scope):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM scope").fetchone()
            if row and row["value"] != scope:
                raise ValueError("저장된 Slack 설정과 현재 설정이 다릅니다. 운영 안내의 설정 변경 절차를 확인하세요.")
            db.execute("INSERT OR IGNORE INTO scope VALUES (?)", (scope,))

    def accept(self, event, *, receipt=None):
        with self.db() as db:
            cursor = db.execute("""INSERT OR IGNORE INTO requests
                (event_id, channel, thread, ts, kind, text, files, stage, stage_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, '접수', ?)""",
                (event["event_id"], event["channel"], event["thread"], event["ts"],
                 event["kind"], event["text"], encode(event["files"]), now()))
            if not cursor.rowcount:
                return False
            if receipt:
                db.execute("INSERT INTO outbox(request_id, part, body) VALUES (?, -2, ?)",
                           (cursor.lastrowid, receipt))
            return True

    def recover(self):
        with self.db() as db:
            db.execute("UPDATE requests SET state='queued', stage='재시작 후 처리 대기', stage_at=? "
                       "WHERE state='working'", (now(),))
            db.execute("UPDATE outbox SET state='unknown' WHERE state='sending'")
            db.execute("""UPDATE requests SET stage='Slack 전송 결과 확인 필요', stage_at=?
                WHERE id IN (SELECT request_id FROM outbox WHERE state='unknown' AND part >= 0)""", (now(),))

    def next_request(self, kind):
        with self.db() as db:
            row = db.execute("SELECT * FROM requests WHERE state='queued' AND kind=? ORDER BY ts LIMIT 1",
                             (kind,)).fetchone()
            if row:
                db.execute("UPDATE requests SET state='working' WHERE id=?", (row["id"],))
                return dict(row)

    def stage(self, request_id, stage, notice=None):
        with self.db() as db:
            db.execute("UPDATE requests SET stage=?, stage_at=? WHERE id=?", (stage, now(), request_id))
            if notice:
                db.execute("INSERT OR IGNORE INTO outbox(request_id, part, body) VALUES (?, -1, ?)",
                           (request_id, notice))

    def history(self, request):
        with self.db() as db:
            rows = db.execute("""SELECT ts, text, materials, answer FROM requests
                WHERE channel=? AND thread=? AND ts<? AND kind='analysis' AND answer IS NOT NULL
                ORDER BY ts DESC LIMIT 16""", (request["channel"], request["thread"], request["ts"])).fetchall()
        return [{"ts": r["ts"], "text": r["text"], "materials": json.loads(r["materials"] or "[]"),
                 "answer": json.loads(r["answer"])} for r in reversed(rows)]

    def cases(self, request):
        with self.db() as db:
            rows = db.execute("""WITH case_versions AS (
                SELECT r.ts, c.value AS analysis, ROW_NUMBER() OVER (
                    PARTITION BY lower(trim(json_extract(c.value, '$.company'))),
                                 lower(trim(json_extract(c.value, '$.role'))),
                                 lower(trim(json_extract(c.value, '$.reference')))
                    ORDER BY r.ts DESC
                ) AS version FROM requests r JOIN json_each(r.answer, '$.cases') c
                WHERE r.channel=? AND r.thread=? AND r.ts<? AND r.kind='analysis' AND r.answer IS NOT NULL
                ) SELECT ts, analysis FROM case_versions WHERE version=1 ORDER BY ts DESC LIMIT 16""",
                (request["channel"], request["thread"], request["ts"])).fetchall()
        return [{**json.loads(row["analysis"]), "last_message_ts": row["ts"]} for row in rows]

    def materials(self, request_id, materials):
        with self.db() as db:
            db.execute("UPDATE requests SET materials=? WHERE id=?", (encode(materials), request_id))

    def finish(self, request_id, chunks, answer=None, failed=False):
        with self.db() as db:
            db.execute("UPDATE requests SET state=?, answer=?, stage=?, stage_at=? WHERE id=?",
                       ("error" if failed else "ready", encode(answer) if answer else None,
                        "분석 중단 · 안내 전송 대기" if failed else "답변 전송 대기", now(), request_id))
            db.executemany("INSERT INTO outbox(request_id, part, body) VALUES (?, ?, ?)",
                           [(request_id, part, content) for part, content in enumerate(chunks)])

    def status(self, request):
        with self.db() as db:
            row = db.execute("""SELECT stage, stage_at FROM requests
                WHERE kind='analysis' AND channel=? AND thread=? AND ts<? ORDER BY ts DESC LIMIT 1""",
                (request["channel"], request["thread"], request["ts"])).fetchone()
        if row is None:
            return "이 스레드에 기록된 분석 요청이 없습니다."
        stamp = datetime.fromisoformat(row["stage_at"]).strftime("%Y-%m-%d %H:%M:%S")
        return f"마지막 기록은 ‘{row['stage']}’ · {stamp} KST입니다."

    def next_post(self, clock):
        with self.db() as db:
            row = db.execute("""SELECT o.*, r.channel, r.thread FROM outbox o JOIN requests r ON r.id=o.request_id
                WHERE o.state='pending' AND o.due<=? AND (o.part<0 OR NOT EXISTS (
                    SELECT 1 FROM outbox p WHERE p.request_id=o.request_id AND p.part>=0 AND p.part<o.part
                    AND p.state!='sent'))
                ORDER BY (r.kind='status') DESC, o.id LIMIT 1""", (clock,)).fetchone()
            if row:
                db.execute("UPDATE outbox SET state='sending' WHERE id=?", (row["id"],))
                if row["part"] >= 0:
                    db.execute("UPDATE requests SET stage='Slack 답변 전송 중', stage_at=? WHERE id=?",
                               (now(), row["request_id"]))
                return dict(row)

    def posted(self, outbox_id, state, slack_ts=None, due=0):
        with self.db() as db:
            row = db.execute("SELECT request_id, part FROM outbox WHERE id=?", (outbox_id,)).fetchone()
            if not row:
                raise ValueError("답글 번호를 찾을 수 없습니다.")
            db.execute("UPDATE outbox SET state=?, slack_ts=?, due=? WHERE id=?", (state, slack_ts, due, outbox_id))
            if state == "sent" and row["part"] > -2:
                db.execute("""UPDATE outbox SET state='superseded' WHERE request_id=?
                              AND part=-2 AND state='pending'""", (row["request_id"],))
            if row["part"] < 0:
                return
            request_id = row["request_id"]
            if state in {"unknown", "rejected"}:
                stage = "Slack 전송 결과 확인 필요" if state == "unknown" else "Slack 전송 거절"
            elif state == "pending":
                stage = "Slack 답변 재전송 대기"
            elif db.execute("SELECT 1 FROM outbox WHERE request_id=? AND part>=0 AND state!='sent'",
                            (request_id,)).fetchone():
                stage = "Slack 답변 일부 전송 완료"
            else:
                stage = "분석 중단 · 안내 전송 완료" if db.execute(
                    "SELECT state FROM requests WHERE id=?", (request_id,)).fetchone()["state"] == "error" else "답변 전송 완료"
            db.execute("UPDATE requests SET stage=?, stage_at=? WHERE id=?", (stage, now(), request_id))

    def resolve(self, outbox_id, slack_ts):
        with self.db() as db:
            row = db.execute("SELECT state FROM outbox WHERE id=?", (outbox_id,)).fetchone()
        if not row or row["state"] not in {"unknown", "rejected"}:
            raise ValueError("결과 미확인 또는 거절 상태인 답글 번호를 입력하세요.")
        self.posted(outbox_id, "sent" if slack_ts else "pending", slack_ts)

    def report(self):
        with self.db() as db:
            requests = [dict(r) for r in db.execute("SELECT thread, ts, kind, stage, stage_at FROM requests "
                                                   "ORDER BY id DESC LIMIT 12")]
            issues = [dict(r) for r in db.execute("SELECT o.id, o.part, o.state, r.thread, r.ts FROM outbox o "
                                                 "JOIN requests r ON r.id=o.request_id "
                                                 "WHERE o.state IN ('unknown','rejected') ORDER BY o.id")]
        return {"recent_requests": requests, "delivery_issues": issues}
