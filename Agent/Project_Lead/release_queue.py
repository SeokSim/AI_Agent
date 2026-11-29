"""Queue owner requests and eligible review PRs, and deliver their release results."""
from contextlib import closing
from datetime import datetime
import html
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
from Agent.Project_Lead.release_git import ReleaseError, ReleaseGit, checked_sha


ROOT = Path(__file__).resolve().parents[2]
LIVE_QUEUE = Path(__file__).resolve().parent / ".runtime" / "releases.sqlite3"
DISCOVERY_INTERVAL = 120
LOG = logging.getLogger("project_lead")
REQUEST = re.compile(
    r"PR[ \t]*#?[ \t]*(?P<pr>[1-9][0-9]{0,8})(?:번)?(?:을|를)?[ \t]+"
    r"운영(?:에|으로)?[ \t]*(?:반영|배포)(?:해[ \t]*(?:줘|주세요|주시겠어요)|합시다|하자)[.!]?",
    re.IGNORECASE)
RESULT_TYPE = "project_lead_release_result"


def recovery_action(category, number):
    checks = f"<https://github.com/SeokSim/AI_Agent/pull/{number}/checks|PR 시험 결과>"
    return {
        "records": "Records_Coordinator는 원래 #code-history 통지의 승인과 기록 커밋을 대조합니다. "
                   "새 보호 승인이 필요하면 해당 원문에서 지정 사용자에게 요청합니다.",
        "tests": f"Agent_Builder와 변경 담당은 {checks}에서 첫 실패 단계를 확인합니다. "
                 "실행 환경 문제면 같은 커밋을 재시험하고, 코드 결함이면 수정본의 최종 시험을 확인합니다.",
        "preflight": "Project_Lead와 변경 담당은 검토 브랜치·원격 main·로컬 편집의 차이를 확인합니다. "
                     "충돌하는 수정은 보존하고, 어느 내용을 반영할지 결정이 필요할 때만 사용자에게 요청합니다.",
        "windows": "Project_Lead는 설정 변경 여부와 해당 역할의 작업자 수·새 Slack 연결 로그를 확인합니다. "
                   "재시작을 마친 역할은 저장된 상태와 대조합니다.",
        "connection": "Project_Lead는 운영 계정의 GitHub 연결과 원격 PR 상태를 대조합니다. "
                      "계정 재인증이 필요할 때만 사용자에게 요청합니다.",
        "evidence": "Project_Lead와 Records_Coordinator가 실제 병합 커밋과 병합 전 승인·시험 증빙을 대조해야 합니다. "
                    "증빙을 복구할 수 없으면 검증 가능한 후속 변경을 제안합니다.",
    }.get(category, "Project_Lead는 PR의 현재 상태와 마지막으로 저장된 단계를 대조합니다.")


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


def launch_module(module, *args):
    env = {key: value for key, value in os.environ.items()
           if key not in {"LEAD_SLACK_BOT_TOKEN", "LEAD_SLACK_APP_TOKEN"}}
    subprocess.Popen([sys.executable, "-B", "-m", module, *args],
                     cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, close_fds=True,
                     creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)


def launch_release(event_id):
    launch_module("Agent.Project_Lead.release_worker", "--request", event_id)


def launch_discovery():
    launch_module("Agent.Project_Lead.release_auto", "--discover")


