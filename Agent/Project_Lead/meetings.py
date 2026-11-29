"""Project channel commands and meeting coordination for the Project_Lead bot."""

from hashlib import sha256
from datetime import datetime, timezone
from pathlib import Path
import json
import logging
import re
import time
import uuid
from html import escape

from Agent.Common.display_numbers import DisplayNumbers
from Agent.Common.project_draft import draft_destination, verified_draft
from Agent.Common.project_sources import extract_project_sources
from Agent.Common.slack_reply import slack_reply, title_link
from Agent.Position_Analyst.codex_model import AnalysisError
from Agent.Position_Analyst.slack_runtime import STATUS
from Agent.Project_Coach.storage import encode

from .meeting_protocol import (
    BOT_EVENTS, CHANNEL, KEY, QUESTION, RECORD_REPLY, RECORD_REQUEST, ROLE_REPLY, ROLE_REQUEST,
    TS, MEETING_START, PROJECT_START, ROSTER_REQUEST, ROSTER_STATUS, ROSTER_APPROVAL_HELP,
    MeetingInput, agenda_spec, fields, is_text, metadata, notion_url, options_for, permalink,
    feedback_targets, kickoff_control, kickoff_decision_command, lead_control_text, owner_role_briefs,
    pre_read_spec, project_proposal, project_tasks, revision_requested, PROJECT_WORK_ROLES,
    role_result, roster_action,
)
from .meeting_store import MeetingStore
from .project_channels import ProjectChannels, permalink_channel, slack_error, trusted_roles


LOG = logging.getLogger("project_lead")
DELIVERY_NOTE = "lead_meeting_delivery_v1"
HUB_COMMAND = re.compile(r"^프로젝트 (제안|승인|보류|재시도|채널 확인|미생성 확인)(?:\s|$)")
ROSTER_RETRY = re.compile(r"(?:남은|실패한|대기\s*중인)\s*초대(?:를)?\s*(?:다시|재시도)\s*(?:해\s*(?:줘|주세요)|하자)[.!]?")
ROSTER_PLAN_LIMITS = {"title": 100, "goal": 400, "scope": 400, "opening": 300}


class AwaitingDelivery(Exception):
    pass


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def bot_app(event):
    profile = event.get("bot_profile")
    return event.get("app_id") or (profile.get("app_id") if isinstance(profile, dict) else None)


def operator_primary_pdf(reference):
    from Agent.Common.project_sources import MAX_BYTES, ROOT, _local
    path = _local(reference, ROOT)
    if (not Path(reference).is_absolute() or path.suffix.lower() != ".pdf"
            or path.relative_to(ROOT).parts[0].casefold() != "project" or not path.is_file()
            or not 0 < path.stat().st_size <= MAX_BYTES):
        raise MeetingInput("주자료는 Project 폴더 안에서 직접 지정한 PDF 파일이어야 합니다.")
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES or not data.startswith(b"%PDF-"):
        raise MeetingInput("주자료 파일의 PDF 형식과 크기를 확인해 주세요.")
    return {"primary_source_ref": str(path), "primary_source_sha256": sha256(data).hexdigest(),
            "source_authority": "operator_amendment"}


def decision_basis(meeting):
    keys = ("project", "source_refs", "draft_folder", "paper_results", "results")
    values = json.dumps([meeting.get(key) for key in keys], sort_keys=True, ensure_ascii=False)
    return sha256(values.encode()).hexdigest()


