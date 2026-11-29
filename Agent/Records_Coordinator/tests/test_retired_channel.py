import json
from pathlib import Path
from tempfile import TemporaryDirectory
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from Agent.Common.slack_receipts import RECEIPT_EVENT, SlackReceipts
from Agent.Records_Coordinator.contracts import Review, Scope
from Agent.Records_Coordinator.slack_runtime import Slack, Worker, connect
from Agent.Records_Coordinator.storage import Store


HISTORY = "CEXAMPLEHISTORY"
THREAD = "1795801000.000001"


def settings():
    example = Path(__file__).resolve().parents[1] / "settings.example.toml"
    data = tomllib.loads(example.read_text(encoding="utf-8"))
    data["records"]["approved"] = True
    data["change_history"] = {
        "channel_id": HISTORY, "channel_name": "code-history",
        "senders": {"BBUILDER": {"role": "Agent_Builder", "app_id": "ABUILDER", "paths": ["docs/"]}},
    }
    return data


class RetiredChannelTests(unittest.TestCase):
    def setUp(self):
        self.data = settings()
        self.legacy = self.data["slack"]["channel_id"]
        self.owner = self.data["slack"]["user_id"]
        self.data["records"]["legacy_channel_retired"] = True

    def test_retiring_legacy_preserves_existing_receipts_and_needs_separate_history(self):
        retired = Scope.read(self.data)
        self.assertTrue(retired.legacy_channel_retired)
        del self.data["records"]["legacy_channel_retired"]
        active = Scope.read(self.data)
        self.assertFalse(active.legacy_channel_retired)
        self.assertEqual(retired.version, active.version)
        self.assertEqual(retired.change_history.version, active.change_history.version)
        self.data["records"]["legacy_channel_retired"] = "false"
        with self.assertRaises(ValueError):
            Scope.read(self.data)
        self.data["records"]["legacy_channel_retired"] = True
        self.data["records"]["approved"] = False
        with self.assertRaises(ValueError):
            Scope.read(self.data)
        self.data["records"]["approved"] = True
        del self.data["change_history"]
        with self.assertRaises(ValueError):
            Scope.read(self.data)

    def open_slack(self, scope):
        client = Mock()
        client.auth_test.return_value = {"team_id": scope.slack["team_id"], "bot_id": "BSELF", "user_id": "USELF"}
        profiles = {
            "BSELF": {"id": "BSELF", "name": "Records_Coordinator", "app_id": scope.slack["app_id"], "user_id": "USELF"},
            "BEXAMPLE": {"id": "BEXAMPLE", "name": "Project_Lead", "app_id": "ALEAD", "user_id": "ULEAD"},
            "BBUILDER": {"id": "BBUILDER", "name": "Agent_Builder", "app_id": "ABUILDER", "user_id": "UBUILDER"},
        }
        client.bots_info.side_effect = lambda bot: {"bot": profiles[bot]}
        def channel_info(channel):
            self.assertEqual(channel, HISTORY)
            return {"channel": {"id": HISTORY, "name": "code-history", "is_private": True}}
        client.conversations_info.side_effect = channel_info
        members = [self.owner, "USELF", "UBUILDER"]
        client.conversations_members.return_value = {"members": members}
        client.conversations_history.return_value = {"messages": []}
        with patch("slack_sdk.WebClient", return_value=client):
            slack = Slack(scope, "dummy-bot")
        return slack, client, members, profiles

    def test_deleted_channel_not_queried_and_live_membership_still_required(self):
        scope = Scope.read(self.data)
        slack, client, members, profiles = self.open_slack(scope)
        for method in (client.conversations_info, client.conversations_members, client.conversations_history):
            self.assertTrue(method.called)
            self.assertTrue(all(call.kwargs["channel"] == HISTORY for call in method.call_args_list))
        members.append("UOTHER")
        with self.assertRaises(Review):
            slack.check_change_history(scope.change_history)
        members.remove("UOTHER")
        profiles["BBUILDER"]["app_id"] = "AOTHER"
        with self.assertRaisesRegex(Review, "발신 봇과 앱"):
            slack.bind_change_history(scope.change_history)

    def test_socket_acknowledges_deleted_channel_without_dispatching_mentions(self):
        scope = Scope.read(self.data)
        slack, _, _, _ = self.open_slack(scope)
        socket = Mock(message_listeners=[], socket_mode_request_listeners=[])
        worker = Mock(scope=scope)
        with TemporaryDirectory() as folder:
            runtime = Path(folder)
            def exercise_receiver():
                socket.message_listeners[0](socket, {"type": "hello", "connection_info": {"app_id": scope.slack["app_id"]}}, "")
                events = [{"type": "app_mention", "channel": self.legacy},
                          {"type": "message_metadata_posted", "channel_id": self.legacy},
                          {"type": "app_mention", "channel": "CMEETING"}]
                for index, event in enumerate(events):
                    frame = SimpleNamespace(type="events_api", envelope_id=str(index), payload={"event": event})
                    socket.socket_mode_request_listeners[0](socket, frame)
                (runtime / "stop").touch()
            socket.connect.side_effect = exercise_receiver
            with (patch("slack_sdk.socket_mode.SocketModeClient", return_value=socket),
                  patch("Agent.Common.mention_meeting.MentionMeeting") as meetings):
                meetings.return_value.accept.return_value = True
                connect(slack, "xapp-test", scope.slack["app_id"], runtime, worker)
            meetings.return_value.accept.assert_called_once_with({"event": {"type": "app_mention", "channel": "CMEETING"}})
            worker.intake.assert_not_called()
            self.assertEqual(socket.send_socket_mode_response.call_count, 3)

    def test_pending_legacy_work_does_not_block_native_approval_in_history(self):
        scope = Scope.read(self.data)
        with TemporaryDirectory() as folder:
            store = Store(Path(folder) / "state.sqlite3")
            slack = Mock(channel=self.legacy, bot="BSELF", user="USELF")
            worker = Worker(scope, store, slack, Mock(), Mock(), Mock(), Mock())
            approved = "a" * 24
            notice = {"scope": scope.version, "history_scope": scope.change_history.version,
                      "channel": HISTORY, "thread": THREAD, "approval": approved}
            store.put("change", "example", notice)
            # Older inbox rows and replies already persisted before retiring the channel
            # can omit channel because the destination used to default to the role channel.
            archived = {"ts": THREAD, "user": self.owner, "text": "회의록 기존 요청"}
            store.receive("EvLegacy", scope.version, archived)
            store.put("reply", "legacy", {"scope": scope.version, "thread": THREAD, "text": "old reply"})
            wrapped = {"type": "event_callback", "team_id": scope.slack["team_id"], "api_app_id": scope.slack["app_id"]}
            event = {"type": "message", "ts": "1795801000.000002", "thread_ts": THREAD,
                     "user": self.owner, "text": "승인 example " + approved}
            for suffix, fields in (("Deleted", {"channel": self.legacy}), ("Other", {"channel": HISTORY, "user": "UOTHER"}),
                                   ("App", {"channel": HISTORY, "app_id": "AOTHER"}), ("Owner", {"channel": HISTORY})):
                worker.intake({**wrapped, "event_id": "Ev" + suffix, "event": {**event, **fields}})
            with patch.object(worker, "run_change") as run, patch.object(worker, "meeting_event") as meeting:
                for _ in range(4):
                    if not worker.process():
                        break
                run.assert_called_once_with("example", notice, approved)
                meeting.assert_not_called()
            self.assertFalse(worker.deliver())
            slack.post.assert_not_called()
            slack.thread.assert_not_called()
            self.assertFalse(store.get("reply", "legacy").get("sent"))
            with store.connection() as db:
                legacy = db.execute("SELECT payload FROM inbox WHERE id='EvLegacy'").fetchone()
                self.assertEqual(json.loads(legacy["payload"]), archived)
                ids = {row["id"] for row in db.execute("SELECT id FROM inbox")}
                self.assertEqual(ids, {"EvLegacy", "EvOwner"})
            self.assertEqual(store.get("scope_review", "EvLegacy")["retired_channel"], self.legacy)

    def test_only_accepted_history_command_gets_preview_before_approval_check(self):
        scope = Scope.read(self.data)
        slack, client, members, _ = self.open_slack(scope)
        with TemporaryDirectory() as folder:
            store = Store(Path(folder) / "state.sqlite3")
            worker = Worker(scope, store, slack, Mock(), Mock(), Mock(), Mock())
            receipts = SlackReceipts(folder, client, {**scope.slack, "bot_user_id": slack.user})
            worker.bind_receipts(receipts)
            valid = "b" * 24
            store.put("change", "example", {"scope": scope.version, "thread": THREAD, "channel": HISTORY,
                                            "history_scope": scope.change_history.version, "approval": valid})
            wrapper = {"type": "event_callback", "team_id": scope.slack["team_id"], "api_app_id": scope.slack["app_id"]}
            event = {"type": "message", "user": self.owner, "channel": HISTORY, "thread_ts": THREAD,
                     "ts": "1795801000.000002", "text": "승인 example " + "a" * 24}
            with patch.object(worker, "run_change") as run:
                for index, override in enumerate(({"user": "UOTHER"}, {"channel": self.legacy},
                                                  {"text": "회의록 등록"}, {"bot_id": "BBUILDER"})):
                    worker.intake({**wrapper, "event_id": f"EvIgnore{index}", "event": {**event, **override}})
                self.assertFalse(receipts.post_next())
                incoming = {**wrapper, "event_id": "EvCommand", "event": event}
                worker.intake(incoming)
                worker.intake(incoming)
                client.chat_postMessage.return_value = {"ts": "1795801000.000003"}
                self.assertTrue(receipts.post_next())
                self.assertFalse(receipts.post_next())
                posted = client.chat_postMessage.call_args.kwargs
                self.assertEqual((posted["channel"], posted["thread_ts"]), (HISTORY, THREAD))
                self.assertIn("승인 코드", posted["text"])
                self.assertNotIn("a" * 24, posted["text"])
                while worker.process():
                    pass
                run.assert_not_called()
                retry = {**event, "ts": "1795801000.000004", "text": "재시도 example"}
                worker.intake({**wrapper, "event_id": "EvRetry", "event": retry})
                members.append("UOTHER")
                self.assertTrue(receipts.post_next())
                client.chat_postMessage.assert_called_once()

    def test_meeting_acknowledges_an_open_decision_and_excludes_notices_from_minutes(self):
        self.data["records"]["legacy_channel_retired"] = False
        scope = Scope.read(self.data)
        slack = Mock(channel=self.legacy, user="USELF", bot="BSELF")
        state = {"scope": scope.version, "questions": {}, "decisions": {}}
        wrapper = {"type": "event_callback", "team_id": scope.slack["team_id"], "api_app_id": scope.slack["app_id"]}
        event = {"type": "message", "user": self.owner, "channel": self.legacy, "thread_ts": THREAD,
                 "ts": "1795801000.000002", "text": "이번 주에 하겠습니다."}
        with TemporaryDirectory() as folder:
            store = Store(Path(folder) / "state.sqlite3")
            worker = Worker(scope, store, slack, Mock(), Mock(), Mock(), Mock())
            receipts = SlackReceipts(folder, slack.client, scope.slack)
            worker.bind_receipts(receipts)
            store.put("meeting", THREAD, state)
            worker.intake({**wrapper, "event_id": "EvComment", "event": event})
            self.assertFalse(receipts.post_next())
            state["questions"]["q1"] = {"ts": "1795801000.000003", "question": "이번 주에 진행할까요?"}
            store.put("meeting", THREAD, state)
            answer = {**event, "ts": "1795801000.000004"}
            worker.intake({**wrapper, "event_id": "EvAnswer", "event": answer})
            slack.client.chat_postMessage.return_value = {"ts": "1795801000.000005"}
            self.assertTrue(receipts.post_next())
            self.assertIn("결정 질문", slack.client.chat_postMessage.call_args.kwargs["text"])
            worker.model.decision.assert_not_called()
            slack.thread.return_value = [answer, {"ts": "1795801000.000006", "text": "요청을 확인했습니다.",
                                                  "bot_id": "BEXAMPLE", "metadata": {"event_type": RECEIPT_EVENT}}]
            self.assertEqual([row["text"] for row in worker.meetings.read(THREAD)], [answer["text"]])
