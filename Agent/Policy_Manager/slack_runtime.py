import html
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import sys

from Agent.Common.meeting_receiver import MeetingReceiver
from Agent.Common.meeting_review import CodexMeetingReview
from Agent.Common.slack_settings import read_settings
from Agent.Position_Analyst.codex_model import AnalysisError
from Agent.Position_Analyst.slack_runtime import TS, incoming, single_instance
from Agent.Project_Coach.slack_runtime import Service as SlackService, connect
from Agent.Project_Coach.storage import encode
from Agent.Project_Lead.storage import Store

from .codex_model import CodexPolicy


ROLE = Path(__file__).resolve().parent
RUNTIME = ROLE / ".runtime/slack"
LOG = logging.getLogger("policy_manager")


def identify(settings):
    if not settings.get("team_id") or settings.get("channel_name") != "policy-manager":
        raise ValueError("settings.toml의 워크스페이스와 전용 #policy-manager 채널을 확인하세요.")
    bot_token = os.getenv("POLICY_SLACK_BOT_TOKEN", "")
    app_token = os.getenv("POLICY_SLACK_APP_TOKEN", "")
    if not bot_token.startswith("xoxb-") or not app_token.startswith("xapp-"):
        raise ValueError("manage.ps1 -Action Secrets에서 Policy_Manager 전용 토큰을 입력하세요.")
    from slack_sdk import WebClient

    client = WebClient(token=bot_token, timeout=15, retry_handlers=[])
    auth = client.auth_test()
    if auth.get("team_id") != settings["team_id"] or not auth.get("bot_id") or not auth.get("user_id"):
        raise ValueError("Slack 워크스페이스 또는 봇 ID를 확인하세요.")
    bot = client.bots_info(bot=auth["bot_id"])["bot"]
    if bot.get("app_id") != settings["app_id"] or bot.get("user_id") != auth["user_id"]:
        raise ValueError("Slack App ID와 봇 토큰의 앱이 일치하는지 확인하세요.")
    channel = client.conversations_info(channel=settings["channel_id"])["channel"]
    if (channel.get("name") != "policy-manager" or not channel.get("is_private")
            or any(channel.get(key) for key in ("is_archived", "is_shared", "is_ext_shared", "is_org_shared"))):
        raise ValueError("공유되지 않은 활성 비공개 #policy-manager 채널을 확인하세요.")
    required = {auth["user_id"], settings["user_id"]}
    if len(required) != 2 or settings.get("bot_user_id", auth["user_id"]) != auth["user_id"]:
        raise ValueError("지정 사용자와 Policy_Manager 봇 사용자 ID를 확인하세요.")
    cursor = None
    while required:
        page = client.conversations_members(channel=settings["channel_id"], cursor=cursor, limit=200)
        required.difference_update(page["members"])
        cursor = page.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break
    if required:
        raise ValueError("#policy-manager에 지정 사용자와 봇을 초대하세요.")
    scope = {key: settings[key] for key in ("team_id", "app_id", "channel_id", "user_id")}
    scope.update(bot_id=auth["bot_id"], bot_user_id=auth["user_id"])
    return client, app_token, scope


class Service(SlackService):
    def __init__(self, store, client, scope, model):
        self.store = store
        self.client = client
        self.scope = scope
        self.model = model

    def receive(self, payload):
        event = incoming(payload, self.scope)
        if not event:
            return False
        event["text"] = html.unescape(event["text"])
        event["kind"] = "analysis"
        accepted = self.store.accept(event)
        if self.receipts and (accepted or self.store.is_queued(event["ts"], event["thread"])):
            self.receipts.enqueue(payload, "관련 운영 기준을 찾아 이 요청에 어떻게 적용되는지 정리하겠습니다.")
        return accepted

    def process_next(self):
        request = self.store.next_request()
        if not request:
            return False
        text = request["text"]
        if json.loads(request["files"]):
            text += "\n[첨부 본문을 제공받지 않았습니다. 판단에 필요한 부분을 요청하세요.]"
        try:
            reply = self.model.ask(text, self.store.history(request))
        except (AnalysisError, OSError) as error:
            LOG.warning("정책 답변 실패 (%s)", type(error).__name__)
            self.finish(request, "정책 답변을 받지 못했습니다. 같은 스레드에서 다시 요청해 주세요.", state="failed")
        else:
            self.finish(request, reply)
        return True


def run(args):
    if args.slack_command == "resolve":
        if not args.post_id or args.post_id < 1 or not (args.confirmed_absent or re.fullmatch(TS, args.sent_ts or "")):
            raise ValueError("답글 번호와 Slack 타임스탬프 또는 미게시 확인이 필요합니다.")
    RUNTIME.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(RUNTIME / "agent.log", maxBytes=512000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    loggers = (LOG, logging.getLogger("project_coach"))
    for logger in loggers:
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
    logging.getLogger("slack_sdk").setLevel(logging.CRITICAL)
    try:
        store = Store(RUNTIME / "state.sqlite3", conversation_receipts=False)
        if args.slack_command == "status":
            print(encode(store.report()))
            return 0
        with single_instance(RUNTIME / "worker.lock"):
            if args.slack_command == "resolve":
                store.resolve(args.post_id, args.sent_ts)
                return 0
            serving = args.slack_command == "serve"
            pid = RUNTIME / "worker.pid"
            try:
                if serving:
                    pid.write_text(str(os.getpid()), encoding="ascii")
                settings = read_settings(ROLE, require_slack=True)
                client, token, scope = identify(settings["slack"])
                model = CodexPolicy(executable=args.codex)
                model.login()
                if serving:
                    if (RUNTIME / "stop").exists():
                        return 0
                    store.bind(scope)
                    store.recover()
                service = Service(store, client, scope, model)
                meeting_receiver = None
                if serving and (meeting_config := settings.get("lead_meetings")):
                    reviewer = CodexMeetingReview(ROLE, RUNTIME, model=model.profile["model"],
                                                  effort=model.profile["model_reasoning_effort"],
                                                  executable=model.binary)
                    meeting_receiver = MeetingReceiver(store, client, scope, reviewer, meeting_config,
                                                       role="Policy_Manager", logger=LOG)
                connect(service, token, RUNTIME, listening=serving, role="Policy_Manager",
                        meeting_receiver=meeting_receiver, executable=model.binary)
                if not serving:
                    print(encode({**scope, "socket_mode": True, "codex_login": True}))
            finally:
                if serving:
                    pid.unlink(missing_ok=True)
    except Exception as error:
        detail = str(error) if isinstance(error, (AnalysisError, ValueError, FileNotFoundError)) else type(error).__name__
        response = getattr(error, "response", None)
        if response is not None and re.fullmatch(r"[a-z0-9_]+", str(response.get("error", ""))):
            detail = f"Slack 오류 ({response['error']})"
        LOG.error("실행 중단 · %s", detail)
        print(detail, file=sys.stderr)
        return 1
    finally:
        for logger in loggers:
            logger.removeHandler(handler)
        handler.close()
    return 0