class Meetings:
    def __init__(self, base, client, scope, model, role_config, *, directory_roles=None, documents=None):
        self.state = MeetingStore(base)
        state_dir = Path(base.path).resolve().parent
        if state_dir == Path(__file__).resolve().parent / ".runtime":
            self.numbers = DisplayNumbers.for_workspace(Path(__file__).resolve().parents[2])
        else:
            self.numbers = DisplayNumbers(state_dir / "display-numbers.sqlite3")
        self.scope, self.client, self.model = scope, client, model
        self.documents = documents
        self.writer_runtime = Path(__file__).resolve().parents[1] / "Application_Writer" / ".runtime"
        self.roles = trusted_roles(role_config, scope)
        directory = {role: {k: identity[k] for k in ("app_id", "bot_id", "bot_user_id")}
                     for role, identity in (directory_roles or {}).items() if role != "Project_Lead"}
        for role in self.roles.keys() & directory.keys():
            if any(self.roles[role][k] != directory[role][k] for k in ("app_id", "bot_id", "bot_user_id")):
                raise ValueError(f"{role}의 회의 앱 신원이 기존 운영 설정과 다릅니다.")
        self.channels = ProjectChannels(self.state, client, scope, trusted_roles({**directory, **self.roles}, scope))

    def recover(self):
        self.state.recover(time.time())

    def receive(self, payload, *, receipts=None):
        if (payload.get("type"), payload.get("team_id"), payload.get("api_app_id")) != (
                "event_callback", self.scope["team_id"], self.scope["app_id"]):
            return False
        event = payload.get("event")
        event_id = payload.get("event_id")
        if not isinstance(event, dict) or not matches(r"Ev[A-Za-z0-9]+", event_id):
            return False
        kind, data = metadata(event)
        via_metadata = event.get("type") == "message_metadata_posted"
        if via_metadata:
            if event.get("team_id") != self.scope["team_id"] or kind not in BOT_EVENTS:
                return False
            channel, ts, thread = event.get("channel_id"), event.get("message_ts"), data.get("thread_ts")
        elif (event.get("type") == "message" and event.get("subtype") in (None, "bot_message", "thread_broadcast")
              or event.get("type") == "app_mention" and event.get("channel") != self.scope["channel_id"]
              and event.get("user") == self.scope["user_id"] and event.get("thread_ts")
              and isinstance(event.get("text"), str) and kickoff_control(
                  lead_control_text(event["text"], self.scope["bot_user_id"]))):
            channel, ts = event.get("channel"), event.get("ts")
            thread = event.get("thread_ts", ts)
        else:
            return False
        if event.get("hidden") or event.get("edited") or not all((matches(CHANNEL, channel), matches(TS, ts), matches(TS, thread))):
            return False
        row = {k: event[k] for k in ("bot_id", "app_id", "bot_profile", "user", "text", "metadata") if k in event}
        row.update(channel=channel, ts=ts, thread_ts=thread, via_metadata=via_metadata, kind=kind)
        bot = event.get("bot_id")
        if channel == self.scope["channel_id"]:
            if (bot or event.get("app_id") or event.get("bot_profile") or event.get("user") != self.scope["user_id"]
                    or not isinstance(event.get("text"), str)):
                return False
            text = event["text"].replace(f"<@{self.scope['bot_user_id']}>", "").strip()
            if not text:
                return False
            if not HUB_COMMAND.match(text):
                with self.state.db() as db:
                    dialog = self.roster_dialog(db, thread, event["user"])
                if dialog.get("state") == "approved" and dialog.get("project") and ROSTER_RETRY.fullmatch(text):
                    text = "프로젝트 재시도 " + dialog["project"]
                elif (dialog and ROSTER_STATUS.fullmatch(text)
                      or dialog.get("state") == "pending" and ROSTER_APPROVAL_HELP.fullmatch(text)
                      or dialog.get("state") == "approved" and re.search(r"명단|초대|제발\s+좀\s+시작하자", text)
                      and roster_action(text) == "approve"):
                    row["roster_status"] = True
                elif re.sub(r"[^가-힣a-zA-Z0-9]", "", text) in STATUS:
                    return False
                elif (dialog.get("state") not in {"pending", "clarifying"} and not MEETING_START.search(text)
                      and not PROJECT_START.search(text) and not ROSTER_REQUEST.search(text)):
                    return False
                else:
                    row["roster"] = True
            row["text"] = text
            if self.state.accept(row, event_id, event["user"]) and receipts:
                if row.get("roster_status"):
                    action = "이 스레드의 명단 게시와 실제 초대 상태를 확인하겠습니다."
                elif row.get("roster"):
                    action = "이 안건의 참여 역할과 초대 범위를 검토하겠습니다."
                else:
                    action = "프로젝트의 승인 상태를 확인하고 요청하신 채널 작업의 진행 여부를 안내하겠습니다."
                receipts.enqueue(payload, action)
            return True
        link = self.state.project_for(channel)
        if not link or link["phase"] not in {"ready", "partial"}:
            return False
        if via_metadata and not bot:
            role = data.get("role")
            expected = self.participant(link, role, project_work=kind == ROLE_REPLY and data.get("project_work") == 1) if isinstance(role, str) else None
            if (not expected or bot_app(event) != expected["app_id"]
                    or event.get("user_id") not in (None, expected["bot_user_id"])):
                return False
            bot = row["bot_id"] = expected["bot_id"]
        if bot:
            role = data.get("role")
            if not isinstance(role, str):
                return False
            app = bot_app(event)
            if kind not in BOT_EVENTS or not self.trusted(link, role, bot, app, event.get("user"),
                    project_work=kind == ROLE_REPLY and data.get("project_work") == 1):
                return False
        elif (via_metadata or event.get("app_id") or event.get("bot_profile") or event.get("subtype") == "bot_message"
              or event.get("user") not in link["body"].get("active_users", ())
              or not isinstance(event.get("text"), str)):
            return False
        elif (re.search(r"<@[UW][A-Z0-9]+(?:\|[^>]+)?>", event["text"])
              and not re.match(r"^(?:결정|보류|수정|재개)\s+Q-[0-9-]+(?:\s|$)", event["text"].lstrip())
              and not (event["text"].startswith("회의 ") and "\n목표:" in event["text"] and "\n결정:" in event["text"])):
            clean = lead_control_text(event["text"], self.scope["bot_user_id"])
            if (clean == event["text"].strip() or event["user"] != link["body"]["owner"]
                    or re.search(r"<@[UW][A-Z0-9]+(?:\|[^>]+)?>", clean) or not kickoff_control(clean)):
                return False
            with self.state.db() as db:
                if not db.execute("""SELECT 1 FROM lead_meetings WHERE channel=? AND thread=?
                          AND json_extract(body,'$.project_work')=1""", (channel, thread)).fetchone():
                    return False
        actor = f"{bot}:metadata" if via_metadata else (bot or event["user"])
        if self.state.accept(row, event_id, actor) and receipts and not bot:
            if action := self.meeting_action(row):
                receipts.enqueue(payload, action, allowed_users=link["body"]["active_users"], guard="lead_meeting")
        return True

    def meeting_action(self, event):
        text = event["text"].strip()
        if event["ts"] == event["thread_ts"]:
            return "회의 목표와 필요한 결정을 확인해 안건을 정리하겠습니다." if text.startswith("회의 ") else None
        with self.state.db() as db:
            row = db.execute("SELECT json_extract(body,'$.stage') FROM lead_meetings WHERE channel=? AND thread=?",
                             (event["channel"], event["thread_ts"])).fetchone()
        if not row:
            return None
        if text == "회의 상태":
            return "이 회의의 진행 단계와 역할별 회신 상태를 조회하겠습니다."
        if text == "자료 재확인" and row[0] == "material_pending":
            return "보류된 회의 자료를 다시 확인하겠습니다."
        if text == "회의 종합" and row[0] in {"roles", "followup"}:
            return "현재까지 받은 역할별 의견을 모아 회의 결과를 검토하겠습니다."
        if text.startswith("회의 발신 미게시 확인 "):
            return "지정하신 회의 메시지의 발신 기록과 재전송 조건을 확인하겠습니다."
        if row[0] == "decision" and revision_requested(text):
            return "수정할 자료와 담당자를 확인해 같은 스레드에 인계하겠습니다."
        if row[0] == "decision" or re.fullmatch(rf"(결정|보류|수정|재개)\s+({KEY})(?:\s+(.+))?", text, re.DOTALL):
            return "이 회의의 결정 질문과 보내주신 답을 대조하겠습니다."
        return None

    def receipt_scope(self, channel, user):
        return self.delivery_scope({"channel": channel}, None, user=user)

    def participant(self, project, role, *, project_work=False):
        bound = project["body"].get("verified", {}).get(role)
        if project_work and role in PROJECT_WORK_ROLES and role in project["body"]["roles"]:
            directory = self.channels.roles.get(role)
            if (project["team"] == self.scope["team_id"] and project["phase"] == "ready" and directory and bound
                    and all(bound.get(key) == directory[key] for key in ("app_id", "bot_id", "bot_user_id"))):
                return directory
        current = self.roles.get(role)
        if (bound and current and current["enabled"] and
                (current["projects"] is None or project["project"] in current["projects"]) and
                all(bound[key] == current[key] for key in ("app_id", "bot_id", "bot_user_id"))):
            return current
        return None

    def trusted(self, project, role, bot, app, user, *, project_work=False):
        expected = self.participant(project, role, project_work=project_work)
        return (expected and (bot, app) == (expected["bot_id"], expected["app_id"])
                and (not user or user == expected["bot_user_id"]))

    def lookup_thread(self, channel, thread):
        return self.channels.pages(self.client.conversations_replies, "messages",
                                   channel=channel, ts=thread, include_all_metadata=True)

    def resolve_event(self, event):
        for original in self.lookup_thread(event["channel"], event["thread_ts"]):
            if (original.get("ts") == event["ts"] and original.get("thread_ts") == event["thread_ts"]
                    and original.get("bot_id") == event.get("bot_id")
                    and metadata(original) == metadata(event)):
                return {**event, **original, "channel": event["channel"], "via_metadata": False}
        return None

    @staticmethod
    def queue(db, key, channel, thread, text, kind=DELIVERY_NOTE, payload=None):
        MeetingStore.queue(db, key, channel, thread, text, kind, payload)

    @staticmethod
    def save(db, meeting):
        db.execute("""INSERT INTO lead_meetings(id,channel,thread,body) VALUES(?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET body=excluded.body""",
                   (meeting["id"], meeting["channel"], meeting["thread"], encode(meeting)))

    def notice(self, db, event, text):
        self.queue(db, "event-" + event["receipt"], event["channel"], event["thread_ts"], text)

    @staticmethod
    def roster_dialog(db, thread, user):
        row = db.execute("SELECT body FROM lead_roster_dialogs WHERE thread=? AND owner=?",
                         (thread, user)).fetchone()
        return json.loads(row[0]) if row else {}

    @staticmethod
    def latest_roster(db, thread, user):
        row = db.execute("SELECT body FROM lead_project_proposals WHERE hub_thread=? AND user_id=? "
                         "ORDER BY rowid DESC LIMIT 1", (thread, user)).fetchone()
        return json.loads(row[0]) if row else {}

    def roster_status(self, db, event):
        dialog = self.roster_dialog(db, event["thread_ts"], event["user"])
        stage = dialog.get("state")
        if stage == "pending":
            sent = db.execute("SELECT state,slack_ts FROM lead_outbox WHERE delivery=? AND channel=? AND thread=?",
                              (dialog["delivery"], event["channel"], event["thread_ts"])).fetchone()
            if sent and sent["state"] == "sent" and sent["slack_ts"]:
                url = permalink(event["channel"], sent["slack_ts"]) + f"?thread_ts={event['thread_ts']}&cid={event['channel']}"
                return (title_link("게시된 참여 제안", url) + "의 명단 확인을 기다리고 있습니다. 초대는 시작 전입니다.\n"
                        "이 명단이 맞으면 이 스레드에 ‘그 명단으로 시작해줘’라고 답해 주세요. 그때 채널 연결과 초대를 시작합니다.")
            if not sent or sent["state"] == "rejected":
                return ("명단 게시를 확인할 수 없어 초대를 시작하지 못했습니다.\n"
                        "Slack 게시 문제를 해결한 뒤 ‘명단 다시 준비해줘’라고 답하면 새 명단을 제안합니다.")
            if sent["state"] == "unknown":
                return ("Slack의 응답이 없어 명단 게시 결과를 확인 중입니다. 초대는 시작 전입니다.\n"
                        "추가 답변은 필요 없습니다. 게시 여부를 확인한 뒤 이 스레드에서 ‘초대 상태’를 조회할 수 있습니다.")
            return ("명단 제안을 준비했고 Slack 게시는 아직 확인되지 않았습니다. 초대는 시작 전입니다.\n"
                    "지금은 답변할 필요가 없습니다. 명단이 게시된 뒤 확인해 주세요.")
        if stage == "clarifying":
            if question := dialog.get("clarification"):
                return f"초대 제안을 작성하려면 이 질문에 대한 답변이 필요합니다.\n{question}"
            return "아직 참여 명단이 준비되지 않았습니다.\n‘명단 다시 준비해줘’라고 답하면 기존 요청으로 다시 작성합니다."
        if stage == "approved":
            project = db.execute("SELECT phase,channel FROM lead_projects WHERE project=? AND team=?",
                                 (dialog["project"], self.scope["team_id"])).fetchone()
            if project and project["phase"] == "ready":
                return f"이 명단의 초대가 완료됐습니다. {permalink_channel(project['channel'])}에서 회의를 이어가세요."
            if project and project["phase"] == "partial":
                return "일부 역할의 초대가 남았습니다. 원인을 해결한 뒤 ‘남은 초대 다시 해줘’라고 답해 주세요."
            if project and project["phase"] in {"approved", "creating", "lookup", "inviting"}:
                return "이 명단은 이미 접수했습니다. 추가 답변은 필요 없습니다. 채널과 초대 결과를 이 스레드에 남기겠습니다."
            return "이 명단의 착수 승인은 기록됐습니다. 이 스레드의 채널 연결 안내에서 확인이 필요한 항목을 살펴봐 주세요."
        return "현재 초대할 명단이 없습니다. 새 명단을 제안받으려면 이 스레드에 ‘회의를 시작하자’라고 말씀해 주세요."

    @staticmethod
    def save_dialog(db, event, **data):
        db.execute("INSERT OR REPLACE INTO lead_roster_dialogs VALUES(?,?,?)",
                   (event["thread_ts"], event["user"], encode(data)))

    def conversation_context(self, thread):
        with self.state.db() as db:
            dialog = self.roster_dialog(db, thread, self.scope["user_id"])
            if dialog.get("state") != "approved":
                return None
            row = db.execute("SELECT * FROM lead_projects WHERE project=? AND team=?",
                             (dialog["project"], self.scope["team_id"])).fetchone()
        if not row:
            return None
        body = json.loads(row["body"])
        return {"project": body.get("title") or row["project"], "approved_roles": body["roles"],
                "joined_roles": list(body.get("verified", {})), "waiting": body.get("waiting", {}),
                "project_channel": permalink_channel(row["channel"]) if row["channel"] else None}

    def roster_plan_error(self, plan):
        for key, limit in ROSTER_PLAN_LIMITS.items():
            if not is_text(plan.get(key), limit):
                return f"{key}에는 1~{limit}자의 내용을 넣어 주세요."
        if not matches(r"[a-z0-9][a-z0-9-]{0,69}", plan.get("channel_name")):
            return "channel_name에는 소문자 영문이나 숫자로 시작하는 70자 이내의 영문 소문자·숫자·하이픈을 넣어 주세요."
        if not isinstance(plan.get("participants"), list):
            return "participants에는 참여 역할 목록을 넣어 주세요."
        for member in plan["participants"]:
            if (not isinstance(member, dict) or not isinstance(member.get("role"), str)
                    or member["role"] not in self.channels.roles or not is_text(member.get("reason"), 200)):
                return "participants에는 등록된 role과 역할별 1~200자의 reason을 넣어 주세요."
            if "depends_on" in member and (not isinstance(member["depends_on"], list)
                    or any(not isinstance(name, str) for name in member["depends_on"])):
                return "depends_on에는 선행 역할 이름 목록을 넣어 주세요."
        assignments = {member["role"]: member for member in plan["participants"]}
        if len(assignments) != len(plan["participants"]):
            return "한 역할은 한 번만 지정해 주세요."
        try:
            project_tasks(assignments, assignments)
        except MeetingInput as error:
            return str(error)
        public = [plan[key] for key in ROSTER_PLAN_LIMITS] + [member["reason"] for member in plan["participants"]]
        public.append(str(plan.get("discussion") or ""))
        if any(re.search(r"https?://|[a-zA-Z]:[\\/]|\\\\[^\s\\]+\\|\b(?:Project|Offer)[/\\]", value, re.I) for value in public):
            return "공개될 설명에는 자료명과 업무만 적고 링크와 로컬 경로는 제외해 주세요."
        return None

    def plan_roster(self, event):
        thread = event["thread_ts"]
        with self.state.db() as db:
            dialog = self.roster_dialog(db, thread, event["user"])
            previous = self.latest_roster(db, thread, event["user"])
            action = roster_action(event["text"], project_title=previous.get("title"))
            if (dialog.get("state") == "approved" and action == "approve" and PROJECT_START.search(event["text"])
                    or dialog.get("state") == "pending" and action in {"approve", "hold", "different_project"}
                    or dialog.get("state") == "clarifying" and action == "hold"):
                return
            history = [dict(r) for r in db.execute("""SELECT substr(text,1,3500) AS request,
                substr(reply,1,2000) AS reply FROM requests WHERE thread=? AND ts<? ORDER BY ts DESC LIMIT 6""",
                                                    (thread, event["ts"]))]
            checkpoint = db.execute("SELECT checkpoint FROM threads WHERE root=?", (thread,)).fetchone()
        context = {"request": event["text"], "thread": history[::-1],
                   "last_clarification": dialog.get("clarification"),
                   "earlier_request": dialog.get("request"),
                   "confirmed": json.loads(checkpoint[0]) if checkpoint else {},
                   "previous": {key: value for key, value in previous.items()
                                if key not in ("source_refs", "draft_folder", "owner_briefs")} or None,
                   "available_roles": sorted(self.channels.roles)}
        try:
            result = self.model.propose_roster(context)
            if not isinstance(result, dict):
                raise AnalysisError("참여 명단을 받지 못했습니다.")
            if not result.get("question") and (error := self.roster_plan_error(result)):
                result = self.model.propose_roster({**context, "validation_error": error})
                if not isinstance(result, dict):
                    raise AnalysisError("참여 명단을 받지 못했습니다.")
        except AnalysisError:
            result = {}
        event["roster_plan"] = result
        event["source_context"] = "\n".join([event["text"], dialog.get("request", ""), *(item["request"] or "" for item in history)])

    def roster_hub(self, db, event):
        thread, owner = event["thread_ts"], event["user"]
        db.execute("INSERT OR IGNORE INTO threads(root) VALUES(?)", (thread,))
        dialog = self.roster_dialog(db, thread, owner)
        prior = self.latest_roster(db, thread, owner)
        action = roster_action(event["text"], project_title=prior.get("title"))
        if dialog.get("state") == "approved" and action == "approve" and PROJECT_START.search(event["text"]):
            self.notice(db, event, self.roster_status(db, event))
            return
        if dialog.get("state") in {"pending", "clarifying"} and action == "hold":
            if proposal_id := dialog.get("token"):
                db.execute("UPDATE lead_project_proposals SET body=json_set(body,'$.held',json('true')) "
                           "WHERE approval=?", (proposal_id,))
            self.save_dialog(db, event, state="held")
            self.notice(db, event, "이번 명단의 초대를 보류했습니다.\n재개하려면 이 스레드에 ‘회의를 시작하자’라고 말씀해 주세요. 새 명단을 제안하겠습니다.")
            return
        if dialog.get("state") == "pending" and action == "different_project":
            self.notice(db, event, f"이 스레드에서 제안한 프로젝트는 ‘{prior['title']}’입니다.\n"
                        "이 프로젝트가 맞으면 ‘그 명단으로 시작해줘’라고 답해 주세요. 다른 프로젝트라면 새 메시지로 시작해 주세요.")
            return
        if dialog.get("state") == "pending" and action == "approve":
            delivered = db.execute("SELECT state,slack_ts FROM lead_outbox WHERE delivery=?",
                                   (dialog["delivery"],)).fetchone()
            if not delivered or delivered["state"] != "sent" or not delivered["slack_ts"] or delivered["slack_ts"] >= event["ts"]:
                self.notice(db, event, "명단 게시를 아직 확인하지 못했습니다.\n"
                            "이 스레드에 참여 제안이 보이면 ‘그 명단으로 시작해줘’라고 답해 주세요. 그때 초대를 시작합니다.")
                return
            self.hub(db, {**event, "text": f"프로젝트 승인 {dialog['project']} {dialog['token']}"})
            self.save_dialog(db, event, state="approved", project=dialog["project"])
            return
        if dialog.get("state") == "pending":
            # Supersede the old permission even when the revised discussion needs clarification.
            db.execute("UPDATE lead_project_proposals SET body=json_set(body,'$.held',json('true')) WHERE approval=?",
                       (dialog["token"],))
        plan = event["roster_plan"]
        if question := plan.get("question"):
            message = escape(str(question)[:350], quote=False)
            self.save_dialog(db, event, state="clarifying", request=event["text"], clarification=message)
            self.notice(db, event, message + "\n위 질문에 답해 주시면 같은 스레드에 초대 명단을 제안하겠습니다.")
            return
        if self.roster_plan_error(plan):
            request = (dialog.get("request") if event["text"] == "명단 다시 준비해줘" else None) or event["text"]
            self.save_dialog(db, event, state="clarifying", request=request)
            self.notice(db, event, "초대 명단을 게시할 수 있는 형태로 준비하지 못했습니다. 초대는 시작 전입니다.\n"
                        "‘명단 다시 준비해줘’라고 답하면 이미 받은 요청으로 명단을 다시 작성합니다.")
            return
        reasons = {p["role"]: escape(p["reason"], quote=False) for p in plan["participants"]}
        title, goal, bounds, opening = [escape(plan[k].strip(), quote=False) for k in ROSTER_PLAN_LIMITS]
        official = plan.get("project_id")
        source = event["source_context"]
        confirmed_id = matches(KEY, official) and re.search(rf"(?<![A-Za-z0-9_.-]){re.escape(official)}(?![A-Za-z0-9_-])", source)
        if confirmed_id:
            project = official
        elif prior.get("title") == title:
            project = prior["project"]
        else:
            project = "PRJ-" + event["ts"].replace(".", "")
        existing = db.execute("SELECT * FROM lead_projects WHERE team=? AND project=?",
                              (self.scope["team_id"], project)).fetchone()
        if not existing and not confirmed_id:
            candidates = db.execute("SELECT * FROM lead_projects WHERE team=? AND json_extract(body,'$.title')=?",
                                    (self.scope["team_id"], title)).fetchall()
            named = [row for row in candidates if row["channel"] and (
                re.search(rf"#{re.escape(row['name'])}(?![a-z0-9-])", source)
                or re.search(rf"<#{re.escape(row['channel'])}(?:\|[^>]+)?>", source))]
            if len(named) == 1:
                existing = named[0]
            elif candidates:
                question = f"‘{title}’이라는 이름의 프로젝트가 이미 있습니다. 기존 채널을 지정하거나 새 프로젝트 이름을 알려 주세요."
                self.save_dialog(db, event, state="clarifying", request=event["text"], clarification=question)
                self.notice(db, event, question)
                return
        existing_roles = []
        if existing:
            old = self.state.unpack(existing)["body"]
            project, name, channel = existing["project"], existing["name"], existing["channel"]
            if not channel or old["owner"] != owner or existing["phase"] not in {"ready", "partial"}:
                raise MeetingInput("이 프로젝트의 기존 채널 연결이 진행 중입니다. 연결 결과를 확인한 뒤 이어갑니다.")
            users, existing_roles = old["users"], old["roles"]
            title = old.get("title") or title
        else:
            name, channel, users = plan["channel_name"], None, [owner]
        collision = db.execute("SELECT project FROM lead_projects WHERE team=? AND name=? AND project<>?",
                               (self.scope["team_id"], name, project)).fetchone()
        if collision:
            self.save_dialog(db, event, state="clarifying", request=event["text"])
            self.notice(db, event, f"#{name} 채널은 다른 프로젝트에 연결되어 있습니다. 프로젝트나 새 채널 이름을 알려 주세요.")
            return
        proposal_id = "P-" + event["ts"].replace(".", "")
        roles = list(dict.fromkeys([*existing_roles, *reasons]))
        assignments = {p["role"]: {"reason": reasons[p["role"]], **({"depends_on": p["depends_on"]}
                       if "depends_on" in p else {})} for p in plan["participants"]}
        owner_text = event["text"] if prior and prior.get("project") != project else source
        refs = extract_project_sources(owner_text)
        draft_folder = draft_destination(owner_text, refs)
        if prior.get("project") == project:
            refs = list(dict.fromkeys([*prior.get("source_refs", []), *refs]))
        data = dict(project=project, name=name, title=title, users=users, roles=roles, goal=goal, bounds=bounds,
                    existing=channel, opening=opening, conversational=True, assignments=assignments, source_refs=refs,
                    draft_folder=draft_folder, owner_briefs=owner_role_briefs(owner_text, roles))
        db.execute("INSERT OR IGNORE INTO lead_project_proposals VALUES(?,?,?,?)", (proposal_id, thread, owner, encode(data)))
        if (existing and existing["phase"] == "ready" and set(roles) == set(existing_roles)
                and MEETING_START.search(event["text"]) and dialog.get("state") not in {"pending", "clarifying"}):
            self.channels.open_conversation(db, project, channel, data, proposal_id)
            self.save_dialog(db, event, state="approved", project=project)
            self.notice(db, event, f"{title}의 기존 참여 명단으로 {permalink_channel(channel)}에서 회의를 시작합니다.")
            return
        self.save_dialog(db, event, state="pending", project=project, token=proposal_id, delivery="event-" + event["receipt"])
        lines = [f"[승인 대기건] {title} 회의 참여 제안", f"목표 · {goal}", f"범위 · {bounds}", f"비공개 채널 · #{name}",
                 "참여 · 요청자와 Project_Lead" + (", " + ", ".join(existing_roles) if existing_roles else "")]
        if note := plan.get("discussion"):
            lines.append(escape(str(note)[:400], quote=False))
        for role, assignment in assignments.items():
            after = ", ".join(assignment.get("depends_on", []))
            lines.append(f"• {role} — {assignment['reason']}" + (f" ({after}의 결과 확인 후)" if after else ""))
        lines.append("이 스레드에 ‘그 명단으로 시작해줘’라고 답하면 위 역할을 한 번에 초대합니다. 명단을 바꾸려면 변경할 역할을 말씀해 주세요.")
        self.notice(db, event, "\n".join(lines))

    def process(self):
        now = time.time()
        record = self.state.next_event(now)
        if record is None:
            return self.channels.process() or self.review()
        event = record["body"]
        if event.get("roster"):
            self.plan_roster(event)
        if event["via_metadata"]:
            try:
                event = self.resolve_event(event)
            except Exception as error:
                LOG.warning("회의 봇 회신 원문 확인 실패 (%s)", slack_error(error))
                event = None
            if not event and record["attempts"] < 3:
                self.state.retry_event(record, now + 5 * (2 ** record["attempts"]))
                return True
        with self.state.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM lead_events WHERE event_id=? AND handled=0", (record["event_id"],)).fetchone():
                return True
            if event:
                event["receipt"] = record["event_id"]
                try:
                    if event.get("roster_status"):
                        self.notice(db, event, self.roster_status(db, event))
                    elif event.get("roster"):
                        self.roster_hub(db, event)
                    elif event["channel"] == self.scope["channel_id"]:
                        self.hub(db, event)
                    else:
                        self.in_project(db, event)
                except AwaitingDelivery:
                    if record["attempts"] < 3:
                        db.execute("UPDATE lead_events SET attempts=attempts+1,due=? WHERE event_id=?",
                                   (now + 6 * (2 ** record["attempts"]), record["event_id"]))
                        return True
                except MeetingInput as error:
                    if not event.get("bot_id"):
                        self.notice(db, event, str(error))
            self.state.finish_event(db, record)
        return True

    def hub(self, db, event):
        text = event["text"].strip()
        thread, user = event["thread_ts"], event["user"]
        head = text.splitlines()[0]
        if head.startswith("프로젝트 제안"):
            data = project_proposal(text, user)
            if data["name"] == "project-lead" or data["existing"] == self.scope["channel_id"]:
                raise MeetingInput("#project-lead는 접수 채널입니다. 프로젝트 채널명을 별도로 입력해 주세요.")
            previous = db.execute("SELECT project FROM lead_projects WHERE team=? AND name=?",
                                  (self.scope["team_id"], data["name"])).fetchone()
            if previous and previous["project"] != data["project"]:
                raise MeetingInput("같은 채널명이 다른 프로젝트에 연결돼 있습니다. 프로젝트 ID와 이름을 확인해 주세요.")
            proposal_id = "P-" + event["ts"].replace(".", "")
            db.execute("INSERT OR IGNORE INTO lead_project_proposals VALUES(?,?,?,?)",
                       (proposal_id, thread, user, encode(data)))
            channel = permalink_channel(data["existing"]) if data["existing"] else data["name"]
            roles = ", ".join(data["roles"]) or "Project_Lead"
            users = ", ".join(data["users"])
            self.notice(db, event, f"[승인 대기건] 착수 제안 {data.get('title') or data['name']}\n목적 · {data['goal']}\n"
                        f"범위 · {data['bounds']}\n비공개 채널 · {channel}\n"
                        f"초대 사용자 · {users}\n참여 역할 · {roles}\n"
                        f"이 범위를 승인하려면 같은 스레드에 프로젝트 승인 {data['project']} {proposal_id} 을 보내 주세요.")
            return
        hold = re.fullmatch(rf"프로젝트 보류\s+({KEY})", text)
        if hold:
            project = hold[1]
            if not db.execute("""SELECT 1 FROM lead_project_proposals WHERE hub_thread=? AND user_id=?
                AND json_extract(body,'$.project')=?""", (thread, user, project)).fetchone():
                raise MeetingInput("보류할 착수 제안의 프로젝트 ID와 원래 스레드를 확인해 주세요.")
            if db.execute("SELECT 1 FROM lead_projects WHERE project=?", (project,)).fetchone():
                raise MeetingInput("이미 착수가 승인된 프로젝트입니다. 현재 채널과 운영 범위를 먼저 확인해 주세요.")
            db.execute("""UPDATE lead_project_proposals SET body=json_set(body,'$.held',json('true'))
                WHERE user_id=? AND json_extract(body,'$.project')=?""", (user, project))
            self.notice(db, event, f"{project} 착수 보류를 기록했습니다. 다시 추진할 때 새 착수 제안을 올려 주세요.")
            return
        approval = re.fullmatch(rf"프로젝트 승인\s+({KEY})\s+({KEY})", text)
        if approval:
            project, proposal_id = approval.groups()
            proposed = db.execute("""SELECT * FROM lead_project_proposals
                WHERE approval=? AND hub_thread=? AND user_id=? AND approval=(
                    SELECT approval FROM lead_project_proposals
                    WHERE hub_thread=? AND user_id=? ORDER BY rowid DESC LIMIT 1
                )""", (proposal_id, thread, user, thread, user)).fetchone()
            if not proposed or json.loads(proposed["body"])["project"] != project:
                raise MeetingInput("이 스레드의 최신 착수 제안에서 프로젝트 ID와 승인 코드를 확인해 주세요.")
            data = json.loads(proposed["body"])
            if data.get("held") is True:
                raise MeetingInput("보류된 착수 제안입니다. 다시 추진할 때 새 착수 제안을 올려 주세요.")
            row = db.execute("SELECT * FROM lead_projects WHERE project=?", (project,)).fetchone()
            if row:
                old = self.state.unpack(row)["body"]
                if (row["team"] != self.scope["team_id"] or
                        any(data[k] != old[k] for k in ("name", "users")) or
                        (data["existing"] and data["existing"] not in {row["channel"], old.get("existing")})):
                    raise MeetingInput("기존 프로젝트의 승인 채널·참여 범위와 다릅니다. 연결을 먼저 확인해 주세요.")
                if data["roles"] != old["roles"]:
                    if (row["phase"] not in {"ready", "partial"} or not row["channel"]
                            or data["existing"] != row["channel"] or not set(old["roles"]) < set(data["roles"])):
                        raise MeetingInput("역할을 추가하려면 기존 채널 ID와 현재 역할 전체를 새 착수 제안에 넣어 주세요.")
                    updated = {**old, **data, "approval": proposal_id, "hub_thread": thread, "attempt": old["attempt"] + 1,
                               "approval_url": permalink(event["channel"], event["ts"])}
                    db.execute("UPDATE lead_projects SET phase='approved',body=? WHERE project=?",
                               (encode(updated), project))
                    self.notice(db, event, f"프로젝트 {project}의 추가 역할이 승인됐습니다. 기존 채널의 멤버십을 대조합니다.")
                    return
                if row["channel"] and row["phase"] in {"ready", "partial"}:
                    if data.get("conversational") and row["phase"] == "ready":
                        self.channels.open_conversation(db, project, row["channel"], data, proposal_id)
                        self.notice(db, event, f"{data['title']}의 기존 참여 명단으로 {permalink_channel(row['channel'])}에서 회의를 시작합니다.")
                    elif row["phase"] == "partial" and data.get("conversational"):
                        updated = {**old, **data, "approval": proposal_id, "hub_thread": thread, "attempt": old["attempt"] + 1,
                                   "approval_url": permalink(event["channel"], event["ts"])}
                        db.execute("UPDATE lead_projects SET phase='approved',body=? WHERE project=?", (encode(updated), project))
                        self.notice(db, event, "기존 명단에서 아직 참여하지 못한 역할의 초대를 이어갑니다.")
                    else:
                        self.notice(db, event, f"기존 프로젝트 채널 {permalink_channel(row['channel'])}에서 새 회의 스레드를 열어 주세요.")
                else:
                    self.notice(db, event, f"프로젝트 {project}의 기존 승인과 연결 상태를 사용합니다.")
                return
            if db.execute("SELECT 1 FROM lead_projects WHERE team=? AND (name=? OR channel=?)",
                          (self.scope["team_id"], data["name"], data["existing"])).fetchone():
                raise MeetingInput("이미 다른 프로젝트에 연결된 채널입니다. 채널을 확인해 주세요.")
            data.update(owner=user, approval=proposal_id, hub_thread=thread, attempt=1,
                        approval_url=permalink(event["channel"], event["ts"]))
            data["display_id"] = self.numbers.assign("PJ", project, datetime.fromtimestamp(float(event["ts"]), timezone.utc))
            db.execute("INSERT INTO lead_projects(project,team,name,phase,body) VALUES(?,?,?,'approved',?)",
                       (project, self.scope["team_id"], data["name"], encode(data)))
            self.notice(db, event, f"{data.get('title') or data['name']} ({data['display_id']}) 착수와 초대 범위를 기록했습니다.\n"
                        "추가 답변은 필요 없습니다. 비공개 채널과 실제 참여자를 확인한 뒤 이 스레드에 결과를 남기겠습니다.")
            return
        resume = re.fullmatch(rf"프로젝트 (재시도|채널 확인|미생성 확인)\s+({KEY})(?:\s+({CHANNEL}))?", text)
        if not resume:
            raise MeetingInput("프로젝트 승인 <프로젝트 ID> <승인 코드> 또는 프로젝트 재시도 <프로젝트 ID> 형식을 사용해 주세요.")
        action, project, channel = resume.groups()
        row = db.execute("SELECT * FROM lead_projects WHERE project=?", (project,)).fetchone()
        body = self.state.unpack(row)["body"] if row else {}
        if not row or (thread, user) != (body["hub_thread"], body["owner"]):
            raise MeetingInput("처음 승인한 스레드의 프로젝트 ID를 확인해 주세요.")
        if row["phase"] not in {"partial", "review", "ready"}:
            raise MeetingInput("현재 연결 확인 또는 초대를 처리 중입니다.")
        phase = "approved"
        if action == "채널 확인":
            if not channel or (row["channel"] and row["channel"] != channel) or channel == self.scope["channel_id"]:
                raise MeetingInput("현재 프로젝트에 연결할 채널 ID를 확인해 주세요.")
            body["existing"] = channel
        elif action == "미생성 확인":
            if row["channel"] or body.get("existing") or not body.get("creating_since"):
                raise MeetingInput("채널 생성 응답이 유실된 안건에서만 이 명령을 사용해 주세요.")
            body.pop("creating_since")
        elif not (row["channel"] or body.get("existing")) and body.get("creating_since"):
            phase = "lookup"
        body["attempt"] += 1
        db.execute("UPDATE lead_projects SET phase=?,body=? WHERE project=?", (phase, encode(body), project))

    def in_project(self, db, event):
        channel, thread = event["channel"], event["thread_ts"]
        linked = db.execute("SELECT * FROM lead_projects WHERE channel=?", (channel,)).fetchone()
        if not linked or linked["phase"] not in {"ready", "partial"}:
            return
        project = self.state.unpack(linked)
        row = db.execute("SELECT body FROM lead_meetings WHERE channel=? AND thread=?", (channel, thread)).fetchone()
        if event.get("bot_id"):
            if row:
                self.bot_reply(db, project, json.loads(row["body"]), event)
            return
        if event.get("user") not in project["body"]["active_users"]:
            return
        original = event.get("text", "").strip()
        text = lead_control_text(original, self.scope["bot_user_id"])
        if not row:
            if event["ts"] != thread or not text.startswith("회의 "):
                return
            spec = agenda_spec(text, project["body"]["roles"], permalink(channel, thread))
            identifier = "M-" + channel + "-" + thread.replace(".", "")
            display_id = self.numbers.assign(spec["kind"], identifier, datetime.fromtimestamp(float(thread), timezone.utc))
            meeting = {**spec, "id": identifier, "project": project["project"], "channel": channel, "thread": thread,
                       "display_id": display_id,
                       "stage": "agenda", "requests": {}, "results": {}, "decision_log": [], "record": None,
                       "round": 1, "followup": False, "question": None}
            if self.documents is not None and spec["tasks"]:
                meeting.update(paper_workflow=1, project_name=project["body"].get("title") or project["name"],
                               paper_results={}, peer_results={})
            self.save(db, meeting)
            roles = ", ".join(spec["tasks"]) or "Project_Lead"
            material = spec.get("pre_read")
            self.queue(db, identifier + "-agenda", channel, thread,
                       f"회의 {spec['title']} ({display_id})\n목표 · {spec['goal']}\n"
                       f"필요한 결정 · {spec['decision']}\n제약 · {spec['constraints']}\n참여 역할 · {roles}"
                       + (f"\n사전 자료 · {material['version']} · {material['url']}" if material else ""))
            return
        meeting = json.loads(row["body"])
        if event["ts"] != thread:
            self.user_reply(db, project, meeting, event, text, original)

    def resume_project_decision(self, channel, thread, owner_ts, *, primary_source_ref=None):
        """Reconcile one previously received, unedited owner adoption. Never replay feedback."""
        if not matches(CHANNEL, channel) or not matches(TS, thread) or not matches(TS, owner_ts) or owner_ts <= thread:
            return False
        owner = self.scope["user_id"]
        if not self.delivery_scope({"channel": channel}, None, user=owner):
            return False
        # The paginated Slack iterator is single-use. All checks must share the
        # same complete read, including the question posted before the reply.
        messages = list(self.lookup_thread(channel, thread))
        source = next((m for m in messages if m.get("ts") == owner_ts and m.get("thread_ts") == thread), None)
        if (not source or source.get("user") != owner or any(source.get(k) for k in
                ("bot_id", "bot_profile", "app_id", "edited", "hidden")) or source.get("subtype") not in (None, "thread_broadcast")
                or not isinstance(source.get("text"), str)):
            return False
        if any(m.get("ts", "") > owner_ts and m.get("user") == owner
               and not (m.get("bot_id") or m.get("app_id")) for m in messages):
            return False
        with self.state.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT body FROM lead_meetings WHERE channel=? AND thread=?", (channel, thread)).fetchone()
            received = db.execute("SELECT event_id FROM lead_events WHERE channel=? AND ts=? AND actor=? AND handled=1",
                                  (channel, owner_ts, owner)).fetchone()
            link = db.execute("SELECT * FROM lead_projects WHERE channel=? AND team=? AND phase='ready'",
                              (channel, self.scope["team_id"])).fetchone()
            if not row or not received or not link:
                return False
            meeting, project = json.loads(row["body"]), self.state.unpack(link)
            question = meeting.get("question") or {}
            if (meeting.get("project_work") != 1 or meeting["stage"] != "decision" or not question
                    or project["body"]["owner"] != owner or owner not in project["body"]["active_users"]):
                return False
            if "basis" in question and decision_basis(meeting) != question["basis"]:
                return False
            pending = db.execute("SELECT slack_ts,metadata FROM lead_outbox WHERE channel=? AND thread=? AND delivery=? AND state='sent'",
                                 (channel, thread, question["delivery"])).fetchone()
            if not pending or not pending["slack_ts"] or pending["slack_ts"] >= owner_ts:
                return False
            posted_question = next((m for m in messages if m.get("ts") == pending["slack_ts"]), None)
            if (not posted_question or posted_question.get("bot_id") != self.scope["bot_id"] or posted_question.get("edited")
                    or posted_question.get("thread_ts") != thread or posted_question.get("metadata") != json.loads(pending["metadata"])):
                return False
            original = source["text"].strip()
            text = lead_control_text(original, self.scope["bot_user_id"])
            key = next((k for k, value in meeting["options"].items() if value == "검토 결과를 채택"), None)
            if not key or kickoff_decision_command(text, question["id"], meeting["options"]) != f"결정 {question['id']} {key}":
                return False
            event = dict(channel=channel, thread_ts=thread, ts=owner_ts, user=owner, text=original,
                         receipt=received["event_id"])
            if primary_source_ref is not None:
                if not meeting.get("draft_folder") or not meeting["results"].get("Application_Writer", {}).get("document_url"):
                    raise MeetingInput("새 주자료를 적용할 기존 작성 담당과 검토본을 확인해 주세요.")
                event["source_amendment"] = operator_primary_pdf(primary_source_ref)
            self.user_reply(db, project, meeting, event, text, original)
            return True

    def resume_kickoff(self, channel, thread, *, recover_owner_sources=False):
        """Start a confirmed, already delivered kickoff in its original thread, at most once."""
        if not matches(CHANNEL, channel) or not matches(TS, thread):
            return False
        with self.state.db() as db:
            row = db.execute("""SELECT o.delivery,o.metadata,p.hub_thread,p.body FROM lead_outbox o
                JOIN lead_project_proposals p ON o.delivery='kickoff-' || p.approval
                WHERE o.channel=? AND o.thread='' AND o.slack_ts=? AND o.state='sent' AND p.user_id=?
                AND json_extract(o.metadata,'$.event_type')='lead_project_conversation_v1'
                AND NOT EXISTS (SELECT 1 FROM lead_meetings m WHERE m.channel=o.channel AND m.thread=o.slack_ts)""",
                             (channel, thread, self.scope["user_id"])).fetchone()
        if not row:
            return False
        proposal = json.loads(row["body"])
        payload = json.loads(row["metadata"])["event_payload"]
        if (not proposal.get("conversational") or proposal.get("held") or payload.get("project_id") != proposal["project"]
                or not (payload.get("start_work") == 1 or recover_owner_sources)):
            return False
        if recover_owner_sources:
            if not self.delivery_scope({"channel": channel}, None, user=self.scope["user_id"]):
                return False
            root = next((m for m in self.lookup_thread(channel, thread) if m.get("ts") == thread), None)
            if (not root or root.get("bot_id") != self.scope["bot_id"] or bot_app(root) != self.scope["app_id"]
                    or root.get("edited") or root.get("hidden") or metadata(root) !=
                    ("lead_project_conversation_v1", payload) or root.get("thread_ts") not in (None, thread)):
                return False
        refs = proposal.get("source_refs", [])
        draft_folder = proposal.get("draft_folder", "")
        briefs = proposal.get("owner_briefs", {})
        assignments = proposal.get("assignments")
        if "source_refs" not in proposal and recover_owner_sources:
            # An old opener has no source snapshot. Read only original, owner-authored text
            # of this exact hub thread up to the roster proposal; later edits cannot grant access.
            cutoff = payload["approval_ts"]
            with self.state.db() as db:
                roster = db.execute("""SELECT o.slack_ts FROM lead_events e JOIN lead_outbox o
                    ON o.delivery='event-' || e.event_id WHERE e.channel=? AND e.ts=? AND e.actor=?
                    AND o.channel=e.channel AND o.thread=? AND o.state='sent'""",
                                    (self.scope["channel_id"], cutoff, self.scope["user_id"], row["hub_thread"])).fetchone()
            source = []
            for message in self.lookup_thread(self.scope["channel_id"], row["hub_thread"]):
                ts = message.get("ts", "")
                if (assignments is None and roster and ts == roster[0] and message.get("bot_id") == self.scope["bot_id"]
                        and bot_app(message) == self.scope["app_id"] and message.get("thread_ts") == row["hub_thread"]
                        and not message.get("edited") and not message.get("hidden")):
                    public = owner_role_briefs(message.get("text", ""), proposal["roles"])
                    assignments = {role: {"reason": public[role][:200]} if role in public and
                                   not re.search(r"https?://|[a-zA-Z]:[\\/]|(?:Project|Offer)[/\\]", public[role], re.I)
                                   else {} for role in proposal["roles"]}
                if (message.get("user") == self.scope["user_id"] and not any(message.get(key) for key in
                        ("bot_id", "app_id", "bot_profile", "hidden", "subtype"))
                        and message.get("thread_ts", ts) == row["hub_thread"] and matches(TS, ts) and ts <= cutoff
                        and (message.get("edited") or {}).get("ts", ts) <= cutoff):
                    source.append(message.get("text") or "")
            owner_text = "\n".join(source)
            refs = extract_project_sources(owner_text)
            draft_folder = draft_destination(owner_text, refs)
            briefs = owner_role_briefs(owner_text, proposal["roles"])
        with self.state.db() as db:
            db.execute("BEGIN IMMEDIATE")
            linked = db.execute("SELECT * FROM lead_projects WHERE channel=? AND project=? AND team=? AND phase='ready'",
                                (channel, proposal["project"], self.scope["team_id"])).fetchone()
            if not linked or db.execute("SELECT 1 FROM lead_meetings WHERE channel=? AND thread=?", (channel, thread)).fetchone():
                return False
            project = self.state.unpack(linked)
            approved = project["body"]
            latest = db.execute("SELECT body FROM lead_project_proposals WHERE 'kickoff-' || approval=?",
                                (row["delivery"],)).fetchone()
            if (not latest or latest["body"] != row["body"] or approved.get("owner") != self.scope["user_id"]
                    or set(approved["active_users"]) != set(proposal["users"])
                    or set(approved["roles"]) != set(proposal["roles"])
                    or set(approved.get("verified", {})) != set(proposal["roles"])):
                return False
            tasks = project_tasks(proposal["roles"] if assignments is None else assignments, assignments or {})
            for role, task in tasks.items():
                task["constraints"] = proposal["bounds"]
                if role in briefs:
                    task["owner_brief"] = briefs[role]
            identifier = "M-" + channel + "-" + thread.replace(".", "")
            display = self.numbers.assign("RV", identifier, datetime.fromtimestamp(float(thread), timezone.utc))
            meeting = {"id": identifier, "display_id": display, "kind": "RV", "project": project["project"],
                       "project_name": proposal["title"], "title": proposal["title"], "channel": channel, "thread": thread,
                       "goal": proposal["goal"], "constraints": proposal["bounds"], "decision": proposal["opening"],
                       "options": options_for("검토 결과를 채택 | 수정 요청 | 보류"), "round": 1, "followup": False,
                       "decision_log": [], "question": None, "record": None, "tasks": tasks, "requests": {}, "results": {},
                       "paper_results": {}, "project_work": 1, "source_refs": refs, "draft_folder": draft_folder,
                       "stage": "roles", "pre_read": None}
            self.advance(db, project, meeting)
            return True

    def draft_role(self, db, meeting, role, request, task, reason):
        self.queue(db, request["id"] + "-draft", meeting["channel"], meeting["thread"],
                   f"{role} 인계 초안 · {request['id']} · {reason}\n질문 · {task['question']}\n"
                   f"자료 · {task['sources']}\n제약 · {task['constraints']}\n"
                   f"기대 답변 · {task['expected']}" + self.material_prompt(meeting))

    def material_prompt(self, meeting):
        source = meeting.get("pre_read")
        if not source:
            return ""
        return (f"\n사전 자료 · {source['version']} · {source['url']}"
                "\n본문을 읽은 뒤 자료 버전과 직접 확인한 근거 한 줄을 회신해 주세요.")

    def queue_role(self, db, project, meeting, role, task, *, followup=False):
        request_id = "R-" + uuid.uuid4().hex
        request = {"id": request_id, "state": "queued"}
        meeting["requests"][role] = request
        work = meeting.get("project_work") == 1 and role in PROJECT_WORK_ROLES
        identity = self.participant(project, role, project_work=work)
        if not identity:
            request["state"] = "draft"
            self.draft_role(db, meeting, role, request, task, "연동 대기")
            return
        prior = [f"{name}: {meeting['results'][name]['conclusion']}" for name in task["depends"]
                 if name in meeting["results"]]
        payload = {"project_id": meeting["project"], "agenda_id": meeting["id"], "request_id": request_id,
                   "thread_ts": meeting["thread"], "role": role, "sender_role": "Project_Lead",
                   "agenda_url": permalink(meeting["channel"], meeting["thread"]),
                   "recipient_app_id": identity["app_id"], "question": task["question"],
                   "sources": task["sources"], "constraints": task["constraints"], "expected": task["expected"],
                   "depends_on": prior, "round": 2 if followup else 1}
        if meeting.get("pre_read"):
            payload["pre_read"] = meeting["pre_read"]
        if work:
            payload.update(project_work=1, paper_workflow=1, project_name=meeting["project_name"], agenda_title=meeting["title"],
                           depends_on=task["depends"])
        prompt = ""
        if meeting.get("paper_workflow"):
            payload.update(paper_workflow=1, project_name=meeting["project_name"], agenda_title=meeting["title"])
            if meeting.get("paper_phase") == "peers":
                payload.update(paper_phase="peers", round=2,
                               peer_papers={name: {"url": item["paper_url"], "ts": item["request_ts"]}
                                            for name, item in meeting["paper_results"].items()})
                prompt = "\n상호 검토 · 같은 안건의 참여 문서를 읽고 상대의 근거가 판단에 미친 영향을 알려 주세요."
            else:
                prompt = "\n검토 자료 · 프로젝트와 안건을 적은 역할별 Notion 페이지에 의견과 출처를 작성해 공유해 주세요."
        text = (f"{role} 검토 요청 · {request_id}\n질문 · {task['question']}\n"
                   f"자료 · {task['sources']}\n제약 · {task['constraints']}\n기대 답변 · {task['expected']}"
                   + self.material_prompt(meeting) + prompt
                   + (f"\n선행 결론 · {' / '.join(prior)}" if prior else ""))
        if work:
            text = f"[업무 배정] {role}\n{task['question']}\n결과물 · {task['expected']}"
        self.queue(db, request_id, meeting["channel"], meeting["thread"], text, ROLE_REQUEST, payload)

    def queue_work_action(self, db, project, meeting, event, role, action):
        """Preserve the first-round evidence and bind follow-up work to its own Slack reply."""
        identity = self.participant(project, role, project_work=True)
        if not identity or role not in meeting["tasks"]:
            return False
        basis = "|".join((meeting["id"], event["ts"], role, action))
        key = "R-" + sha256(basis.encode()).hexdigest()[:32]
        actions = meeting.setdefault("work_actions", {})
        if key in actions:
            return True
        original = event["text"].strip()
        question_id = meeting["question"]["id"]
        actions[key] = dict(role=role, action=action, owner_ts=event["ts"], instruction=original,
                            state="queued", question_id=question_id, source_refs=list(meeting["source_refs"]),
                            draft_folder=meeting.get("draft_folder"), paper_url=meeting["paper_results"][role]["paper_url"])
        if action == "continue_draft":
            actions[key]["document_url"] = meeting["results"][role]["document_url"]
            if amendment := event.get("source_amendment"):
                actions[key].update(amendment)
                refs = list(dict.fromkeys([*meeting["source_refs"], amendment["primary_source_ref"]]))
                meeting["source_refs"] = refs
                actions[key]["source_refs"] = refs
        label = "기존 역할 문서 수정" if action == "revise_paper" else "기존 Google Docs 검토본 갱신"
        task = meeting["tasks"][role]
        payload = dict(project_id=meeting["project"], agenda_id=meeting["id"], request_id=key,
                       thread_ts=meeting["thread"], role=role, sender_role="Project_Lead",
                       agenda_url=permalink(meeting["channel"], meeting["thread"]),
                       recipient_app_id=identity["app_id"], question=label, sources=task["sources"],
                       constraints=task["constraints"], expected=label + " 후 검증된 변경 요약과 원래 문서 링크",
                       depends_on=task["depends"], round=2, project_work=1, paper_workflow=1,
                       project_name=meeting["project_name"], agenda_title=meeting["title"],
                       work_action=action, owner_ts=event["ts"])
        self.queue(db, key, meeting["channel"], meeting["thread"],
                   f"[업무 배정] {role}\n{label}\n" + title_link("사용자 요청", permalink(meeting["channel"], event["ts"])),
                   ROLE_REQUEST, payload)
        return True

    def work_action_reply(self, db, meeting, event, data):
        key = data.get("request_id")
        item = meeting.get("work_actions", {}).get(key) if isinstance(key, str) else None
        if (not item or item["state"] not in {"queued", "proof_pending"} or item["role"] != data["role"]
                or item["action"] != data.get("work_action") or item["owner_ts"] != data.get("owner_ts")):
            return
        call = db.execute("SELECT state,slack_ts FROM lead_outbox WHERE delivery=?", (key,)).fetchone()
        if call and call["state"] in {"sending", "unknown"}:
            raise AwaitingDelivery()
        if not call or call["state"] != "sent" or not call["slack_ts"] or event["ts"] <= call["slack_ts"]:
            return
        if data.get("work_status") == "blocked":
            item["state"] = "blocked"
        elif data.get("work_status") == "ready" and role_result(data):
            if item["action"] == "continue_draft":
                from Agent.Common.project_draft import verified_draft_revision
                proof = verified_draft_revision(self.writer_runtime, meeting["id"] + ":Application_Writer",
                                                meeting["draft_folder"], key)
                valid = (proof and proof["url"] == data.get("draft_url")
                         and proof["url"] == meeting["results"]["Application_Writer"].get("document_url")
                         and proof["revision"] == data.get("draft_revision"))
            else:
                original_url = meeting["paper_results"][item["role"]]["paper_url"]
                receipt = self.documents and self.documents.receipt(self.documents.identifier(
                    self.scope["team_id"], meeting["channel"], meeting["thread"], call["slack_ts"], item["role"]))
                valid = receipt and receipt["state"] == "saved" and receipt["url"] == original_url == data.get("paper_url")
            item["state"] = "answered" if valid else "proof_pending"
            if not valid:
                self.queue(db, key + "-proof", meeting["channel"], meeting["thread"],
                           f"{item['role']}의 후속 회신을 받았습니다. 기존 문서의 변경 증빙을 확인 중입니다.")
        else:
            return
        item["reply_ts"] = event["ts"]
        self.save(db, meeting)

    def advance(self, db, project, meeting):
        if meeting["stage"] not in {"roles", "followup"}:
            return
        for role, task in meeting["tasks"].items():
            request = meeting["requests"].get(role)
            if request and request["state"] == "queued":
                row = db.execute("SELECT state FROM lead_outbox WHERE delivery=?", (request["id"],)).fetchone()
                if row and row["state"] == "sent":
                    request["state"] = "sent"
                if row and row["state"] == "rejected":
                    request["state"] = row["state"]
                    self.draft_role(db, meeting, role, request, task, "발신 권한 또는 연동 확인 대기")
            if request or meeting["stage"] == "followup":
                continue
            deps = [meeting["requests"].get(name, {}).get("state") for name in task["depends"]]
            if any(state in {"draft", "unknown", "rejected", "blocked", "held"} for state in deps):
                request = {"id": "R-" + uuid.uuid4().hex, "state": "blocked"}
                meeting["requests"][role] = request
                self.draft_role(db, meeting, role, request, task, "선행 답변 대기")
            elif all(state == "answered" for state in deps):
                self.queue_role(db, project, meeting, role, task)
        terminal = {"answered", "draft", "unknown", "rejected", "blocked", "held"}
        if len(meeting["requests"]) == len(meeting["tasks"]) and all(
                request["state"] in terminal for request in meeting["requests"].values()):
            missing = [role for role, request in meeting["requests"].items() if request["state"] != "answered"]
            if (meeting.get("paper_workflow") or meeting.get("project_work")) and missing:
                self.queue(db, meeting["id"] + f"-waiting-{meeting['round']}-{meeting.get('paper_phase','papers')}",
                           meeting["channel"], meeting["thread"],
                           "검토 자료 확인 대기 · " + ", ".join(missing)
                           + "\n현재까지 받은 내용으로 정리하려면 이 스레드에서 회의 종합을 요청해 주세요.")
            elif (meeting.get("paper_workflow") and not meeting.get("paper_phase") and len(meeting["tasks"]) > 1):
                meeting["paper_phase"] = "peers"
                for role, task in meeting["tasks"].items():
                    self.queue_role(db, project, meeting, role, task)
            else:
                meeting["stage"] = "review"
        self.save(db, meeting)

    def role_paper(self, meeting, role, payload, sent_ts):
        if self.documents is None or type(payload.get("paper_workflow")) is not int or payload["paper_workflow"] != 1:
            return None
        url = payload.get("paper_url")
        if not notion_url(url) or "#" in url:
            return None
        peers = meeting.get("paper_phase") == "peers"
        original = meeting["paper_results"].get(role, {})
        expected_ts = original.get("request_ts") if peers else sent_ts
        evidence = {"paper_url": url, "request_ts": expected_ts}
        if peers:
            compared = payload.get("peer_roles")
            others = set(meeting["paper_results"]) - {role}
            if (payload.get("paper_phase") != "peers" or url != original.get("paper_url")
                    or not isinstance(compared, list) or any(not isinstance(name, str) for name in compared)
                    or len(compared) != len(others) or set(compared) != others):
                return None
            review_url = payload.get("peer_review_url")
            if not notion_url(review_url):
                return None
            receipt = self.documents.receipt(self.documents.identifier(
                self.scope["team_id"], meeting["channel"], meeting["thread"], sent_ts, role))
            if not receipt or receipt["state"] != "saved" or receipt["url"] != review_url:
                return None
            evidence["peer_review_url"] = review_url
        elif payload.get("paper_phase") not in (None, "papers"):
            return None
        elif any(name != role and item["paper_url"] == url for name, item in meeting["paper_results"].items()):
            return None
        papers = self.documents.saved_papers(self.scope["team_id"], meeting["channel"], meeting["thread"])
        if not any(p["role"] == role and p["url"] == url and p["ts"] == expected_ts
                   and p["project"] == meeting["project_name"] and p["topic"] == meeting["title"] for p in papers):
            return None
        return evidence

    def bot_reply(self, db, project, meeting, event):
        kind, payload = metadata(event)
        role = payload.get("role")
        app = bot_app(event)
        if not isinstance(role, str):
            return
        work = kind == ROLE_REPLY and meeting.get("project_work") == 1 and role in PROJECT_WORK_ROLES
        if (work and payload.get("project_work") != 1
                or not self.trusted(project, role, event.get("bot_id"), app, event.get("user"), project_work=work)
                or any(payload.get(k) != v for k, v in {"project_id": meeting["project"], "agenda_id": meeting["id"],
                                                       "thread_ts": meeting["thread"]}.items())):
            return
        if kind == ROLE_REPLY:
            if work and "work_action" in payload:
                self.work_action_reply(db, meeting, event, payload)
                return
            if meeting["stage"] not in {"roles", "followup"}:
                return
            request = meeting["requests"].get(role)
            expected_states = {"sent", "queued", "unknown", "proof_pending"} if work else {"sent", "queued", "unknown"}
            if not request or payload.get("request_id") != request["id"] or request["state"] not in expected_states:
                return
            sent = db.execute("SELECT state,slack_ts FROM lead_outbox WHERE delivery=?", (request["id"],)).fetchone()
            result = role_result(payload)
            blocked = work and payload.get("work_status") == "blocked"
            if (blocked or result) and sent and sent["state"] in {"unknown", "sending"}:
                raise AwaitingDelivery()
            if not sent or sent["state"] != "sent" or not sent["slack_ts"] or sent["slack_ts"] >= event["ts"]:
                return
            if blocked:
                request["state"] = "blocked"
                self.advance(db, project, meeting)
                return
            if not result or work and payload.get("work_status") != "ready":
                return
            if work and role == "Application_Writer" and meeting.get("draft_folder"):
                draft = verified_draft(self.writer_runtime, meeting["id"] + ":Application_Writer", meeting["draft_folder"])
                if not draft:
                    request["state"] = "proof_pending"
                    self.save(db, meeting)
                    self.queue(db, request["id"] + "-document", meeting["channel"], meeting["thread"],
                               "지정 폴더에 검토용 초안이 저장됐다는 증빙을 확인하지 못했습니다. "
                               "원본이나 접근 권한을 보완한 뒤 ‘자료 재확인’이라고 답하면 작성 업무를 다시 배정합니다.")
                    return
                result["document_url"] = draft["url"]
            if source := meeting.get("pre_read"):
                quote = payload.get("pre_read_quote", "")
                if (payload.get("pre_read_version") != source["version"] or not is_text(quote, 500)
                        or len(quote.strip()) < 8 or quote.strip() not in meeting.get("pre_read_text", "")):
                    self.queue(db, request["id"] + "-source", meeting["channel"], meeting["thread"],
                               f"{role} 회신의 사전 자료 근거 확인 대기 · {request['id']}\n"
                               f"{source['version']} 본문에서 직접 확인한 문장을 포함해 주세요.")
                    return
                result.update(pre_read_version=source["version"], pre_read_quote=quote.strip())
            result["link"] = permalink(meeting["channel"], event["ts"])
            if meeting.get("paper_workflow") or work:
                paper = self.role_paper(meeting, role, payload, sent["slack_ts"])
                if paper is None:
                    if work:
                        request["state"] = "proof_pending"
                        self.save(db, meeting)
                    self.queue(db, request["id"] + "-paper", meeting["channel"], meeting["thread"],
                               (f"{role}의 이번 요청에 해당하는 Notion 검토 문서 저장 증빙을 찾지 못했습니다. "
                                "수신한 문서와 연결을 복구한 뒤 ‘자료 재확인’이라고 답하면 다시 배정합니다.")
                               if work else f"{role}의 Notion 검토 문서와 이번 요청의 저장 결과를 확인하고 있습니다.")
                    return
                result.update(paper)
                if meeting.get("paper_phase") == "peers":
                    result["peer_roles"] = payload["peer_roles"]
                    meeting["peer_results"][role] = result.copy()
                else:
                    meeting["paper_results"][role] = result.copy()
            request["state"] = "answered"
            meeting["results"][role] = result
            self.advance(db, project, meeting)
        elif kind == RECORD_REPLY and role == "Records_Coordinator":
            record = meeting.get("record")
            if (not record or payload.get("request_id") != record["id"] or
                    type(payload.get("decision_version")) is not int or payload["decision_version"] != record["version"]
                    or payload.get("question_id") != record["question_id"]):
                return
            sent = db.execute("SELECT state,slack_ts FROM lead_outbox WHERE delivery=?", (record["id"],)).fetchone()
            state, url = payload.get("status"), payload.get("notion_url")
            if sent and sent["state"] in {"unknown", "sending"}:
                raise AwaitingDelivery()
            if (not sent or sent["state"] != "sent" or not sent["slack_ts"]
                    or sent["slack_ts"] >= event["ts"] or record["status"] == "saved"):
                return
            if state not in ("saved", "pending", "needs_review") or (state == "saved" and not notion_url(url)):
                return
            if state == record["status"]:
                return
            record["status"], record["notion_url"] = state, url if state == "saved" else None
            sheet_row = payload.get("sheet_row")
            if state == "saved" and type(sheet_row) is int and sheet_row >= 2:
                record["sheet_row"] = sheet_row
            status = {"saved": "저장 완료", "pending": "저장 대기", "needs_review": "확인 필요"}[state]
            self.notice(db, event, f"회의록 반영 상태 · {status}"
                        + (f"\nNotion · {title_link(meeting['title'], url)}" if state == "saved" else "")
                        + (f"\nSheets · {record['sheet_row']}행" if "sheet_row" in record else ""))
            self.save(db, meeting)

    def review(self):
        with self.state.db() as db:
            kickoffs = db.execute("""SELECT o.channel,o.slack_ts FROM lead_outbox o JOIN lead_projects p
                ON p.channel=o.channel AND p.phase='ready' WHERE o.state='sent' AND o.thread=''
                AND json_extract(o.metadata,'$.event_payload.start_work')=1
                AND NOT EXISTS (SELECT 1 FROM lead_meetings m WHERE m.channel=o.channel AND m.thread=o.slack_ts)
                ORDER BY o.id""").fetchall()
            rows = db.execute("""SELECT body FROM lead_meetings
                WHERE json_extract(body,'$.stage') IN ('agenda','roles','followup','review','revised_material','work_summary')
                ORDER BY rowid""").fetchall()
        for root in kickoffs:
            if self.resume_kickoff(root["channel"], root["slack_ts"]):
                return True
        for row in rows:
            meeting = json.loads(row["body"])
            if self.progress(meeting):
                return True
        return False

    def progress(self, meeting):
        project = self.state.project_for(meeting["channel"])
        if not project or project["phase"] not in {"ready", "partial"}:
            return False
        stage = meeting["stage"]
        if stage == "work_summary":
            pending = meeting["work_question"]
            with self.state.db() as db:
                delivered = db.execute("SELECT state FROM lead_outbox WHERE delivery=?", (pending["summary"],)).fetchone()
                if not delivered or delivered["state"] != "sent":
                    return False
                self.queue(db, pending["delivery"], meeting["channel"], meeting["thread"], pending["text"],
                           QUESTION, pending["payload"])
                meeting["question"] = {"id": pending["payload"]["id"], "delivery": pending["delivery"],
                                       "text": pending["payload"]["question"], "basis": decision_basis(meeting)}
                meeting.pop("work_question")
                meeting["stage"] = "decision"
                self.save(db, meeting)
                return True
        if stage == "revised_material":
            if self.check_material(meeting):
                with self.state.db() as db:
                    if meeting.get("paper_workflow"):
                        meeting.update(stage="roles", requests={}, results={}, paper_results={}, peer_results={}, followup=False)
                        meeting.pop("paper_phase", None)
                        self.advance(db, project, meeting)
                    else:
                        self.question(db, meeting, {})
            return True
        if stage == "review":
            if not self.check_material(meeting):
                return True
            result = self.model.review_meeting(meeting)
            with self.state.db() as db:
                retry = [role for role in result.get("recheck", ()) if not meeting.get("project_work") and role in meeting["results"]
                         and self.participant(project, role)]
                followup = result.get("followup_question", "")
                if (not meeting["followup"] and len(meeting["results"]) > 1 and retry
                        and is_text(result.get("disagreements"), 1000) and is_text(followup, 500)):
                    meeting["followup"] = True
                    meeting["stage"] = "followup"
                    for role in dict.fromkeys(retry):
                        task = {**meeting["tasks"][role], "question": followup}
                        self.queue_role(db, project, meeting, role, task, followup=True)
                    self.save(db, meeting)
                else:
                    self.question(db, meeting, result)
            return True
        if stage == "agenda":
            with self.state.db() as db:
                status = db.execute("SELECT state FROM lead_outbox WHERE delivery=?",
                                    (meeting["id"] + "-agenda",)).fetchone()
            if status and status["state"] == "sent":
                if not self.check_material(meeting):
                    return True
                with self.state.db() as db:
                    meeting["stage"] = "roles"
                    self.advance(db, project, meeting)
                return True
        with self.state.db() as db:
            if stage in {"roles", "followup"}:
                before = encode(meeting)
                self.advance(db, project, meeting)
                return before != encode(meeting)
        return False

    def check_material(self, meeting):
        source = meeting.get("pre_read")
        if not source:
            return True
        try:
            body = self.model.fetch_pre_read(source["page_id"])
        except (AnalysisError, OSError, TimeoutError):
            reason = "Notion에서 본문을 읽을 수 없습니다. 연결과 페이지 권한을 확인해 주세요."
        else:
            version_line = rf"(?m)^\s*자료 버전\s*[·:]\s*{re.escape(source['version'])}[ \t]*$"
            fingerprint = sha256(body.encode("utf-8")).hexdigest()
            if not re.search(version_line, body):
                reason = f"Notion 본문에서 지정 버전 {source['version']}을 확인할 수 없습니다."
            elif meeting.get("pre_read_hash", fingerprint) != fingerprint:
                reason = "검토 중 본문이 바뀌었습니다. 새 자료 버전으로 회의를 열어 주세요."
            else:
                meeting.update(pre_read_hash=fingerprint, pre_read_text=body)
                return True
        meeting["resume_material"] = meeting["stage"]
        meeting["stage"] = "material_pending"
        attempt = meeting.get("material_attempt", 0) + 1
        meeting["material_attempt"] = attempt
        with self.state.db() as db:
            self.queue(db, f"{meeting['id']}-material-{attempt}", meeting["channel"], meeting["thread"],
                       f"사전 자료 확인 대기 · {source['version']} · {source['url']}\n{reason}\n"
                       "같은 버전을 확인한 뒤 이 스레드에서 자료 재확인을 보내 주세요.")
            self.save(db, meeting)
        return False

    def question(self, db, meeting, review):
        identifier = f"Q-{meeting['thread'].replace('.', '')}-{meeting['round']}"
        body = " ".join(meeting["decision"].split())[:750].rstrip(" ?？")
        question = f"{body} 어떤 방향으로 결정할까요?"
        if meeting.get("project_work"):
            delivery = meeting["id"] + "-" + identifier
            summary = delivery + "-summary"
            items = meeting["results"]
            missing = [role for role in meeting["tasks"] if role not in items]
            lines = [f"[검토 결과] {meeting['title']}"]
            if review.get("summary") and items:
                lines.append(review["summary"])
            if review.get("disagreements") and items:
                lines.append("이견 · " + review["disagreements"])
            lines.extend(title_link(f"{role} 검토 자료", result["paper_url"]) for role, result in items.items()
                         if result.get("paper_url"))
            if draft := items.get("Application_Writer", {}).get("document_url"):
                lines.append(title_link("사용자 검토용 Google Docs 초안", draft))
            if missing:
                lines.append("회신 미확인 · " + ", ".join(missing))
            if not items and not missing:
                lines.append("이번 안건에는 별도 역할 검토가 지정되지 않았습니다.")
            self.queue(db, summary, meeting["channel"], meeting["thread"], "\n".join(lines))
            question = (meeting["decision"].strip() if meeting["round"] > 1
                        else f"‘{meeting['title']}’ 검토 결과를 채택할까요, 수정을 요청할까요?")
            recommendation = review.get("recommendation")
            prompt = [question]
            if recommendation in meeting["options"] and not missing and items:
                prompt.append("권고 · " + meeting["options"][recommendation])
            prompt.extend(f"{key} · {value}" for key, value in meeting["options"].items())
            prompt.append("수정할 자료와 원하는 변경을 말씀하시면 담당자에게 넘기겠습니다. "
                          "검토 결과를 채택하시면 회의록에 기록합니다."
                          + (" 작성 담당은 같은 Google Docs 검토본에서 이어갑니다." if draft else ""))
            meeting["work_question"] = {
                "summary": summary, "delivery": delivery, "text": "\n".join(prompt),
                "payload": {"schema": "records.meeting.question/v1", "id": identifier, "question": question,
                            "project_id": meeting["project"], "agenda_id": meeting["id"], "thread_ts": meeting["thread"]}}
            meeting.update(stage="work_summary", question=None)
            self.save(db, meeting)
            return
        lines = [f"회의 종합 · {meeting['title']}"]
        if source := meeting.get("pre_read"):
            lines.append(f"확인한 사전 자료 · {source['version']} · {source['url']}")
        if meeting.get("paper_workflow"):
            for role, item in meeting["paper_results"].items():
                lines.append(title_link(f"{role} 검토 자료", item["paper_url"]))
            if len(meeting["tasks"]) > 1:
                complete = [r for r in meeting["tasks"] if r in meeting["peer_results"]]
                lines.append("상호 검토를 확인한 역할 · " + (", ".join(complete) or "아직 없음"))
        if review.get("summary"):
            lines.append(review["summary"])
        if review.get("disagreements"):
            lines.append("이견과 영향 · " + review["disagreements"])
        clean = {"draft": "인계 초안", "blocked": "선행 답변 대기", "held": "답변 대기",
                 "rejected": "발신 실패", "unknown": "발신 확인 대기", "answered": "회신 확인"}
        for role, item in meeting["requests"].items():
            result = meeting["results"].get(role)
            line = f"• {role} · {clean.get(item['state'], item['state'])}"
            if result:
                version = result.get("pre_read_version")
                if version and source and version != source["version"]:
                    line += f" · 이전 회신 자료 {version}"
                line += f" · {result['conclusion']} · {result['link']}"
            lines.append(line)
        recommendation = review.get("recommendation")
        if recommendation in meeting["options"]:
            lines.append(f"권고 · {recommendation} {meeting['options'][recommendation]}"
                         + (f" · {review['reason']}" if review.get("reason") else ""))
        else:
            hold = next((key for key, value in meeting["options"].items() if value == "보류"), None)
            lines.append(f"권고 · {hold} 보류. 결정에 필요한 근거를 확인한 뒤 범위를 확정하세요." if hold else
                         "권고 · 회신과 근거가 충분해진 뒤 범위를 확정하세요.")
        lines.extend([question, *(f"{key} · {value}" for key, value in meeting["options"].items())])
        lines.append(f"같은 스레드에 결정 {identifier} <선택지 문자> 또는 "
                     f"결정 {identifier} 직접 <확정 내용> 을 보내 주세요. 보류 {identifier} 도 가능합니다.")
        delivery = meeting["id"] + "-" + identifier
        self.queue(db, delivery, meeting["channel"], meeting["thread"], "\n".join(lines), QUESTION,
                   {"schema": "records.meeting.question/v1", "id": identifier, "question": question,
                    "project_id": meeting["project"], "agenda_id": meeting["id"], "thread_ts": meeting["thread"]})
        meeting["question"] = {"id": identifier, "delivery": delivery, "text": question}
        meeting["stage"] = "decision"
        self.save(db, meeting)

    def user_reply(self, db, project, meeting, event, text, original):
        if (meeting.get("project_work") and meeting["stage"] == "roles" and event["user"] == project["body"]["owner"]
                and any(r["state"] in {"blocked", "proof_pending"} for r in meeting["requests"].values())):
            added = extract_project_sources(text)
            if added or re.fullmatch(r"(?:원본|자료|권한|업무)\s*(?:다시\s*)?(?:재확인|확인|재시도)"
                                     r"(?:해\s*(?:줘|주세요)|하자)?[.!]?", text):
                meeting["source_refs"] = list(dict.fromkeys([*meeting["source_refs"], *added]))
                if folder := draft_destination(text, added):
                    meeting["draft_folder"] = folder
                meeting["requests"] = {role: req for role, req in meeting["requests"].items()
                                       if req["state"] not in {"blocked", "proof_pending"}}
                self.advance(db, project, meeting)
                return
        if text == "자료 재확인" and meeting["stage"] == "material_pending":
            meeting["stage"] = meeting.pop("resume_material")
            self.save(db, meeting)
            return
        if text == "회의 상태":
            record = meeting.get("record")
            record_state = record["status"] if record else ""
            if record_state == "queued":
                out = db.execute("SELECT state FROM lead_outbox WHERE delivery=?", (record["id"],)).fetchone()
                if out:
                    record_state = {"sent": "발신 확인 · 회신 대기", "rejected": "발신 실패",
                                    "unknown": "발신 확인 대기"}.get(out["state"], "발신 대기")
            deliveries = db.execute("""SELECT delivery,state,error FROM lead_outbox WHERE channel=? AND thread=?
                AND state IN ('unknown','rejected') ORDER BY id LIMIT 12""", (meeting["channel"], meeting["thread"]))
            self.notice(db, event, f"{meeting['id']} · {meeting['stage']}\n"
                        + "\n".join(f"{name} · {item['state']}" for name, item in meeting["requests"].items())
                        + (f"\n회의록 · {record_state}" if record else "")
                        + "".join(f"\n전송 상태 · {row['delivery']} · {row['state']} · {row['error'] or '-'}"
                                  for row in deliveries))
            return
        delivery_recovery = re.fullmatch(r"회의 발신 미게시 확인\s+([A-Za-z0-9_.-]{1,130})", text)
        if delivery_recovery:
            key = delivery_recovery[1]
            if not db.execute("""UPDATE lead_outbox SET state='pending',due=0,error=NULL
                WHERE channel=? AND thread=? AND delivery=? AND state IN ('unknown','rejected') AND slack_ts IS NULL
                AND COALESCE(error,'') NOT IN ('review_requested','membership_changed')""",
                              (meeting["channel"], meeting["thread"], key)).rowcount:
                raise MeetingInput("이 스레드의 회의 상태에서 미게시를 확인한 발신 ID를 확인해 주세요.")
            self.notice(db, event, f"{key} 미게시를 확인했습니다. 다시 전송합니다.")
            return
        if text == "회의 종합" and meeting["stage"] in {"roles", "followup"}:
            for request in meeting["requests"].values():
                if request["state"] in {"sent", "queued"}:
                    request["state"] = "held"
                    db.execute("UPDATE lead_outbox SET state='rejected',error='review_requested' "
                               "WHERE delivery=? AND state='pending'", (request["id"],))
            for role, task in meeting["tasks"].items():
                if role not in meeting["requests"]:
                    request = {"id": "R-" + uuid.uuid4().hex, "state": "blocked"}
                    meeting["requests"][role] = request
                    self.draft_role(db, meeting, role, request, task, "선행 답변 대기")
            meeting["stage"] = "review"
            self.save(db, meeting)
            return
        if meeting.get("project_work") and meeting["stage"] == "decision":
            if event["user"] != project["body"]["owner"] or event["user"] != self.scope["user_id"]:
                return
            text = kickoff_decision_command(text, meeting["question"]["id"], meeting["options"])
        command = re.fullmatch(rf"(결정|보류|수정|재개)\s+({KEY})(?:\s+(.+))?", text, re.DOTALL)
        if not command:
            if meeting["stage"] == "decision" and meeting.get("project_work"):
                question = db.execute("SELECT state,slack_ts FROM lead_outbox WHERE delivery=?",
                                      (meeting["question"]["delivery"],)).fetchone()
                if not question or question["state"] != "sent" or not question["slack_ts"] or question["slack_ts"] >= event["ts"]:
                    return
                targets = feedback_targets(text, meeting)
                assigned = [role for role, action in targets if self.queue_work_action(db, project, meeting, event, role, action)]
                if assigned:
                    self.save(db, meeting)
                    missing = [role for role, _ in targets if role not in assigned]
                    self.notice(db, event, "수정 요청을 접수했습니다. 담당 · " + ", ".join(dict.fromkeys(assigned))
                                + ("\n연동 대기 · " + ", ".join(missing) if missing else "")
                                + "\n기존 결정 질문은 열어 두겠습니다.")
                elif targets:
                    self.notice(db, event, "수정할 자료는 확인했습니다. 해당 문서 담당자의 프로젝트 연결을 확인해야 합니다.")
                else:
                    self.notice(db, event, "어떤 자료의 어느 부분을 바꿀까요? 검토 의견을 더 주셔도 됩니다. "
                                "현재 결정 질문은 열려 있습니다.")
            elif meeting["stage"] == "decision":
                identifier = meeting["question"]["id"]
                self.notice(db, event, f"결정 범위를 확인해 주세요. 결정 {identifier} <선택지 문자> "
                            f"또는 보류 {identifier} 로 알려 주세요.")
            return
        action, identifier, value = command.groups()
        question = meeting.get("question") or {}
        if identifier != question.get("id"):
            raise MeetingInput("이 안건의 현재 질문 ID를 확인해 주세요.")
        sent = db.execute("SELECT state,slack_ts FROM lead_outbox WHERE delivery=?",
                          (question["delivery"],)).fetchone()
        if not sent or sent["state"] != "sent" or not sent["slack_ts"] or sent["slack_ts"] >= event["ts"]:
            raise MeetingInput("이 스레드에 결정 질문이 게시된 뒤 답해 주세요.")
        if action in {"수정", "재개"}:
            if ((action == "재개" and (value or meeting["stage"] != "deferred"))
                    or (action == "수정" and not is_text(value, 750))):
                raise MeetingInput("보류 안건은 재개 <질문 ID>, 질문 변경은 수정 <질문 ID> <새 질문>을 사용해 주세요.")
            if meeting["stage"] in {"revised_material", "material_pending"}:
                raise MeetingInput("사전 자료를 확인 중입니다. 필요한 경우 같은 스레드에서 자료 재확인을 보내 주세요.")
            source = None
            if action == "수정":
                if "\n사전자료:" in value:
                    topic, revisions = fields(value, ("선택지", "사전자료"))
                    source = pre_read_spec(revisions["사전자료"])
                    previous = meeting.get("pre_read")
                    if (not previous or source["page_id"] != previous["page_id"]
                            or source["version"] == previous["version"]):
                        raise MeetingInput("같은 Notion 페이지의 새 자료 버전을 지정해 주세요.")
                    choices = revisions.get("선택지")
                else:
                    topic, separator, value_choices = value.partition("\n선택지:")
                    choices = value_choices if separator else None
                if choices is not None:
                    meeting["options"] = options_for(choices)
                meeting["decision"] = topic
            meeting["round"] += 1
            if source:
                meeting.update(pre_read=source, stage="revised_material")
                meeting.pop("pre_read_hash", None)
                meeting.pop("pre_read_text", None)
                self.save(db, meeting)
            else:
                self.question(db, meeting, {})
            return
        if meeting["stage"] != "decision":
            raise MeetingInput("이미 기록된 질문입니다. 범위를 변경할 때는 수정 <질문 ID> <새 질문>을 보내 주세요.")
        if action == "보류":
            if value:
                raise MeetingInput("보류 <질문 ID> 형식으로 확인해 주세요.")
            confirmed = "보류"
        else:
            confirmed = meeting["options"].get(value or "")
            if not confirmed and value and value.startswith("직접 ") and is_text(value[3:], 1200):
                candidate = value[3:].strip()
                if (not candidate.endswith(("?", "？"))
                        and candidate not in {"응", "네", "좋아요", "그걸로", "그걸로 해", "보류", "나중에"}):
                    confirmed = candidate
            if not confirmed:
                raise MeetingInput(f"결정 {identifier} 뒤에 선택지 문자 하나 또는 직접 <확정 내용>을 입력해 주세요.")
        version = len(meeting["decision_log"]) + 1
        source = permalink(meeting["channel"], event["ts"])
        item = {"version": version, "question_id": identifier, "author": event["user"], "source": source,
                "text": original, "confirmed": confirmed, "status": "confirmed" if action == "결정" else "deferred"}
        meeting["decision_log"].append(item)
        meeting["stage"] = item["status"]
        if action == "결정":
            self.record_handoff(db, project, meeting, item)
            if (meeting.get("project_work") and confirmed == "검토 결과를 채택"
                    and meeting.get("draft_folder") and meeting["results"].get("Application_Writer", {}).get("document_url")):
                if not self.queue_work_action(db, project, meeting, event, "Application_Writer", "continue_draft"):
                    self.queue(db, meeting["id"] + f"-writer-wait-{version}", meeting["channel"], meeting["thread"],
                               "검토 자료 채택을 기록했습니다. 기존 검토본 작성은 Application_Writer의 프로젝트 연결을 기다립니다.")
        self.notice(db, event, f"{'확정 결정 기록' if action == '결정' else '보류 기록'} · v{version}\n"
                    f"{confirmed}\n사용자 원문 · {source}"
                    + (f"\n회의록 인계 · {meeting['record']['status']}" if action == "결정" else ""))
        self.save(db, meeting)

    def record_handoff(self, db, project, meeting, decision):
        key = f"{meeting['id']}-record-{decision['version']}"
        if meeting.get("record"):
            meeting.setdefault("record_history", []).append(meeting["record"])
        recipient = self.participant(project, "Records_Coordinator")
        meeting["record"] = {"id": key, "version": decision["version"], "question_id": decision["question_id"],
                             "status": "queued" if recipient else "draft"}
        question = db.execute("SELECT slack_ts FROM lead_outbox WHERE delivery=?",
                              (meeting["question"]["delivery"],)).fetchone()
        payload = {"role": "Records_Coordinator", "sender_role": "Project_Lead", "request_id": key,
                   "project_id": meeting["project"], "agenda_id": meeting["id"], "channel_id": meeting["channel"],
                   "thread_ts": meeting["thread"], "thread_url": permalink(meeting["channel"], meeting["thread"]),
                   "question_id": decision["question_id"], "question_url": permalink(meeting["channel"], question["slack_ts"]),
                   "decision_url": decision["source"], "decision_text": decision["confirmed"],
                   "decision_version": decision["version"]}
        if meeting.get("pre_read"):
            payload["pre_read"] = meeting["pre_read"]
        meeting["record"]["handoff"] = payload
        if meeting["record"]["status"] == "queued":
            payload["recipient_app_id"] = recipient["app_id"]
            self.queue(db, key, meeting["channel"], meeting["thread"],
                       f"Records_Coordinator 회의록 인계 · {key}\n사용자 결정 원문 · {decision['source']}",
                       RECORD_REQUEST, payload)
        else:
            self.queue(db, key + "-draft", meeting["channel"], meeting["thread"],
                       f"Records_Coordinator 인계 초안 · 프로젝트 채널 연동 대기\n"
                       f"프로젝트 {meeting['project']} · 안건 {meeting['id']} · 질문 {decision['question_id']} · v{decision['version']}\n"
                       f"회의 원문 · {payload['thread_url']}\n질문 원문 · {payload['question_url']}\n"
                       f"사용자 결정 원문 · {decision['source']}\n확정 내용 · {decision['confirmed']}")

    def delivered(self, now):
        row = self.state.next_delivery(now)
        if not row:
            return False
        details = json.loads(row["metadata"]) if row["metadata"] else None
        if row["state"] == "unknown":
            try:
                history = (self.lookup_thread(row["channel"], row["thread"]) if row["thread"] else
                           self.channels.pages(self.client.conversations_history, "messages", channel=row["channel"],
                                               oldest=details["event_payload"]["approval_ts"], include_all_metadata=True))
                matches_found = [event["ts"] for event in history
                                 if event.get("bot_id") == self.scope["bot_id"] and event.get("metadata") == details]
            except Exception:
                matches_found = []
            if len(matches_found) == 1:
                self.state.delivery_result(row, "sent", ts=matches_found[0])
            else:
                self.state.delivery_result(row, "unknown", due=now + 180, error="manual_review")
            return True
        try:
            if row["channel"] != self.scope["channel_id"] and not self.delivery_scope(row, details):
                self.state.delivery_result(row, "rejected", error="membership_changed")
                return True
            reply = self.client.chat_postMessage(channel=row["channel"], thread_ts=row["thread"] or None,
                                                 metadata=details, unfurl_links=False, unfurl_media=False,
                                                 **slack_reply(row["text"]))
        except Exception as error:
            code = slack_error(error)
            status = getattr(getattr(error, "response", None), "status_code", 0) or 0
            if code == "ratelimited" or status == 429:
                retry_after = error.response.headers.get("Retry-After", 5)
                self.state.delivery_result(row, "pending", due=now + max(1, int(retry_after)) if str(retry_after).isdigit() else now + 5)
            elif code == "response_unknown" or status >= 500 or code in {"internal_error", "fatal_error"}:
                self.state.delivery_result(row, "unknown", due=now + 5, error=code)
            else:
                self.state.delivery_result(row, "rejected", error=code)
        else:
            ts = reply.get("ts")
            warnings = (reply.get("response_metadata") or {}).get("warnings") or []
            if any("metadata" in str(warning) for warning in [reply.get("warning") or "", *warnings]):
                self.state.delivery_result(row, "rejected", ts=ts, error="metadata_rejected")
            elif matches(TS, ts):
                self.state.delivery_result(row, "sent", ts=ts)
                LOG.info("회의 답글 발신 (%s, %s)", row["delivery"], ts)
            else:
                self.state.delivery_result(row, "unknown", due=now + 5, error="missing_timestamp")
        return True

    def delivery_scope(self, row, details, *, user=None):
        project = self.state.project_for(row["channel"])
        if not project or project["phase"] not in {"ready", "partial"}:
            return False
        data = project["body"]
        info = self.client.conversations_info(channel=row["channel"])["channel"]
        if not self.channels.safe_channel(info, project["name"]):
            return False
        members = self.channels.members(row["channel"])
        allowed = {self.scope["bot_user_id"], *data["active_users"],
                   *(identity["bot_user_id"] for identity in data.get("verified", {}).values())}
        if user is not None and (user not in data["active_users"] or user not in members):
            return False
        if members - allowed or not {self.scope["bot_user_id"], data["owner"]} <= members:
            return False
        if details and details["event_type"] in {ROLE_REQUEST, RECORD_REQUEST}:
            data = details["event_payload"]
            recipient = self.participant(project, data["role"], project_work=details["event_type"] == ROLE_REQUEST
                                         and data.get("project_work") == 1)
            return bool(recipient and recipient["bot_user_id"] in members)
        return True
