import logging
import os
import threading
import time

from Agent.Common.slack_reply import slack_reply
from Agent.Common.slack_receipts import SlackReceipts

from codex_model import ModelError
from manager import CONFIRM, compact
from slack_archive import file_id_valid, process_archive, target_text
from storage import describe_request_status, file_lock


LOG = logging.getLogger("project_manager")
STATUS_REQUESTS = {
    "지금어디까지됐어", "지금어디까지진행됐어", "현재요청진행상황", "현재요청진행상황알려줘",
    "이요청어디까지됐어", "이안건어디까지됐어", "진행상황알려줘", "어디까지됐어",
}


class ThreadReply:
    def __init__(self, store, client, event, receipts=None):
        self.store, self.client, self.event = store, client, event
        self.receipts = receipts
        self.key = event["event_key"]
        self.ts = store.progress_ts(self.key)
        self.last = None

    def finish_receipt(self):
        if self.receipts:
            self.receipts.finish(self.event["channel"], self.key.rsplit(":", 1)[-1])

    def post(self, text):
        return self.client.chat_postMessage(channel=self.event["channel"], thread_ts=self.event["thread_ts"],
                                            unfurl_links=False, unfurl_media=False, **slack_reply(text))

    def update(self, text):
        return self.client.chat_update(channel=self.event["channel"], ts=self.ts, **slack_reply(text))

    def progress(self, text):
        if text == self.last:
            return
        try:
            if self.ts:
                self.update(text)
            elif self.store.claim_progress(self.key):
                self.ts = self.post(text)["ts"]
                self.store.save_progress(self.key, self.ts)
            if self.ts:
                self.finish_receipt()
            self.last = text
        except Exception as error:
            LOG.info("Slack 진행 안내 실패 (%s, %s)", self.key, type(error).__name__)

    def complete(self, text):
        from slack_sdk.errors import SlackApiError

        if self.ts:
            try:
                self.update(text)
                self.finish_receipt()
                return
            except SlackApiError as error:
                if error.response.get("error") != "message_not_found":
                    raise
                self.ts = ""
                self.store.save_progress(self.key, "")
        self.post(text)
        self.finish_receipt()


def deliver(store, notice, reply):
    from slack_sdk.errors import SlackApiError

    key = notice.key
    store.delivery(key, "sending")
    try:
        notice.complete(reply[:35000])
    except SlackApiError as error:
        if error.response.status_code == 429:
            store.delivery(key, "pending")
            time.sleep(min(int(error.response.headers.get("Retry-After", "1")), 30))
        else:
            store.delivery(key, "failed")
            LOG.warning("Slack 답글 거절 (%s)", key)
    except Exception as error:
        # Editing an existing message is safe to retry without creating a duplicate.
        store.delivery(key, "pending" if notice.ts else "unknown")
        LOG.warning("Slack 답글 결과 확인 필요 (%s, %s)", key, type(error).__name__)
        if notice.ts:
            time.sleep(5)
    else:
        store.delivery(key, "sent")


def answer_status_query(store, event):
    if event["reply"] is not None:
        return event["reply"]
    status = store.request_status(event["session"], before=event["event_key"])
    reply = describe_request_status(status)
    store.finish_status_query(event["event_key"], reply)
    return reply


def accept(store, settings, payload, bot_user, receipts=None):
    event = payload.get("event", {})
    if (payload.get("type") != "event_callback" or payload.get("team_id") != settings["team_id"]
            or (settings.get("app_id") and payload.get("api_app_id") != settings["app_id"])
            or event.get("type") != "message" or event.get("bot_id") or event.get("app_id")
            or event.get("bot_profile") or event.get("hidden") or event.get("edited")
            or event.get("channel") != settings["channel_id"] or event.get("user") != settings["user_id"]
            or event.get("user") == bot_user):
        return False
    ts, thread, message = event.get("ts"), event.get("thread_ts"), event.get("text")
    if not ts or not isinstance(message, str) or not message.strip():
        return False
    archive = target_text(message) is not None
    subtype = event.get("subtype")
    if subtype and (subtype != "file_share" or not archive):
        return False
    file_ids = []
    if archive and isinstance(event.get("files"), list):
        file_ids = list(dict.fromkeys(item["id"] for item in event["files"]
                                      if isinstance(item, dict) and file_id_valid(item.get("id"))))
    channel = settings["channel_id"]
    prefix = f"slack:{settings['team_id']}:{channel}:"
    source = "slack-status" if compact(message) in STATUS_REQUESTS else "slack"
    key = prefix + ts
    added = store.enqueue(key, prefix + (thread or ts), source, channel, thread or ts, message.strip(), file_ids)
    pending = store.event(key) if receipts and not added else None
    if receipts and (added or (pending and pending["reply"] is None and pending["thread_ts"] == (thread or ts)
                               and pending["message"] == message.strip())):
        if source == "slack-status":
            action = "이 스레드에서 마지막으로 기록된 진행 단계를 조회하겠습니다."
        elif archive:
            action = "첨부 파일과 보관할 프로젝트를 확인하겠습니다."
        elif message.strip().rstrip(" .!?。") in CONFIRM:
            action = "이 스레드에서 확정할 변경안과 저장 대상을 확인하겠습니다."
        else:
            action = "대상 프로젝트와 요청에 필요한 자료를 확인하겠습니다."
        receipts.enqueue(payload, action)
    return added


