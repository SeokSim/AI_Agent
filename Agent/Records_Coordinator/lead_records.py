"""Record a confirmed Project_Lead decision in its approved Slack project."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path
import re
import sqlite3

from Agent.Common.display_numbers import AGENDA_KINDS, DisplayNumbers
from Agent.Common.slack_reply import title_link
from Agent.Project_Lead.meeting_protocol import (
    ROLE_REPLY, ROLE_REQUEST, MeetingInput, kickoff_decision_command, lead_control_text, pre_read_spec, role_result,
)

from .contracts import IDENTIFIER, QUESTION, TS, Review, Sender, Uncertain, digest, fits, line
from .lead_approvals import ApprovedProject
from .meeting_discussion import formal_paper_note, peer_review_note
from .meetings import chat_only_turn, metadata, permalink, reader_text
from .notion import save_managed_page


REQUEST = "lead_meeting_record_request_v1"
REPLY = "lead_meeting_record_reply_v1"
KST = timezone(timedelta(hours=9))
OPTION_LINE = re.compile(r"(?m)^(?:([A-Z]) · |• (?:\*([A-Z]) :\*|([A-Z]) :) )([^\r\n]+)$")


def issued_meeting_numbers(registry, project, agenda):
    """Look up already issued numbers for a verified handoff without allocating any."""
    if not registry.is_file():
        return {}
    with closing(sqlite3.connect(registry.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='display_numbers'").fetchone():
            return {}
        rows = db.execute("""SELECT kind, number FROM display_numbers
            WHERE (kind='PJ' AND (source=? OR number=?)) OR (kind<>'PJ' AND source=?)""",
                          (project, project, agenda)).fetchall()
    values = {}
    for kind, number in rows:
        if (kind not in {"PJ", *AGENDA_KINDS.values()} or not isinstance(number, str)
                or not re.fullmatch(rf"{kind}-[0-9]{{8}}-[0-9]{{2,}}", number)):
            raise Review("프로젝트·안건 표시 번호의 발급 원장을 확인해 주세요.")
        name = "PJ 번호" if kind == "PJ" else "안건 번호"
        if name in values:
            raise Review("같은 원본에 서로 다른 표시 번호가 연결되어 있습니다.")
        values[name] = number
    return values


def slack_app(event):
    profile = event.get("bot_profile") or {}
    return event.get("app_id") or (profile.get("app_id") if isinstance(profile, dict) else None)


def url_ts(value, channel):
    prefix = f"https://app.slack.com/archives/{channel}/p"
    if not isinstance(value, str) or not value.startswith(prefix) or not re.fullmatch(r"[0-9]{16}", value[len(prefix):]):
        raise Review("Slack 원문 링크가 승인된 프로젝트 채널과 일치하지 않습니다.")
    digits = value[len(prefix):]
    return digits[:10] + "." + digits[10:]


def question_options(question):
    # Slack can flatten the fallback text even when its rich-text block keeps the lines.
    sections = ["".join(part.get("text", "") for part in section.get("elements", ()))
                for block in question.get("blocks") or () if block.get("type") == "rich_text"
                for section in block.get("elements", ()) if section.get("type") == "rich_text_section"]
    source = "\n".join(sections) if sections else question["text"]
    return [(plain or bold or rich, value)
            for plain, bold, rich, value in OPTION_LINE.findall(unescape(source))]


def role_note(fields, request, original, accepted, reply_url):
    """Link the quoted edition only when the Lead's request and the role's reply agree."""
    result = role_result(fields)
    source = request.get("pre_read")
    if not source and not result:
        return original
    quote = fields.get("pre_read_quote")
    version = fields.get("pre_read_version")
    if source and not (result and isinstance(source, dict) and line(quote, 500)
                       and source.get("version") == version and accepted.get("link") == reply_url
                       and accepted.get("pre_read_version") == version and accepted.get("pre_read_quote") == quote):
        return "자료 확인 대기 · 요청한 개정판에서 리드가 대조한 회신을 확인할 수 없습니다."
    lines = [result["conclusion"], "근거 · " + result["evidence"]]
    if source:
        try:
            edition = pre_read_spec(f"{source.get('url', '')} | {source.get('version', '')}")
        except MeetingInput:
            edition = {}
        if edition and source.get("page_id") == edition["page_id"]:
            lines.append(f"읽은 자료 · <{edition['url']}|공용 사전자료 {edition['version']}>\n원문 근거 · {quote}")
        else:
            lines.append("자료 확인 대기 · 요청에서 지정한 문서 위치를 확인할 수 없습니다.")
    lines.extend(("이견 · " + result["disagreement"], "영향 · " + result["impact"]))
    return "\n".join(lines)


class LeadRecords:
    def __init__(self, scope, store, slack, notion, sheets, approvals=None):
        self.scope, self.store, self.slack, self.notion, self.sheets = scope, store, slack, notion, sheets
        self.approvals = approvals
        self.documents = None
        self.number_registry = DisplayNumbers.for_workspace(Path(__file__).resolve().parents[2]).path

    def authorization(self, project):
        if self.approvals:
            return self.approvals.find(project, self.slack.bot, self.slack.user)
        binding = self.scope.lead_projects.get(project) if isinstance(project, str) else None
        return ApprovedProject(binding) if binding else None

    def trusted(self, event, binding):
        return (event.get("bot_id") == binding["lead_bot_id"] and slack_app(event) == binding["lead_app_id"]
                and event.get("user") in (None, binding["lead_user_id"]) and not event.get("edited")
                and not event.get("hidden"))

    def intake(self, envelope, event, data):
        if not isinstance(data, dict):
            return
        approved = self.authorization(data.get("project_id"))
        if not approved:
            return
        binding = approved.binding
        channel = binding["channel_id"]
        if event.get("type") == "message_metadata_posted":
            ts = event.get("message_ts")
            if (event.get("channel_id") != channel or event.get("team_id") != self.scope.slack["team_id"]
                    or slack_app(event) != binding["lead_app_id"] or event.get("bot_id") not in (None, binding["lead_bot_id"])
                    or event.get("user_id") not in (None, binding["lead_user_id"])):
                return
        elif event.get("type") == "message" and event.get("subtype") in (None, "bot_message", "thread_broadcast"):
            ts = event.get("ts")
            if (event.get("channel") != channel or event.get("thread_ts") != data.get("thread_ts")
                    or not self.trusted(event, binding)):
                return
        else:
            return
        thread = data.get("thread_ts")
        version = data.get("decision_version")
        if (not fits(TS, ts) or not fits(TS, thread) or thread >= ts or type(version) is not int or not 1 <= version <= 10000
                or data.get("channel_id") != channel or data.get("role") != "Records_Coordinator"
                or data.get("sender_role") != "Project_Lead" or data.get("recipient_app_id") != self.scope.slack["app_id"]):
            return
        agenda = f"M-{channel}-{thread.replace('.', '')}"
        if (data.get("agenda_id") != agenda or data.get("request_id") != f"{agenda}-record-{version}"
                or not fits(IDENTIFIER, data.get("question_id")) or not isinstance(data.get("decision_text"), str)
                or not 1 <= len(data["decision_text"].strip()) <= 1200):
            return
        self.store.receive(envelope["event_id"], self.scope.version,
                           {"lead_record": data, "ts": ts, "binding": digest(binding)})

    def source(self, data, ts, approved):
        binding = approved.binding
        channel, thread = binding["channel_id"], data["thread_ts"]
        if approved.members is None:
            self.slack.check_project(channel, binding["lead_user_id"])
        else:
            self.slack.check_project(channel, binding["lead_user_id"], name=approved.name, allowed=approved.members)
        root_ts, question_ts, decision_ts = (url_ts(data.get(key), channel)
                                             for key in ("thread_url", "question_url", "decision_url"))
        if root_ts != thread or not thread < question_ts < decision_ts < ts:
            raise Review("안건, 질문, 사용자 결정과 인계의 Slack 순서를 확인해 주세요.")
        messages = {event["ts"]: event for event in self.slack.thread(thread, channel=channel) if fits(TS, event.get("ts"))}
        if not all(value in messages for value in (thread, question_ts, decision_ts, ts)):
            raise Uncertain("Slack 원문이 표시된 뒤 다시 확인합니다.")
        root, question, decision, original = (messages[value] for value in (thread, question_ts, decision_ts, ts))
        if (not self.trusted(original, binding) or original.get("thread_ts") != thread
                or metadata(original) != (REQUEST, data)):
            raise Review("Project_Lead가 올린 인계 원문과 일치하지 않습니다.")
        kind, question_data = metadata(question)
        question_text = question.get("text")
        if (not self.trusted(question, binding) or question.get("thread_ts") != thread or kind != QUESTION
                or not isinstance(question_data, dict)
                or question_data.get("schema") != "records.meeting.question/v1"
                or any(question_data.get(key) != expected for key, expected in {
                    "id": data["question_id"], "project_id": data["project_id"],
                    "agenda_id": data["agenda_id"], "thread_ts": thread}.items())
                or not line(question_data.get("question"), 1200)
                or not isinstance(question_text, str) or question_data["question"] not in question_text):
            raise Review("Project_Lead가 발행한 결정 질문의 원문을 확인해 주세요.")
        user = self.scope.slack["user_id"]
        lead_root = (self.approvals and self.trusted(root, binding)
                     and metadata(root)[0] == "lead_project_conversation_v1" and root.get("thread_ts") in (None, thread))
        if any(item.get("user") != user or item.get("bot_id") or slack_app(item) or item.get("edited")
               or item.get("hidden") or item.get("subtype") in {"bot_message", "message_changed"}
               for item in ((decision,) if lead_root else (root, decision))):
            raise Review("지정 사용자의 안건과 결정 원문을 확인해 주세요.")
        if decision.get("thread_ts") != thread or not isinstance(decision.get("text"), str):
            raise Review("결정 메시지가 안건과 같은 스레드에 있어야 합니다.")
        pattern = rf"결정\s+{re.escape(data['question_id'])}\s+(.+)"
        owner_text = decision["text"].strip()
        decision_text = unescape(owner_text)
        if lead_root:
            title = self.approvals.kickoff_title(data, root["metadata"], owner_text)
            if not line(title, 140):
                raise Review("착수 스레드와 사용자의 확정 답변을 승인된 원본에 연결할 수 없습니다.")
            decision_text = kickoff_decision_command(lead_control_text(decision_text, binding["lead_user_id"]),
                                                    data["question_id"], dict(question_options(question)))
        answer = re.fullmatch(pattern, decision_text, re.DOTALL)
        if not answer:
            raise Review("지정 사용자가 직접 확정한 Slack 답변을 확인해 주세요.")
        choice = answer.group(1)
        if choice.startswith("직접 "):
            confirmed = choice[3:].strip()
        else:
            matching = [value for option, value in question_options(question) if choice == option]
            confirmed = matching[0] if len(matching) == 1 else None
        if not confirmed or confirmed != unescape(data["decision_text"]).strip():
            raise Review("인계의 확정 내용과 Slack 사용자 답변이 다릅니다.")
        if not lead_root:
            root_text = root.get("text")
            if not isinstance(root_text, str) or not root_text.startswith("회의 "):
                raise Review("Slack 원문에서 회의 제목을 확인해 주세요.")
            title = unescape(root_text.split("\n", 1)[0]).removeprefix("회의 ").strip()
        if not line(title, 140):
            raise Review("Slack 원문에서 회의 제목을 확인해 주세요.")
        notes, requests, initial_requests, private_turns = [], {}, {}, set()
        chat_only_turn(root, private_turns)
        accepted = papers = None
        for stamp, message in sorted(messages.items()):
            if not thread < stamp < decision_ts or message.get("edited") or message.get("hidden"):
                continue
            kind, fields = metadata(message)
            if not isinstance(fields, dict) or message.get("thread_ts") != thread:
                continue
            text = message.get("text")
            if not isinstance(text, str):
                text = ""
            text = text.strip()
            if chat_only_turn(message, private_turns):
                continue
            request_key = (fields.get("role"), fields.get("request_id"))
            if kind in (ROLE_REQUEST, ROLE_REPLY):
                if (not all(isinstance(value, str) for value in request_key)
                        or any(fields.get(k) != data[k] for k in ("project_id", "agenda_id", "thread_ts"))):
                    continue
                if kind == ROLE_REQUEST:
                    if self.trusted(message, binding) and fields.get("sender_role") == "Project_Lead":
                        requests[request_key] = (stamp, fields)
                        if fields.get("paper_workflow") == 1 and fields.get("paper_phase") != "peers":
                            initial_requests[fields["role"], stamp] = fields
                    continue
            bot = message.get("bot_id")
            registered = self.scope.change_history.senders.get(bot) if self.scope.change_history else None
            member = registered or self.scope.senders.get(bot)
            if bot == self.slack.bot and message.get("user") == self.slack.user:
                member = Sender("Records_Coordinator", app_id=self.scope.slack["app_id"])
            if not text:
                continue
            if (member and (not member.app_id or member.app_id == slack_app(message))
                    and kind in {ROLE_REPLY, "agent_meeting_opinion_v1"}
                    and (approved.members is None or message.get("user") in approved.members)):
                if kind == ROLE_REPLY:
                    sent = requests.get(request_key)
                    if (fields["role"] != member.role or not sent or sent[1].get("recipient_app_id") != slack_app(message)):
                        continue
                    request_ts, request = sent
                    if accepted is None:
                        accepted = self.approvals.meeting_results(data["project_id"], channel, thread,
                            data["agenda_id"]) if self.approvals else {}
                    reply_url = permalink(channel, stamp)
                    verified = accepted.get((member.role, reply_url), {})
                    text = role_note(fields, request, text, verified, reply_url)
                    if request.get("paper_workflow") or fields.get("paper_workflow"):
                        team = self.scope.slack["team_id"]
                        if papers is None:
                            papers = self.documents.saved_papers(team, channel, thread) if self.documents else []
                        receipt = None
                        if self.documents and request.get("paper_phase") == "peers" and fields.get("peer_review_url"):
                            key = self.documents.identifier(team, channel, thread, request_ts, member.role)
                            receipt = self.documents.receipt(key)
                        text = formal_paper_note(member.role, fields, request, request_ts, verified, text,
                                                 papers, initial_requests, receipt)
                else:
                    stage = fields.get("stage", "opinion")
                    if fields.get("thread") != thread or stage not in (
                            "opinion", "result", "peer_review", "peer_incomplete", "peer_blocked"):
                        continue
                    if stage in ("peer_incomplete", "peer_blocked"):
                        text = "상호 검토 미완료 · " + text
                    elif stage == "peer_review":
                        if not member.app_id or not self.documents:
                            continue
                        group = fields.get("trigger")
                        assignment = messages.get(group) if fits(TS, group) else None
                        if (not assignment or assignment.get("edited") or assignment.get("hidden")
                                or (assignment.get("thread_ts") or assignment["ts"]) != thread):
                            continue
                        human = (assignment.get("user") == user and not assignment.get("bot_id") and not slack_app(assignment))
                        if not human and not self.trusted(assignment, binding):
                            continue
                        if papers is None:
                            papers = self.documents.saved_papers(self.scope.slack["team_id"], channel, thread)
                        text = peer_review_note(message, fields, role=member.role, thread=thread, papers=papers)
                        if not text:
                            continue
                author = member.role
            elif (message.get("user") == user and not slack_app(message) and not message.get("bot_id")
                  and not re.match(r"^(결정|보류|수정|재개)\s+Q-|^회의 (상태|종합)$", text.strip(" `*_"))):
                author = "사용자"
            else:
                continue
            notes.append(f"• {author} · {reader_text(text)}")
        return title, notes, {"confirmed": confirmed, "question": question_data["question"],
                       "decision_ts": decision_ts, "decision_url": data["decision_url"],
                       "question_url": data["question_url"]}

    def render(self, key, title, data, versions, notes):
        current = max(map(int, versions))
        latest = versions[str(current)]
        history = [f"• v{n} · {reader_text(entry['confirmed'])}"
                   for n, entry in sorted(versions.items(), key=lambda pair: int(pair[0]))]
        discussion = "\n\n의견과 근거\n" + "\n".join(reader_text(note) for note in notes) if notes else ""
        return (f"핵심 요약\n{reader_text(latest['question'])}{discussion}\n\n"
                f"확정 결정\nv{current} · {reader_text(latest['confirmed'])}\n\n결정 변경 이력\n"
                + "\n".join(history) + f"\n\n회의 원문\n{data['thread_url']}")

    def process(self, event):
        data = event["lead_record"]
        approved = self.authorization(data["project_id"])
        if not approved or digest(approved.binding) != event["binding"]:
            raise Review("회의 인계 승인 범위가 변경됐습니다.")
        binding = approved.binding
        key = f"RC-{binding['channel_id']}-{data['thread_ts']}"
        state = self.store.get("lead_meeting", key) or {"scope": digest([self.scope.version, binding]), "versions": {}}
        if state["scope"] != digest([self.scope.version, binding]):
            raise Review("기존 공식 회의록의 승인 범위를 확인해 주세요.")
        title, notes, decision = self.source(data, event["ts"], approved)
        version = str(data["decision_version"])
        prior = state["versions"].get(version)
        if prior and prior != decision:
            raise Review("같은 결정 버전에 다른 Slack 원문이 있습니다.")
        if any(other != version and entry["decision_ts"] == decision["decision_ts"]
               for other, entry in state["versions"].items()):
            raise Review("사용자 결정 원문이 이미 다른 버전에 기록됐습니다.")
        if state.get("attempted_update") or state.get("creating") or state.get("adding_managed"):
            # Finish the last attempted content before mixing a newly received version into it.
            save_managed_page(self.notion, key, state["title"], state["content"], state,
                              lambda: self.store.put("lead_meeting", key, state))
        state["versions"][version] = decision
        state["title"] = title
        if not prior and int(version) == max(map(int, state["versions"])):
            state["notes"] = notes
        state["content"] = self.render(key, title, data, state["versions"], state.get("notes", []))
        save_managed_page(self.notion, key, title, state["content"], state,
                          lambda: self.store.put("lead_meeting", key, state))
        if getattr(self.notion, "meeting_data_source_id", None):
            latest = max(state["versions"], key=int)
            summary = " ".join(reader_text(state["versions"][latest]["confirmed"]).split())
            if len(summary) > 160:
                summary = summary[:159].rstrip() + "…"
            fields = issued_meeting_numbers(self.number_registry, data["project_id"], data["agenda_id"])
            fields["한 줄 요약"] = f"v{latest} · {summary}"
            self.notion.sync_meeting_properties(state["page"], data["thread_url"], fields, state,
                                                lambda: self.store.put("lead_meeting", key, state))
        stamp = datetime.fromtimestamp(float(decision["decision_ts"]), KST).strftime("%Y-%m-%d %H:%M:%S")
        identifier = data["request_id"]
        values = [stamp, "Project_Lead", f"{title} · 결정 v{version} · {decision['confirmed']}",
                  "기록 완료", decision["decision_url"], identifier]
        row = self.store.get("decision_row", identifier) or {"scope": self.scope.version}
        if row["scope"] != self.scope.version:
            raise Review("변경 이력의 기존 Sheets 연결 범위를 확인해 주세요.")
        number, reconciled = self.sheets.locate(values, row.get("row"), self.store.minimum_sheet_row(self.scope.version))
        row["row"] = number
        self.store.put("decision_row", identifier, row)
        if not reconciled:
            number = self.sheets.write(number, values)
        row.update(row=number, completed=True)
        self.store.put("decision_row", identifier, row)
        self.receipt(data, state["title"], state["url"], number)

    def receipt(self, data, title, notion_url, row):
        channel, thread = data["channel_id"], data["thread_ts"]
        payload = {key: data[key] for key in ("project_id", "agenda_id", "request_id", "thread_ts", "question_id", "decision_version")}
        payload.update(role="Records_Coordinator", status="saved", notion_url=notion_url, sheet_row=row)
        key = data["request_id"]
        send = self.store.get("lead_receipt", key) or {}
        if send.get("sent"):
            return
        previous = next((message for message in self.slack.thread(thread, channel=channel)
                         if message.get("bot_id") == self.slack.bot and metadata(message) == (REPLY, payload)), None)
        if previous:
            send["sent"] = previous["ts"]
        elif send.get("attempted"):
            raise Uncertain("기록 확인 회신의 Slack 전송 결과를 다시 확인합니다.")
        else:
            send["attempted"] = True
            self.store.put("lead_receipt", key, send)
            try:
                response = self.slack.post(thread, f"[기록 완료] {title} · 결정 v{data['decision_version']}\n"
                                           f"Notion : {title_link(title, notion_url)}\nSheets : {row}행", key, channel=channel,
                                           wire={"event_type": REPLY, "event_payload": payload})
            except Uncertain:
                raise
            except RuntimeError:
                send["attempted"] = False
                self.store.put("lead_receipt", key, send)
                raise
            if response.get("channel") != channel or not fits(TS, response.get("ts")):
                raise Uncertain("기록 확인 회신의 채널과 시각을 다시 확인합니다.")
            send["sent"] = response["ts"]
        self.store.put("lead_receipt", key, send)
