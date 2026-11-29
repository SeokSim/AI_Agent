"""Read verified project approvals from the local Project_Lead worker."""

from contextlib import closing
from dataclasses import dataclass
import json
import sqlite3

from .contracts import IDENTIFIER, Review, fits


ROLE = "Records_Coordinator"


@dataclass(frozen=True)
class ApprovedProject:
    binding: dict
    name: str | None = None
    members: frozenset | None = None


class LeadApprovals:
    def __init__(self, scope, database):
        self.scope = scope
        self.database = database.resolve().as_uri() + "?mode=ro"
        self.authority = scope.lead_approval

    def check(self):
        with closing(sqlite3.connect(self.database, uri=True, timeout=1)) as db:
            tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"lead_projects", "lead_project_proposals"} <= tables:
            raise Review("Project_Lead의 로컬 착수 승인 데이터베이스를 확인해 주세요.")

    def meeting_results(self, project, channel, thread, agenda):
        """Read the replies the Lead accepted after checking their quotations against the edition."""
        with closing(sqlite3.connect(self.database, uri=True, timeout=1)) as db:
            row = db.execute("""SELECT json_extract(body,'$.paper_results'), json_extract(body,'$.peer_results'),
                json_extract(body,'$.results') FROM lead_meetings
                WHERE id=? AND channel=? AND thread=? AND json_extract(body,'$.project')=?""",
                             (agenda, channel, thread, project)).fetchone()
        return {(role, result["link"]): result for group in (row or ()) if group
                for role, result in json.loads(group).items() if isinstance(result, dict) and result.get("link")}

    def kickoff_title(self, data, root_metadata, owner_text):
        """Bind the bot's opener and the human's exact decision to the same local meeting."""
        with closing(sqlite3.connect(self.database, uri=True, timeout=1)) as db:
            row = db.execute("""SELECT o.metadata, json_extract(a.body,'$.title'), json_extract(m.body,'$.decision_log')
                FROM lead_outbox o JOIN lead_project_proposals a ON o.delivery='kickoff-' || a.approval
                JOIN lead_meetings m ON m.channel=o.channel AND m.thread=o.slack_ts
                WHERE o.channel=? AND o.slack_ts=? AND o.state='sent' AND o.thread=''
                  AND json_extract(o.metadata,'$.event_type')='lead_project_conversation_v1'
                  AND a.user_id=? AND json_extract(a.body,'$.project')=? AND json_extract(a.body,'$.conversational')=1
                  AND COALESCE(json_extract(a.body,'$.held'),0)=0 AND m.id=? AND json_extract(m.body,'$.project_work')=1
                  AND json_extract(m.body,'$.project')=json_extract(a.body,'$.project')
                  AND json_extract(o.metadata,'$.event_payload.project_id')=json_extract(a.body,'$.project')""",
                             (data["channel_id"], data["thread_ts"], self.scope.slack["user_id"],
                              data["project_id"], data["agenda_id"])).fetchone()
        if not row or root_metadata != json.loads(row[0]):
            return None
        yes = {"version": data["decision_version"], "question_id": data["question_id"],
               "author": self.scope.slack["user_id"], "source": data["decision_url"], "text": owner_text,
               "confirmed": data["decision_text"], "status": "confirmed"}
        if not any(all(item.get(k) == v for k, v in yes.items()) for item in json.loads(row[2] or "[]")):
            return None
        return row[1]

    def find(self, project, recorder_bot, recorder_user):
        if not fits(IDENTIFIER, project):
            return None
        cfg, slack = self.authority, self.scope.slack
        owner = slack["user_id"]
        with closing(sqlite3.connect(self.database, uri=True, timeout=1)) as db:
            row = db.execute("""SELECT p.channel,p.name,p.body,a.body FROM lead_projects p
                JOIN lead_project_proposals a ON a.approval=json_extract(p.body,'$.approval')
                    AND a.hub_thread=json_extract(p.body,'$.hub_thread')
                WHERE p.project=? AND p.team=? AND p.phase IN ('ready','partial') AND a.user_id=?""",
                             (project, slack["team_id"], owner)).fetchone()
        if not row:
            return None
        channel, name, serialized, proposal = row
        record, approval = json.loads(serialized), json.loads(proposal)
        hub = cfg["hub_channel_id"]
        verified = record["verified"]
        active = set(record["active_users"])
        recipient = verified.get(ROLE, {})
        if (not fits(r"[CG][A-Z0-9]+", channel) or channel in {hub, slack["channel_id"]}
                or record["owner"] != owner or owner not in active or not active <= set(approval["users"])
                or (approval["project"], approval["name"]) != (project, name)
                or (approval["existing"] and approval["existing"] != channel)
                or not fits(rf"https://app\.slack\.com/archives/{hub}/p[0-9]{{16}}", record.get("approval_url"))
                or ROLE not in approval["roles"] or ROLE not in record["roles"]
                or not set(verified) <= set(approval["roles"])
                or (recipient.get("app_id"), recipient.get("bot_id"), recipient.get("bot_user_id"))
                   != (slack["app_id"], recorder_bot, recorder_user)):
            return None
        binding = {"channel_id": channel, **{k: cfg[k] for k in ("lead_app_id", "lead_bot_id", "lead_user_id")}}
        explicit = self.scope.lead_projects.get(project)
        if explicit and explicit != binding:
            return None
        members = frozenset({cfg["lead_user_id"], *active,
                             *(identity["bot_user_id"] for identity in verified.values())})
        return ApprovedProject(binding, name, members)
