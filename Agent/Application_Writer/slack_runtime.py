import argparse
import html
import logging
import os
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from Agent.Common.slack_reply import slack_reply
from Agent.Common.slack_settings import read_settings
from Agent.Common.workspace_tools import WorkspaceTools

from .storage import Store, encode
from .writer import Codex, ModelError, Writer


ROOT = Path(__file__).resolve().parent
RUNTIME = ROOT / ".runtime"
METADATA = "application_writer_reply"
LOG = logging.getLogger("application_writer")
TIMESTAMP = re.compile(r"^\d+\.\d{6}$")


def accept(store, scope, payload, *, receipts=None):
    event = payload.get("event", {})
    if (payload.get("type") != "event_callback" or payload.get("team_id") != scope["team_id"]
            or payload.get("api_app_id") != scope["app_id"] or event.get("type") != "message"
            or event.get("channel") != scope["channel_id"] or event.get("user") != scope["user_id"]
            or event.get("bot_id") or event.get("app_id") or event.get("bot_profile") or event.get("hidden")
            or event.get("subtype") not in (None, "file_share")):
        return False
    event_id, ts = payload.get("event_id"), event.get("ts")
    thread = event.get("thread_ts") or ts
    if not (event_id and ts and thread and TIMESTAMP.fullmatch(ts) and TIMESTAMP.fullmatch(thread)):
        return False
    text = html.unescape(event.get("text") or "")
    text = re.sub(rf"^\s*<@{re.escape(scope['bot_user_id'])}>\s*", "", text, count=1)
    attachments = len(event.get("files") or [])
    if not text.strip() and not attachments:
        return False
    accepted = store.accept(event_id, ts, thread, text, attachments)
    if receipts and (accepted or store.is_queued(ts, thread)):
        action = ("이 스레드의 이전 본문과 새 요청을 확인해 답하겠습니다." if thread != ts else
                  "요청하신 글의 목적과 조건을 확인해 본문이나 검토 의견을 작성하겠습니다.")
        receipts.enqueue(payload, action)
    return accepted


def identity(settings):
    from slack_sdk import WebClient

    token = os.environ.get("APPLICATION_WRITER_SLACK_BOT_TOKEN", "")
    app_token = os.environ.get("APPLICATION_WRITER_SLACK_APP_TOKEN", "")
    if not token.startswith("xoxb-") or not app_token.startswith("xapp-"):
        raise ValueError("manage.ps1 Secrets에서 전용 봇 토큰과 앱 수준 토큰을 입력하세요.")
    client = WebClient(token=token, timeout=15, retry_handlers=[])
    auth = client.auth_test()
    if auth.get("team_id") != settings["team_id"] or not auth.get("bot_id") or not auth.get("user_id"):
        raise ValueError("전용 봇 토큰의 워크스페이스와 봇 사용자 ID를 확인하세요.")
    bot = client.bots_info(bot=auth["bot_id"])["bot"]
    if bot.get("app_id") != settings["app_id"] or bot.get("user_id") != auth["user_id"]:
        raise ValueError("전용 앱의 Bot User OAuth Token을 다시 확인하세요.")
    channel = client.conversations_info(channel=settings["channel_id"])["channel"]
    if (not channel.get("is_private") or channel.get("is_archived") or channel.get("is_ext_shared")
            or channel.get("is_org_shared")):
        raise ValueError("공유되지 않은 활성 비공개 채널을 사용하세요.")
    required = {auth["user_id"], settings["user_id"]}
    cursor = None
    while required:
        page = client.conversations_members(channel=settings["channel_id"], cursor=cursor, limit=200)
        required.difference_update(page["members"])
        cursor = page.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break
    if required:
        raise ValueError("지정한 사용자와 전용 봇을 비공개 채널에 초대하세요.")
    scope = {key: settings[key] for key in ("app_id", "team_id", "channel_id", "user_id")}
    scope.update(bot_user_id=auth["user_id"], bot_id=auth["bot_id"])
    return client, app_token, scope


