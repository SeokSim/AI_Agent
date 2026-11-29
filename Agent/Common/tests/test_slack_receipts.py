import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock

from Agent.Common.mention_meeting import MentionMeeting
from Agent.Common.slack_receipts import RECEIPT_EVENT, SlackReceipts
from Agent.Common.workspace_tools import WorkspaceTools


class Limited(Exception):
    class Response(dict):
        status_code = 429
        headers = {"Retry-After": "3"}

    response = Response(error="ratelimited")


class SlackReceiptTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = directory.name
        self.scope = {"app_id": "A1", "team_id": "T1", "channel_id": "C1", "user_id": "U1", "bot_user_id": "U9"}
        self.client = Mock()
        self.client.chat_postMessage.return_value = {"ts": "1700000002.000002"}
        self.receipts = SlackReceipts(self.runtime, self.client, self.scope)

    def event(self, **fields):
        return {"type": "event_callback", "api_app_id": "A1", "team_id": "T1",
                "event": {"type": "message", "channel": "C1", "ts": "1700000001.000001",
                          "user": "U1", **fields}}

    def test_socket_redelivery_and_restart_send_once_in_original_thread(self):
        thread = "1700000000.000007"
        self.assertTrue(self.receipts.enqueue(self.event(thread_ts=thread), "자료를 확인하겠습니다."))
        recovered = SlackReceipts(self.runtime, self.client, self.scope)
        self.assertFalse(recovered.enqueue(self.event(thread_ts=thread, type="app_mention"), "다시 검토하겠습니다."))
        self.assertTrue(recovered.post_next())
        self.assertFalse(self.receipts.post_next())
        sent = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(sent["thread_ts"], thread)
        self.assertEqual(sent["text"],
                         f"[접수] <https://app.slack.com/archives/C1/p1700000001000001?thread_ts={thread}&cid=C1"
                         "|요청을 확인했습니다.> 자료를 확인하겠습니다.")
        self.assertEqual(sent["metadata"]["event_type"], RECEIPT_EVENT)
        self.assertEqual(sent["metadata"]["event_payload"]["request_ts"], self.event()["event"]["ts"])

    def test_refuses_bot_wrong_user_wrong_scope_and_mutation_events(self):
        for fields in ({"bot_id": "B1"}, {"app_id": "A2"}, {"bot_profile": {"id": "B2"}},
                       {"user": "U0"}, {"user": "U9"}, {"hidden": True}, {"subtype": "message_changed"},
                       {"type": "message_metadata_posted"}, {"edited": {"user": "U1"}},
                       {"thread_ts": "invalid"}):
            with self.subTest(fields=fields):
                self.assertFalse(self.receipts.enqueue(self.event(**fields), "검토하겠습니다."))
        for fields in ({"team_id": "T2"}, {"api_app_id": "A2"}, {"type": "wrong"}):
            self.assertFalse(self.receipts.enqueue({**self.event(), **fields}, "검토하겠습니다."))
        self.assertFalse(self.receipts.post_next())

    def test_uncertain_reply_and_interrupted_send_are_never_reposted(self):
        self.receipts.enqueue(self.event(), "확인하겠습니다.")
        self.client.chat_postMessage.side_effect = TimeoutError
        self.assertTrue(self.receipts.post_next())
        queued = self.event(ts="1700000002.000002")
        self.receipts.enqueue(queued, "확인하겠습니다.")
        with self.receipts.db() as db:
            db.execute("UPDATE receipts SET state='sending' WHERE ts=?", (queued["event"]["ts"],))
        restarted = SlackReceipts(self.runtime, self.client, self.scope)
        self.assertFalse(restarted.post_next())
        with restarted.db() as db:
            self.assertEqual([row[0] for row in db.execute("SELECT state FROM receipts")], ["unknown", "unknown"])
        self.client.chat_postMessage.assert_called_once()

    def test_rate_limit_retry_and_completed_request_suppression(self):
        self.receipts.enqueue(self.event(), "확인하겠습니다.")
        self.client.chat_postMessage.side_effect = [Limited(), {"ts": "1700000003.000001"}]
        self.assertTrue(self.receipts.post_next(now=10))
        self.assertFalse(self.receipts.post_next(now=12))
        self.assertTrue(self.receipts.post_next(now=13))
        event = self.event(ts="1700000002.000002")
        self.receipts.enqueue(event, "답하겠습니다.")
        self.receipts.finish("C1", event["event"]["ts"])
        self.assertFalse(self.receipts.post_next())
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        quick = self.event(ts="1700000003.000003")
        self.receipts.finish("C1", quick["event"]["ts"])
        self.assertFalse(self.receipts.enqueue(quick, "늦은 안내입니다."))

    def test_project_participant_revalidated_for_current_scope_at_send(self):
        event = self.event(user="U2", channel="CP")
        current = {"U2"}
        self.receipts.register_guard("project", lambda channel, user: channel == "CP" and user in current)
        self.assertFalse(self.receipts.enqueue(event, "검토하겠습니다."))
        self.assertTrue(self.receipts.enqueue(event, "검토하겠습니다.", allowed_users=current, guard="project"))
        current.clear()
        self.assertTrue(self.receipts.post_next())
        self.client.chat_postMessage.assert_not_called()
        self.assertTrue(self.receipts.enqueue(self.event(), "확인하겠습니다."))
        other = SlackReceipts(self.runtime, self.client, {**self.scope, "user_id": "U3"})
        self.assertFalse(other.post_next())

    def test_receipt_thread_runs_while_work_loop_is_busy(self):
        received = threading.Event()

        def record(**kwargs):
            self.assertEqual(kwargs["thread_ts"], self.event()["event"]["ts"])
            self.assertIn("p1700000001000001|요청을 확인했습니다.", kwargs["text"])
            received.set()
            return {"ts": "1700000002.000002"}

        self.client.chat_postMessage.side_effect = record
        self.receipts.start()
        try:
            self.receipts.enqueue(self.event(), "요청을 분석하겠습니다.")
            self.assertTrue(received.wait(3))
        finally:
            self.receipts.close()
        self.assertFalse(self.receipts.thread.is_alive())

    def test_direct_meeting_mentions_only_notify_the_addressee_and_skip_receipts_in_history(self):
        runtime = Path(self.runtime)
        registry = runtime / "rooms.json"
        registry.write_text(json.dumps({"team_id": "T1", "user_id": "U1",
                                        "roles": {"Project_Lead": {"app_id": "A1", "bot_id": "B9", "bot_user_id": "U9"}},
                                        "channels": {"CP": ["Project_Lead"]}}))
        engine = MentionMeeting("Project_Lead", runtime, self.client, self.scope, receipts=self.receipts,
                                registry_path=registry, projects_path=runtime / "unused", documents=Mock())
        root = self.event(channel="CP", text="<@U9> 출시 전에 무엇을 확인할까요?")
        self.assertFalse(engine.accept(self.event(channel="CP", text="<@U8> 먼저 검토해 주세요")))
        self.assertTrue(engine.accept(root))
        self.assertTrue(engine.accept({**root, "event": {**root["event"], "type": "app_mention"}}))
        self.client.conversations_info.return_value = {"channel": {"id": "CP", "is_private": True}}
        self.assertTrue(self.receipts.post_next())
        notice = self.client.chat_postMessage.call_args.kwargs
        self.client.chat_postMessage.assert_called_once()
        self.assertEqual(notice["thread_ts"], root["event"]["ts"])
        self.client.conversations_replies.return_value = {"messages": [root["event"], {
            **notice, "app_id": "A1", "bot_id": "B9", "ts": "1700000002.000002"}]}
        self.assertEqual(list(engine.messages({"channel": "CP", "thread": root["event"]["ts"]})), [root["event"]])

    def test_workspace_writes_are_acknowledged_once_and_forwarded_lead_reads_keep_their_owner(self):
        forwarded = Mock()
        tools = WorkspaceTools("Project_Lead", Path(self.runtime), self.client, self.scope,
                               read_handler=forwarded, receipts=self.receipts)
        rejected = self.event(user="U2", text="도구 쓰기 자료 저장")
        self.assertFalse(tools.accept(rejected))
        delegated = self.event(text="도구 읽기 자료 확인")
        self.assertTrue(tools.accept(delegated))
        forwarded.assert_called_once_with(delegated)
        self.assertFalse(self.receipts.post_next())
        write = self.event(text="도구 쓰기 자료 저장", ts="1700000002.000002", thread_ts="1700000000.000001")
        self.assertTrue(tools.accept(write))
        self.assertTrue(tools.accept(write))
        self.assertTrue(self.receipts.post_next())
        self.assertFalse(self.receipts.post_next())
        self.assertIn("변경과 저장 대상", self.client.chat_postMessage.call_args.kwargs["text"])
        self.assertEqual(self.client.chat_postMessage.call_args.kwargs["thread_ts"], write["event"]["thread_ts"])


if __name__ == "__main__":
    unittest.main()
