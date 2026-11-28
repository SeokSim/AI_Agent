from Agent.Project_Coach.storage import Store as ThreadStore


HISTORY_LIMIT = 6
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
    def __init__(self, path):
        super().__init__(path)
        prune = PRUNE_REQUESTS.format(thread="NEW.thread", recent_offset=HISTORY_LIMIT - 1)
        with self.db() as db:
            db.executescript(f"""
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

    def recover(self):
        super().recover()
        with self.db() as db:
            db.execute("UPDATE outbox SET body='' WHERE state='sent' AND body<>''")
            prune = PRUNE_REQUESTS.format(thread=":thread", recent_offset=HISTORY_LIMIT - 1)
            for row in db.execute("SELECT root FROM threads"):
                db.execute(prune, {"thread": row["root"]})

    def history(self, request):
        """The latest confirmed decisions are stored separately in threads.checkpoint."""
        with self.db() as db:
            rows = db.execute(
                """SELECT ts, text, reply FROM requests
                   WHERE thread=? AND ts<? AND kind='analysis' AND state='done' AND reply IS NOT NULL
                   ORDER BY ts DESC LIMIT ?""",
                (request["thread"], request["ts"], HISTORY_LIMIT),
            ).fetchall()
        return [{"ts": row["ts"], "text": row["text"][:6000], "reply": row["reply"][:4200]}
                for row in reversed(rows)]

    def report(self):
        result = super().report()
        with self.db() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lead_meetings'").fetchone():
                return result
            result["project_channels"] = dict(db.execute("SELECT phase,count(*) FROM lead_projects GROUP BY phase"))
            result["meetings"] = dict(db.execute(
                "SELECT json_extract(body,'$.stage'),count(*) FROM lead_meetings GROUP BY 1"))
            result["meeting_deliveries"] = dict(db.execute("SELECT state,count(*) FROM lead_outbox GROUP BY state"))
        return result
