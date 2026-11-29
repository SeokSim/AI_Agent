import argparse
import html
import json
import logging
import os
import re
import sys
import threading
import time
import tomllib
from logging.handlers import RotatingFileHandler
from pathlib import Path

from Agent.Common.slack_reply import slack_reply
from Agent.Common.slack_settings import read_slack_settings
from Agent.Position_Analyst.codex_model import AnalysisError, split_message
from Agent.Position_Analyst.evidence import collect
from Agent.Position_Analyst.slack_runtime import TS, incoming, single_instance, socket_client

from .codex_model import CodexCoach
from .storage import Store, encode


ROOT = Path(__file__).resolve().parent
RUNTIME = ROOT / ".runtime"
LOG = logging.getLogger("project_coach")
CONTROLS = {"보류": "pause", "재개": "resume", "진행상황": "status", "지금어디까지됐어": "status"}
AMBIGUOUS_API_ERRORS = {"fatal_error", "internal_error", "request_timeout", "service_unavailable"}


def settings(runtime):
    return read_slack_settings(runtime.parent, runtime)


def identify(config):
    from slack_sdk import WebClient

    bot_token = os.environ.get("PROJECT_COACH_SLACK_BOT_TOKEN", "")
    app_token = os.environ.get("PROJECT_COACH_SLACK_APP_TOKEN", "")
    if not bot_token.startswith("xoxb-") or not app_token.startswith("xapp-"):
        raise ValueError("manage.ps1 -Action Secrets에서 코치 전용 토큰을 입력하세요.")
    client = WebClient(token=bot_token, timeout=15, retry_handlers=[])
    return client, bot_token, app_token, verified_scope(client, config)


def verified_scope(client, config):
    auth = client.auth_test()
    if not all(auth.get(key) for key in ("bot_id", "team_id", "user_id")):
        raise ValueError("봇 토큰에서 워크스페이스와 봇 사용자 ID를 확인할 수 없습니다.")
    if config.get("team_id") and auth["team_id"] != config["team_id"]:
        raise ValueError("Slack 토큰의 워크스페이스가 settings.toml과 일치하지 않습니다.")
    if config.get("bot_user_id") and auth["user_id"] != config["bot_user_id"]:
        raise ValueError("Slack 토큰의 봇 사용자 ID가 설정과 일치하지 않습니다.")
    bot = client.bots_info(bot=auth["bot_id"])["bot"]
    if bot.get("app_id") != config["app_id"] or bot.get("user_id") != auth["user_id"]:
        raise ValueError("Bot User OAuth Token이 코치 전용 App ID와 일치하는지 확인하세요.")
    channel = client.conversations_info(channel=config["channel_id"])["channel"]
    if (channel.get("name") != "project-coach" or not channel.get("is_private")
            or channel.get("is_archived") or channel.get("is_shared")
            or channel.get("is_ext_shared") or channel.get("is_org_shared")):
        raise ValueError("공유되지 않은 활성 비공개 #project-coach 채널을 확인하세요.")
    required = {auth["user_id"], config["user_id"]}
    if len(required) != 2:
        raise ValueError("코칭을 요청하는 사용자와 봇은 서로 다른 Slack 사용자여야 합니다.")
    cursor = None
    while required:
        page = client.conversations_members(channel=config["channel_id"], cursor=cursor, limit=200)
        required.difference_update(page["members"])
        cursor = page.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break
    if required:
        raise ValueError("#project-coach에 코치 봇과 지정 사용자를 초대하세요.")
    scope = {key: config[key] for key in ("app_id", "channel_id", "user_id")}
    scope.update(team_id=auth["team_id"], bot_user_id=auth["user_id"], bot_id=auth["bot_id"])
    return scope


