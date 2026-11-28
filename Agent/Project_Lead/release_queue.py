"""Accept explicit owner requests and deliver the detached release worker's result."""
from contextlib import closing
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
import uuid

from Agent.Position_Analyst.slack_runtime import TS, single_instance
from Agent.Project_Lead.release_git import ReleaseError, ReleaseGit


ROOT = Path(__file__).resolve().parents[2]
LOG = logging.getLogger("project_lead")
REQUEST = re.compile(
    r"PR[ \t]*#?[ \t]*(?P<pr>[1-9][0-9]{0,8})(?:번)?(?:을|를)?[ \t]+"
    r"운영(?:에|으로)?[ \t]*(?:반영|배포)(?:해[ \t]*(?:줘|주세요|주시겠어요)|합시다|하자)[.!]?",
    re.IGNORECASE)
RESULT_TYPE = "project_lead_release_result"


def plain_message(event):
    """Slack quotes, links and formatted examples are never release commands."""
    text = event.get("text")
    if not isinstance(text, str):
        return None
    if "blocks" not in event:
        return text
    blocks = event["blocks"]
    if not isinstance(blocks, list) or len(blocks) != 1 or not isinstance(blocks[0], dict):
        return None
    sections = blocks[0].get("elements")
    if (blocks[0].get("type") != "rich_text" or not isinstance(sections, list) or len(sections) != 1
            or not isinstance(sections[0], dict) or sections[0].get("type") != "rich_text_section"):
        return None
    parts = []
    for element in sections[0].get("elements", []):
        if not isinstance(element, dict) or element.get("style"):
            return None
        if element.get("type") == "text" and isinstance(element.get("text"), str):
            parts.append(element["text"])
        elif element.get("type") == "user" and isinstance(element.get("user_id"), str):
            parts.append(f"<@{element['user_id']}>")
        else:
            return None
    return text if "".join(parts).strip() == text.strip() else None


def release_request(payload, scope):
    if (payload.get("type"), payload.get("team_id"), payload.get("api_app_id")) != (
            "event_callback", scope["team_id"], scope["app_id"]):
        return None
    event = payload.get("event") or {}
    if (not isinstance(event, dict) or event.get("type") not in ("message", "app_mention")
            or event.get("user") != scope["user_id"] or event.get("channel") != scope["channel_id"]
            or event.get("team", scope["team_id"]) != scope["team_id"]
            or event.get("subtype") is not None
            or any(key in event for key in ("bot_id", "app_id", "bot_profile", "edited", "metadata"))
            or event.get("hidden") or event.get("files") or event.get("attachments")):
        return None
    ts = event.get("ts")
    thread = event.get("thread_ts", ts)
    text = plain_message(event)
    if (not text or not isinstance(ts, str) or not isinstance(thread, str)
            or not re.fullmatch(TS, ts) or not re.fullmatch(TS, thread)
            or float(thread) > float(ts) or not re.fullmatch(r"Ev[A-Za-z0-9]+", str(payload.get("event_id")))):
        return None
    text = text.strip().removeprefix(f"<@{scope['bot_user_id']}>").strip()
    command = REQUEST.fullmatch(text)
    if not command:
        return None
    return (payload["event_id"], int(command["pr"]), scope["team_id"], scope["app_id"],
            scope["channel_id"], scope["user_id"], thread, ts)


def launch_release(event_id):
    env = {key: value for key, value in os.environ.items()
           if key not in {"LEAD_SLACK_BOT_TOKEN", "LEAD_SLACK_APP_TOKEN"}}
    subprocess.Popen([sys.executable, "-B", "-m", "Agent.Project_Lead.release_worker", "--request", event_id],
                     cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, close_fds=True,
                     creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)


