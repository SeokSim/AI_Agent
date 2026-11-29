from Agent.Project_Coach.storage import Store as ThreadStore


HISTORY_LIMIT = 6


def history_excerpt(text, limit):
    if len(text) <= limit:
        return text
    # Keep the closing decision question, even after a long document review.
    separator = "\n[…]\n"
    tail = limit // 3
    return text[:limit - tail - len(separator)] + separator + text[-tail:]


# Both delivery and newly completed turns can make older delivered text expire.
# Keep receipt rows (event_id, ts) and all undelivered work intact.
PRUNE_REQUESTS = """
    UPDATE requests SET text='', reply=NULL, files='[]', materials=NULL
    WHERE thread={thread} AND state IN ('done', 'failed') AND reply IS NOT NULL
      AND (kind <> 'analysis' OR state = 'failed' OR ts < (
          SELECT ts FROM requests WHERE thread={thread} AND kind='analysis' AND state='done'
          ORDER BY ts DESC LIMIT 1 OFFSET {recent_offset}
      ))
      AND EXISTS (SELECT 1 FROM outbox WHERE request_ts=requests.ts)
      AND NOT EXISTS (SELECT 1 FROM outbox WHERE request_ts=requests.ts AND state<>'sent')
"""


class Store(ThreadStore):
    def __init__(self, path, *, conversation_receipts=True):
        super().__init__(path)
        prune = PRUNE_REQUESTS.format(thread="NEW.thread", recent_offset=HISTORY_LIMIT - 1)
        with self.db() as db:
            db.executescript(f"""
                CREATE TABLE IF NOT EXISTS lead_receipts (
                    request_ts TEXT PRIMARY KEY REFERENCES requests(ts),
                    state TEXT NOT NULL DEFAULT 'pending', due REAL NOT NULL DEFAULT 0, slack_ts TEXT
                );
                CREATE INDEX IF NOT EXISTS lead_receipt_delivery ON lead_receipts(state, due, request_ts);
                CREATE TRIGGER IF NOT EXISTS project_lead_request_receipt
                AFTER INSERT ON requests WHEN NEW.state='queued' AND NEW.kind IN ('analysis','status')
                BEGIN
                    INSERT INTO lead_receipts(request_ts) VALUES (NEW.ts);
                END;
                CREATE TRIGGER IF NOT EXISTS project_lead_skip_late_receipt
                AFTER UPDATE OF state ON outbox WHEN NEW.state='sent'
                BEGIN
                    UPDATE lead_receipts SET state='superseded'
                    WHERE request_ts=NEW.request_ts AND state='pending';
                END;
                CREATE TRIGGER IF NOT EXISTS project_lead_sent
                AFTER UPDATE OF state ON outbox WHEN NEW.state='sent'
                BEGIN
                    UPDATE outbox SET body='' WHERE id=NEW.id;
                    {prune};
                END;
                CREATE TRIGGER IF NOT EXISTS project_lead_turn_completed
                AFTER UPDATE OF state ON requests WHEN NEW.kind='analysis' AND NEW.state='done'
                BEGIN
                    {prune};
                END;
            """)
            if not conversation_receipts:
                # Policy_Manager shares thread history but delivers its own acknowledgements.
                db.execute("DROP TRIGGER IF EXISTS project_lead_request_receipt")

    def recover(self):
        super().recover()
        with self.db() as db:
            db.execute("UPDATE lead_receipts SET state='unknown' WHERE state='sending'")
            db.execute("UPDATE outbox SET body='' WHERE state='sent' AND body<>''")
            prune = PRUNE_REQUESTS.format(thread=":thread", recent_offset=HISTORY_LIMIT - 1)
            for row in db.execute("SELECT root FROM threads"):
                db.execute(prune, {"thread": row["root"]})

    def claim_receipt(self, now):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT a.request_ts, r.thread, r.kind, r.text,
                                (SELECT o.state FROM outbox o WHERE o.thread=r.thread
                                 AND o.request_ts<>a.request_ts AND o.state IN ('unknown','rejected')
                                 ORDER BY o.id LIMIT 1) AS blocked_delivery
                                FROM lead_receipts a
                                JOIN requests r ON r.ts=a.request_ts
                                WHERE a.state='pending' AND a.due<=? ORDER BY a.request_ts LIMIT 1""",
                             (now,)).fetchone()
            if row:
                db.execute("UPDATE lead_receipts SET state='sending' WHERE request_ts=?", (row["request_ts"],))
        return row

    def receipt_posted(self, ts, state, slack_ts=None, due=0):
        with self.db() as db:
            db.execute("""UPDATE lead_receipts SET state=?, slack_ts=?, due=?
                          WHERE request_ts=? AND state='sending'""", (state, slack_ts, due, ts))

    def history(self, request):
        """The latest confirmed decisions are stored separately in threads.checkpoint."""
        with self.db() as db:
            rows = db.execute(
                """SELECT ts, text, reply FROM requests
                   WHERE thread=? AND ts<? AND kind='analysis' AND state='done' AND reply IS NOT NULL
                   ORDER BY ts DESC LIMIT ?""",
                (request["thread"], request["ts"], HISTORY_LIMIT),
            ).fetchall()
        return [{"ts": row["ts"], "text": history_excerpt(row["text"], 6000),
                 "reply": history_excerpt(row["reply"], 4200)}
                for row in reversed(rows)]

    def report(self):
        result = super().report()
        with self.db() as db:
            result["receipts"] = dict(db.execute("SELECT state, count(*) FROM lead_receipts GROUP BY state"))
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lead_meetings'").fetchone():
                return result
            result["project_channels"] = dict(db.execute("SELECT phase,count(*) FROM lead_projects GROUP BY phase"))
            result["meetings"] = dict(db.execute(
                "SELECT json_extract(body,'$.stage'),count(*) FROM lead_meetings GROUP BY 1"))
            result["meeting_deliveries"] = dict(db.execute("SELECT state,count(*) FROM lead_outbox GROUP BY state"))
        return result
