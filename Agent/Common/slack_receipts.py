"""Deliver short same-thread acknowledgements independently of each role's work loop."""

from contextlib import closing, contextmanager
import json
import logging
from pathlib import Path
import re
import sqlite3
import threading
import time


LOG = logging.getLogger(__name__)
TS = re.compile(r"[0-9]+\.[0-9]{6}")
RECEIPT_EVENT = "ai_agent_request_received"
UNCERTAIN_ERRORS = {"fatal_error", "internal_error", "request_timeout", "service_unavailable"}


def receipt_text(channel, ts, thread, action):
    link = f"https://app.slack.com/archives/{channel}/p{ts.replace('.', '')}"
    if thread != ts:
        link += f"?thread_ts={thread}&cid={channel}"
    return f"[접수] <{link}|요청을 확인했습니다.> {action}"


def retry_delay(response):
    value = str((getattr(response, "headers", None) or {}).get("Retry-After", "5"))
    return max(1, int(value)) if value.isascii() and value.isdigit() and len(value) < 10 else 5


class SlackReceipts:
    """Call enqueue only after the role has accepted the request under its own rules."""

    def __init__(self, runtime, client, scope, *, validate_channel=None):
        self.client = client
        self.scope = scope
        self.binding = json.dumps([scope[key] for key in ("team_id", "app_id", "channel_id", "user_id")])
        self.path = Path(runtime) / "slack-receipts.sqlite3"
        self.validate_channel = validate_channel
        self.guards = {}
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.thread = None
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS receipts (
                binding TEXT NOT NULL, channel TEXT NOT NULL, ts TEXT NOT NULL, thread TEXT NOT NULL,
                user TEXT NOT NULL, action TEXT NOT NULL, guard TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending', due REAL NOT NULL DEFAULT 0, sent_ts TEXT,
                PRIMARY KEY(binding,channel,ts))""")
            db.execute("CREATE INDEX IF NOT EXISTS receipt_due ON receipts(binding,state,due)")
            # A process may have died after Slack accepted a post. Never repeat such a send.
            db.execute("UPDATE receipts SET state='unknown' WHERE binding=? AND state='sending'", (self.binding,))

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def register_guard(self, name, check):
        """Register a route's current channel/participant check before starting the sender."""
        self.guards[name] = check

    def enqueue(self, payload, action, *, allowed_users=None, guard=""):
        event = payload.get("event")
        if (payload.get("type") != "event_callback" or payload.get("team_id") != self.scope["team_id"]
                or payload.get("api_app_id") != self.scope["app_id"] or not isinstance(event, dict)
                or event.get("type") not in {"message", "app_mention"} or event.get("bot_id")
                or event.get("app_id") or event.get("bot_profile") or event.get("edited") or event.get("hidden")
                or event.get("subtype") not in {None, "file_share", "thread_broadcast"}):
            return False
        user = event.get("user")
        channel, ts = event.get("channel"), event.get("ts")
        thread = event.get("thread_ts") or ts
        if (not isinstance(user, str) or user == self.scope.get("bot_user_id")
                or user not in (allowed_users if allowed_users is not None else {self.scope["user_id"]})
                or not isinstance(channel, str) or not re.fullmatch("[CG][A-Z0-9]+", channel)
                or not isinstance(ts, str) or not TS.fullmatch(ts)
                or not isinstance(thread, str) or not TS.fullmatch(thread)
                or (guard and guard not in self.guards) or not action.strip()):
            return False
        with self.db() as db:
            inserted = db.execute("""INSERT OR IGNORE INTO receipts(binding,channel,ts,thread,user,action,guard)
                                     VALUES(?,?,?,?,?,?,?)""",
                                  (self.binding, channel, ts, thread, user, action.strip(), guard)).rowcount
        if inserted:
            self.wake.set()
        return bool(inserted)

    def finish(self, channel, ts):
        """A progress or final reply already reached Slack; discard any still-pending notice."""
        if not channel or not isinstance(ts, str) or not TS.fullmatch(ts):
            return
        try:
            with self.db() as db:
                # A fast result can be delivered between accepting the job and queuing its receipt.
                db.execute("""INSERT INTO receipts(binding, channel, ts, thread, user, action, guard, state)
                              VALUES(?,?,?,?,'','','','superseded') ON CONFLICT(binding,channel,ts)
                              DO UPDATE SET state='superseded' WHERE state IN ('pending','sending')""",
                           (self.binding, channel, ts, ts))
        except sqlite3.Error as error:
            LOG.warning("Slack 답변 후 접수 안내 상태 저장 실패 (%s)", type(error).__name__)

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, name="slack-receipts", daemon=True)
            self.thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread is not None:
            self.thread.join()

    def _run(self):
        while not self.stop.is_set():
            self.wake.clear()
            try:
                worked = self.post_next()
            except Exception as error:
                LOG.warning("Slack 접수 안내 대기열 확인 실패 (%s)", type(error).__name__)
                worked = False
            if worked:
                self.stop.wait(1.05)
            else:
                self.wake.wait(1)

    def post_next(self, now=None):
        now = time.time() if now is None else now
        with self.db() as db:
            row = db.execute("""SELECT rowid,* FROM receipts WHERE binding=? AND state='pending' AND due<=?
                                ORDER BY rowid LIMIT 1""", (self.binding, now)).fetchone()
        if row is None:
            return False
        try:
            allowed = self.validate_channel is None or self.validate_channel(row["channel"]) is not False
            if allowed and row["guard"]:
                validator = self.guards.get(row["guard"])
                allowed = validator is not None and validator(row["channel"], row["user"]) is not False
        except ValueError:
            allowed = False
        except Exception as error:
            # Only a scope lookup ran. Retrying this read cannot duplicate a post.
            LOG.warning("Slack 접수 안내 권한 확인 지연 (%s)", type(error).__name__)
            with self.db() as db:
                db.execute("UPDATE receipts SET due=? WHERE rowid=? AND state='pending'",
                           (now + retry_delay(getattr(error, "response", None)), row["rowid"]))
            return True
        with self.db() as db:
            state = "sending" if allowed else "rejected"
            claimed = db.execute("UPDATE receipts SET state=? WHERE rowid=? AND state='pending' AND due<=?",
                                 (state, row["rowid"], now)).rowcount
        if not claimed or not allowed:
            return True
        sent_ts, due = None, 0
        try:
            sent = self.client.chat_postMessage(
                channel=row["channel"], thread_ts=row["thread"],
                text=receipt_text(row["channel"], row["ts"], row["thread"], row["action"]),
                mrkdwn=True, parse="none", unfurl_links=False, unfurl_media=False,
                metadata={"event_type": RECEIPT_EVENT, "event_payload": {"request_ts": row["ts"]}},
            )
            sent_ts = sent.get("ts")
            state = "sent" if sent_ts else "unknown"
        except Exception as error:
            result = getattr(error, "response", None)
            status = getattr(result, "status_code", None)
            code = result.get("error") if result is not None else None
            if status == 429 or code == "ratelimited":
                state, due = "pending", now + retry_delay(result)
            elif status is None or status >= 500 or code in UNCERTAIN_ERRORS:
                state = "unknown"
            else:
                state = "rejected"
        with self.db() as db:
            db.execute("UPDATE receipts SET state=?,due=?,sent_ts=? WHERE rowid=? AND state='sending'",
                       (state, due, sent_ts, row["rowid"]))
        if state in {"unknown", "rejected"}:
            LOG.warning("Slack 접수 안내 전송 확인 필요 (%s / %s / %s)", row["channel"], row["ts"], state)
        return True