class ReleaseQueue:
    def __init__(self, path):
        self.path = Path(path)
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS releases (
                event_id TEXT PRIMARY KEY, pr INTEGER NOT NULL, team TEXT NOT NULL, app TEXT NOT NULL,
                channel TEXT NOT NULL, user TEXT NOT NULL, thread TEXT NOT NULL, ts TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'queued', launched REAL NOT NULL DEFAULT 0,
                progress TEXT NOT NULL DEFAULT '{}', result TEXT, due REAL NOT NULL DEFAULT 0,
                posted TEXT, UNIQUE(team,channel,ts))""")
        self.next_check = 0

    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        return db

    def accept(self, payload, scope):
        row = release_request(payload, scope)
        if row is None:
            return False
        with closing(self.connect()) as db, db:
            reserved = db.execute("""INSERT OR IGNORE INTO releases(event_id,pr,team,app,channel,user,thread,ts,state,due)
                          VALUES(?,?,?,?,?,?,?,?,'pinning',?)""", (*row, time.time() + 300))
            if not reserved.rowcount:
                return True  # A repeat cannot replace the owner's first snapshot.
        event_id, number = row[:2]
        try:
            info = ReleaseGit(ROOT).inspect(number)
            if not info["merged"]:
                changed = datetime.fromisoformat(info["updated_at"])
                if changed.tzinfo is None:
                    raise ValueError("Missing timezone")
                # GitHub reports seconds; a same-second edit cannot safely be ordered.
                if changed.timestamp() >= int(row[-1].split(".")[0]):
                    raise ReleaseError("요청 시각 이후에 PR이 갱신됐거나 같은 초에 변경됐습니다.")
            snapshot = {"pinned_at_receipt": True, "head": info["head"], "base": info["base"]}
            state, result = "queued", None
        except Exception as error:
            reason = str(error) if isinstance(error, ReleaseError) else "GitHub에서 PR 버전을 확인할 수 없습니다."
            snapshot, state = {}, "ready"
            result = f"*[운영 반영 보류] PR #{number}*\n{reason}\nPR 상태를 확인한 후 새 메시지로 요청해 주세요."
            LOG.warning("운영 반영 접수 시 버전 확인 실패 (%s, %s)", event_id, type(error).__name__)
        with closing(self.connect()) as db, db:
            db.execute("""UPDATE releases SET state=?,progress=?,result=?,due=0
                WHERE event_id=? AND state='pinning'""", (state, json.dumps(snapshot), result, event_id))
        return True

    def get(self, event_id):
        with closing(self.connect()) as db:
            row = db.execute("SELECT * FROM releases WHERE event_id=?", (event_id,)).fetchone()
        if row:
            return {**row, "progress": json.loads(row["progress"])}
        return None

    def previous(self, pr, exclude_event):
        with closing(self.connect()) as db:
            row = db.execute("""SELECT prev.progress FROM releases prev JOIN releases current
                ON (prev.team,prev.app,prev.channel,prev.user)=(current.team,current.app,current.channel,current.user)
                WHERE current.event_id=? AND prev.pr=? AND prev.rowid<current.rowid
                AND (json_type(prev.progress,'$.windows')='object' OR json_extract(prev.progress,'$.verified')=1)
                ORDER BY prev.rowid DESC LIMIT 1""", (exclude_event, pr)).fetchone()
        return json.loads(row["progress"]) if row else None

    def checkpoint(self, event_id, progress):
        with closing(self.connect()) as db, db:
            cursor = db.execute("UPDATE releases SET progress=? WHERE event_id=? AND state='running'",
                                (json.dumps(progress, ensure_ascii=False), event_id))
            if cursor.rowcount != 1:
                raise ValueError("처리 중인 운영 반영 요청을 확인해 주세요.")

    def finish(self, event_id, result):
        with closing(self.connect()) as db, db:
            db.execute("UPDATE releases SET state='ready',result=? WHERE event_id=? AND state='running'",
                       (result, event_id))

    def report_completed(self, scope, pr, thread, source_ts, progress, result):
        """Queue a verified operator result for delivery only. It cannot start a deployment."""
        from .release_windows import ROLES

        head, merged = progress["head"], progress["merge_sha"]
        workers = progress.get("workers", [])
        if (type(pr) is not int or pr < 1 or not all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (head, merged))
                or not all(re.fullmatch(TS, ts) for ts in (thread, source_ts)) or float(thread) > float(source_ts)
                or progress.get("local") != merged or progress.get("verified") is not True
                or progress.get("approval_source") != "Codex user instruction"
                or len(workers) != len(ROLES) or {worker["role"] for worker in workers} != set(ROLES)
                or any(worker["workers"] != 1 or worker["connected"] is not True for worker in workers)):
            raise ValueError("확인된 운영 결과와 원래 스레드가 필요합니다.")
        key = "OperatorReport" + uuid.uuid5(uuid.NAMESPACE_URL, f"{scope['team_id']}/{pr}/{head}/{source_ts}").hex
        with closing(self.connect()) as db, db:
            db.execute("""INSERT OR IGNORE INTO releases(event_id,pr,team,app,channel,user,thread,ts,
                state,progress,result) VALUES(?,?,?,?,?,?,?,?,'ready',?,?)""",
                       (key, pr, *self.audience(scope), thread, source_ts, json.dumps(progress), result))
            stored = db.execute("SELECT event_id FROM releases WHERE team=? AND channel=? AND ts=?",
                                (scope["team_id"], scope["channel_id"], source_ts)).fetchone()
            if not stored or stored["event_id"] != key:
                raise ValueError("이 원문에 연결한 기존 배포 기록을 확인해 주세요.")
        return key

    @staticmethod
    def audience(scope):
        return (scope["team_id"], scope["app_id"], scope["channel_id"], scope["user_id"])

    def dispatch(self, scope, *, launch=launch_release, now=None):
        now = time.time() if now is None else now
        if now < self.next_check:
            return False
        self.next_check = now + 2
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            # A terminated receiver may only release an unpinned request as a hold.
            db.execute("""UPDATE releases SET state='ready',due=0,result='운영 반영 보류 · PR #' || pr
                || ' 접수 시 버전 조회가 중단됐습니다. 최신 변경을 확인하고 다시 요청해 주세요.'
                WHERE state='pinning' AND due<=?""", (now,))
            row = db.execute("""SELECT event_id,launched FROM releases
                WHERE team=? AND app=? AND channel=? AND user=? AND state IN ('running','queued')
                ORDER BY (state='running') DESC,rowid LIMIT 1""", self.audience(scope)).fetchone()
            if not row or (row["launched"] and now - row["launched"] < 30):
                return False
            # The detached process owns this lock during deployment, including Lead's restart.
            try:
                with single_instance(self.path.with_suffix(".lock")):
                    pass
            except ValueError:
                return False
            db.execute("UPDATE releases SET state='running',launched=? WHERE event_id=?", (now, row["event_id"]))
        try:
            launch(row["event_id"])
        except OSError:
            self.finish(row["event_id"], "운영 반영 작업자를 시작할 수 없습니다. Windows Python 실행 환경을 확인해 주세요.")
        return True

    @staticmethod
    def find_result(client, scope, row, marker):
        cursor = None
        seen = set()
        while True:
            page = client.conversations_replies(channel=row["channel"], ts=row["thread"],
                                                include_all_metadata=True, limit=100, cursor=cursor)
            for msg in page["messages"]:
                if (msg.get("bot_id") == scope["bot_id"] and msg.get("thread_ts") == row["thread"]
                        and msg.get("metadata") == marker and re.fullmatch(TS, str(msg.get("ts")))):
                    return msg["ts"]
            cursor = (page.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                return None
            if cursor in seen:
                raise ValueError("Slack 스레드 조회를 마치지 못했습니다.")
            seen.add(cursor)

    def deliver(self, client, scope, now):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT * FROM releases WHERE team=? AND app=? AND channel=? AND user=?
                AND state IN ('ready','sending') AND due<=? ORDER BY rowid LIMIT 1""",
                             (*self.audience(scope), now)).fetchone()
            if not row:
                return False
            db.execute("UPDATE releases SET state='sending',due=? WHERE event_id=?", (now + 45, row["event_id"]))
        marker = {"event_type": RESULT_TYPE, "event_payload": {"request": row["event_id"]}}
        try:
            ts = self.find_result(client, scope, row, marker) if row["state"] == "sending" else None
            if ts is None:
                # This also recovers a process that stopped just before its first post.
                # After an uncertain response, repeat only after reading the whole original
                # thread with no receipt present, using the same Slack message identifier.
                receipt = client.chat_postMessage(
                    channel=row["channel"], thread_ts=row["thread"], metadata=marker,
                    client_msg_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"release/{row['team']}/{row['event_id']}")),
                    unfurl_links=False, unfurl_media=False, link_names=False, mrkdwn=True, text=row["result"])
                ts = receipt.get("ts") if receipt.get("channel") == row["channel"] else None
        except Exception as error:
            # Retrying a confirmed rate limit is safe. Network uncertainty is reconciled by metadata.
            response = getattr(error, "response", None)
            if row["state"] == "ready" and response is not None and response.get("error") == "ratelimited":
                with closing(self.connect()) as db, db:
                    db.execute("UPDATE releases SET state='ready' WHERE event_id=?", (row["event_id"],))
            LOG.warning("운영 반영 결과 회신 재확인 (%s, %s)", row["event_id"], type(error).__name__)
            return True
        if re.fullmatch(TS, str(ts)):
            with closing(self.connect()) as db, db:
                db.execute("UPDATE releases SET state='sent',posted=? WHERE event_id=?", (ts, row["event_id"]))
        return True