def identity(settings):
    from slack_sdk import WebClient

    bot_token = os.environ.get("SLACK_BOT_TOKEN", "")
    if not bot_token.startswith("xoxb-"):
        raise ValueError("Slack 봇 토큰을 설정하세요")
    client = WebClient(token=bot_token, timeout=15, retry_handlers=[])
    auth = client.auth_test()
    bot_user = auth.get("user_id")
    if (auth.get("team_id") != settings["team_id"] or not auth.get("bot_id") or not bot_user
            or (settings.get("bot_user_id") and bot_user != settings["bot_user_id"])):
        raise ValueError("Slack 봇 토큰의 워크스페이스 또는 봇 사용자를 확인하세요")
    return client, bot_user


def check(settings):
    app_token = os.environ.get("SLACK_APP_TOKEN", "")
    if not app_token.startswith("xapp-"):
        raise ValueError("Slack 앱 수준 토큰을 설정하세요")
    client, bot_user = identity(settings)
    info = client.conversations_info(channel=settings["channel_id"])["channel"]
    if not info.get("is_private") or info.get("is_archived"):
        raise ValueError("지정한 Slack 채널이 사용 가능한 비공개 채널인지 확인하세요")
    cursor = None
    found = set()
    while True:
        page = client.conversations_members(channel=settings["channel_id"], cursor=cursor, limit=200)
        found.update(page["members"])
        cursor = page.get("response_metadata", {}).get("next_cursor")
        if not cursor or {bot_user, settings["user_id"]} <= found:
            break
    if not {bot_user, settings["user_id"]} <= found:
        raise ValueError("Slack 채널에서 봇 및 지정 사용자 멤버십을 확인하세요")
    return client, bot_user, app_token


def serve(manager, settings, runtime):
    from Agent.Common.mention_meeting import MentionMeeting
    from Agent.Common.workspace_tools import WorkspaceTools
    from slack_sdk.socket_mode import SocketModeClient
    from slack_sdk.socket_mode.response import SocketModeResponse

    store = manager.store
    if unknown := store.recover_deliveries():
        LOG.warning("이전 종료 시 Slack 답글 발송 결과 확인 필요 (%s건)", unknown)
    client, bot_user, app_token = check(settings)
    scope = {**settings, "bot_user_id": bot_user}
    receipts = SlackReceipts(runtime, client, scope)
    workspace = WorkspaceTools("Project_Manager", runtime, client, settings, receipts=receipts)
    mentions = MentionMeeting("Project_Manager", runtime, client, scope,
                              executable=manager.model.binary, receipts=receipts)
    socket = SocketModeClient(app_token=app_token, web_client=client)
    signal = threading.Event()
    status_signal = threading.Event()
    shutdown = threading.Event()
    stopping = runtime / "stop"

    def receive(connection, request):
        try:
            if request.type == "events_api":
                if not workspace.accept(request.payload) and not mentions.accept(request.payload):
                    accept(store, settings, request.payload, bot_user, receipts)
            connection.send_socket_mode_response(SocketModeResponse(envelope_id=request.envelope_id))
            signal.set()
            status_signal.set()
        except Exception as error:
            LOG.warning("Slack 이벤트 저장 또는 확인 실패 (%s)", type(error).__name__)

    def serve_status():
        while not shutdown.is_set() and not stopping.exists():
            if event := store.waiting("slack-status"):
                reply = answer_status_query(store, event)
                deliver(store, ThreadReply(store, client, event, receipts), reply)
                continue
            status_signal.wait(1)
            status_signal.clear()

    socket.socket_mode_request_listeners.append(receive)
    status_worker = threading.Thread(target=serve_status, name="slack-request-status", daemon=True)
    receipts.start()
    try:
        socket.connect()
        status_worker.start()
        LOG.info("Socket Mode 시작 (%s)", bot_user)
        due_sync = 0
        failed_key = None
        while not stopping.exists():
            if workspace.process_next() or mentions.process_next():
                continue
            if event := store.waiting():
                key = event["event_key"]
                notice = ThreadReply(store, client, event, receipts)
                try:
                    with file_lock(runtime / "work.lock"):
                        request = store.event(key)
                        target = target_text(request["message"])
                        if target is not None:
                            reply = process_archive(manager, client, settings, request, target, notice.progress)
                        else:
                            reply = manager.process(request, notice.progress)
                except ModelError:
                    if failed_key != key:
                        failed_key = key
                        retry_stage = "Codex 응답이 지연되어 다시 시도하고 있습니다."
                        store.save_request_stage(key, retry_stage)
                        notice.progress(retry_stage)
                        for _ in range(10):
                            if stopping.exists():
                                break
                            time.sleep(1)
                        continue
                    reply = "Codex 응답 지연으로 이번 요청을 마치지 못했습니다. 같은 스레드에서 요청을 다시 보내 주세요."
                    store.finish(event, store.state(event["session"]), reply,
                                 stage="Codex 응답 지연으로 요청을 마치지 못했습니다.")
                failed_key = None
                deliver(store, notice, reply)
                continue
            if time.monotonic() >= due_sync:
                with file_lock(runtime / "work.lock"):
                    manager.recover()
                due_sync = time.monotonic() + 45
            signal.wait(1)
            signal.clear()
    finally:
        shutdown.set()
        status_signal.set()
        if status_worker.is_alive():
            status_worker.join(timeout=16)
        socket.close()
        receipts.close()
        LOG.info("Socket Mode 종료")
