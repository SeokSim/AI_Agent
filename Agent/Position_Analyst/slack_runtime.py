import argparse
import json
import logging
import os
import re
import threading
import time
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from Agent.Common.slack_receipts import receipt_text
from Agent.Common.slack_reply import slack_reply, title_link, valid_url
from Agent.Common.slack_settings import read_slack_settings

from .codex_model import AnalysisError, CodexAnalyst, render, split_message
from .evidence import collect
from .storage import Store, encode


ROOT = Path(__file__).resolve().parent
RUNTIME = ROOT / ".runtime"
LOG = logging.getLogger("position_analyst")
TS = r"[0-9]{9,16}\.[0-9]{6}"
REQUEST_LABEL = re.compile(r"(?:(?:현재|이번|원래)\s*)?(?:Slack\s*)?요청\s*(?:메시지|원문)", re.I)
ARCHIVES = r"https?://(?:[\w-]+\.)*slack\.com/archives"
MODEL_LINK = re.compile(r"\[(?P<markdown>[^\]\n]+)\]\(<?(?P<url>https?://[^\s<>()]+)>?\)"
                        r"|<(?P<href>https?://[^\s<>|]+)\|(?P<slack>[^<>\n]+)>"
                        rf"|<?(?P<empty>{ARCHIVES}/?)(?![/\w?#%-])>?", re.I)
STATUS = {"지금어디까지됐어", "어디까지됐어", "진행상황", "진행상황알려줘",
          "이안건어디까지됐어", "현재요청진행상황", "현재요청진행상황알려줘"}


def config(runtime):
    return read_slack_settings(runtime.parent, runtime)


def identify(settings):
    from slack_sdk import WebClient

    bot_token = os.environ.get("POSITION_SLACK_BOT_TOKEN", "")
    app_token = os.environ.get("POSITION_SLACK_APP_TOKEN", "")
    if not bot_token.startswith("xoxb-") or not app_token.startswith("xapp-"):
        raise ValueError("manage.ps1 -Action Secrets에서 포지션 분석 전용 토큰을 입력하세요.")
    client = WebClient(token=bot_token, timeout=15, retry_handlers=[])
    auth = client.auth_test()
    if not auth.get("bot_id") or not auth.get("user_id") or not auth.get("team_id"):
        raise ValueError("Bot User OAuth Token의 Slack 봇 정보를 확인할 수 없습니다.")
    if settings.get("team_id") and auth["team_id"] != settings["team_id"]:
        raise ValueError("Slack 토큰의 워크스페이스가 settings.toml과 일치하지 않습니다.")
    if settings.get("bot_user_id") and auth["user_id"] != settings["bot_user_id"]:
        raise ValueError("Slack 토큰의 봇 사용자가 settings.toml과 일치하지 않습니다.")
    bot = client.bots_info(bot=auth["bot_id"])["bot"]
    if bot.get("app_id") != settings["app_id"] or bot.get("user_id") != auth["user_id"]:
        raise ValueError("입력한 Slack App ID와 Bot User OAuth Token의 앱이 일치하지 않습니다.")
    channel = client.conversations_info(channel=settings["channel_id"])["channel"]
    if not channel.get("is_private") or channel.get("is_archived") or channel.get("is_ext_shared"):
        raise ValueError("Slack 채널은 보관되지 않은 비공개 워크스페이스 채널이어야 합니다.")
    if channel.get("name") != settings.get("channel_name", "position-analyst"):
        raise ValueError("설정한 채널 ID가 #position-analyst를 가리키는지 확인하세요.")
    required = {auth["user_id"], settings["user_id"]}
    if len(required) != 2:
        raise ValueError("지정 사용자 ID와 봇 사용자 ID는 달라야 합니다.")
    members = set()
    cursor = None
    while True:
        page = client.conversations_members(channel=settings["channel_id"], cursor=cursor, limit=200)
        members.update(page["members"])
        cursor = page.get("response_metadata", {}).get("next_cursor")
        if required <= members or not cursor:
            break
    if not required <= members:
        raise ValueError("비공개 채널에 포지션 분석 전용 봇과 지정 사용자를 초대하세요.")
    scope = {**settings, "team_id": auth["team_id"], "bot_user_id": auth["user_id"], "bot_id": auth["bot_id"]}
    return client, app_token, bot_token, scope


