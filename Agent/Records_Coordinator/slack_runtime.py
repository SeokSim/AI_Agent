"""Route Slack events to independent, durable change and meeting records."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import logging
import re
import sqlite3
import threading
import time

from Agent.Common.slack_reply import slack_reply, title_link
from Agent.Common.slack_receipts import SlackReceipts
from Agent.Common.workspace_tools import WorkspaceTools

from .approval_buttons import ACTION_ID, button_block, button_event_id, button_receipt_key, interaction, prompt_fingerprint
from .change_history import history_row, read_private, save_notion_row
from .contracts import CHANGE, COMMIT_URL, QUESTION, SHA, TS, Change, RestrictedChange, Review, Uncertain, digest, fits, line, requires_review
from .git_records import GitError, GitTargetChanged, safe_text
from .history_body import change_body
from .lead_records import LeadRecords, REQUEST, slack_app
from .meetings import Meetings, metadata, permalink


LOG = logging.getLogger("records_coordinator")
RECEIPT = "records_receipt_v1"
KST = timezone(timedelta(hours=9))
CHANGE_COMMAND = re.compile(r"(상태|재시도|승인)\s+([A-Za-z0-9_.-]{1,64})(?:\s+([0-9a-f]{24}))?")
CREATE_MINUTES = re.compile(r"회의록(?:\s+작성)?\s+(.+)")
DECISION_RECEIPT = "이 스레드의 결정 질문과 사용자 답변을 대조하겠습니다."


def git_confirmed(state):
    return state.get("pushed") is True and fits(SHA, state.get("sha"))


def recorded(state):
    return bool(state.get("completed") and (git_confirmed(state) or state.get("restricted"))
                and (not state.get("history_notion_source") or state.get("notion_verified")))


def approval_message(text, prompt_key, *, single_line_fallback=False):
    content = slack_reply(text)
    if single_line_fallback:
        # Match Slack's top-level text while preserving line breaks in the visible blocks.
        content["text"] = re.sub(r"\r\n|[\r\n]", " ", content["text"])
    content["blocks"].append(button_block(prompt_key))
    return content


class Slack:
    def __init__(self, scope, bot_token):
        from slack_sdk import WebClient

        self.scope = scope.slack
        self.legacy_channel_retired = scope.legacy_channel_retired
        self.client = WebClient(token=bot_token, timeout=15, retry_handlers=[])
        auth = self.client.auth_test()
        self.channel, self.bot, self.user = self.scope["channel_id"], auth.get("bot_id"), auth.get("user_id")
        if (auth.get("team_id") != self.scope["team_id"] or not self.bot or not self.user
                or self.user == self.scope["user_id"] or self.user != self.scope.get("bot_user_id", self.user)):
            raise Review("Slack 워크스페이스와 전용 봇을 확인해 주세요.")
        bot = self.client.bots_info(bot=self.bot)["bot"]
        if (bot.get("app_id") != self.scope["app_id"] or bot.get("user_id") != self.user
                or bot.get("name") != "Records_Coordinator"):
            raise Review("Slack 앱 ID, 봇 이름과 전용 토큰을 확인해 주세요.")
        expected = {self.user, self.scope["user_id"]}
        for bot_id, sender in scope.senders.items():
            profile = self.client.bots_info(bot=bot_id)["bot"]
            if profile.get("name") != sender.role or not profile.get("user_id") or bot_id == self.bot:
                raise Review(f"발신 봇과 역할 표시명을 확인해 주세요 ({sender.role}).")
            expected.add(profile["user_id"])
        if self.legacy_channel_retired:
            # The original channel ID still identifies historical receipts. Only the
            # active, fully validated history channel can receive new change records.
            self.bind_change_history(scope.change_history)
            return
        info = self.client.conversations_info(channel=self.channel)["channel"]
        if (info.get("name") != self.scope["channel_name"] or not info.get("is_private")
                or any(info.get(k) for k in ("is_shared", "is_ext_shared", "is_org_shared", "is_archived"))):
            raise Review("지정된 활성 비공개 Slack 채널을 확인해 주세요.")
        expected.difference_update(self.pages(self.client.conversations_members, "members"))
        if expected:
            raise Review("비공개 채널에 지정 사용자와 등록된 봇을 추가해 주세요.")
        history = self.client.conversations_history(channel=self.channel, limit=1)
        if history.get("messages"):
            # Exercise thread-read authorization on the same restricted channel.
            next(self.thread(history["messages"][0]["ts"]), None)

    def bind_change_history(self, history):
        expected = {self.user, self.scope["user_id"]}
        for bot_id, sender in history.senders.items():
            profile = self.client.bots_info(bot=bot_id)["bot"]
            if (bot_id == self.bot or profile.get("user_id") == self.user
                    or profile.get("id") != bot_id or profile.get("app_id") != sender.app_id
                    or not fits(r"[UW][A-Z0-9]+", profile.get("user_id"))
                    or sender.app_id == self.scope.get("app_id")):
                raise Review(f"변경 전용 채널의 발신 봇과 앱을 확인해 주세요 ({sender.role}).")
            expected.add(profile["user_id"])
        self.change_history_members = expected
        self.check_change_history(history)
        latest = self.client.conversations_history(channel=history.channel, limit=1).get("messages", [])
        if latest:
            next(self.thread(latest[0]["ts"], channel=history.channel), None)

    def check_change_history(self, history):
        self.check_project(history.channel, self.scope["user_id"], name=history.name,
                           allowed=self.change_history_members, exact=True)

    def pages(self, method, field, *, channel=None, **kwargs):
        cursor = None
        while True:
            result = method(channel=channel or self.channel, cursor=cursor, limit=100, **kwargs)
            yield from result.get(field, [])
            next_cursor = (result.get("response_metadata") or {}).get("next_cursor")
            if not next_cursor:
                if result.get("has_more"):
                    raise RuntimeError("Slack 목록의 다음 페이지를 확인할 수 없습니다.")
                return
            if next_cursor == cursor:
                raise RuntimeError("Slack 목록의 다음 페이지가 반복됐습니다.")
            cursor = next_cursor

    def check_project(self, channel, lead_user, *, name=None, allowed=None, exact=False):
        info = self.client.conversations_info(channel=channel)["channel"]
        if (info.get("id") != channel or not info.get("is_private")
                or (name is not None and info.get("name") != name)
                or any(info.get(k) for k in ("is_shared", "is_ext_shared", "is_org_shared", "is_archived", "is_im", "is_mpim"))):
            raise Review("승인된 비공개 프로젝트 채널을 확인해 주세요.")
        members = set(self.pages(self.client.conversations_members, "members", channel=channel))
        unexpected = members != allowed if exact else allowed is not None and members - allowed
        if not {self.user, self.scope["user_id"], lead_user} <= members or unexpected:
            raise Review("프로젝트 채널의 지정 사용자와 기록·진행 봇 멤버십을 확인해 주세요.")

    def thread(self, thread, *, channel=None):
        return self.pages(self.client.conversations_replies, "messages", channel=channel, ts=thread, include_all_metadata=True)

    def mark_complete(self, channel, ts):
        from slack_sdk.errors import SlackApiError

        try:
            return self.client.reactions_add(channel=channel, timestamp=ts, name="white_check_mark").get("ok") is True
        except SlackApiError as error:
            if error.response.get("error") == "already_reacted":
                return True
            if error.response.get("error") in {"message_not_found", "not_reactable"}:
                return None
            raise

    def post(self, thread, text, key, *, channel=None, wire=None, approval_button=None, single_line_fallback=False):
        from slack_sdk.errors import SlackApiError, SlackRequestError
        from urllib.error import URLError

        content = slack_reply(text) if not approval_button else approval_message(
            text, key, single_line_fallback=single_line_fallback)
        try:
            return self.client.chat_postMessage(channel=channel or self.channel, thread_ts=thread,
                                                unfurl_links=False, unfurl_media=False,
                                                metadata=wire or {"event_type": RECEIPT, "event_payload": {"id": key}},
                                                **content)
        except SlackApiError as error:
            if error.response.status_code >= 500 or error.response.get("error") in {"internal_error", "fatal_error"}:
                raise Uncertain("Slack 답글 전송 결과를 다시 확인해야 합니다.") from None
            raise RuntimeError("Slack 답글의 채널 또는 권한을 확인해 주세요.") from None
        except (SlackRequestError, TimeoutError, URLError, OSError):
            raise Uncertain("Slack 답글 전송 결과를 다시 확인해야 합니다.") from None


class Worker:
    def __init__(self, scope, store, slack, git, sheets, model, notion, *, approvals=None):
        self.scope, self.store, self.slack, self.git, self.sheets, self.model = scope, store, slack, git, sheets, model
        self.meetings = Meetings(scope, store, slack, model, notion, self.notify)
        self.lead = LeadRecords(scope, store, slack, notion, sheets, approvals)
        self.receipts = None
        self.reply_to_ts = None

    def history_for(self, channel):
        history = self.scope.change_history
        return history if history and history.channel == channel else None

    def bind_receipts(self, receipts):
        self.receipts = receipts
        receipts.register_guard("records", self.receipt_channel)

    def receipt_channel(self, channel, user):
        if user != self.scope.slack["user_id"]:
            return False
        if channel == self.slack.channel:
            return not self.scope.legacy_channel_retired
        history = self.history_for(channel)
        if not history:
            return False
        self.slack.check_change_history(history)
        return True

    def intake(self, payload):
        cfg = self.scope.slack
        if (payload.get("type") != "event_callback" or payload.get("team_id") != cfg["team_id"]
                or payload.get("api_app_id") != cfg["app_id"] or not fits(r"Ev[A-Za-z0-9]+", payload.get("event_id"))):
            return
        event = payload.get("event") or {}
        if not isinstance(event, dict):
            return
        resolve = event.get("type") == "message_metadata_posted"
        channel = event.get("channel_id" if resolve else "channel")
        if self.scope.legacy_channel_retired and channel == cfg["channel_id"]:
            return
        kind, data = metadata(event)
        if kind == REQUEST:
            self.lead.intake(payload, event, data)
            return
        history = self.history_for(channel)
        if not history and channel != cfg["channel_id"]:
            return
        bot_id = event.get("bot_id")
        if bot_id:
            if bot_id == self.slack.bot:
                return
            sender = (history.senders if history else self.scope.senders).get(bot_id)
            if history:
                app_id = slack_app(event)
                if not sender or kind != CHANGE or app_id == cfg["app_id"] or app_id != sender.app_id:
                    return
            elif (not sender or kind not in {CHANGE, QUESTION}
                  or (kind == CHANGE and self.scope.change_history)):
                return
        if resolve:
            if (not bot_id or event.get("team_id") != cfg["team_id"]
                    or not fits(TS, event.get("message_ts"))):
                return
            observed = {"ts": event["message_ts"], "bot_id": bot_id, "metadata": event["metadata"],
                        "resolve": True, "sender_app": slack_app(event)}
        elif (event.get("type") != "message" or not fits(TS, event.get("ts"))
              or not fits(TS, event.get("thread_ts", event["ts"]))
              or event.get("subtype") not in {None, "bot_message", "thread_broadcast"}
              or event.get("hidden") or event.get("edited")):
            return
        elif not bot_id and (event.get("user") != cfg["user_id"] or slack_app(event)
                             or event.get("subtype") == "bot_message" or not isinstance(event.get("text"), str)):
            return
        else:
            observed = {key: event[key] for key in ("ts", "thread_ts", "user", "bot_id", "text", "metadata") if key in event}
        if history:
            observed.update(channel=channel, history_scope=history.version)
        waiting = self.store.receive(payload["event_id"], self.scope.version, observed)
        if waiting and self.receipts and not bot_id:
            action = self.receipt_action(event, history)
            if action:
                self.receipts.enqueue(payload, action, guard="records")

    def receipt_action(self, event, history):
        text = event["text"].strip()
        if command := CHANGE_COMMAND.fullmatch(text):
            return {"상태": "요청한 변경 기록의 현재 상태를 조회하겠습니다.",
                    "재시도": "변경 기록에서 다시 처리할 단계를 확인하겠습니다.",
                    "승인": "이 스레드의 변경 기록과 승인 코드를 대조하겠습니다."}[command[1]]
        if text == "답글 미전송 확인":
            return "이 스레드에 전송 대기 중인 답글을 확인하겠습니다."
        if history:
            if text in {"Notion 본문 미작성 확인", "Notion 이력 미생성 확인"}:
                return "이 스레드에서 보류된 Notion 기록의 저장 단계를 확인하겠습니다."
            return None
        if not text:
            return None
        if text == "회의록 상태":
            return "이 스레드의 회의록 저장 상태를 조회하겠습니다."
        if text in {"회의록 갱신", "회의록 재시도", "회의록 미생성 확인"}:
            return "회의록의 마지막 저장 단계와 갱신할 내용을 확인하겠습니다."
        state = self.store.get("meeting", event.get("thread_ts", event["ts"]))
        if not state:
            if create := CREATE_MINUTES.fullmatch(text):
                if line(create[1], 140):
                    return "이 스레드의 원문을 확인해 회의록 작성 요청을 검토하겠습니다."
            return "이 채널에서 사용할 수 있는 기록 요청 형식을 안내하겠습니다."
        if state.get("scope") == self.scope.version and (
                re.fullmatch(r"결정\s+[A-Za-z0-9_.-]+\s+.+", text, re.DOTALL)
                or self.meetings.open_questions(state, event["ts"])):
            return DECISION_RECEIPT
        return None

    def intake_button(self, payload):
        history, cfg = self.scope.change_history, self.scope.slack
        if not self.scope.approved or not history or history.name != "code-history":
            return "", None
        source = interaction(payload, cfg, history.channel, self.slack.bot)
        if not source:
            return "", None
        prompt_key, thread, stamp, clicked = source
        reply = self.store.get("reply", prompt_key) or {}
        button = reply.get("approval_button")
        expired = "이 버튼은 현재 승인 요청과 일치하지 않습니다. 최신 승인 안내를 확인해 주세요."
        if (not button or reply.get("scope") != self.scope.version or reply.get("thread") != thread
                or reply.get("channel", self.slack.channel) != history.channel):
            return expired, thread
        key = button["change_id"]
        state = self.store.get("change", key) or {}
        if (state.get("version") != button["version"] or state.get("history_scope") != history.version
                or state.get("scope") != self.scope.version or state.get("channel") != history.channel
                or state.get("thread") != thread or not fits(TS, state.get("notice_ts"))
                or state["notice_ts"] >= stamp):
            return expired, thread
        if state.get("git_target_changed"):
            return str(GitTargetChanged()), thread
        if state.get("approval") != button["token"]:
            return expired, thread
        comment = f"같은 스레드에 ‘승인 {key} {button['token']}’을 댓글로 보내 주세요."
        if not reply.get("sent") and reply.get("attempted"):
            return "Slack에서 승인 안내의 발송 결과를 확인 중입니다. " + comment, thread
        if reply.get("sent") != stamp:
            return expired, thread
        message = payload["message"]
        if (message.get("edited") or not reply.get("prompt_fingerprint")
                or prompt_fingerprint(message) != reply["prompt_fingerprint"]):
            return "승인 안내가 처음 보낸 내용과 달라 버튼을 사용할 수 없습니다. " + comment, thread
        evidence = {**button, "prompt_key": prompt_key, "prompt_ts": stamp, "team_id": cfg["team_id"],
                    "app_id": cfg["app_id"], "action_id": ACTION_ID, "prompt_fingerprint": reply["prompt_fingerprint"]}
        event = {"approval_button": evidence, "thread_ts": thread, "channel": history.channel,
                 "history_scope": history.version, "user": cfg["user_id"], "ts": clicked}
        event_id = button_event_id(self.scope.version, history.version, history.channel, thread, prompt_key, cfg["user_id"])
        receipt_key = button_receipt_key(event_id)
        if (self.store.get("reply", receipt_key) or {}).get("cancelled"):
            return "처음 접수한 버튼의 승인 증빙을 확인할 수 없습니다. " + comment, thread
        targets = ["Sheets"] if state.get("restricted") else ["Git", "Sheets"]
        if state.get("history_notion_source"):
            targets.append("Notion")
        note = f"승인을 접수했습니다. {'·'.join(targets)} 기록을 진행하겠습니다."
        receipt = {"scope": self.scope.version, "channel": history.channel, "thread": thread,
                   "text": "[승인 접수] " + note, "approval_event": event_id, "approval_click_ts": clicked}
        retry_failed = (state.get("status") in {"Git 기록 대기", "시트 기록 대기", "Notion 기록 대기"}
                        and state.get("error") not in {None, "Review"}
                        and not (state.get("body_pending") or state.get("notion_creating")))
        try:
            outcome = self.store.receive_button(event_id, self.scope.version, event, recorded(state),
                                                receipt_key, receipt, retry_failed)
        except sqlite3.Error as error:
            LOG.warning("승인 버튼 접수 저장 보류 (%s)", type(error).__name__)
            return "승인을 잠시 저장하지 못했습니다. 이 버튼을 다시 누르거나 같은 스레드의 승인 댓글을 보내 주세요.", thread
        if outcome == "completed":
            return "이미 기록을 완료했습니다.", thread
        if outcome == "duplicate":
            return "이미 접수한 승인입니다. 같은 변경은 한 번만 기록합니다.", thread
        if outcome == "resumed":
            return "접수된 승인을 확인했습니다. 마지막 저장 단계부터 이어가겠습니다.", thread
        return note, thread

    def reply_key(self, thread, purpose, channel):
        identity = [self.scope.version, thread, purpose]
        if channel != self.slack.channel:
            identity.insert(1, channel)
        return digest(identity)[:24]

    def notify(self, thread, purpose, text, *, channel=None, mark_ts=None, approval_button=None):
        channel = channel or self.slack.channel
        key = self.reply_key(thread, purpose, channel)
        if not self.store.get("reply", key):
            reply = {"scope": self.scope.version, "thread": thread, "text": text}
            if self.reply_to_ts:
                reply["request_ts"] = self.reply_to_ts
            if channel != self.slack.channel:
                reply["channel"] = channel
            if mark_ts:
                reply["mark_ts"] = mark_ts
            if approval_button and self.history_for(channel):
                reply["approval_button"] = approval_button
                reply["single_line_fallback"] = True
                reply["prompt_fingerprint"] = prompt_fingerprint(
                    approval_message(text, key, single_line_fallback=True))
            self.store.put("reply", key, reply)

    def confirm_approval_prompt(self, key, reply, message):
        if (not reply.get("approval_button") or not isinstance(message, dict)
                or message.get("ts") != reply["sent"] or message.get("thread_ts") != reply["thread"]
                or message.get("bot_id", self.slack.bot) != self.slack.bot
                or message.get("app_id", self.scope.slack["app_id"]) != self.scope.slack["app_id"]
                or message.get("edited") or message.get("hidden")):
            return
        original = approval_message(reply["text"], key, single_line_fallback=reply.get("single_line_fallback", False))
        if prompt_fingerprint(original, normalize_slack=True) == prompt_fingerprint(message, normalize_slack=True):
            reply["prompt_fingerprint"] = prompt_fingerprint(message)

    def deliver(self):
        for key, reply in self.store.states("reply"):
            channel = reply.get("channel", self.slack.channel)
            if self.scope.legacy_channel_retired and channel == self.slack.channel:
                continue
            history = self.history_for(channel)
            if (reply.get("cancelled") or reply["scope"] != self.scope.version or reply.get("next", 0) > time.time()
                    or (channel != self.slack.channel and not history)):
                continue
            if reply.get("sent"):
                if reply.get("mark_ts") and not reply.get("reaction_done"):
                    return self.deliver_reaction(key, reply, channel)
                continue
            try:
                if history:
                    self.slack.check_change_history(history)
                previous = [msg for msg in self.slack.thread(reply["thread"], channel=channel)
                            if msg.get("bot_id") == self.slack.bot and fits(TS, msg.get("ts"))
                            and metadata(msg) == (RECEIPT, {"id": key})]
                if previous:
                    reply["sent"] = previous[0]["ts"]
                    if len(previous) == 1:
                        self.confirm_approval_prompt(key, reply, previous[0])
                elif (event_id := reply.get("approval_event")) and self.store.get(
                        "approval_click", event_id + ":" + reply["approval_click_ts"]) != {
                            "event": event_id, "ts": reply["approval_click_ts"], "status": "accepted"}:
                    self.store.cancel_unsent_reply(key, self.scope.version)
                    return True
                elif not reply.get("attempted"):
                    reply["attempted"] = True
                    self.store.put("reply", key, reply)
                    try:
                        options = {}
                        if reply.get("approval_button"):
                            options = {"approval_button": reply["approval_button"],
                                       "single_line_fallback": reply.get("single_line_fallback", False)}
                        response = self.slack.post(reply["thread"], reply["text"], key, channel=channel, **options)
                        if response.get("channel") != channel or not fits(TS, response.get("ts")):
                            raise Uncertain("Slack 답글 채널과 시각을 재확인해야 합니다.")
                        reply["sent"] = response["ts"]
                        self.confirm_approval_prompt(key, reply, response.get("message"))
                    except Uncertain:
                        raise
                    except RuntimeError:
                        reply["attempted"] = False
                        raise
                else:
                    reply["next"] = time.time() + 60
                if reply.get("sent") and reply.get("request_ts") and self.receipts:
                    self.receipts.finish(channel, reply["request_ts"])
            except Exception as error:
                reply["next"] = time.time() + 60
                LOG.warning("Slack reply %s pending (%s)", key, type(error).__name__)
            self.store.put("reply", key, reply)
            return True
        return False

    def deliver_reaction(self, key, reply, channel):
        from slack_sdk.errors import SlackApiError

        try:
            self.slack.check_change_history(self.history_for(channel))
            marked = self.slack.mark_complete(channel, reply["mark_ts"])
            if marked is False:
                raise RuntimeError("Slack 반응 결과를 다시 확인해 주세요.")
            reply.update(reaction_done=True, reaction=marked is True)
        except Exception as error:
            reason = error.response.get("error") if isinstance(error, SlackApiError) else None
            reply["next"] = time.time() + (300 if reason == "missing_scope" else 60)
            LOG.warning("Slack completion reaction %s pending (%s)", key, reason or type(error).__name__)
        self.store.put("reply", key, reply)
        return True

    def record(self, event, received, thread, event_id, channel):
        history = self.history_for(channel)
        sender = (history.senders if history else self.scope.senders)[event["bot_id"]]
        data = metadata(event)[1]
        change = Change.parse(data, sender)
        safe_text(change.summary)
        safe_text(change.verification)
        if isinstance(change, RestrictedChange) and not (history and history.notion_data_source_id):
            raise Review("제한 기록에 승인된 변경 이력 원본이 필요합니다.")
        if data.get("thread_ts", thread) != thread:
            raise Review("통지에 명시된 스레드와 Slack의 실제 스레드가 다릅니다.")
        current = self.store.get("change", change.id)
        if current:
            if current["version"] != change.version or current["scope"] != self.scope.version:
                raise Review(f"{change.id} · 같은 ID의 다른 변경 버전 또는 범위입니다. 담당 역할이 변경 ID를 확인해 주세요.")
            if current["thread"] != thread or current.get("channel", self.slack.channel) != channel:
                self.status_change(change.id, current, thread, event_id, channel)
            elif recorded(current):
                self.complete_change(change, current)
            elif current.get("event") == event_id:
                self.run_change(change.id, current)
            return
        current = {"version": change.version, "scope": self.scope.version, "bot": event["bot_id"], "event": event_id,
                   "thread": thread, "notice_ts": event["ts"], "notice": metadata(event)[1],
                   "slack_url": permalink(channel, event["ts"]), "received": received}
        if history:
            current.update(channel=channel, history_scope=history.version)
            if history.notion_data_source_id:
                current["history_notion_source"] = history.notion_data_source_id
            if getattr(history, "handbook_data_source_id", None):
                current["history_handbook_source"] = history.handbook_data_source_id
        if isinstance(change, RestrictedChange):
            current["restricted"] = True
        self.store.put("change", change.id, current)
        self.run_change(change.id, current)

    def complete_change(self, change, state):
        label = "[시험] " if change.test else ""
        channel = state.get("channel", self.slack.channel)
        git_line = "" if state.get("restricted") else f"{COMMIT_URL}{state['sha']}\n"
        notion_line = "\nNotion : 변경 이력 확인" if state.get("notion_verified") else ""
        self.notify(state["thread"], f"complete:{change.id}",
                    f"✅ [기록 완료] {label}{change.summary}\n{git_line}Sheets : {state['row']}행{notion_line}",
                    channel=channel, mark_ts=state["notice_ts"] if self.history_for(channel) else None)

    def run_change(self, key, state, approval=None):
        if state["scope"] != self.scope.version:
            raise Review("변경 기록의 승인 범위가 달라졌습니다. 현재 대상을 다시 확인해 주세요.")
        channel = state.get("channel", self.slack.channel)
        history = self.history_for(channel)
        if channel != self.slack.channel and (not history or history.version != state.get("history_scope")):
            raise Review("변경 전용 채널의 승인 범위가 달라졌습니다. 현재 대상을 다시 확인해 주세요.")
        sender = (history.senders if history else self.scope.senders)[state["bot"]]
        change = Change.parse(state["notice"], sender)
        if state["version"] != change.version:
            raise Review("저장된 변경 버전이 다릅니다. 담당 역할이 확인해 주세요.")
        if recorded(state):
            self.complete_change(change, state)
            return
        restricted = isinstance(change, RestrictedChange)
        try:
            if state.get("git_target_changed"):
                raise GitTargetChanged()
            if approval is not None and approval == state.get("approval"):
                field = "restricted_approval" if restricted else "git_approval"
                if state.get(field) != approval and (restricted or not state.get("git_approval_legacy_parent")):
                    state[field] = approval
                    self.store.put("change", key, state)
            if history:
                self.slack.check_change_history(history)
            source = state.get("history_notion_source")
            if source and (not history or history.notion_data_source_id != source):
                raise Review("처음 승인된 Notion 변경 이력 원본과 현재 설정이 다릅니다.")
            handbook = state.get("history_handbook_source")
            if handbook and (not source or handbook != getattr(history, "handbook_data_source_id", None)):
                raise Review("처음 접수한 역할 지침 보드와 현재 설정이 다릅니다.")
            if restricted:
                if not source or not state.get("restricted"):
                    raise Review("제한 자료의 승인된 저장 대상을 확인하세요.")
                entries = read_private(self.git.shared, sender, change)
                paths = {entry["path"]: entry["kind"] for entry in entries}
                if any(requires_review(path, kind) for path, kind in paths.items()) and not state.get("restricted_approved"):
                    expected = digest([change.version, source])[:24]
                    if state.get("restricted_approval") != expected or state.get("approval") != expected:
                        state.pop("restricted_approval", None)
                        state.update(approval=expected, status="승인 대기")
                        self.store.put("change", key, state)
                        self.notify(state["thread"], f"approval:{key}:{expected}",
                                    f"[승인 대기건] {change.summary}\n제한 이력에 변경 {len(paths)}건을 기록합니다.\n"
                                    f"같은 스레드의 승인 댓글도 사용할 수 있습니다. ‘승인 {key} {expected}’",
                                    channel=channel, approval_button={"change_id": key, "version": change.version,
                                                                     "token": expected})
                        return
                    state["restricted_approved"] = True
                links = list(dict.fromkeys(link for item in entries for link in item["links"]))
                details = "\n".join([change.summary, *(f"{kind} {path}" for path, kind in paths.items()), *links])
                if len(details) > 40000:
                    raise Review("제한 자료의 참조가 한 이력 행의 범위를 초과했습니다. 변경을 분리하세요.")
                state.update(summary=change.summary, status="시트 기록 대기")
                self.store.put("change", key, state)
            elif not git_confirmed(state):
                with self.git.prepare(change) as (work, plan, blobs):
                    if plan.approval:
                        accepted = state.get("git_approval")
                        if not accepted or accepted not in (plan.approval, plan.legacy_approval):
                            state.pop("git_approval", None)
                            state.pop("git_approval_legacy_parent", None)
                            state.update(approval=plan.approval, status="승인 대기")
                            self.store.put("change", key, state)
                            impacts = "\n".join(f"• {path} ({change.paths[path]}) · +{added} / -{removed}"
                                                for stat in plan.impacts for added, removed, path in [stat.split("\t", 2)])
                            self.notify(state["thread"], f"approval:{key}:{plan.approval}",
                                        f"[승인 대기건] {change.summary}\n원본 {COMMIT_URL}{change.source}\n"
                                        f"검토 브랜치 {self.scope.review_branch} · 확인 시점 {plan.head}\n{impacts}\n"
                                        f"같은 스레드의 승인 댓글도 사용할 수 있습니다. ‘승인 {key} {plan.approval}’",
                                        channel=channel, approval_button={"change_id": key, "version": change.version,
                                                                         "token": plan.approval})
                            return
                        if accepted != plan.approval:
                            state.update(git_approval=plan.approval, git_approval_legacy_parent=plan.head)
                            self.store.put("change", key, state)
                        if legacy_parent := state.get("git_approval_legacy_parent"):
                            self.git.verify_legacy_approval(work, legacy_parent, plan.head, change.paths)
                    if not state.get("summary") or not state.get("message"):
                        draft = self.model.change(change)
                        safe_text(draft["summary"])
                        safe_text(draft["commit"])
                        state.update(summary=("[시험] " if change.test else "") + draft["summary"],
                                     message=("[시험] " if change.test else "") + draft["commit"])
                        self.store.put("change", key, state)
                    sha = self.git.publish(work, plan, change, blobs, state["message"])
                    self.git.confirm(sha)
                    state.update(sha=sha, status="시트 기록 대기", pushed=True, completed=False)
                    self.store.put("change", key, state)
            stamp = datetime.fromisoformat(state["received"]).astimezone(KST).strftime("%Y-%m-%d %H:%M:%S")
            if not restricted:
                paths = change.paths
                details = "\n".join([state["summary"], *(f"{kind} {path}" for path, kind in paths.items())])
            values = [stamp, change.role, details if restricted else state["summary"], "시트 반영" if source else "기록 완료",
                      state["slack_url"] if restricted else COMMIT_URL + state["sha"], key]
            row, ready = self.sheets.locate(values, state.get("row"), self.store.minimum_sheet_row(self.scope.version))
            state["row"] = row
            self.store.put("change", key, state)
            if not ready:
                state["row"] = self.sheets.write(row, values)
            if source:
                state.update(sheet_verified=True, status="Notion 기록 대기")
                self.store.put("change", key, state)
                properties = history_row(change, stamp, paths)
                body = change_body(self.git, change, state.get("sha"), entries if restricted else None)
                save_notion_row(self.meetings.notion, source, key, properties, state,
                                lambda: self.store.put("change", key, state), body=body, legacy_details=details,
                                verification=change.verification)
                if handbook and not restricted:
                    from .role_handbook import sync_changed_guides
                    with self.git.confirmed_objects(state["sha"]) as repo:
                        sync_changed_guides(self.meetings.notion, handbook, repo, state["sha"], change.paths)
            state.update(completed=True, status="기록 완료")
            state.pop("error", None)
            self.store.put("change", key, state)
            self.complete_change(change, state)
        except Exception as error:
            if isinstance(error, GitTargetChanged):
                state["git_target_changed"] = True
                state.pop("git_approval", None)
                state.pop("git_approval_legacy_parent", None)
                state.pop("approval", None)
            pushed = git_confirmed(state) or state.get("restricted")
            status = ("Notion 기록 대기" if state.get("sheet_verified") else "시트 기록 대기" if pushed
                      else "확인 필요" if isinstance(error, Review) else "Git 기록 대기")
            text = str(error) if isinstance(error, (Review, GitError)) else (
                "Notion 이력을 다시 확인합니다." if state.get("sheet_verified") else
                "Sheets 기록을 재확인할 수 있습니다." if pushed else "Git 또는 모델 실행을 재확인할 수 있습니다.")
            state.update(status=status, error=type(error).__name__)
            self.store.put("change", key, state)
            LOG.warning("Change %s pending (%s)", key, type(error).__name__)
            recovery = (f"\nNotion에서 이력이 없음을 직접 확인했다면 이 스레드에 ‘Notion 이력 미생성 확인’을 보내 주세요."
                        if state.get("notion_creating") and not state.get("notion_page") else "")
            if state.get("body_pending"):
                recovery = "\nNotion에 마지막 본문 묶음이 추가되지 않았음을 확인했다면 이 스레드에 ‘Notion 본문 미작성 확인’을 보내 주세요."
            retry = "" if state.get("git_target_changed") else f"\n같은 스레드에서 ‘재시도 {key}’로 이어갈 수 있습니다."
            self.notify(state["thread"], f"pending:{key}:{status}:{text}",
                        f"{key} · {status}\n{text}{retry}{recovery}", channel=channel)

    def status_change(self, key, state, thread, event_id, channel):
        if thread != state["thread"] or channel != state.get("channel", self.slack.channel):
            self.notify(thread, "origin:" + event_id, f"{key} · 원래 스레드에서 확인해 주세요.\n{state['slack_url']}", channel=channel)
        else:
            status = state.get("status", "접수")
            if status == "기록 완료" and not recorded(state):
                status = "Git 기록 대기"
            self.notify(thread, "status:" + event_id, f"{key} · {status}", channel=channel)

    def accepted_button(self, key, state, channel, thread, *, queued=None):
        """Validate the original click evidence for a queued job or an already processed retry."""
        history, cfg = self.history_for(channel), self.scope.slack
        token = state.get("approval")
        if not token or not history or history.version != state.get("history_scope"):
            return None
        prompt_key = self.reply_key(thread, f"approval:{key}:{token}", channel)
        event_id = button_event_id(self.scope.version, history.version, channel, thread, prompt_key, cfg["user_id"])
        if queued is None:
            event = self.store.finished_event(event_id, self.scope.version)
        else:
            actual_id, event = queued
            if actual_id != event_id:
                return None
        if not event or not fits(TS, event.get("ts")):
            return None
        reply = self.store.get("reply", prompt_key) or {}
        stamp = reply.get("sent")
        button = {"change_id": key, "version": state["version"], "token": token}
        expected = {**button, "prompt_key": prompt_key, "prompt_ts": stamp, "team_id": cfg["team_id"],
                    "app_id": cfg["app_id"], "action_id": ACTION_ID, "prompt_fingerprint": reply.get("prompt_fingerprint")}
        accepted = self.store.get("approval_click", event_id + ":" + event["ts"])
        if (accepted == {"event": event_id, "ts": event["ts"], "status": "accepted"}
                and reply.get("approval_button") == button and fits(r"[0-9a-f]{64}", reply.get("prompt_fingerprint"))
                and reply.get("scope") == self.scope.version and reply.get("thread") == thread
                and reply.get("channel", self.slack.channel) == channel and fits(TS, stamp)
                and state["notice_ts"] < stamp < event["ts"]
                and event == {"approval_button": expected, "thread_ts": thread, "channel": channel,
                              "history_scope": history.version, "user": cfg["user_id"], "ts": event["ts"]}):
            return token
        return None

    def user_change(self, text, thread, event_id, channel):
        if text == "Notion 본문 미작성 확인" and self.history_for(channel):
            pending = [(key, state) for key, state in self.store.states("change")
                       if state.get("channel") == channel and state["thread"] == thread
                       and state["scope"] == self.scope.version and state.get("body_pending")]
            if len(pending) == 1:
                key, state = pending[0]
                state["body_absence_confirmed"] = True
                self.store.put("change", key, state)
                self.run_change(key, state)
            return True
        if text == "Notion 이력 미생성 확인" and self.history_for(channel):
            pending = [(key, state) for key, state in self.store.states("change")
                       if state.get("channel") == channel and state["thread"] == thread
                       and state["scope"] == self.scope.version and state.get("notion_creating")
                       and not state.get("notion_page")]
            if len(pending) == 1:
                key, state = pending[0]
                state.pop("notion_creating")
                self.store.put("change", key, state)
                self.run_change(key, state)
            return True
        if text == "답글 미전송 확인":
            for key, reply in self.store.states("reply"):
                if (reply["scope"] == self.scope.version and reply["thread"] == thread
                        and reply.get("channel", self.slack.channel) == channel
                        and reply.get("attempted") and not reply.get("sent")):
                    reply.update(attempted=False, next=0)
                    self.store.put("reply", key, reply)
            return True
        command = CHANGE_COMMAND.fullmatch(text)
        if not command:
            return False
        action, key, approval = command.groups()
        state = self.store.get("change", key)
        if not state:
            raise Review(f"{key} · 접수한 변경 ID를 확인해 주세요.")
        history = self.history_for(channel)
        completed_in_previous_scope = (history and history.version != state.get("history_scope")
                                       and recorded(state))
        if (action == "상태" or completed_in_previous_scope or thread != state["thread"]
                or channel != state.get("channel", self.slack.channel)):
            self.status_change(key, state, thread, event_id, channel)
        else:
            if state.get("git_target_changed"):
                raise GitTargetChanged()
            if action == "승인" and (not approval or approval != state.get("approval")):
                raise Review("이 스레드에 표시된 버전의 승인 코드를 확인해 주세요.")
            if action == "재시도":
                approval = self.accepted_button(key, state, channel, thread)
            self.run_change(key, state, approval)
        return True

    def run_meeting(self, thread, state):
        try:
            self.meetings.run(thread, state)
        except Exception as error:
            state["error"] = type(error).__name__
            self.store.put("meeting", thread, state)
            LOG.warning("Meeting pending (%s)", type(error).__name__)
            text = str(error) if isinstance(error, (Review, Uncertain)) else "Slack 원문, 모델 응답 또는 Notion 저장을 다시 확인해야 합니다."
            self.notify(thread, f"meeting-pending:{thread}:{state['revision']}:{text}",
                        f"회의록 저장 대기\n{text}\n같은 스레드에서 ‘회의록 재시도’로 이어갈 수 있습니다.")

    def meeting_event(self, event, thread, event_id):
        state = self.store.get("meeting", thread)
        is_question = bool(event.get("bot_id"))
        text = (event.get("text") or "").strip()
        if is_question and (not state or not self.meetings.question(event)):
            return
        if state and state["scope"] != self.scope.version:
            raise Review("회의록의 이전 연결 범위를 확인해 주세요.")
        if state and event_id == state.get("event"):
            if state["pending"]:
                self.run_meeting(thread, state)
            elif state.get("url"):
                self.notify(thread, f"meeting:{thread}:{state['revision']}",
                            f"회의록 : {title_link(state['title'], state['url'])}")
            return
        if is_question:
            question_id, _ = self.meetings.question(event)
            prior = state["questions"].get(question_id)
            if prior and prior["ts"] >= event["ts"]:
                return
        create = CREATE_MINUTES.fullmatch(text)
        if not state:
            if not is_question and create and line(create[1], 140) and create[1] not in {"갱신", "재시도", "상태", "미생성 확인"}:
                state = {"title": create[1], "scope": self.scope.version, "revision": 0,
                         "decisions": {}, "questions": {}}
            else:
                self.notify(thread, "help:" + event_id, "같은 스레드에서 ‘회의록 <안건>’으로 시작하거나 ‘상태 <변경 ID>’로 변경 기록을 조회할 수 있습니다.")
                return
        elif text == "회의록 상태":
            notice = "회의록 저장 대기" if state["pending"] else f"회의록 : {title_link(state['title'], state['url'])}"
            self.notify(thread, "status:" + event_id, notice)
            return
        elif text in {"회의록 재시도", "회의록 미생성 확인"}:
            if state["pending"]:
                if text.endswith("미생성 확인"):
                    state["absence_confirmed"] = True
                self.run_meeting(thread, state)
            return
        else:
            if any(state.get(flag) for flag in ("creating", "adding_managed", "attempted_update")):
                self.run_meeting(thread, state)
                if state["pending"]:
                    raise Uncertain("첫 페이지 저장 결과를 확인한 뒤 이 답변을 다시 처리합니다.")
            if not is_question and text != "회의록 갱신":
                # A question in the same backlog may only now be visible to the meeting worker.
                def verified_answer():
                    if self.receipts:
                        payload = {"type": "event_callback", "team_id": self.scope.slack["team_id"],
                                   "api_app_id": self.scope.slack["app_id"], "event_id": event_id,
                                   "event": {**event, "type": "message", "channel": self.slack.channel}}
                        try:
                            self.receipts.enqueue(payload, DECISION_RECEIPT, guard="records")
                        except sqlite3.Error as error:
                            LOG.warning("결정 답변 접수 안내 저장 실패 (%s)", type(error).__name__)

                if not self.meetings.answer(thread, state, event, verified_answer):
                    return
        state.pop("rendered", None)
        self.meetings.sync_questions(self.slack.thread(thread), state)
        state.update(revision=state["revision"] + 1, pending=True, event=event_id)
        self.store.put("meeting", thread, state)
        self.run_meeting(thread, state)

    def process(self):
        import json

        job = self.store.next()
        if not job:
            return False
        if job["scope"] != self.scope.version:
            LOG.warning("Event requires previous approved scope (%s)", job["id"])
            self.store.put("scope_review", job["id"], {"scope": job["scope"]})
            self.store.finish(job["id"])
            return True
        event = json.loads(job["payload"])
        channel = (event["lead_record"].get("channel_id") if "lead_record" in event
                   else event.get("channel", self.slack.channel))
        if self.scope.legacy_channel_retired and channel == self.slack.channel:
            self.store.put("scope_review", job["id"], {"scope": job["scope"], "retired_channel": channel})
            self.store.finish(job["id"])
            return True
        if "lead_record" in event:
            try:
                self.lead.process(event)
            except Review as error:
                LOG.warning("Project meeting record needs review (%s / %s)", job["id"], error)
            except Exception as error:
                LOG.warning("Project meeting record pending (%s / %s)", job["id"], type(error).__name__)
                self.store.delay(job["id"], time.time() + 60)
                return True
            self.store.finish(job["id"])
            return True
        history = self.history_for(channel)
        if channel != self.slack.channel and (not history or history.version != event.get("history_scope")):
            LOG.warning("Event requires previous approved history scope (%s)", job["id"])
            self.store.put("scope_review", job["id"], {"scope": job["scope"], "history_scope": event.get("history_scope")})
            self.store.finish(job["id"])
            return True
        if event.get("resolve"):
            _, declared = metadata(event)
            root = declared.get("thread_ts") if isinstance(declared, dict) else None
            lookup = root if fits(TS, root) else event["ts"]
            try:
                original = next((row for row in self.slack.thread(lookup, channel=channel) if row.get("ts") == event["ts"]
                                 and row.get("bot_id") == event["bot_id"]
                                 and slack_app(row) == event["sender_app"]
                                 and metadata(row) == metadata(event)
                                 and not (history and (row.get("hidden") or row.get("edited")))), None)
            except Exception as error:
                LOG.warning("Slack metadata source pending (%s)", type(error).__name__)
                self.store.delay(job["id"], time.time() + 60)
                return True
            if not original:
                LOG.warning("Slack metadata original needs review (%s)", job["id"])
                self.store.delay(job["id"], time.time() + 60)
                return True
            event = original
        thread = event.get("thread_ts", event["ts"])
        if not fits(TS, thread):
            self.store.finish(job["id"])
            return True
        change_notice = bool(event.get("bot_id")) and metadata(event)[0] == CHANGE
        # Slack can deliver the same notice as a message and as a metadata event.
        reply_key = f"change-notice:{event['ts']}" if history and change_notice else job["id"]
        self.reply_to_ts = None if event.get("bot_id") or "approval_button" in event else event["ts"]
        try:
            if "approval_button" in event:
                button = event["approval_button"]
                key = button.get("change_id") if isinstance(button, dict) else None
                state = self.store.get("change", key) or {}
                if state.get("git_target_changed"):
                    raise GitTargetChanged()
                if not (state.get("scope") == self.scope.version and state.get("channel") == channel
                        and state.get("thread") == thread
                        and (approval := self.accepted_button(key, state, channel, thread, queued=(job["id"], event)))):
                    raise Review("승인 버튼의 접수 정보나 버전이 달라졌습니다. 최신 안내의 승인 코드를 같은 스레드에 댓글로 보내 주세요.")
                self.run_change(key, state, approval)
            elif change_notice:
                self.record(event, job["received"], thread, job["id"], channel)
            elif event.get("bot_id"):
                self.meeting_event(event, thread, job["id"])
            elif not self.user_change(event["text"].strip(), thread, job["id"], channel) and not history:
                self.meeting_event(event, thread, job["id"])
        except Review as error:
            if "approval_button" in event:
                self.store.cancel_unsent_reply(button_receipt_key(job["id"]), self.scope.version)
            self.notify(thread, "review:" + reply_key, str(error), channel=channel)
        except Uncertain as error:
            self.notify(thread, "deferred:" + reply_key, str(error), channel=channel)
            self.store.delay(job["id"], time.time() + 60)
            return True
        except Exception as error:
            LOG.warning("Event %s needs retry (%s)", job["id"], type(error).__name__)
            self.notify(thread, "review:" + reply_key, "처리가 지연됐습니다. 같은 스레드에서 질문이나 요청을 다시 보내 주세요.",
                        channel=channel)
        finally:
            self.reply_to_ts = None
        self.store.finish(job["id"])
        return True


def connect(slack, app_token, app_id, runtime, worker=None, *, workspace_only=False, executable=None):
    from Agent.Common.mention_meeting import MentionMeeting, room, scope_stamp
    from slack_sdk.socket_mode import SocketModeClient
    from slack_sdk.socket_mode.response import SocketModeResponse

    socket = SocketModeClient(app_token=app_token, web_client=slack.client, auto_reconnect_enabled=True, concurrency=1)
    hello, valid, wake = threading.Event(), threading.Event(), threading.Event()
    feedback = ThreadPoolExecutor(max_workers=1, thread_name_prefix="records-approval-feedback")
    serving = worker is not None or workspace_only
    retired = slack.legacy_channel_retired is True
    scope = {**slack.scope, "bot_user_id": slack.user}

    receipts = (SlackReceipts(runtime, slack.client, scope, validate_channel=lambda ch: not (retired and ch == slack.channel))
                if serving else None)
    workspace = (WorkspaceTools("Records_Coordinator", runtime, slack.client, slack.scope, receipts=receipts)
                 if serving and not retired else None)
    mentions = (MentionMeeting("Records_Coordinator", runtime, slack.client, scope,
                               executable=executable, receipts=receipts)
                if serving else None)
    if worker:
        worker.bind_receipts(receipts)
        worker.lead.documents = mentions.documents

    def may_publish(row):
        if retired and row["channel"] == slack.channel:
            return False
        audience = room(slack.scope["team_id"], slack.scope["user_id"], row["channel"])
        return bool(audience and row["role"] in audience[0] and scope_stamp(*audience) == row["stamp"])

    def handshake(_socket, frame, _raw):
        if frame.get("type") == "hello":
            if (frame.get("connection_info") or {}).get("app_id") == app_id:
                valid.set()
            else:
                valid.clear()
            hello.set()

    def show_feedback(thread, message):
        try:
            slack.client.chat_postEphemeral(channel=worker.scope.change_history.channel, thread_ts=thread,
                                            user=worker.scope.slack["user_id"], text=message)
        except Exception as error:
            LOG.warning("승인 버튼의 개인 접수 안내 전송 보류 (%s)", type(error).__name__)

    def receive(connection, frame):
        try:
            if frame.type == "interactive":
                message, thread = worker.intake_button(frame.payload) if valid.is_set() and worker else ("", None)
                connection.send_socket_mode_response(SocketModeResponse(envelope_id=frame.envelope_id))
                wake.set()
                if thread:
                    feedback.submit(show_feedback, thread, message)
                return
            if frame.type == "events_api":
                if not valid.is_set() or not serving:
                    return
                event = frame.payload.get("event") or {}
                channel = event.get("channel_id" if event.get("type") == "message_metadata_posted" else "channel")
                if not (retired and channel == slack.channel):
                    if not (workspace and workspace.accept(frame.payload)) and not mentions.accept(frame.payload) and worker:
                        worker.intake(frame.payload)
            connection.send_socket_mode_response(SocketModeResponse(envelope_id=frame.envelope_id))
            wake.set()
        except Exception as error:
            LOG.warning("Socket Mode 수신 보류 (%s)", type(error).__name__)

    socket.message_listeners.append(handshake)
    socket.socket_mode_request_listeners.append(receive)
    try:
        if receipts:
            receipts.start()
        socket.connect()
        if not hello.wait(15) or not valid.is_set():
            raise Review("Socket Mode의 앱 ID와 앱 수준 토큰을 확인해 주세요.")
        LOG.info("Slack Socket Mode 확인")
        while serving and not (runtime / "stop").exists():
            if valid.is_set() and ((workspace and workspace.process_next()) or (worker and (worker.deliver() or worker.process()))
                                   or mentions.process_next()
                                   or (worker and mentions.documents.publish(slack.scope["team_id"],
                                                                            worker.meetings.notion, may_publish,
                                                                            records=worker.store))):
                continue
            wake.wait(0.5)
            wake.clear()
    finally:
        socket.close()
        feedback.shutdown(wait=False)
        if receipts:
            receipts.close()