class ReleaseQueue:
    def __init__(self, path, *, receipts=None):
        self.path = Path(path)
        self.receipts = receipts
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS releases (
                event_id TEXT PRIMARY KEY, pr INTEGER NOT NULL, team TEXT NOT NULL, app TEXT NOT NULL,
                channel TEXT NOT NULL, user TEXT NOT NULL, thread TEXT NOT NULL, ts TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'queued', launched REAL NOT NULL DEFAULT 0,
                progress TEXT NOT NULL DEFAULT '{}', result TEXT, due REAL NOT NULL DEFAULT 0,
                posted TEXT, UNIQUE(team,channel,ts))""")
            db.execute("""CREATE TABLE IF NOT EXISTS release_discovery (
                team TEXT NOT NULL, app TEXT NOT NULL, channel TEXT NOT NULL, user TEXT NOT NULL,
                due REAL NOT NULL, PRIMARY KEY(team,app,channel,user))""")
        self.next_check = 0
        self.next_discovery = 0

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
        if self.receipts:
            try:
                self.receipts.enqueue(payload, f"PR #{number}의 현재 버전과 운영 반영 조건을 확인하겠습니다.")
            except sqlite3.Error as error:
                # Capture the requested Git snapshot even if local receipt storage is busy.
                LOG.warning("운영 반영 접수 안내 저장 실패 (%s, %s)", event_id, type(error).__name__)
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
            result = (f"*[운영 반영 보류] PR #{number}*\n{html.escape(reason, quote=False)}\n"
                      f"• *재개 방법 :* PR 버전을 확인한 뒤 이 스레드에 `PR #{number} 운영 반영해줘`를 보내 주세요.")
            LOG.warning("운영 반영 접수 시 버전 확인 실패 (%s, %s)", event_id, type(error).__name__)
        with closing(self.connect()) as db, db:
            db.execute("""UPDATE releases SET state=?,progress=?,result=?,due=0
                WHERE event_id=? AND state='pinning'""", (state, json.dumps(snapshot), result, event_id))
        return True

    def auto_identity(self, scope, number, info, category=None):
        if type(number) is not int or number < 1 or info.get("merged") is not False:
            raise ValueError("자동 반영에는 열려 있는 PR이 필요합니다.")
        head, base = checked_sha(info["head"]), checked_sha(info["base"])
        parts = [*self.audience(scope), number, head, base]
        if category is not None:
            parts.append(category)
        identity = json.dumps(parts, separators=(",", ":"))
        prefix = "AutoHold" if category is not None else "Auto"
        return prefix + uuid.uuid5(uuid.NAMESPACE_URL, identity).hex

    def enqueue_auto(self, scope, number, info):
        key = self.auto_identity(scope, number, info)
        progress = {"automatic": True, "pinned_at_receipt": True, "head": info["head"], "base": info["base"]}
        # Automatic reports have no source message. Use a distinct non-Slack key
        # in the original timestamp column to coexist with older queue databases.
        with closing(self.connect()) as db, db:
            inserted = db.execute("""INSERT INTO releases(event_id,pr,team,app,channel,user,thread,ts,progress)
                VALUES(?,?,?,?,?,?,'',?,?) ON CONFLICT(event_id) DO NOTHING""",
                                  (key, number, *self.audience(scope), key, json.dumps(progress)))
            return inserted.rowcount == 1

    def report_hold(self, scope, number, info, category, reason):
        """Announce each failed gate once. A later successful check can queue the same PR."""
        if (not isinstance(category, str) or not category.strip() or len(category) > 80
                or not isinstance(reason, str) or not reason.strip() or len(reason) > 2000):
            raise ValueError("확인할 보류 항목과 사유가 필요합니다.")
        key = self.auto_identity(scope, number, info, category)
        result = (f"*[운영 반영 보류] PR #{number}*\n• *대상 커밋 :* `{info['head'][:12]}`\n"
                  f"• *사유 :* {html.escape(reason, quote=False)}\n• *담당과 다음 행동 :* {recovery_action(category, number)}\n"
                  "• *재확인 :* 리드가 열린 PR의 기록과 최종 시험 상태를 주기적으로 다시 확인합니다.")
        progress = json.dumps({"head": info["head"], "base": info["base"]})
        with closing(self.connect()) as db, db:
            inserted = db.execute("""INSERT INTO releases(event_id,pr,team,app,channel,user,thread,ts,state,result,progress)
                VALUES(?,?,?,?,?,?,'',?,'ready',?,?) ON CONFLICT(event_id) DO NOTHING""",
                                  (key, number, *self.audience(scope), key, result, progress))
            return inserted.rowcount == 1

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
            completed = db.execute("UPDATE releases SET state='ready',result=? WHERE event_id=? AND state='running'",
                                   (result, event_id))
            if completed.rowcount:
                # If Slack was offline throughout recovery, deliver only the current result.
                db.execute("DELETE FROM releases WHERE event_id=? AND state='ready'", (event_id + "-retry",))

    def defer(self, event_id, *, pending=False, notice=None, now=None):
        """Retry a gated automatic job in place, preserving its pinned pair and checkpoints."""
        delays = (120, 300, 900)
        now = time.time() if now is None else now
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT progress,due FROM releases WHERE event_id=? AND state='running'",
                             (event_id,)).fetchone()
            if not row or row["due"] > now:
                return False
            progress = json.loads(row["progress"])
            attempts = progress.get("transient_retries", 0)
            if (progress.get("automatic") is not True or progress.get("verified")
                    or (not pending and attempts >= len(delays))):
                return False
            delay = DISCOVERY_INTERVAL
            if not pending:
                progress["transient_retries"] = attempts + 1
                delay = delays[attempts]
                if notice and attempts == 0:
                    # A single notice survives a receiver restart and never starts another release.
                    notice_key = event_id + "-retry"
                    db.execute("""INSERT INTO releases(event_id,pr,team,app,channel,user,thread,ts,state,result,progress)
                        SELECT ?,pr,team,app,channel,user,thread,?,'ready',?,? FROM releases WHERE event_id=?
                        ON CONFLICT(event_id) DO NOTHING""",
                               (notice_key, notice_key, notice,
                                json.dumps({"head": progress["head"], "base": progress["base"]}), event_id))
            # After Windows capture the remote merge may already have succeeded, even
            # if its response was lost. Finish this deployment before starting another.
            state = "running" if progress.get("windows") or progress.get("merge_sha") else "queued"
            db.execute("UPDATE releases SET progress=?,state=?,due=? WHERE event_id=?",
                       (json.dumps(progress, ensure_ascii=False), state, now + delay, event_id))
        return True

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

    def discover_if_due(self, scope, now, discover):
        if now < self.next_discovery:
            return
        audience = self.audience(scope)
        with closing(self.connect()) as db, db:
            reserved = db.execute("""INSERT INTO release_discovery(team,app,channel,user,due)
                VALUES(?,?,?,?,?) ON CONFLICT(team,app,channel,user) DO UPDATE SET due=excluded.due
                WHERE release_discovery.due<=?""", (*audience, now + DISCOVERY_INTERVAL, now))
            row = db.execute("""SELECT due FROM release_discovery WHERE team=? AND app=? AND channel=? AND user=?""",
                             audience).fetchone()
        self.next_discovery = row["due"]
        if reserved.rowcount:
            try:
                discover()
            except OSError as error:
                LOG.warning("자동 운영 반영 PR 조회 프로세스를 시작하지 못했습니다 (%s)", type(error).__name__)

    def dispatch(self, scope, *, launch=launch_release, now=None, discover=None):
        now = time.time() if now is None else now
        if now < self.next_check:
            return False
        self.next_check = now + 2
        if discover is not None or self.path.resolve() == LIVE_QUEUE:
            self.discover_if_due(scope, now, discover or launch_discovery)
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            # A terminated receiver may only release an unpinned request as a hold.
            db.execute("""UPDATE releases SET state='ready',due=0,result='운영 반영 보류 · PR #' || pr
                || ' 접수 시 버전 조회가 중단됐습니다. 최신 변경을 확인하고 다시 요청해 주세요.'
                WHERE state='pinning' AND due<=?""", (now,))
            row = db.execute("""SELECT event_id,pr,launched,due FROM releases
                WHERE team=? AND app=? AND channel=? AND user=? AND (state='running' OR (state='queued' AND due<=?))
                ORDER BY (state='running') DESC,rowid LIMIT 1""", (*self.audience(scope), now)).fetchone()
            if not row or row["due"] > now or (row["launched"] and now - row["launched"] < 30):
                return False
            # The detached process owns this lock during deployment, including Lead's restart.
            try:
                with single_instance(self.path.with_suffix(".lock")):
                    pass
            except ValueError:
                return False
            db.execute("UPDATE releases SET state='running',launched=?,due=0 WHERE event_id=?", (now, row["event_id"]))
        try:
            launch(row["event_id"])
        except OSError:
            number = row["pr"]
            self.finish(row["event_id"], f"*[운영 반영 보류] PR #{number}*\nWindows 배포 작업자를 시작할 수 없습니다. "
                        f"Project_Lead가 Python 실행 경로를 복구한 뒤 이 스레드에서 `PR #{number} 운영 반영해줘`로 재개할 수 있습니다.")
        return True

    @staticmethod
    def find_result(client, scope, row, marker):
        cursor = None
        seen = set()
        while True:
            params = dict(channel=row["channel"], include_all_metadata=True, limit=100, cursor=cursor)
            if row["thread"]:
                page = client.conversations_replies(ts=row["thread"], **params)
            else:
                page = client.conversations_history(**params)
            for msg in page["messages"]:
                in_place = (msg.get("thread_ts") == row["thread"] if row["thread"]
                            else msg.get("thread_ts") in (None, msg.get("ts")))
                if (in_place and msg.get("bot_id") == scope["bot_id"]
                        and msg.get("metadata") == marker and re.fullmatch(TS, str(msg.get("ts")))):
                    return msg["ts"]
            cursor = (page.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                return None
            if cursor in seen:
                raise ValueError("Slack 결과 메시지 조회를 마치지 못했습니다.")
            seen.add(cursor)

    def deliver(self, client, scope, now):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT * FROM releases WHERE team=? AND app=? AND channel=? AND user=?
                AND state IN ('ready','sending') AND due<=? ORDER BY (state='sending') DESC,rowid LIMIT 1""",
                             (*self.audience(scope), now)).fetchone()
            if not row:
                return False
            if row["state"] == "ready" and not row["thread"] and row["event_id"].startswith("Auto"):
                # Keep each automatically discovered PR revision in its first report's thread.
                anchor = db.execute("""SELECT state,thread,posted FROM releases
                    WHERE team=? AND app=? AND channel=? AND user=? AND pr=? AND event_id GLOB 'Auto*'
                    AND state IN ('sent','sending') AND event_id!=?
                    AND json_extract(progress,'$.head')=json_extract(?,'$.head')
                    AND json_extract(progress,'$.base')=json_extract(?,'$.base')
                    ORDER BY (state='sent') DESC,rowid LIMIT 1""",
                    (*self.audience(scope), row["pr"], row["event_id"], row["progress"], row["progress"])).fetchone()
                if anchor:
                    if anchor["state"] == "sending":
                        return False  # The first Slack post may already exist. Reconcile it first.
                    row = {**row, "thread": anchor["thread"] or anchor["posted"]}
            db.execute("UPDATE releases SET state='sending',due=?,thread=? WHERE event_id=?",
                       (now + 45, row["thread"], row["event_id"]))
        marker = {"event_type": RESULT_TYPE, "event_payload": {"request": row["event_id"]}}
        try:
            ts = self.find_result(client, scope, row, marker) if row["state"] == "sending" else None
            if ts is None:
                # This also recovers a process that stopped just before its first post.
                thread_arg = {"thread_ts": row["thread"]} if row["thread"] else {}
                receipt = client.chat_postMessage(
                    channel=row["channel"], **thread_arg, metadata=marker,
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
            if self.receipts and row["event_id"].startswith("Ev"):
                self.receipts.finish(row["channel"], row["ts"])
        return True