def incoming(payload, scope):
    event = payload.get("event", {})
    if (payload.get("type") != "event_callback" or payload.get("team_id") != scope["team_id"]
            or payload.get("api_app_id") != scope["app_id"] or event.get("type") != "message"
            or event.get("subtype") not in (None, "file_share") or event.get("hidden")
            or event.get("bot_id") or event.get("app_id") or event.get("bot_profile")
            or event.get("channel") != scope["channel_id"]
            or event.get("user") != scope["user_id"] or event.get("user") == scope["bot_user_id"]):
        return None
    ts = event.get("ts") or ""
    thread = event.get("thread_ts") or ts
    event_id = payload.get("event_id", "")
    if not re.fullmatch(TS, ts) or not re.fullmatch(TS, thread) or not re.fullmatch(r"Ev[A-Za-z0-9]+", event_id):
        return None
    raw = event.get("text", "")
    text = (raw if isinstance(raw, str) else "").replace(f"<@{scope['bot_user_id']}>", "").strip()
    files = [file["id"] for file in (event.get("files") or []) if isinstance(file, dict)
             and isinstance(file.get("id"), str) and re.fullmatch(r"F[A-Z0-9]+", file["id"])]
    if not (text or files):
        return None
    kind = "status" if not files and re.sub(r"[^가-힣a-zA-Z0-9]", "", text) in STATUS else "analysis"
    return {"event_id": event_id, "channel": scope["channel_id"], "thread": thread, "ts": ts,
            "kind": kind, "text": text, "files": list(dict.fromkeys(files))}


def request_permalink(client, request):
    channel, ts = request["channel"], request["ts"]
    try:
        reply = client.chat_getPermalink(channel=channel, message_ts=ts)
        url = reply.get("permalink")
        if reply.get("ok") and reply.get("channel") == channel and isinstance(url, str) and valid_url(url):
            parsed = urlsplit(url)
            query = parse_qs(parsed.query, keep_blank_values=True)
            if (parsed.scheme == "https" and parsed.hostname.endswith(".slack.com")
                    and parsed.path == f"/archives/{channel}/p{ts.replace('.', '')}"
                    and query.get("cid", [channel]) == [channel]
                    and query.get("thread_ts", [request["thread"]]) == [request["thread"]]):
                return url
    except Exception as error:
        LOG.warning("Slack 요청 링크 조회 실패 (%s)", type(error).__name__)
    return None


def unlink_model_request(match):
    if match["empty"]:
        return "Slack 메시지"
    label = match["markdown"] or match["slack"]
    url = match["url"] or match["href"]
    # A generic '요청 원문' label may legitimately refer to a brief outside Slack.
    if re.fullmatch(ARCHIVES + "/?", url, re.I):
        return label
    if REQUEST_LABEL.fullmatch(label) and ("slack" in label.casefold() or re.match(ARCHIVES + "/", url, re.I)):
        return label
    return match[0]


