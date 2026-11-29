"""Handle authenticated Project_Lead requests in explicitly approved Slack channels."""

import json
import logging
import sqlite3
from contextlib import closing
from functools import partial
from hashlib import sha256
from pathlib import Path
import re
import time

from slack_sdk.errors import SlackApiError

from Agent.Common.formal_meeting_papers import opinion_document, unversioned_paper, valid_request, verify_shared_papers
from Agent.Common.meeting_documents import MeetingDocuments
from Agent.Common.meeting_material import MissingMaterial
from Agent.Common.meeting_peer_review import compare_papers
from Agent.Common.mention_meeting import room, scope_stamp, structured
from Agent.Common.slack_reply import slack_reply, title_link
from Agent.Position_Analyst.codex_model import AnalysisError
from Agent.Project_Lead.meeting_protocol import (
    CHANNEL, KEY, ROLE_REPLY, ROLE_REQUEST, TS, USER, MeetingInput, is_text, meta, metadata, pre_read_spec,
)

from Agent.Project_Coach.storage import encode


RESULT_FIELDS = ("conclusion", "evidence", "disagreement", "impact")
REQUEST_FIELDS = ("project_id", "agenda_id", "request_id", "thread_ts")


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def app_id(event):
    profile = event.get("bot_profile")
    return event.get("app_id") or (profile.get("app_id") if isinstance(profile, dict) else None)