@contextmanager
def connected(client, app_token, scope, store=None, wake=None, workspace=None, mentions=None, receipts=None):
    from slack_sdk.socket_mode import SocketModeClient
    from slack_sdk.socket_mode.response import SocketModeResponse

    socket = SocketModeClient(app_token=app_token, web_client=client, concurrency=1)
    ready = threading.Event()
    matching_app = threading.Event()

    def hello(_client, message, _raw):
        if message.get("type") == "hello":
            app_id = message.get("connection_info", {}).get("app_id")
            if app_id == scope["app_id"]:
                matching_app.set()
            else:
                matching_app.clear()
            ready.set()

    def receive(connection, request):
        try:
            if store is not None and matching_app.is_set() and request.type == "events_api":
                if ((workspace and workspace.accept(request.payload)) or (mentions and mentions.accept(request.payload))
                        or accept(store, scope, request.payload, receipts=receipts)):
                    wake.set()
            connection.send_socket_mode_response(SocketModeResponse(envelope_id=request.envelope_id))
        except Exception as error:
            LOG.warning("Slack 이벤트 저장 또는 ACK 실패 (%s)", type(error).__name__)

    socket.message_listeners.append(hello)
    socket.socket_mode_request_listeners.append(receive)
    try:
        if receipts:
            receipts.start()
        socket.connect()
        if not ready.wait(15) or not matching_app.is_set():
            raise ValueError("Socket Mode에서 전용 앱 ID를 확인하지 못했습니다. 앱 수준 토큰을 확인하세요.")
        yield socket
    finally:
        socket.close()
        if receipts:
            receipts.close()


def delivery_key(post):
    return f"{post['id']}:{post['request_id']}:{post['part']}"


def send(store, client, scope, post, now, *, receipts=None):
    from slack_sdk.errors import SlackApiError

    try:
        response = client.chat_postMessage(channel=scope["channel_id"], thread_ts=post["thread"],
                                           unfurl_links=False, unfurl_media=False, **slack_reply(post["text"]),
                                           metadata={"event_type": METADATA,
                                                     "event_payload": {"delivery_key": delivery_key(post)}})
    except SlackApiError as error:
        status = error.response.status_code
        code = error.response.get("error", "")
        if status == 429 or code == "ratelimited":
            wait = error.response.headers.get("Retry-After", "5")
            store.delivery(post["id"], "pending", due=now + (int(wait) if str(wait).isdigit() else 5))
        elif status >= 500 or code in {"fatal_error", "internal_error", "request_timeout", "service_unavailable"}:
            store.delivery(post["id"], "unknown", due=now + 5)
        else:
            LOG.warning("Slack이 답글 %s 전송을 거절했습니다 (%s)", post["id"], code)
            store.delivery(post["id"], "rejected")
    except Exception as error:
        LOG.warning("Slack 답글 %s 전송 결과 미확인 (%s)", post["id"], type(error).__name__)
        store.delivery(post["id"], "unknown", due=now + 5)
    else:
        if slack_ts := response.get("ts"):
            store.delivery(post["id"], "sent", slack_ts)
            if receipts:
                receipts.finish(scope["channel_id"], post["ts"])
        else:
            store.delivery(post["id"], "unknown", due=now + 5)


def reconcile(store, client, scope, post, now, *, receipts=None):
    retry = 120
    try:
        cursor = None
        while True:
            page = client.conversations_replies(channel=scope["channel_id"], ts=post["thread"],
                                                cursor=cursor, limit=100, include_all_metadata=True)
            for message in page["messages"]:
                metadata = message.get("metadata") or {}
                if (message.get("user") == scope["bot_user_id"] or message.get("bot_id") == scope["bot_id"]):
                    if (metadata.get("event_type") == METADATA
                            and (metadata.get("event_payload") or {}).get("delivery_key") == delivery_key(post)
                            and message.get("ts")):
                        store.delivery(post["id"], "sent", message["ts"])
                        if receipts:
                            receipts.finish(scope["channel_id"], post["ts"])
                        return
            cursor = page.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                break
    except Exception as error:
        LOG.warning("Slack 답글 %s 조회 실패 (%s)", post["id"], type(error).__name__)
        response = getattr(error, "response", None)
        if response is not None and response.status_code == 429:
            retry_after = response.headers.get("Retry-After", "120")
            retry = max(retry, int(retry_after)) if str(retry_after).isdigit() else retry
    # A missing or unreadable Slack reply does not prove that a previous POST failed.
    store.delivery(post["id"], "unknown", due=now + retry)