class Service:
    analysis_receipt = "공고의 요구사항과 제공하신 경험을 대조해 준비 방향을 정리하겠습니다."

    def __init__(self, store, client, token, scope, analyst):
        self.store = store
        self.client = client
        self.token = token
        self.scope = scope
        self.analyst = analyst

    def receive(self, payload):
        if not (event := incoming(payload, self.scope)):
            return False
        action = ("이 스레드에 기록된 최근 처리 단계를 조회하겠습니다."
                  if event["kind"] == "status" else self.analysis_receipt)
        receipt = receipt_text(event["channel"], event["ts"], event["thread"], action)
        if self.store.accept(event, receipt=receipt):
            LOG.info("Slack 요청 접수 (%s, %s)", event["thread"], event["kind"])
            return True
        return False

    def analyze_next(self):
        if not (request := self.store.next_request("analysis")):
            return False
        key = request["id"]
        try:
            self.store.stage(key, "제공 자료 확인 중", "처리를 시작했습니다. 제공 자료를 확인한 뒤 포지션과 경험을 대조합니다.")
            materials = (json.loads(request["materials"]) if request["materials"] is not None
                         else collect(request["text"], json.loads(request["files"]), self.client, self.token))
            self.store.materials(key, materials)
            self.store.stage(key, "Codex 포지션 분석 중")
            answer = self.analyst.analyze(request, materials, self.store.history(request), self.store.cases(request))
            # The model may quote an invented or older request URL. Only Slack supplies the current citation.
            body = MODEL_LINK.sub(unlink_model_request, render(answer))
            url = request_permalink(self.client, request)
            citation = title_link("Slack 요청 메시지", url) if url else "Slack 요청 메시지 링크를 확인하지 못했습니다."
            self.store.finish(key, split_message(f"{body}\n\n{citation}"), answer)
            LOG.info("분석 완료 (%s)", request["ts"])
        except Exception as error:
            LOG.warning("분석 중단 (%s, %s)", request["ts"], type(error).__name__)
            detail = str(error) if isinstance(error, AnalysisError) else "로컬 자료 처리 중 오류가 발생했습니다."
            self.store.finish(key, [f"이번 요청의 분석을 마치지 못했습니다. {detail} 같은 스레드에서 요청을 다시 보낼 수 있습니다."], failed=True)
        return True

    def status_next(self):
        if not (request := self.store.next_request("status")):
            return False
        self.store.finish(request["id"], [self.store.status(request)])
        return True

    def post_next(self, clock=None):
        from slack_sdk.errors import SlackApiError

        clock = time.time() if clock is None else clock
        if not (post := self.store.next_post(clock)):
            return False
        key = post["id"]
        try:
            reply = self.client.chat_postMessage(channel=post["channel"], thread_ts=post["thread"],
                                                 unfurl_links=False, unfurl_media=False, **slack_reply(post["body"]))
            self.store.posted(key, "sent", reply["ts"])
        except SlackApiError as error:
            code = error.response.status_code
            if code == 429:
                retry = error.response.headers.get("Retry-After", "1")
                self.store.posted(key, "pending", due=clock + (max(1, int(retry)) if str(retry).isdigit() else 1))
            elif code >= 500 or error.response.get("error") in {"fatal_error", "internal_error", "request_timeout"}:
                self.store.posted(key, "unknown")
                LOG.warning("Slack 답글 전송 결과 확인 필요 (답글 번호 %s)", key)
            else:
                self.store.posted(key, "rejected")
                LOG.warning("Slack 답글 전송 거절 (답글 번호 %s)", key)
        except Exception as error:
            self.store.posted(key, "unknown")
            LOG.warning("Slack 답글 전송 결과 확인 필요 (답글 번호 %s, %s)", key, type(error).__name__)
        return True


@contextmanager
def single_instance(path):
    with path.open("a+b") as file:
        file.seek(0)
        if os.name == "nt":
            import msvcrt

            try:
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise ValueError("이 역할의 Slack 실행기가 이미 실행 중입니다.") from None
        else:
            import fcntl

            try:
                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise ValueError("이 역할의 Slack 실행기가 이미 실행 중입니다.") from None
        yield


def socket_client(client, app_token, scope):
    from slack_sdk.socket_mode import SocketModeClient

    socket = SocketModeClient(app_token=app_token, web_client=client, auto_reconnect_enabled=True, concurrency=1)
    hello = threading.Event()
    valid = threading.Event()

    def handshake(_client, message, _raw):
        if message.get("type") != "hello":
            return
        app_id = (message.get("connection_info") or {}).get("app_id")
        if app_id == scope["app_id"]:
            valid.set()
        else:
            valid.clear()
        hello.set()

    socket.message_listeners.append(handshake)
    return socket, hello, valid


def serve(runtime, service, app_token, *, role="Position_Analyst", meeting_receiver=None, executable=None):
    from Agent.Common.mention_meeting import MentionMeeting
    from Agent.Common.slack_receipts import SlackReceipts
    from Agent.Common.workspace_tools import WorkspaceTools
    from slack_sdk.socket_mode.response import SocketModeResponse

    service.store.recover()
    receipts = SlackReceipts(runtime, service.client, service.scope)
    workspace = WorkspaceTools(role, runtime, service.client, service.scope, receipts=receipts)
    mentions = MentionMeeting(role, runtime, service.client, service.scope, executable=executable, receipts=receipts)
    socket, hello, valid_socket = socket_client(service.client, app_token, service.scope)
    signal = threading.Event()
    shutdown = threading.Event()

    def receive(connection, request):
        try:
            if request.type == "events_api":
                if not valid_socket.is_set():
                    return
                if (not workspace.accept(request.payload)
                        and not (meeting_receiver and meeting_receiver.receive(request.payload))
                        and not mentions.accept(request.payload)):
                    service.receive(request.payload)
            connection.send_socket_mode_response(SocketModeResponse(envelope_id=request.envelope_id))
            signal.set()
        except Exception as error:
            LOG.warning("이벤트 저장 또는 수신 확인 실패 (%s)", type(error).__name__)

    def analyze():
        while not shutdown.is_set() and not (runtime / "stop").exists():
            if (not workspace.process_next() and not (meeting_receiver and meeting_receiver.process_next())
                    and not mentions.process_next() and not service.analyze_next()):
                signal.wait(0.5)
                signal.clear()

    socket.socket_mode_request_listeners.append(receive)
    analyst_thread = threading.Thread(target=analyze, name="position-analysis", daemon=True)
    try:
        receipts.start()
        socket.connect()
        if not hello.wait(8) or not valid_socket.is_set():
            raise ValueError("Socket Mode 응답의 App ID가 설정과 일치하는지 확인하세요.")
        analyst_thread.start()
        LOG.info("Socket Mode 연결 완료 (앱 %s · 봇 사용자 %s · 채널 %s)", service.scope["app_id"],
                 service.scope["bot_user_id"], service.scope["channel_id"])
        while not (runtime / "stop").exists():
            service.status_next()
            if service.post_next():
                # Slack permits about one message per second per channel.
                time.sleep(1)
            else:
                signal.wait(0.4)
                signal.clear()
    finally:
        shutdown.set()
        signal.set()
        socket.close()
        receipts.close()
        if analyst_thread.is_alive():
            LOG.info("진행 중인 Codex 분석 저장 대기")
            analyst_thread.join()
        LOG.info("Socket Mode 종료")