def progress(checkpoint, paused):
    if not checkpoint:
        return "보류 상태입니다. 저장된 코칭 결과가 없습니다." if paused else "저장된 코칭 결과가 없습니다."
    lines = [
        f"진행 상태 · {'보류' if paused else checkpoint['stage']}",
        f"선택 과제 · {checkpoint['selected_project'] or '선택 전'}",
        "근거로 확인한 완료 항목",
    ]
    lines += [f"- {item['finding']} ({item['source']})" for item in checkpoint["verified"]] or ["- 아직 없습니다."]
    lines.append(f"다음 행동 · {checkpoint['next_action'] or '추가 작업 없음'}")
    return "\n".join(lines)


class Service:
    receipts = None

    def __init__(self, store, client, token, scope, coach):
        self.store, self.client, self.token = store, client, token
        self.scope, self.coach = scope, coach

    def receive(self, payload):
        if not (event := incoming(payload, self.scope)):
            return False
        event["text"] = html.unescape(event["text"])
        control = re.sub(r"[\s?.!]+", "", event["text"])
        event["kind"] = CONTROLS.get(control, "coach") if not event["files"] else "coach"
        accepted = self.store.accept(event)
        if self.receipts and (accepted or self.store.is_queued(event["ts"], event["thread"])):
            action = {
                "pause": "이 스레드의 코칭을 보류하고 현재 단계를 알려드리겠습니다.",
                "resume": "보류 중인 코칭을 재개하고 다음 단계를 확인하겠습니다.",
                "status": "이 스레드에 저장된 코칭 단계와 다음 행동을 확인하겠습니다.",
                "coach": "이 스레드의 진행 상태와 요청 자료를 확인해 다음 코칭 단계를 정리하겠습니다.",
            }[event["kind"]]
            self.receipts.enqueue(payload, action)
        if accepted:
            LOG.info("Slack 요청 접수 (%s / %s / %s)", event["thread"], event["ts"], event["kind"])
            return True
        return False

    def process_next(self):
        if not (request := self.store.next_request()):
            return False
        kind, paused = request["kind"], bool(request["paused"])
        checkpoint = json.loads(request["checkpoint"])
        if kind in {"pause", "resume"}:
            if request["control_ts"] and float(request["ts"]) < float(request["control_ts"]):
                reply = "이 스레드의 더 최근 보류·재개 요청을 적용한 상태입니다.\n"
                self.finish(request, reply + progress(checkpoint, paused))
            else:
                paused = kind == "pause"
                reply = ("보류했습니다. 이 스레드에 오는 자료는 재개 뒤 검토합니다." if paused else
                         "재개했습니다. 보류 중 도착한 요청이 있으면 이어서 확인합니다.")
                self.finish(request, reply + "\n\n" + progress(checkpoint, paused), paused=paused)
        elif kind == "status":
            self.finish(request, progress(checkpoint, paused))
        elif paused:
            self.finish(request, "보류 중에 받은 요청을 저장했습니다. 같은 스레드에 ‘재개’를 보내면 확인합니다.",
                        state="deferred")
        else:
            try:
                materials = (json.loads(request["materials"]) if request["materials"] is not None else
                             collect(request["text"], json.loads(request["files"]), self.client, self.token))
                self.store.save_materials(request["ts"], materials)
                LOG.info("근거 읽기 (%s): 성공 %s · 확인 불가 %s", request["ts"],
                         sum("text" in item for item in materials), sum("unavailable" in item for item in materials))
                answer = self.coach.ask(request["text"], materials, self.store.history(request), checkpoint)
                self.finish(request, answer["reply"], checkpoint=answer["checkpoint"])
                LOG.info("코칭 완료 (%s / %s)", request["ts"], answer["checkpoint"]["stage"])
            except (AnalysisError, OSError) as error:
                LOG.warning("코칭 응답 실패 (%s / %s)", request["ts"], type(error).__name__)
                self.finish(request, "이번 요청의 코칭 응답을 받지 못했습니다. 같은 스레드에서 다시 요청해 주세요.",
                            state="failed")
        return True

    def finish(self, request, reply, **changes):
        self.store.finish(request, reply, split_message(reply), **changes)

    def post_next(self, now):
        from slack_sdk.errors import SlackApiError

        if not (post := self.store.next_post(now)):
            return False
        key = post["id"]
        try:
            response = self.client.chat_postMessage(
                channel=self.scope["channel_id"], thread_ts=post["thread"],
                unfurl_links=False, unfurl_media=False, **slack_reply(post["body"]),
            )
        except SlackApiError as error:
            status, code = error.response.status_code, error.response.get("error")
            if status == 429 or code == "ratelimited":
                delay = str(error.response.headers.get("Retry-After", "5"))
                self.store.posted(key, "pending", due=now + (max(1, int(delay)) if delay.isdigit() else 5))
                return True
            state, slack_ts = ("unknown" if status >= 500 or code in AMBIGUOUS_API_ERRORS else "rejected"), None
        except Exception:
            state, slack_ts = "unknown", None
        else:
            slack_ts = response.get("ts")
            state = "sent" if slack_ts else "unknown"
        self.store.posted(key, state, slack_ts)
        if state == "sent" and self.receipts:
            self.receipts.finish(self.scope["channel_id"], post["request_ts"])
        LOG.info("Slack 답글 (%s / %s / %s / %s)", key, post["thread"], state, slack_ts or "-")
        return True