@contextmanager
def single_worker(runtime):
    import msvcrt

    with (runtime / "worker.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise ValueError("이미 실행 중인 지원서 작성 봇이 있습니다.") from None
        pid = runtime / "server.pid"
        pid.write_text(str(os.getpid()), encoding="ascii")
        try:
            yield
        finally:
            pid.unlink(missing_ok=True)
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def serve(runtime, settings, store, model):
    from Agent.Common.mention_meeting import MentionMeeting
    from Agent.Common.slack_receipts import SlackReceipts

    with single_worker(runtime):
        client, token, scope = identity(settings)
        store.bind(scope)
        model.login()
        store.recover()
        wake = threading.Event()
        worker = Writer(store, model, ROOT.parent.parent)
        receipts = SlackReceipts(runtime, client, scope)
        workspace = WorkspaceTools("Application_Writer", runtime, client, scope, receipts=receipts)
        mentions = MentionMeeting("Application_Writer", runtime, client, scope, executable=model.binary, receipts=receipts)
        with connected(client, token, scope, store, wake, workspace, mentions, receipts):
            LOG.info("Socket Mode 준비 완료 · %s", encode(scope))
            send_after = 0
            while not (runtime / "stop").exists():
                now = time.time()
                if post := store.next_outbox("unknown", now):
                    reconcile(store, client, scope, post, now, receipts=receipts)
                if time.monotonic() >= send_after and (post := store.next_outbox("pending", now)):
                    send(store, client, scope, post, now, receipts=receipts)
                    send_after = time.monotonic() + 1.05
                    continue
                if workspace.process_next() or mentions.process_next():
                    continue
                if request := store.next_request():
                    try:
                        worker.process(request)
                    except ModelError as error:
                        LOG.warning("요청 %s · %s", request["id"], error)
                        notice = "작성 응답을 받지 못했습니다. 같은 스레드에 요청을 다시 보내 주세요."
                        store.finish(request, notice, [], [notice])
                    continue
                wake.wait(0.5)
                wake.clear()
            LOG.info("Socket Mode 종료")


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("serve", "check", "status"):
        commands.add_parser(action)
    resolve = commands.add_parser("resolve")
    resolve.add_argument("outbox_id", type=int)
    result = resolve.add_mutually_exclusive_group(required=True)
    result.add_argument("--slack-ts")
    result.add_argument("--absent", action="store_true")
    args = parser.parse_args()
    RUNTIME.mkdir(exist_ok=True)
    logging.getLogger("slack_sdk").setLevel(logging.CRITICAL)
    if args.action == "serve":
        logging.basicConfig(filename=RUNTIME / "application_writer.log", encoding="utf-8",
                            level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        store = Store(RUNTIME / "state.sqlite3")
        if args.action == "status":
            print(encode(store.status()))
        elif args.action == "resolve":
            if args.slack_ts and not TIMESTAMP.fullmatch(args.slack_ts):
                raise ValueError("Slack 메시지 타임스탬프는 초.마이크로초 형식입니다.")
            with single_worker(RUNTIME):
                store.resolve(args.outbox_id, args.slack_ts)
        else:
            config = read_settings(ROOT, require_slack=True)
            model = Codex(config["codex"], RUNTIME)
            if args.action == "serve":
                serve(RUNTIME, config["slack"], store, model)
            else:
                with single_worker(RUNTIME):
                    client, token, scope = identity(config["slack"])
                    model.login()
                    with connected(client, token, scope):
                        print(encode({**scope, "private_channel_membership": True,
                                      "socket_mode": True, "codex_chatgpt_login": True}))
    except (ModelError, ValueError) as error:
        LOG.error("%s", error)
        return 1
    except Exception as error:
        response = getattr(error, "response", None)
        code = response.get("error", "") if response is not None else ""
        LOG.error("실행이 중단됐습니다 (%s %s)", type(error).__name__, code)
        return 1
    return 0