class MeetingReceiver:
    def __init__(self, store, client, scope, reviewer, config, *, role="Project_Coach", logger=None,
                 documents=None, audience=room, project_store=None, executable=None):
        self.store, self.client, self.scope, self.reviewer = store, client, scope, reviewer
        self.role = role
        self._documents, self.audience = documents, audience
        self.project_store = Path(project_store) if project_store is not None else None
        self.executable = executable or getattr(reviewer, "binary", None)
        self.next_recovery = 0.0
        self.log = logger if logger is not None else logging.getLogger("project_coach")
        # Retain the Coach table and its history when sharing the receiver.
        self.table = "coach_meeting_requests" if role == "Project_Coach" else "meeting_requests"
        self.lead = {key: config.get(key) for key in ("app_id", "bot_id", "bot_user_id")}
        self.projects = config.get("projects", {})
        if not isinstance(self.projects, dict) or any(not matches(KEY, key) or not matches(CHANNEL, channel)
                                                     for key, channel in self.projects.items()):
            raise ValueError("회의 요청을 받을 프로젝트 ID와 승인된 비공개 채널 ID를 확인하세요.")
        if (not matches(r"A[A-Z0-9]+", self.lead["app_id"]) or not matches(r"B[A-Z0-9]+", self.lead["bot_id"])
                or not matches(USER, self.lead["bot_user_id"]) or scope["channel_id"] in self.projects.values()
                or len(set(self.projects.values())) != len(self.projects)):
            raise ValueError("회의 요청의 Project_Lead 봇 신원과 승인된 프로젝트 채널을 확인하세요.")
        with self.store.db() as db:
            db.execute(f"""CREATE TABLE IF NOT EXISTS {self.table} (
                       project TEXT NOT NULL, request_id TEXT NOT NULL, channel TEXT NOT NULL,
                       thread TEXT NOT NULL, message_ts TEXT NOT NULL, body TEXT NOT NULL,
                       state TEXT NOT NULL DEFAULT 'queued', due REAL NOT NULL DEFAULT 0,
                       response TEXT, reply_ts TEXT, PRIMARY KEY(project, request_id))""")
            if project_store is not None and "start_notice" not in {
                    field[1] for field in db.execute(f"PRAGMA table_info({self.table})")}:
                db.execute(f"ALTER TABLE {self.table} ADD COLUMN start_notice TEXT NOT NULL DEFAULT ''")
            if project_store is not None and self.role == "Application_Writer":
                db.execute("""CREATE TABLE IF NOT EXISTS project_writer_reviews (
                    project TEXT NOT NULL, request_id TEXT NOT NULL, scope TEXT NOT NULL, basis TEXT NOT NULL,
                    phase TEXT NOT NULL, paper TEXT NOT NULL, PRIMARY KEY(project,request_id))""")
            db.execute(f"UPDATE {self.table} SET state='queued' WHERE state='reading'")
            db.execute(f"UPDATE {self.table} SET state='waiting_paper' WHERE state='checking_paper'")
            db.execute(f"UPDATE {self.table} SET state='unknown' WHERE state='sending'")

    def trusted(self, event):
        return ((app_id(event), event.get("bot_id")) == (self.lead["app_id"], self.lead["bot_id"])
                and event.get("user") in (None, self.lead["bot_user_id"]))

    def project_assignment(self, channel, ts, data, *, reconcile=False):
        """Resolve the owner-approved assignment from the Lead's private durable state."""
        if not self.project_store or not self.project_store.is_file():
            return None
        with closing(sqlite3.connect(self.project_store.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("""SELECT p.body, m.body, o.metadata, o.state, o.slack_ts
                FROM lead_projects p JOIN lead_meetings m ON m.channel=p.channel
                JOIN lead_outbox o ON o.channel=m.channel AND o.thread=m.thread
                WHERE p.team=? AND p.project=? AND p.channel=? AND p.phase='ready'
                  AND m.id=? AND m.thread=? AND o.delivery=?""",
                (self.scope["team_id"], data["project_id"], channel, data["agenda_id"], data["thread_ts"], data["request_id"])).fetchone()
        if not row or not row[2]:
            return None
        project, meeting, message = (json.loads(item) for item in row[:3])
        owner = self.scope["user_id"]
        identity = project.get("verified", {}).get(self.role, {})
        audience = self.paper_audience(channel)
        if not audience or set(audience[1]) != set(project.get("active_users", ())):
            return None
        expected = {**project.get("verified", {}), "Project_Lead": self.lead}
        if any(role not in expected or any(expected[role].get(k) != value for k, value in member.items())
               for role, member in audience[0].items()):
            return None
        if "work_action" in data:
            action = meeting.get("work_actions", {}).get(data["request_id"], {})
            if (data["work_action"] not in {"revise_paper", "continue_draft"}
                    or data["work_action"] == "continue_draft" and self.role != "Application_Writer"
                    or (action.get("role"), action.get("action"), action.get("owner_ts")) !=
                       (self.role, data["work_action"], data.get("owner_ts"))
                    or not matches(TS, action.get("owner_ts")) or not data["thread_ts"] < action["owner_ts"] < ts
                    or not is_text(action.get("instruction"), 6000)
                    or action.get("source_refs") != meeting.get("source_refs")
                    or action.get("draft_folder") != meeting.get("draft_folder")
                    or action.get("question_id") != (meeting.get("question") or {}).get("id")
                    or (not reconcile and action.get("state") != "queued")):
                return None
        elif (meeting.get("requests", {}).get(self.role, {}).get("id") != data["request_id"]
              or not reconcile and meeting.get("stage") not in {"roles", "followup"}):
            return None
        if (project.get("owner") != owner or owner not in project.get("active_users", ())
                or self.role not in project.get("roles", ()) or identity.get("app_id") != self.scope["app_id"]
                or identity.get("bot_user_id") != self.scope["bot_user_id"]
                or meeting.get("project") != data["project_id"] or meeting.get("project_work") != 1
                or metadata({"metadata": message}) != (ROLE_REQUEST, data)
                or row[3] not in {"pending", "sending", "unknown", "sent"}
                or (row[3] == "sent" and row[4] != ts)):
            return None
        return meeting, row[3]

    def recover_project_request(self):
        """A restarted worker can catch an assignment posted while its socket was offline."""
        if not self.project_store or time.monotonic() < self.next_recovery or not self.project_store.is_file():
            return False
        self.next_recovery = time.monotonic() + 30
        with closing(sqlite3.connect(self.project_store.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='lead_outbox'").fetchone():
                return False
            rows = db.execute("""SELECT o.channel,o.thread,o.slack_ts,o.metadata FROM lead_meetings m
                JOIN lead_projects p ON p.channel=m.channel JOIN lead_outbox o ON o.channel=m.channel AND o.thread=m.thread
                WHERE p.team=? AND p.phase='ready' AND json_extract(m.body,'$.project_work')=1
                  AND o.state='sent' AND json_extract(o.metadata,'$.event_type')=?
                  AND ((json_extract(m.body,'$.stage') IN ('roles','followup') AND o.delivery=json_extract(m.body,?))
                       OR EXISTS(SELECT 1 FROM json_each(m.body,'$.work_actions') a WHERE a.key=o.delivery
                                 AND json_extract(a.value,'$.state')='queued' AND json_extract(a.value,'$.role')=?))
                  AND json_extract(o.metadata,'$.event_payload.recipient_app_id')=?""",
                (self.scope["team_id"], ROLE_REQUEST, f"$.requests.{self.role}.id", self.role, self.scope["app_id"])).fetchall()
        for channel, thread, ts, raw in rows:
            data = json.loads(raw)["event_payload"]
            with self.store.db() as db:
                seen = db.execute(f"SELECT 1 FROM {self.table} WHERE project=? AND request_id=?",
                                  (data["project_id"], data["request_id"])).fetchone()
            if seen or not ts or not self.project_assignment(channel, ts, data):
                continue
            page = self.client.conversations_replies(channel=channel, ts=thread, oldest=ts, latest=ts,
                                                     inclusive=True, include_all_metadata=True, limit=15)
            for message in page["messages"]:
                if message.get("ts") != ts or message.get("edited") or metadata(message) != (ROLE_REQUEST, data):
                    continue
                if self.receive({"type": "event_callback", "team_id": self.scope["team_id"],
                                 "api_app_id": self.scope["app_id"], "event": {**message, "channel": channel}}):
                    return True
        return False

    def receive(self, payload):
        if (payload.get("type"), payload.get("team_id"), payload.get("api_app_id")) != (
                "event_callback", self.scope["team_id"], self.scope["app_id"]):
            return False
        event = payload.get("event")
        if not isinstance(event, dict) or event.get("hidden"):
            return False
        kind, data = metadata(event)
        if kind != ROLE_REQUEST or (data.get("role"), data.get("sender_role"), data.get("recipient_app_id")) != (
                self.role, "Project_Lead", self.scope["app_id"]):
            return False
        if (self.project_store is not None) != (type(data.get("project_work")) is int and data["project_work"] == 1):
            return False
        if self.project_store and (not valid_request(data) or data.get("paper_phase", "papers") != "papers"):
            return False
        if "paper_workflow" in data and not valid_request(data):
            return False
        thread = data.get("thread_ts")
        if event.get("type") == "message_metadata_posted" and event.get("team_id") == self.scope["team_id"]:
            if (app_id(event) != self.lead["app_id"] or event.get("bot_id") not in (None, self.lead["bot_id"])
                    or event.get("user_id") not in (None, self.lead["bot_user_id"])):
                return False
            channel, ts = event.get("channel_id"), event.get("message_ts")
        elif event.get("type") == "message" and event.get("subtype") in {None, "bot_message", "thread_broadcast"}:
            channel, ts = event.get("channel"), event.get("ts")
            if event.get("thread_ts") != thread or not self.trusted(event):
                return False
        else:
            return False
        project, request = data.get("project_id"), data.get("request_id")
        if (not matches(KEY, project) or not matches(KEY, request) or not matches(CHANNEL, channel)
                or not matches(TS, thread) or not matches(TS, ts)
                or ts <= thread or data.get("agenda_id") != f"M-{channel}-{thread.replace('.', '')}"
                or not all(is_text(data.get(key), 1500) for key in ("question", "constraints", "expected"))):
            return False
        if self.project_store:
            if not self.project_assignment(channel, ts, data):
                return False
        elif self.projects.get(project) != channel:
            return False
        with self.store.db() as db:
            db.execute(f"INSERT OR IGNORE INTO {self.table}(project, request_id, channel, thread, message_ts, body) "
                       "VALUES (?,?,?,?,?,?)", (project, request, channel, thread, ts, encode(data)))
        return True

    def approved_channel(self, channel, audience=None):
        info = self.client.conversations_info(channel=channel)["channel"]
        if (info.get("id") != channel or not info.get("is_private")
                or any(info.get(key) for key in ("is_archived", "is_shared", "is_ext_shared", "is_org_shared"))):
            return False
        expected = {self.scope["bot_user_id"], self.scope["user_id"], self.lead["bot_user_id"]}
        allowed = ({item["bot_user_id"] for item in audience[0].values()} | set(audience[1])
                   if audience else None)
        cursor = None
        while True:
            page = self.client.conversations_members(channel=channel, cursor=cursor, limit=200)
            if allowed is not None and set(page["members"]) - allowed:
                return False
            expected.difference_update(page["members"])
            cursor = page.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                break
        return not expected

    def original_request(self, row, data):
        ts = row["message_ts"]
        found = self.client.conversations_replies(channel=row["channel"], ts=row["thread"], oldest=ts, latest=ts,
                                                  inclusive=True, include_all_metadata=True, limit=15)
        return any(message.get("ts") == ts and message.get("thread_ts") == row["thread"]
                   and not message.get("hidden") and not message.get("edited")
                   and self.trusted(message) and metadata(message) == (ROLE_REQUEST, data)
                   for message in found["messages"])

    def notify_project_start(self, row):
        with self.store.db() as db:
            fresh = db.execute(f"UPDATE {self.table} SET start_notice='sending' WHERE project=? AND request_id=? "
                               "AND state='reading' AND start_notice=''", (row['project'], row['request_id'])).rowcount
        if not fresh:
            return
        try:
            # A missing acknowledgement must never repeat the work or keep it from starting.
            action = json.loads(row["body"]).get("work_action")
            activity = {"continue_draft": "채택된 자료로 기존 Google Docs 검토본을 다듬고, 확인한 결과를 공유하겠습니다.",
                        "revise_paper": "수정 의견을 기존 역할 Notion 문서에 반영하고 같은 문서의 링크를 공유하겠습니다."}
            message = self.client.chat_postMessage(channel=row['channel'], thread_ts=row['thread'],
                text=f"*[접수] {self.role}*\n" + activity.get(action, "지정된 원본을 확인하고 맡은 검토 결과를 이 스레드에 공유하겠습니다."),
                unfurl_links=False, unfurl_media=False,
                metadata=meta("agent_project_work_received_v1", role=self.role, request_id=row['request_id']))
            state = 'sent' if message.get('ts') else 'unknown'
        except Exception as error:
            self.log.warning("프로젝트 접수 알림 발신 미확인 (%s)", type(error).__name__)
            state = 'unknown'
        with self.store.db() as db:
            db.execute(f"UPDATE {self.table} SET start_notice=? WHERE project=? AND request_id=?",
                       (state, row['project'], row['request_id']))

    def review(self, data):
        source = data.get("pre_read")
        if not isinstance(source, dict):
            raise AnalysisError("Notion 페이지와 자료 버전이 필요합니다.")
        try:
            if pre_read_spec(f"{source['url']} | {source['version']}") != source:
                raise AnalysisError("Notion 페이지 식별자와 자료 버전이 일치하지 않습니다.")
        except (KeyError, MeetingInput) as error:
            raise AnalysisError("Notion 페이지와 자료 버전의 형식을 확인해 주세요.") from error
        version = source["version"]
        body = self.reviewer.fetch_pre_read(source["page_id"])
        if not re.search(rf"(?m)^\s*자료 버전\s*[·:]\s*{re.escape(version)}[ \t]*$", body):
            raise AnalysisError("Notion 본문에서 요청한 자료 버전을 확인할 수 없습니다.")
        review = self.reviewer.review_meeting(data, body)
        quote = review.get("quote", "")
        if (not is_text(quote, 500) or len(quote.strip()) < 8 or quote.strip() not in body
                or quote.strip().startswith("자료 버전") or not all(is_text(review.get(key), 1000) for key in RESULT_FIELDS)):
            raise AnalysisError("검토 의견과 일치하는 Notion 근거를 확인할 수 없습니다.")
        fields = {key: review[key].strip() for key in RESULT_FIELDS}
        receipt = meta(ROLE_REPLY, role=self.role, **{key: data[key] for key in REQUEST_FIELDS}, **fields,
                       pre_read_version=version, pre_read_quote=quote.strip())
        if len(encode(receipt).encode("utf-8")) > 3000:
            raise AnalysisError("검토 의견이 회의 회신의 전송 범위를 초과했습니다.")
        label = "실행안" if self.role == "Project_Coach" else "검토 의견"
        return {"text": f"{self.role} · 자료 {version}\n{label} · {fields['conclusion']}\n"
                        f"근거 · {quote.strip()}\n이견 · {fields['disagreement']}\n영향 · {fields['impact']}",
                "metadata": receipt}

    @property
    def documents(self):
        if self._documents is None:
            self._documents = MeetingDocuments()
        return self._documents

    def thread_messages(self, row):
        cursor = None
        while True:
            page = self.client.conversations_replies(channel=row["channel"], ts=row["thread"],
                                                       include_all_metadata=True, limit=100, cursor=cursor)
            yield from page["messages"]
            next_cursor = page.get("response_metadata", {}).get("next_cursor")
            if not next_cursor:
                break
            if next_cursor == cursor:
                raise RuntimeError("같은 회의 스레드의 다음 회신을 읽지 못했습니다.")
            cursor = next_cursor

    def bound_writer_draft(self, row, data, meeting, refs, runtime):
        from Agent.Common.project_draft import FOLDER, METADATA_FIELDS, NATIVE, _call, verified_draft
        folder = meeting.get("draft_folder")
        if self.role != "Application_Writer" or not folder:
            return None
        agenda = "M-" + row["channel"] + "-" + row["thread"].replace(".", "")
        if (data["agenda_id"] != agenda or data["thread_ts"] != row["thread"]
                or meeting["project"] != row["project"] or data["project_id"] != row["project"]):
            raise MissingMaterial("검토본을 만든 프로젝트와 안건 스레드가 일치하는지 확인해 주세요.")
        draft = verified_draft(runtime, agenda + ":" + self.role, folder)
        if not draft:
            return None
        destination = FOLDER.fullmatch(folder)
        if folder not in refs or not destination:
            raise MissingMaterial("검토본 작성에 승인한 폴더가 이 프로젝트의 원래 자료 목록에 없습니다.")
        if draft["title"] != data["project_name"][:105].strip() + " — 검토본":
            raise MissingMaterial("검증 기록의 검토본과 이 프로젝트의 이름이 다릅니다.")
        # verified_draft returns only canonical URLs for this role's own checked document IDs.
        identifier = draft["url"].split("/")[-2]
        location = _call("get_file_metadata", {"fileId": identifier, "fields": METADATA_FIELDS}, runtime, self.executable)
        if (location.get("id") != identifier or location.get("title") != draft["title"]
                or location.get("mime_type") != NATIVE or location.get("parent_ids") != [destination[1]]
                or location.get("trashed") or location.get("is_trashed")):
            raise MissingMaterial("검증된 검토본의 실제 문서·이름·저장 위치를 확인해 주세요.")
        return draft

    def read_writer_draft(self, draft, runtime):
        from Agent.Common.project_draft import _read_form
        from Agent.Common.project_sources import _item
        identifier = draft["url"].split("/")[-2]
        paragraphs, revision = _read_form(identifier, runtime, self.executable)
        text = "\n".join(paragraphs[i][0] for i in sorted(paragraphs) if i not in paragraphs.read_only)
        source = _item(draft["title"], "drive", draft["url"], text)
        if not revision or not source["text"]:
            raise MissingMaterial("검증된 Google Docs 검토본의 공유 가능한 본문을 확인해야 합니다.")
        return source

    def project_material(self, row, meeting, data, *, resume_initial=False):
        from Agent.Common.project_sources import read_project_sources
        refs = meeting.get("source_refs")
        if not isinstance(refs, list) or not refs or not all(isinstance(ref, str) for ref in refs):
            raise MissingMaterial("지정된 자료 위치가 저장되지 않았습니다. 리드에게 기존 원본의 위치를 연결해 달라고 알려 주세요.")
        refs = list(refs)
        task = meeting["tasks"][self.role]
        dependencies = task.get("depends", [])
        dependency_urls = []
        saved = self.documents.saved_papers(self.scope["team_id"], row["channel"], row["thread"]) if dependencies else []
        for dependency in dependencies:
            result = meeting["results"].get(dependency, {})
            url = result.get("paper_url")
            if not url or not any(p["role"] == dependency and p["url"] == url
                                  and p["ts"] == result.get("request_ts") for p in saved):
                raise MissingMaterial("선행 역할의 원본 문서 저장 결과를 확인해야 합니다. 리드가 같은 안건에서 연결할 수 있습니다.")
            dependency_urls.append(url)
        runtime = Path(self.store.path).parent
        draft = self.bound_writer_draft(row, data, meeting, refs, runtime)
        final = bool(draft and len(dependency_urls) == 1 and not resume_initial)
        refs = list(dict.fromkeys([*dependency_urls, *refs]))
        own_output = (meeting["draft_folder"], draft["url"].split("/")[-2]) if resume_initial and draft else None
        entries = read_project_sources(dependency_urls if final else refs, runtime=runtime, executable=self.executable,
                                       verified_folder_output=own_output)
        if final:
            dependency_body = [item for item in entries if item.get("kind") == "notion"
                               and dependency_urls[0] in (item.get("url"), item.get("source_ref"))]
            if len(dependency_body) != 1 or not dependency_body[0].get("text", "").strip():
                raise MissingMaterial("최종 확인에 필요한 선행 담당자의 Notion 원문을 읽을 수 없습니다.")
            entries = [dependency_body[0], self.read_writer_draft(draft, runtime)]
        readable = [entry for entry in entries if entry.get("text", "").strip()]
        unavailable = [entry for entry in entries if not entry.get("text", "").strip()]
        if not readable:
            raise MissingMaterial("지정된 원본의 본문을 읽지 못했습니다. 기존 경로와 연결 계정의 읽기 권한을 확인해 주세요.")
        for url in dependency_urls:
            if not any(url in (entry.get("url"), entry.get("source_ref"))
                       for entry in readable):
                raise MissingMaterial("선행 역할의 Notion 본문을 읽을 수 없습니다. 해당 페이지의 읽기 권한을 확인해 주세요.")
        return refs, readable, unavailable, draft, final

    def writer_checkpoint(self, row, data, meeting, audience):
        if self.role != "Application_Writer" or not meeting.get("draft_folder"):
            return "", None
        task = meeting["tasks"][self.role]
        dependencies = {role: meeting["results"].get(role) for role in task.get("depends", [])}
        binding = [self.scope["team_id"], self.scope["user_id"], self.scope["app_id"], self.role, scope_stamp(*audience),
                   row["project"], row["channel"], row["thread"], row["message_ts"], data, task,
                   meeting["draft_folder"], meeting.get("source_refs"), dependencies]
        scope = sha256(encode(binding).encode()).hexdigest()
        with self.store.db() as db:
            saved = db.execute("SELECT basis,phase,paper FROM project_writer_reviews "
                               "WHERE project=? AND request_id=? AND scope=?",
                               (row["project"], row["request_id"], scope)).fetchone()
        return scope, saved

    def prepare_paper(self, row, data, audience, meeting=None):
        work = Path(self.store.path).parent
        executable = self.executable
        generate = partial(structured, runtime=work, executable=executable)
        if meeting is not None and "work_action" in data:
            return self.prepare_owner_action(row, data, audience, meeting, generate)
        if meeting is not None:
            scope, saved = self.writer_checkpoint(row, data, meeting, audience)
            refs, sources, unavailable, draft, final = self.project_material(
                row, meeting, data, resume_initial=bool(saved and saved["phase"] == "initial"))
            review = data
            brief = meeting["tasks"][self.role].get("owner_brief", "")
            if final:
                review = {**data, "question": "선행 검토 문서의 판단이 완성된 지원서에 어떻게 반영됐고, 사용자가 확인할 부분은 무엇인가요?",
                          "sources": "선행 담당자의 Notion 문서와 검증된 Google Docs 검토본",
                          "expected": "두 문서에서 대조한 결과와 사용자가 확인할 사항",
                          "constraints": "이번에 다시 읽은 두 본문의 근거만 사용한다."}
                brief = "원래 전체 자료를 이번에 다시 검토했다고 쓰지 않는다. 최종 제출은 사용자 판단에 맡긴다."
            phase = "final" if final else "initial"
            basis = sha256(encode([phase, refs, sources, unavailable]).encode()).hexdigest() if scope else ""
            if saved and saved["basis"] == basis and saved["phase"] == phase:
                doc, fields = json.loads(saved["paper"])
            else:
                doc, fields = unversioned_paper(self.role, review, row["channel"], work, executable, generate,
                                                 project_sources=sources, owner_brief=brief)
                if saved and saved["phase"] == "initial" and draft and not final:
                    raise MissingMaterial("작성 이후 원본 내용이 바뀌었습니다. 기존 검토본이 변경된 근거를 반영하는지 새로 확인해야 합니다.")
                if scope:
                    with self.store.db() as db:
                        db.execute("INSERT OR REPLACE INTO project_writer_reviews VALUES(?,?,?,?,?,?)",
                                   (row["project"], row["request_id"], scope, basis, phase, encode([doc, fields])))
            if final:
                doc["body"] += "\n\n이번 최종 확인 범위\n선행 담당자의 Notion 문서와 완성된 Google Docs 검토본을 대조했습니다."
            if unavailable:
                doc["body"] += "\n\n본문을 확인하지 못한 자료\n" + "\n".join(
                    f"{item['name']} — {item.get('unavailable') or '읽기 상태 확인 필요'}" for item in unavailable)
                fields["evidence"] += f" 본문을 확인하지 못한 자료 {len(unavailable)}건은 문서에 표시했습니다."
            excerpts = [item['name'] for item in sources if item.get('excerpt')]
            if excerpts:
                doc['body'] += "\n\n본문 일부를 읽은 자료\n" + "\n".join(excerpts)
            reply = {"text": f"*[검토 결과] {self.role}*\n{doc['summary']}", "metadata": meta(
                ROLE_REPLY, role=self.role, project_work=1, work_status="ready",
                **{k: data[k] for k in REQUEST_FIELDS}, **fields)}
            if unavailable or doc["missing"]:
                reply["text"] += "\n추가 확인이 필요한 항목은 역할 문서에 표시했습니다."
            if self.role == "Application_Writer" and meeting.get("draft_folder"):
                from Agent.Common.project_draft import create_review_draft
                if not draft:
                    draft = create_review_draft(folder=meeting["draft_folder"], refs=refs, sources=sources,
                                                project_name=data["project_name"], assignment=data["agenda_id"] + ":Application_Writer",
                                                runtime=work, executable=executable)
                draft_link = title_link(draft["title"], draft["url"])
                reply["text"] += "\n검토용 Google Docs · " + draft_link
                reply["metadata"]["event_payload"]["draft_url"] = draft["url"]
                doc["body"] += "\n\n검토용 Google Docs\n" + draft_link
        elif data.get("paper_phase") != "peers":
            if data.get("pre_read"):
                reply = self.review(data)
                doc = opinion_document(data, reply["metadata"]["event_payload"])
            else:
                doc, fields = unversioned_paper(self.role, data, row["channel"], work, executable, generate)
                reply = {"text": f"*[검토 의견] {self.role}*\n{doc['summary']}",
                         "metadata": meta(ROLE_REPLY, role=self.role, **{k: data[k] for k in REQUEST_FIELDS}, **fields)}
        else:
            roster = audience[0]
            saved = self.documents.saved_papers(self.scope["team_id"], row["channel"], row["thread"])
            papers, own = verify_shared_papers(self.role, data, saved, self.thread_messages(row),
                                               roster, self.trusted, row["message_ts"])
            details = {}
            comparison = compare_papers(self.role, papers, data["agenda_title"], work, executable, generate,
                                        details=details)
            assessment = details["assessment"]
            others = sorted(papers.keys() - {self.role})
            checked = details["evidence"]
            fields = {**{k: data[k] for k in REQUEST_FIELDS}, "role": self.role, "conclusion": assessment[:180],
                      "evidence": "\n".join(f"{author} · {checked[author][0]}" for author in others)[:200],
                      "disagreement": assessment[:150],
                      "impact": "\n".join(f"{author} · {checked[author][1]}" for author in others)[:200],
                      "paper_url": papers[self.role]["url"], "peer_roles": others}
            for k in ("pre_read_version", "pre_read_quote"):
                if k in own:
                    fields[k] = own[k]
            reply = {"metadata": meta(ROLE_REPLY, **fields), "text": comparison}
            doc = {"kind": "peer_review", "topic": data["agenda_title"], "heading": "동료 자료 상호 검토",
                   "summary": assessment, "body": comparison, "missing": ""}
        reply["metadata"]["event_payload"].update(paper_workflow=1,
                                                 paper_phase=data.get("paper_phase", "papers"))
        return {"reply": reply, "document": doc, "stamp": scope_stamp(*audience)}

    def prepare_owner_action(self, row, data, audience, meeting, generate):
        from Agent.Common.project_sources import read_project_sources
        from Agent.Common.project_draft_revision import continue_review_draft
        from Agent.Project_Lead.meeting_protocol import lead_control_text
        action = meeting["work_actions"][data["request_id"]]
        author = self.scope["user_id"]
        owner_ts = action["owner_ts"]
        user_messages = self.client.conversations_replies(channel=row["channel"], ts=row["thread"], oldest=owner_ts,
                                                           latest=owner_ts, inclusive=True, limit=15)["messages"]
        if not any(m.get("user") == author and m.get("ts") == owner_ts and m.get("thread_ts") == row["thread"]
                   and not any(m.get(k) for k in ("bot_id", "app_id", "edited", "hidden"))
                   and m.get("subtype") in (None, "thread_broadcast")
                   and action["instruction"] in (m.get("text", "").strip(),
                                                 lead_control_text(m.get("text", ""), self.lead["bot_user_id"]))
                   for m in user_messages):
            raise MissingMaterial("이 스레드의 지정 사용자 원문에서 같은 수정·작성 요청을 확인할 수 없습니다.")
        work = Path(self.store.path).parent
        own = meeting.get("paper_results", {}).get(self.role) or meeting["results"].get(self.role, {})
        paper_url = action.get("paper_url")
        papers = self.documents.saved_papers(self.scope["team_id"], row["channel"], row["thread"])
        if not paper_url or not any(p["role"] == self.role and p["url"] == paper_url and p["ts"] == own.get("request_ts")
                                    for p in papers):
            raise MissingMaterial("이 역할이 같은 안건에서 작성한 원래 Notion 문서를 확인해야 합니다.")
        own_sources = read_project_sources([paper_url], runtime=work, executable=self.executable)
        own_body = [s for s in own_sources if s.get("kind") == "notion" and s.get("text", "").strip()
                    and paper_url in (s.get("url"), s.get("source_ref"))]
        if len(own_body) != 1:
            raise MissingMaterial("수정 대상 역할 문서의 실제 본문을 확인해야 합니다.")
        stamp = scope_stamp(*audience)
        fields = {k: data[k] for k in (*REQUEST_FIELDS, "work_action", "owner_ts")}
        fields.update(role=self.role, project_work=1, work_status="ready", paper_workflow=1, paper_phase="papers")
        if data["work_action"] == "revise_paper":
            brief = ("기존 문서의 사실·근거·제약을 보존하며 아래 사용자 요청을 해당 역할의 기존 문서에 반영한다.\n"
                     + action["instruction"])
            doc, findings = unversioned_paper(self.role, data, row["channel"], work, self.executable, generate,
                                             project_sources=own_body, owner_brief=brief)
            doc.update(revises_url=paper_url, revision_instruction=action["instruction"])
            reply = {"text": f"*[문서 수정] {self.role}*\n{doc['summary']}", "metadata": meta(ROLE_REPLY, **fields, **findings)}
            return {"reply": reply, "document": doc, "stamp": stamp}
        _, sources, _, draft, _ = self.project_material(row, meeting, data, resume_initial=True)
        if not draft or draft["url"] != action.get("document_url"):
            raise MissingMaterial("채택한 자료와 연결된 기존 검토본이 달라서 편집을 보류했습니다.")
        instruction = action["instruction"]
        primary = action.get("primary_source_ref")
        if primary:
            from Agent.Common.project_sources import MAX_BYTES, ROOT, SourceProblem, _local
            if (action.get("source_authority") != "operator_amendment" or primary not in action["source_refs"]
                    or Path(primary).suffix.lower() != ".pdf" or primary.startswith("https://")):
                raise MissingMaterial("새 주자료가 이 안건의 지정된 로컬 PDF 범위에 없습니다.")
            try:
                candidate = _local(primary, ROOT)
            except (OSError, SourceProblem) as error:
                raise MissingMaterial("지정된 주자료 PDF의 프로젝트 위치를 확인할 수 없습니다.") from error
            def original_pdf():
                try:
                    with candidate.open("rb") as stream:
                        content = stream.read(MAX_BYTES + 1)
                except OSError:
                    return False
                return len(content) <= MAX_BYTES and sha256(content).hexdigest() == action.get("primary_source_sha256")
            if not original_pdf():
                raise MissingMaterial("지정된 주자료 PDF와 승인된 파일 버전이 일치하지 않습니다.")
            focus = read_project_sources([primary], runtime=work, executable=self.executable)
            if len(focus) != 1 or not focus[0].get("text", "").strip() or not original_pdf():
                raise MissingMaterial("지정된 주자료 PDF의 본문을 읽지 못했습니다.")
            sources = [dict(focus[0], primary=True), *[s for s in sources if s.get("name") != focus[0]["name"]]]
        def authorize_write():
            current = self.project_assignment(row["channel"], row["message_ts"], data)
            if (not current or current[1] != "sent"
                    or current[0].get("work_actions", {}).get(data["request_id"]) != action
                    or not self.approved_channel(row["channel"], audience) or not self.original_request(row, data)
                    or self.bound_writer_draft(row, data, current[0], current[0]["source_refs"], work) != draft):
                raise MissingMaterial("작성 준비 중 사용자 지시·자료·검토본 또는 채널 범위가 바뀌어 쓰기를 보류했습니다.")
        result = continue_review_draft(assignment=data["agenda_id"] + ":" + self.role, request_id=data["request_id"],
                                       folder=meeting["draft_folder"], draft=draft, instruction=instruction,
                                       sources=[*sources, *own_body], runtime=work,
                                       executable=self.executable, generate=generate, authorize_write=authorize_write)
        fields.update(paper_url=paper_url, draft_url=result["url"], draft_revision=result["revision"],
                      conclusion="채택한 자료로 기존 검토본의 서술형 문장을 수정했습니다.",
                      evidence="회사 양식의 같은 문서에서 수정 후 버전과 변경한 문장을 다시 확인했습니다.",
                      disagreement="최종 제출은 사용자의 판단에 따릅니다.", impact="기존 검토본에서 바로 확인할 수 있습니다.")
        reply = {"text": f"*[작성 결과] {self.role}*\n{fields['conclusion']}\n"
                 + title_link(result["title"], result["url"]) + " · " + title_link("검토 근거", paper_url),
                 "metadata": meta(ROLE_REPLY, **fields), "_audience": stamp}
        return {"verified_reply": reply}

    def attach_receipt(self, row, data, receipt):
        if receipt["state"] == "blocked":
            raise MissingMaterial("역할 문서 저장에 확인이 필요합니다. " + receipt["error"])
        bundle = json.loads(row["response"])
        reply = bundle["reply"]
        reply["_audience"] = bundle["stamp"]
        fields = reply["metadata"]["event_payload"]
        peer = data.get("paper_phase") == "peers"
        fields["peer_review_url" if peer else "paper_url"] = receipt["url"]
        if len(encode(reply["metadata"]).encode("utf-8")) > 3000:
            raise MissingMaterial("상호 검토 결과가 Slack 회신 범위를 넘었습니다. 자료 범위를 좁혀 주세요.")
        reply["text"] += "\n" + title_link(receipt["title"], receipt["url"])
        return reply

    def paper_audience(self, channel):
        audience = self.audience(self.scope["team_id"], self.scope["user_id"], channel)
        if audience:
            role = audience[0].get(self.role, {})
            lead = audience[0].get("Project_Lead", {})
            if (all(lead.get(k) == v for k, v in self.lead.items()) and role.get("app_id") == self.scope["app_id"]
                    and role.get("bot_user_id") == self.scope["bot_user_id"] and role.get("bot_id")):
                return audience
        return None

    def published_reply(self, row, audience):
        expected = json.loads(row["response"])["metadata"]
        identity = audience[0][self.role]
        hits = [message["ts"] for message in self.thread_messages(row)
                if message.get("thread_ts") == row["thread"] and message.get("ts", "") > row["message_ts"]
                and not message.get("edited") and not message.get("hidden")
                and app_id(message) == identity["app_id"] and message.get("bot_id") == identity["bot_id"]
                and message.get("user") in (None, identity["bot_user_id"]) and message.get("metadata") == expected]
        return hits[0] if len(hits) == 1 else None

    def process_next(self):
        if self.project_store:
            try:
                if self.recover_project_request():
                    return True
            except (OSError, sqlite3.Error, SlackApiError) as error:
                self.log.warning("프로젝트 검토 요청 복구 지연 (%s)", type(error).__name__)
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(f"SELECT * FROM {self.table} WHERE (state IN ('queued','waiting_paper','ready') OR "
                             "(state='unknown' AND json_extract(body,'$.paper_workflow')=1 AND "
                             "json_type(response,'$.metadata')='object')) AND due<=? "
                             "ORDER BY message_ts LIMIT 1", (time.time(),)).fetchone()
            if row is None:
                return False
            new = {"queued": "reading", "ready": "sending", "waiting_paper": "checking_paper",
                   "unknown": "unknown"}[row["state"]]
            db.execute(f"UPDATE {self.table} SET state=? WHERE project=? AND request_id=?",
                       (new, row["project"], row["request_id"]))
        ts, response, delay, posting = None, row["response"], 0, False
        try:
            data = json.loads(row["body"])
            formal = data.get("paper_workflow") == 1
            audience = self.paper_audience(row["channel"]) if formal else None
            keys = self.scope["team_id"], row["channel"], row["thread"], row["message_ts"], self.role
            receipt = self.documents.receipt(self.documents.identifier(*keys)) if new == "checking_paper" else None
            assignment = self.project_assignment(row["channel"], row["message_ts"], data, reconcile=new == "unknown") if self.project_store else None
            project_allowed = assignment is not None if self.project_store else self.projects.get(row["project"]) == row["channel"]
            if not project_allowed or (formal and not audience):
                state = "rejected"
            elif assignment and assignment[1] != "sent":
                state, delay = row["state"], 5
            elif receipt and receipt["state"] == "pending":
                state, delay = "waiting_paper", 8
            elif (formal and new in {"sending", "unknown"} and (stamp := json.loads(response).get("_audience"))
                  and stamp != scope_stamp(*audience)):
                state = "rejected"
            elif not self.approved_channel(row["channel"], audience) or not self.original_request(row, data):
                state = "rejected"
            elif new == "reading" and formal:
                if assignment:
                    self.notify_project_start(row)
                try:
                    material = self.prepare_paper(row, data, audience, assignment[0] if assignment else None)
                except AnalysisError:
                    raise
                except RuntimeError as error:
                    raise MissingMaterial("자료 읽기나 근거 대조를 마치지 못했습니다. 원문 접근과 검토 범위를 확인해 주세요.") from error
                if "verified_reply" in material:
                    state, response = "ready", encode(material["verified_reply"])
                else:
                    state, response = "waiting_paper", encode(material)
            elif new == "checking_paper":
                bundle = json.loads(response)
                if bundle["stamp"] != scope_stamp(*audience):
                    state = "rejected"
                elif receipt is None:
                    self.documents.submit(*keys, bundle["stamp"], bundle["document"])
                    state, delay = "waiting_paper", 5
                elif receipt["state"] in {"saved", "blocked"}:
                    state, response = "ready", encode(self.attach_receipt(row, data, receipt))
                else:
                    state, delay = "waiting_paper", 8
            elif new == "reading":
                state, response = "ready", encode(self.review(data))
            elif new == "unknown":
                ts = self.published_reply(row, audience)
                state, delay = ("sent", 0) if ts else ("unknown", 120)
            else:
                posting = True
                message = json.loads(response)
                message.pop("_audience", None)
                ts = self.client.chat_postMessage(channel=row["channel"], thread_ts=row["thread"],
                                                  unfurl_links=False, unfurl_media=False,
                                                  **slack_reply(message.pop("text")), **message).get("ts")
                state = "sent" if ts else "unknown"
        except (AnalysisError, MissingMaterial) as error:
            state = "ready"
            problem = {"text": (f"*[검토 자료 확인 대기] {self.role}*\n{error}" if formal else
                                f"{self.role} 사전 자료 확인 대기 · {row['request_id']}\n{error}")}
            if self.project_store and audience:
                problem["metadata"] = meta(ROLE_REPLY, role=self.role, project_work=1, work_status="blocked",
                    **{k: data[k] for k in ("work_action", "owner_ts") if k in data},
                    **{k: data[k] for k in REQUEST_FIELDS}, conclusion="자료 확인 대기", evidence="본문·근거 확인이 필요합니다.",
                    disagreement="검토 대기", impact="선행 검토가 끝나면 다음 역할이 이어갑니다.")
            if formal and audience:
                problem["_audience"] = scope_stamp(*audience)
            response = encode(problem)
        except SlackApiError as error:
            if error.response.status_code == 429:
                retry = str(error.response.headers.get("Retry-After", "5"))
                state, delay = row["state"], max(1, int(retry)) if retry.isdigit() else 5
            elif new == "unknown":
                state, delay = "unknown", 120
            elif posting and (error.response.status_code >= 500 or error.response.get("error") in {
                    "fatal_error", "internal_error", "request_timeout", "service_unavailable"}):
                state = "unknown"
            else:
                state = "rejected"
        except Exception as error:
            self.log.warning("회의 요청 처리 실패 (%s / %s)", row["request_id"], type(error).__name__)
            if posting or new == "unknown":
                state, delay = "unknown", 120
            elif formal and new in {"reading", "checking_paper"}:
                # Read/queue failures are recoverable. A saved outbox never regenerates a finished review.
                state, delay = row["state"], 60
            else:
                state = "rejected"
        with self.store.db() as db:
            db.execute(f"UPDATE {self.table} SET state=?, response=?, reply_ts=?, due=? "
                       "WHERE project=? AND request_id=?", (state, response if state in {"waiting_paper", "ready", "unknown"} else None,
                                                           ts, time.time() + delay, row["project"], row["request_id"]))
        self.log.info("회의 요청 (%s / %s / %s)", row["request_id"], state, ts or "-")
        return True
