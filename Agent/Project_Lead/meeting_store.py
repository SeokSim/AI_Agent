"""Durable project meetings, inbound events, and Slack deliveries."""

import json

from Agent.Project_Coach.storage import encode

from .meeting_protocol import meta


SCHEMA = """
CREATE TABLE IF NOT EXISTS lead_project_proposals (
    approval TEXT PRIMARY KEY, hub_thread TEXT NOT NULL, user_id TEXT NOT NULL, body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lead_roster_dialogs (
    thread TEXT PRIMARY KEY, owner TEXT NOT NULL, body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lead_projects (
    project TEXT PRIMARY KEY, team TEXT NOT NULL, name TEXT NOT NULL, channel TEXT UNIQUE,
    phase TEXT NOT NULL, body TEXT NOT NULL, UNIQUE(team, name)
);
CREATE TABLE IF NOT EXISTS lead_meetings (
    id TEXT PRIMARY KEY, channel TEXT NOT NULL, thread TEXT NOT NULL, body TEXT NOT NULL,
    UNIQUE(channel, thread)
);
CREATE INDEX IF NOT EXISTS lead_meeting_stage ON lead_meetings(json_extract(body,'$.stage'));
CREATE TABLE IF NOT EXISTS lead_events (
    event_id TEXT PRIMARY KEY, channel TEXT NOT NULL, ts TEXT NOT NULL, actor TEXT NOT NULL,
    body TEXT NOT NULL, handled INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
    due REAL NOT NULL DEFAULT 0, UNIQUE(channel, ts, actor)
);
CREATE INDEX IF NOT EXISTS lead_events_pending ON lead_events(handled, ts);
CREATE TABLE IF NOT EXISTS lead_outbox (
    id INTEGER PRIMARY KEY, delivery TEXT UNIQUE NOT NULL, channel TEXT NOT NULL, thread TEXT NOT NULL,
    text TEXT NOT NULL, metadata TEXT, state TEXT NOT NULL DEFAULT 'pending',
    due REAL NOT NULL DEFAULT 0, slack_ts TEXT, error TEXT
);
CREATE INDEX IF NOT EXISTS lead_outbox_pending ON lead_outbox(state, due, id);
"""


class MeetingStore:
    def __init__(self, base):
        self.db = base.db
        with self.db() as db:
            db.executescript(SCHEMA)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(lead_events)")}
            if "attempts" not in columns:
                db.execute("ALTER TABLE lead_events ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
            if "due" not in columns:
                db.execute("ALTER TABLE lead_events ADD COLUMN due REAL NOT NULL DEFAULT 0")

    def recover(self, now):
        with self.db() as db:
            db.execute("UPDATE lead_outbox SET state='unknown', due=? WHERE state='sending'", (now,))
            db.execute("UPDATE lead_projects SET phase='lookup' WHERE phase IN ('creating', 'inviting')")

    def project_for(self, channel):
        with self.db() as db:
            row = db.execute("SELECT * FROM lead_projects WHERE channel=?", (channel,)).fetchone()
        return None if row is None else self.unpack(row)

    @staticmethod
    def unpack(row):
        return {**dict(row), "body": json.loads(row["body"])}

    def accept(self, event, event_id, actor):
        with self.db() as db:
            count = db.execute("""INSERT OR IGNORE INTO lead_events(event_id,channel,ts,actor,body)
                VALUES(?,?,?,?,?)""", (event_id, event["channel"], event["ts"], actor, encode(event))).rowcount
        return bool(count)

    def next_event(self, now):
        with self.db() as db:
            row = db.execute("""SELECT * FROM lead_events WHERE handled=0 AND due<=?
                ORDER BY ts,rowid LIMIT 1""", (now,)).fetchone()
        return None if row is None else self.unpack(row)

    def retry_event(self, event, due):
        with self.db() as db:
            db.execute("UPDATE lead_events SET attempts=attempts+1,due=? WHERE event_id=?", (due, event["event_id"]))

    @staticmethod
    def finish_event(db, event):
        db.execute("UPDATE lead_events SET handled=1,body='{}' WHERE event_id=?", (event["event_id"],))

    @staticmethod
    def queue(db, delivery, channel, thread, text, kind=None, payload=None):
        metadata = meta(kind, **(payload or {}), delivery_id=delivery) if kind else None
        db.execute("""INSERT OR IGNORE INTO lead_outbox (delivery,channel,thread,text,metadata)
            VALUES(?,?,?,?,?)""", (delivery, channel, thread, text, encode(metadata) if metadata else None))

    def next_delivery(self, now):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT * FROM lead_outbox o WHERE o.state IN ('pending','unknown') AND o.due<=?
                AND NOT EXISTS (SELECT 1 FROM lead_outbox previous WHERE previous.channel=o.channel
                    AND previous.thread=o.thread AND previous.id<o.id AND previous.state IN ('pending','sending'))
                ORDER BY id LIMIT 1""", (now,)).fetchone()
            if row is not None:
                db.execute("UPDATE lead_outbox SET state='sending' WHERE id=?", (row["id"],))
        return None if row is None else dict(row)

    def delivery_result(self, row, state, *, ts=None, due=0, error=None):
        with self.db() as db:
            db.execute("""UPDATE lead_outbox SET state=?,slack_ts=?,due=?,error=?,
                text=CASE WHEN ?='sent' THEN '' ELSE text END
                WHERE id=? AND state='sending'""", (state, ts, due, error, state, row["id"]))