def configure_logging(runtime):
    LOG.setLevel(logging.INFO)
    handler = RotatingFileHandler(runtime / "position-analyst.log", maxBytes=512000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOG.addHandler(handler)
    logging.getLogger("slack_sdk").setLevel(logging.CRITICAL)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("serve", "doctor", "doctor-codex", "status", "resolve"))
    parser.add_argument("--codex")
    parser.add_argument("--post-id", type=int)
    result = parser.add_mutually_exclusive_group()
    result.add_argument("--sent-ts")
    result.add_argument("--confirmed-absent", action="store_true")
    args = parser.parse_args()
    runtime = RUNTIME
    runtime.mkdir(exist_ok=True)
    configure_logging(runtime)
    try:
        if args.command == "doctor-codex":
            analyst = CodexAnalyst(ROOT.parents[1], runtime, args.codex)
            analyst.login()
            answer = analyst.analyze({"text": "[가상 진단] 샘플사 QA 운영 제안. 체크리스트 설계 경험을 원합니다. "
                                               "제가 동아리 반납 체크리스트를 직접 설계했습니다."}, [], [])
            print(render(answer))
            return 0
        if args.command in {"status", "resolve"}:
            store = Store(runtime / "slack.sqlite3")
            if args.command == "resolve":
                if not args.post_id or (not args.confirmed_absent and not re.fullmatch(TS, args.sent_ts or "")):
                    raise ValueError("답글 번호와 전송된 Slack 타임스탬프 또는 전송되지 않았다는 확인이 필요합니다.")
                store.resolve(args.post_id, args.sent_ts)
            print(json.dumps(store.report(), ensure_ascii=False, indent=2))
            return 0
        if args.command == "doctor":
            client, app_token, _, scope = identify(config(runtime))
            socket, hello, valid = socket_client(client, app_token, scope)
            try:
                socket.connect()
                if not hello.wait(8) or not valid.is_set():
                    raise ValueError("Socket Mode 앱 수준 토큰의 App ID를 확인하세요.")
            finally:
                socket.close()
            CodexAnalyst(ROOT.parents[1], runtime, args.codex).login()
            print(json.dumps(scope, ensure_ascii=False, indent=2))
            return 0
        with single_instance(runtime / "run.lock"):
            (runtime / "serve.pid").write_text(str(os.getpid()), encoding="ascii")
            try:
                client, app_token, bot_token, scope = identify(config(runtime))
                analyst = CodexAnalyst(ROOT.parents[1], runtime, args.codex)
                analyst.login()
                store = Store(runtime / "slack.sqlite3")
                store.bind(encode({k: scope[k] for k in ("team_id", "app_id", "bot_user_id", "channel_id", "user_id")}))
                serve(runtime, Service(store, client, bot_token, scope, analyst), app_token, executable=analyst.binary)
            finally:
                (runtime / "serve.pid").unlink(missing_ok=True)
    except Exception as error:
        from slack_sdk.errors import SlackApiError

        if isinstance(error, SlackApiError):
            code = str(error.response.get("error", "api_error"))
            detail = "Slack 확인 실패 · " + (code if re.fullmatch(r"[a-z0-9_]+", code) else "api_error")
        else:
            detail = str(error) if isinstance(error, (AnalysisError, ValueError)) else type(error).__name__
        if isinstance(error, json.JSONDecodeError):
            detail = "Slack 설정 JSON을 읽을 수 없습니다."
        LOG.error("실행 중단 · %s", detail)
        print(detail)
        return 1
    return 0