def connect(service, app_token, runtime, *, listening, role="Project_Coach", meeting_receiver=None, executable=None):
    from Agent.Common.mention_meeting import MentionMeeting
    from Agent.Common.slack_receipts import SlackReceipts
    from Agent.Common.workspace_tools import WorkspaceTools
    from slack_sdk.socket_mode.response import SocketModeResponse

    if listening:
        service.store.bind(service.scope)
    receipts = SlackReceipts(runtime, service.client, service.scope) if listening else None
    service.receipts = receipts
    releases = None
    if listening and role == "Project_Lead":
        from Agent.Project_Lead.release_queue import ReleaseQueue

        releases = ReleaseQueue(runtime / "releases.sqlite3", receipts=receipts)
        if service.meetings:
            receipts.register_guard("lead_meeting", service.meetings.receipt_scope)
    read_handler = service.receive_conversation if listening and role == "Project_Lead" else None
    workspace = (WorkspaceTools(role, runtime, service.client, service.scope, read_handler=read_handler, receipts=receipts)
                 if listening else None)
    mentions = (MentionMeeting(role, runtime, service.client, service.scope, executable=executable, receipts=receipts)
                if listening else None)
    socket, hello, valid = socket_client(service.client, app_token, service.scope)
    wake = threading.Event()

    def receive(connection, request):
        try:
            if request.type == "events_api":
                if not valid.is_set() or not listening:
                    return
                if (not (releases and releases.accept(request.payload, service.scope))
                        and not workspace.accept(request.payload)
                        and not (meeting_receiver and meeting_receiver.receive(request.payload))
                        and not mentions.accept(request.payload)):
                    service.receive(request.payload)
            connection.send_socket_mode_response(SocketModeResponse(envelope_id=request.envelope_id))
            wake.set()
        except Exception as error:
            LOG.warning("이벤트 저장 또는 Slack 수신 확인 실패 (%s)", type(error).__name__)

    socket.socket_mode_request_listeners.append(receive)
    try:
        if receipts:
            receipts.start()
        socket.connect()
        if not hello.wait(15) or not valid.is_set():
            raise ValueError("Socket Mode의 App ID를 확인하지 못했습니다. 해당 역할의 전용 앱 수준 토큰을 확인하세요.")
        if not listening:
            service.store.bind(service.scope)
            return
        LOG.info("Socket Mode 연결 완료 (%s)", encode(service.scope))
        send_after = 0
        while not (runtime / "stop").exists():
            if time.monotonic() >= send_after and (
                (releases and releases.deliver(service.client, service.scope, time.time())) or service.post_next(time.time())
            ):
                send_after = time.monotonic() + 1.05
                continue
            if (not (releases and releases.dispatch(service.scope))
                    and not workspace.process_next() and not (meeting_receiver and meeting_receiver.process_next())
                    and not mentions.process_next() and not service.process_next()):
                wake.wait(0.4)
                wake.clear()
    finally:
        socket.close()
        if receipts:
            receipts.close()
            service.receipts = None
        if listening:
            LOG.info("Socket Mode 종료")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("serve", "doctor", "doctor-codex", "status", "resolve"))
    parser.add_argument("--codex")
    parser.add_argument("--post-id", type=int)
    delivery = parser.add_mutually_exclusive_group()
    delivery.add_argument("--sent-ts")
    delivery.add_argument("--confirmed-absent", action="store_true")
    args = parser.parse_args()
    RUNTIME.mkdir(exist_ok=True)
    handler = RotatingFileHandler(RUNTIME / "project-coach.log", maxBytes=512000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOG.addHandler(handler)
    LOG.setLevel(logging.INFO)
    logging.getLogger("slack_sdk").setLevel(logging.CRITICAL)
    try:
        if args.command == "doctor-codex":
            coach = CodexCoach(RUNTIME, args.codex)
            coach.login()
            result = coach.ask("가상 업무 실습. 4시간에 로컬 합성 CSV로 필수 컬럼·금지 값 입력 검증을 보여주고 싶어요. "
                               "Python 3을 쓸 수 있고 동일한 과제를 수행한 경험은 없습니다.", [], [], {})
            print(encode(result))
            return 0
        store = Store(RUNTIME / "slack.sqlite3")
        if args.command == "status":
            print(encode(store.report()))
            return 0
        with single_instance(RUNTIME / "run.lock"):
            if args.command == "resolve":
                if not args.post_id or (not args.confirmed_absent and not re.fullmatch(TS, args.sent_ts or "")):
                    raise ValueError("답글 번호와 Slack 타임스탬프 또는 게시되지 않았다는 확인이 필요합니다.")
                store.resolve(args.post_id, args.sent_ts)
                print(encode(store.report()))
                return 0
            client, bot_token, app_token, scope = identify(settings(RUNTIME))
            coach = CodexCoach(RUNTIME, args.codex)
            coach.login()
            service = Service(store, client, bot_token, scope, coach)
            if args.command == "doctor":
                connect(service, app_token, RUNTIME, listening=False)
                print(encode({**scope, "socket_mode": True, "private_channel_membership": True, "codex_login": True}))
            else:
                pid = RUNTIME / "serve.pid"
                pid.write_text(str(os.getpid()), encoding="ascii")
                try:
                    store.recover()
                    config = ROOT / "settings.toml"
                    section = (tomllib.loads(config.read_text(encoding="utf-8-sig")).get("lead_meetings")
                               if config.is_file() else None)
                    receiver = None
                    if section:
                        from .meeting_receiver import MeetingReceiver

                        receiver = MeetingReceiver(store, client, scope, coach, section)
                    connect(service, app_token, RUNTIME, listening=True, meeting_receiver=receiver,
                            executable=coach.binary)
                finally:
                    pid.unlink(missing_ok=True)
    except (AnalysisError, ValueError) as error:
        LOG.error("%s", error)
        if args.command != "serve":
            print(str(error), file=sys.stderr)
        return 1
    except Exception as error:
        response = getattr(error, "response", None)
        reason = response.get("error") if response is not None else None
        LOG.error("실행 중단 (%s / %s)", type(error).__name__, reason or "-")
        if args.command != "serve":
            print(f"실행 중단 ({type(error).__name__} / {reason or '-'}). logs를 확인하세요.", file=sys.stderr)
        return 1
    return 0
