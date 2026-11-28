"""Handle authenticated Project_Lead requests in explicitly approved Slack channels."""

import json
import logging
import re
import time

from slack_sdk.errors import SlackApiError

from Agent.Common.slack_reply import slack_reply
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
    def __init__(self, store, client, scope, reviewer, config, *, role="Project_Coach", logger=None):
        self.store, self.client, self.scope, self.reviewer = store, client, scope, reviewer
        self.role = role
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
            db.execute(f"UPDATE {self.table} SET state='queued' WHERE state='reading'")
            db.execute(f"UPDATE {self.table} SET state='unknown' WHERE state='sending'")

    def trusted(self, event):
        return ((app_id(event), event.get("bot_id")) == (self.lead["app_id"], self.lead["bot_id"])
                and event.get("user") in (None, self.lead["bot_user_id"]))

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
                or self.projects.get(project) != channel or not matches(TS, thread) or not matches(TS, ts)
                or ts <= thread or data.get("agenda_id") != f"M-{channel}-{thread.replace('.', '')}"
                or not all(is_text(data.get(key), 1500) for key in ("question", "constraints", "expected"))):
            return False
        with self.store.db() as db:
            db.execute(f"INSERT OR IGNORE INTO {self.table}(project, request_id, channel, thread, message_ts, body) "
                       "VALUES (?,?,?,?,?,?)", (project, request, channel, thread, ts, encode(data)))
        return True

    def approved_channel(self, channel):
        info = self.client.conversations_info(channel=channel)["channel"]
        if (info.get("id") != channel or not info.get("is_private")
                or any(info.get(key) for key in ("is_archived", "is_shared", "is_ext_shared", "is_org_shared"))):
            return False
        expected = {self.scope["bot_user_id"], self.scope["user_id"], self.lead["bot_user_id"]}
        cursor = None
        while expected:
            page = self.client.conversations_members(channel=channel, cursor=cursor, limit=200)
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
                   and not message.get("hidden") and self.trusted(message) and metadata(message) == (ROLE_REQUEST, data)
                   for message in found["messages"])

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

    def process_next(self):
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(f"SELECT * FROM {self.table} WHERE state IN ('queued','ready') AND due<=? "
                             "ORDER BY message_ts LIMIT 1", (time.time(),)).fetchone()
            if row is None:
                return False
            new = "reading" if row["state"] == "queued" else "sending"
            db.execute(f"UPDATE {self.table} SET state=? WHERE project=? AND request_id=?",
                       (new, row["project"], row["request_id"]))
        ts, response, delay, posting = None, row["response"], 0, False
        try:
            data = json.loads(row["body"])
            if (self.projects.get(row["project"]) != row["channel"] or not self.approved_channel(row["channel"])
                    or not self.original_request(row, data)):
                state = "rejected"
            elif new == "reading":
                try:
                    reply = self.review(data)
                except AnalysisError as error:
                    reply = {"text": f"{self.role} 사전 자료 확인 대기 · {row['request_id']}\n{error}"}
                state, response = "ready", encode(reply)
            else:
                posting = True
                message = json.loads(response)
                ts = self.client.chat_postMessage(channel=row["channel"], thread_ts=row["thread"],
                                                  unfurl_links=False, unfurl_media=False,
                                                  **slack_reply(message.pop("text")), **message).get("ts")
                state = "sent" if ts else "unknown"
        except SlackApiError as error:
            if error.response.status_code == 429:
                retry = str(error.response.headers.get("Retry-After", "5"))
                state, delay = row["state"], max(1, int(retry)) if retry.isdigit() else 5
            elif posting and (error.response.status_code >= 500 or error.response.get("error") in {
                    "fatal_error", "internal_error", "request_timeout", "service_unavailable"}):
                state = "unknown"
            else:
                state = "rejected"
        except Exception as error:
            self.log.warning("회의 요청 처리 실패 (%s / %s)", row["request_id"], type(error).__name__)
            state = "unknown" if posting else "rejected"
        with self.store.db() as db:
            db.execute(f"UPDATE {self.table} SET state=?, response=?, reply_ts=?, due=? "
                       "WHERE project=? AND request_id=?", (state, response if state in {"ready", "unknown"} else None,
                                                           ts, time.time() + delay, row["project"], row["request_id"]))
        self.log.info("회의 요청 (%s / %s / %s)", row["request_id"], state, ts or "-")
        return True
