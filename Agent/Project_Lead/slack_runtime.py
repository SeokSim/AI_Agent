import argparse
from contextlib import contextmanager, nullcontext
import html
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import sys
import threading
import time
import tomllib

from Agent.Common.slack_settings import read_slack_settings
from Agent.Common.workspace_tools import COMMAND, answer_tool_request
from Agent.Position_Analyst.codex_model import AnalysisError, split_message
from Agent.Position_Analyst.slack_runtime import TS, incoming, single_instance
from Agent.Project_Coach.slack_runtime import AMBIGUOUS_API_ERRORS, Service as SlackService, connect
from Agent.Project_Coach.storage import encode

from .codex_model import CodexLead
from .meeting_protocol import permalink
from .meetings import Meetings
from .storage import Store


ROOT = Path(__file__).resolve().parent
RUNTIME = ROOT / ".runtime"
LOG = logging.getLogger("project_lead")


def identify(settings):
    if not re.fullmatch(r"T[A-Z0-9]+", settings.get("team_id", "")):
        raise ValueError("Project_Lead의 Slack 워크스페이스 ID를 확인하세요.")
    if settings.get("channel_name", "project-lead") != "project-lead":
        raise ValueError("전용 채널 이름은 project-lead입니다.")
    bot_token = os.environ.get("LEAD_SLACK_BOT_TOKEN", "")
    app_token = os.environ.get("LEAD_SLACK_APP_TOKEN", "")
    if not bot_token.startswith("xoxb-") or not app_token.startswith("xapp-"):
        raise ValueError("manage.ps1 -Action Secrets에서 Project_Lead 전용 토큰을 입력하세요.")
    from slack_sdk import WebClient

    client = WebClient(token=bot_token, timeout=15, retry_handlers=[])
    auth = client.auth_test()
    if auth.get("team_id") != settings["team_id"] or not auth.get("bot_id") or not auth.get("user_id"):
        raise ValueError("워크스페이스 또는 봇 ID를 확인하세요.")
    bot = client.bots_info(bot=auth["bot_id"])["bot"]
    if bot.get("app_id") != settings["app_id"] or bot.get("user_id") != auth["user_id"]:
        raise ValueError("Project_Lead의 App ID와 Bot User OAuth Token을 확인하세요.")
    channel = client.conversations_info(channel=settings["channel_id"])["channel"]
    if (channel.get("name") != "project-lead" or not channel.get("is_private")
            or any(channel.get(key) for key in ("is_archived", "is_shared", "is_ext_shared", "is_org_shared"))):
        raise ValueError("공유되지 않은 활성 비공개 #project-lead 채널을 확인하세요.")
    required = {auth["user_id"], settings["user_id"]}
    if len(required) != 2:
        raise ValueError("지정 사용자와 Project_Lead 봇 사용자 ID를 확인하세요.")
    cursor = None
    while required:
        page = client.conversations_members(channel=settings["channel_id"], cursor=cursor, limit=200)
        required.difference_update(page["members"])
        cursor = page.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break
    if required:
        raise ValueError("#project-lead에 지정 사용자와 전용 봇을 초대하세요.")
    scope = {key: settings[key] for key in ("team_id", "app_id", "channel_id", "user_id")}
    scope.update(bot_id=auth["bot_id"], bot_user_id=auth["user_id"])
    return client, app_token, scope


def decision_record(decisions):
    return "확정 결정 기록\n" + "\n".join(f"• {item}" for item in decisions)


def conversation_reply(answer, previous_decisions):
    sections = [answer["reply"].strip()]
    changed = [item for item in answer["confirmed_decisions"] if item not in previous_decisions]
    if changed:
        sections.append(decision_record(changed))
    if "next_input" in answer:
        next_input = answer["next_input"].strip()
        sections.append("다음 단계 : " + (next_input or "이번 답변에 대해 보내실 내용은 없습니다."))
    return "\n\n".join(sections)


def read_reply(text):
    reply = text.rstrip()
    last_paragraph = reply.rsplit("\n\n", 1)[-1]
    last = last_paragraph.split("\n")[-1].strip()
    if (re.search(r"(?:다음 단계|진행 조건)(?:\*{0,2}\s*[:·：]|\*{0,2}\s*\n)", last_paragraph)
            or last.endswith(("?", "？")) or re.search(r"주시면|주세요[.!]?$|주십시오[.!]?$|답장.{0,8}필요 없", last)):
        return reply
    if reply == "Windows 작업자에 Codex CLI가 필요합니다.":
        action = "Windows 작업자의 Codex CLI를 복구한 뒤 같은 ‘도구 읽기’ 요청을 보내 주시면 다시 조회합니다."
    elif reply in {"로컬 Codex에서 연결 도구를 조회하지 못했습니다.", "연결 도구의 답변을 받지 못했습니다.",
                   "요청 자료 또는 연결 도구를 읽지 못했습니다."}:
        action = "자료 접근과 도구 연결을 확인한 뒤 같은 ‘도구 읽기’ 요청을 보내 주시면 다시 조회합니다."
    else:
        action = "더 확인할 대목이 있으면 이 스레드에서 이어서 질문해 주세요."
    return f"{reply}\n\n다음 단계 : {action}"


