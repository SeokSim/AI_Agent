import argparse
import html
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import sys
import tomllib

from Agent.Common.slack_settings import read_slack_settings
from Agent.Position_Analyst.codex_model import AnalysisError, split_message
from Agent.Position_Analyst.slack_runtime import TS, incoming, single_instance
from Agent.Project_Coach.slack_runtime import Service as SlackService, connect
from Agent.Project_Coach.storage import encode

from .codex_model import CodexLead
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


class Service(SlackService):
    def __init__(self, store, client, scope, lead, meetings=None):
        self.store = store
        self.client = client
        self.scope = scope
        self.lead = lead
        self.meetings = meetings

    def receive(self, payload):
        if self.meetings and self.meetings.receive(payload):
            return True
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
            self.store.finish(request, reply, split_message(reply))
            return True
        text = request["text"]
        if json.loads(request["files"]):
            text += "\n[첨부 본문이 제공되지 않았습니다. 판단에 필요한 부분은 텍스트로 요청하세요.]"
        try:
            answer = self.lead.ask(text, self.store.history(request), decisions)
            decisions = answer["confirmed_decisions"]
            reply = answer["reply"].strip()
            if decisions:
                reply += "\n\n" + decision_record(decisions)
        except Exception as error:
            LOG.warning("기획 응답 실패 (%s, %s)", request["ts"], type(error).__name__)
            reply = "이번 기획 답변을 받지 못했습니다. 같은 스레드에서 다시 요청해 주세요."
            self.store.finish(request, reply, split_message(reply), state="failed")
        else:
            self.store.finish(request, reply, split_message(reply),
                              checkpoint={"confirmed_decisions": decisions})
        return True

    def post_next(self, now):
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