class Service(SlackService):
    def __init__(self, store, client, scope, lead, meetings=None):
        self.store = store
        self.client = client
        self.scope = scope
        self.lead = lead
        self.meetings = meetings
        self.receipt_lock = None

    def post_receipt(self, now):
        from slack_sdk.errors import SlackApiError

        request = self.store.claim_receipt(now)
        if not request:
            return False
        ts, thread = request["request_ts"], request["thread"]
        channel = self.scope["channel_id"]
        link = permalink(channel, ts)
        if ts != thread:
            link += f"?thread_ts={thread}&cid={channel}"
        if request["kind"] == "status":
            action = "이 스레드에 저장한 확정 결정을 조회하겠습니다."
        elif (tool := COMMAND.fullmatch(request["text"])) and tool[1] == "읽기":
            action = "지정한 자료를 읽고 요청하신 내용을 찾아 정리하겠습니다."
        else:
            action = "이 스레드의 요청과 기존 결정을 검토해 다음 행동을 정리하겠습니다."
        delivery_notice = {
            "unknown": "앞선 답글의 게시 여부를 확인한 뒤 이 요청의 결과를 보낼 수 있습니다.",
            "rejected": "Slack이 앞선 답글 전송을 거절했습니다. 전송 문제를 해결한 뒤 이 요청의 결과를 보낼 수 있습니다.",
        }.get(request["blocked_delivery"], "결과를 이 스레드에 남기겠습니다.")
        try:
            sent = self.client.chat_postMessage(
                channel=channel, thread_ts=thread, unfurl_links=False, unfurl_media=False,
                text=f"[접수] <{link}|요청을 확인했습니다.> {action} {delivery_notice}",
            )
        except SlackApiError as error:
            status, code = error.response.status_code, error.response.get("error")
            if status == 429 or code == "ratelimited":
                delay = str(error.response.headers.get("Retry-After", "5"))
                self.store.receipt_posted(ts, "pending", due=now + (max(1, int(delay)) if delay.isdigit() else 5))
                return True
            state = "unknown" if status >= 500 or code in AMBIGUOUS_API_ERRORS else "rejected"
            self.store.receipt_posted(ts, state)
        except Exception as error:
            LOG.warning("접수 메시지 게시 결과 불명 (%s, %s)", ts, type(error).__name__)
            self.store.receipt_posted(ts, "unknown")
        else:
            posted_ts = sent.get("ts")
            self.store.receipt_posted(ts, "sent" if posted_ts else "unknown", posted_ts)
        return True

    @contextmanager
    def deliver_receipts(self):
        # The model can be busy on another turn when Slack delivers a new reply.
        stop = threading.Event()
        lock = threading.Lock()

        def send():
            while not stop.is_set():
                try:
                    with lock:
                        posted = self.post_receipt(time.time())
                except Exception:
                    LOG.exception("접수 메시지 대기열 확인 실패")
                    posted = False
                stop.wait(1.05 if posted else 0.4)

        self.receipt_lock = lock
        worker = threading.Thread(target=send, name="project-lead-receipts", daemon=True)
        worker.start()
        try:
            yield
        finally:
            stop.set()
            worker.join()
            self.receipt_lock = None

    def receive(self, payload):
        if self.meetings and self.meetings.receive(payload, receipts=self.receipts):
            return True
        return self.receive_conversation(payload)

    def receive_conversation(self, payload):
        event = incoming(payload, self.scope)
        if not event:
            return False
        event["text"] = html.unescape(event["text"])
        return self.store.accept(event)

    def process_next(self):
        if self.meetings and self.meetings.process():
            return True
        request = self.store.next_request()
        if not request:
            return False
        decisions = json.loads(request["checkpoint"]).get("confirmed_decisions", [])
        if request["kind"] == "status":
            reply = decision_record(decisions) if decisions else "이 스레드의 확정 결정 기록이 없습니다."
            reply += "\n\n다음 단계 : 결정 조회를 마쳤습니다. 답장은 필요 없습니다."
            self.store.finish(request, reply, split_message(reply))
            return True
        text = request["text"]
        files = json.loads(request["files"])
        tool = COMMAND.fullmatch(text)
        if tool and tool[1] == "읽기":
            try:
                reply = answer_tool_request("Project_Lead", self.client, "읽기", tool[2], files)
            except Exception as error:
                LOG.warning("도구 읽기 실패 (%s, %s)", request["ts"], type(error).__name__)
                reply = "요청 자료 또는 연결 도구를 읽지 못했습니다."
            # This answer is thread context; reading a document never changes confirmed decisions.
            reply = read_reply(reply)
            self.store.finish(request, reply, split_message(reply))
            return True
        if files:
            text += "\n[첨부 본문이 제공되지 않았습니다. 판단에 필요한 부분은 텍스트로 요청하세요.]"
        try:
            project_state = self.meetings.conversation_context(request["thread"]) if self.meetings else None
            context = {"project_state": project_state} if project_state is not None else {}
            answer = self.lead.ask(text, self.store.history(request), decisions, **context)
            reply = conversation_reply(answer, decisions)
            decisions = answer["confirmed_decisions"]
        except Exception as error:
            LOG.warning("기획 응답 실패 (%s, %s)", request["ts"], type(error).__name__)
            reply = ("이번 기획 답변을 받지 못했습니다.\n\n"
                     "다음 단계 : 같은 스레드에 처리할 요청을 다시 보내 주시면 기존 결정을 이어서 검토합니다.")
            self.store.finish(request, reply, split_message(reply), state="failed")
        else:
            self.store.finish(request, reply, split_message(reply),
                              checkpoint={"confirmed_decisions": decisions})
        return True

    def post_next(self, now):
        if self.receipt_lock is not None:
            if not self.receipt_lock.acquire(blocking=False):
                return False
            try:
                return self.post_receipt(now) or self.post_answer(now)
            finally:
                self.receipt_lock.release()
        return self.post_answer(now)

    def post_answer(self, now):
        if self.meetings and self.meetings.delivered(now):
            return True
        return super().post_next(now)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Project_Lead Slack 실행기")
    parser.add_argument("command", choices=("serve", "check", "status", "resolve", "doctor-codex"))
    parser.add_argument("--codex")
    parser.add_argument("--post-id", type=int)
    delivery = parser.add_mutually_exclusive_group()
    delivery.add_argument("--sent-ts")
    delivery.add_argument("--confirmed-absent", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "resolve":
        outcome = args.confirmed_absent or re.fullmatch(TS, args.sent_ts or "")
        if not args.post_id or args.post_id < 1 or not outcome:
            parser.error("답글 번호와 Slack 타임스탬프 또는 미게시 확인이 필요합니다.")
    RUNTIME.mkdir(exist_ok=True)
    handler = RotatingFileHandler(RUNTIME / "agent.log", maxBytes=512000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    loggers = (LOG, logging.getLogger("project_coach"))
    for logger in loggers:
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
    logging.getLogger("slack_sdk").setLevel(logging.CRITICAL)
    try:
        if args.command == "doctor-codex":
            model = CodexLead(args.codex)
            model.login()
            print(encode(model.ask("가상 진단입니다. 금요일 발표용 차트와 가계부 앱 중 2시간에 할 일을 추천해 줘.", [], [])))
            return 0
        store = Store(RUNTIME / "state.sqlite3")
        if args.command == "status":
            print(encode(store.report()))
            return 0
        with single_instance(RUNTIME / "worker.lock"):
            if args.command == "resolve":
                store.resolve(args.post_id, args.sent_ts)
                print(encode(store.report()))
                return 0
            pid = RUNTIME / "worker.pid" if args.command == "serve" else None
            if pid:
                pid.write_text(str(os.getpid()), encoding="ascii")
            try:
                client, token, scope = identify(read_slack_settings(ROOT, RUNTIME))
                model = CodexLead(args.codex)
                model.login()
                meetings = None
                if args.command == "serve":
                    from Agent.Common.meeting_documents import MeetingDocuments
                    from Agent.Common.mention_meeting import registered_roles

                    store.bind(scope)
                    store.recover()
                    config = ROOT / "settings.toml"
                    settings = tomllib.loads(config.read_text(encoding="utf-8-sig")) if config.is_file() else {}
                    directory = registered_roles(scope["team_id"], scope["user_id"])
                    meetings = Meetings(store, client, scope, model, settings.get("meeting_roles", {}),
                                        directory_roles=directory, documents=MeetingDocuments())
                    meetings.recover()
                service = Service(store, client, scope, model, meetings)
                with service.deliver_receipts() if args.command == "serve" else nullcontext():
                    connect(service, token, RUNTIME, listening=args.command == "serve", role="Project_Lead",
                            executable=model.binary)
                if args.command == "check":
                    print(encode({**scope, "socket_mode": True, "codex_login": True}))
            finally:
                if pid:
                    pid.unlink(missing_ok=True)
    except Exception as error:
        detail = str(error) if isinstance(error, (AnalysisError, ValueError)) else type(error).__name__
        response = getattr(error, "response", None)
        if response is not None:
            code = response.get("error", "")
            if isinstance(code, str) and re.fullmatch(r"[a-z0-9_]+", code):
                detail = f"Slack 오류 ({code})"
        LOG.error("실행 중단 · %s", detail)
        print(detail, file=sys.stderr)
        return 1
    finally:
        for logger in loggers:
            logger.removeHandler(handler)
        handler.close()
    return 0
