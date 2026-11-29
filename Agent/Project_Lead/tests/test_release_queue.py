import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from Agent.Position_Analyst.slack_runtime import single_instance
from Agent.Project_Coach.slack_runtime import connect
from Agent.Project_Lead.release_git import ReleaseError
from Agent.Project_Lead.release_queue import ReleaseQueue, launch_discovery


SCOPE = {"team_id": "T100", "app_id": "A123", "user_id": "U333",
         "channel_id": "C700", "bot_id": "B123", "bot_user_id": "U123"}
TEXT = "PR #5를 운영에 반영해 줘."


def envelope(seq=1, text=TEXT, **attrs):
    return {"type": "event_callback", "team_id": "T100", "api_app_id": "A123",
            "event_id": f"Ev{seq}", "event": {"type": "message", "user": "U333", "channel": "C700",
                "ts": f"1900000000.{seq:06d}", "text": text, **attrs}}


class QueueTests(unittest.TestCase):
    def test_user_release_receipt_precedes_git_read_and_is_not_repeated(self):
        receipts = Mock()
        queue = ReleaseQueue(self.path, receipts=receipts)
        def inspect(_):
            receipts.enqueue.assert_called_once()
            return self.inspect.return_value

        self.inspect.side_effect = inspect
        payload = envelope()
        self.assertTrue(queue.accept(payload, SCOPE))
        self.assertTrue(queue.accept(payload, SCOPE))
        self.assertIn("PR #5", receipts.enqueue.call_args.args[1])
        receipts.enqueue.assert_called_once()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "releases.sqlite3"
        self.queue = ReleaseQueue(self.path)
        self.inspect = self.enterContext(patch("Agent.Project_Lead.release_queue.ReleaseGit")).return_value.inspect
        self.inspect.return_value = {"head": "a" * 40, "base": "b" * 40, "merged": False,
                                     "updated_at": "2026-11-29T00:00:00Z"}

    def test_poll_starts_without_messages_and_throttle_survives_lead_restart(self):
        discover, worker = Mock(), Mock()
        with patch("Agent.Project_Lead.release_queue.LIVE_QUEUE", self.path.resolve()), patch(
                "Agent.Project_Lead.release_queue.launch_discovery", discover):
            self.assertFalse(self.queue.dispatch(SCOPE, launch=worker, now=10))
            other = ReleaseQueue(self.path)
            self.assertFalse(other.dispatch(SCOPE, launch=worker, now=100))
            discover.assert_called_once_with()
            self.assertFalse(other.dispatch(SCOPE, launch=worker, now=130))
            self.assertFalse(self.queue.dispatch(SCOPE, launch=worker, now=130))
        self.assertEqual(discover.call_count, 2)
        worker.assert_not_called()
        self.inspect.assert_not_called()

    def test_poll_launch_failure_preserves_manual_jobs_and_retry_interval(self):
        self.queue.accept(envelope(), SCOPE)
        bad_launch, worker = Mock(side_effect=OSError), Mock()
        self.assertTrue(self.queue.dispatch(SCOPE, launch=worker, discover=bad_launch, now=100))
        worker.assert_called_once_with("Ev1")
        self.assertFalse(self.queue.dispatch(SCOPE, launch=worker, discover=bad_launch, now=108))
        bad_launch.assert_called_once_with()

    def test_discovery_process_has_fixed_module_and_no_lead_slack_secrets(self):
        with patch.dict("os.environ", {"LEAD_SLACK_APP_TOKEN": "dummy-app", "LEAD_SLACK_BOT_TOKEN": "dummy-bot"}), patch(
                "Agent.Project_Lead.release_queue.subprocess.Popen") as popen:
            launch_discovery()
        self.assertEqual(popen.call_args.args[0][1:], ["-B", "-m", "Agent.Project_Lead.release_auto", "--discover"])
        self.assertNotIn("LEAD_SLACK_APP_TOKEN", popen.call_args.kwargs["env"])
        self.assertNotIn("LEAD_SLACK_BOT_TOKEN", popen.call_args.kwargs["env"])

    def test_auto_pins_exact_pair_and_repeated_discovery_keeps_terminal_state(self):
        info = self.inspect.return_value
        self.assertTrue(self.queue.enqueue_auto(SCOPE, 5, info))
        restarted = ReleaseQueue(self.path)
        self.assertFalse(restarted.enqueue_auto(SCOPE, 5, info))
        worker = Mock()
        self.assertTrue(restarted.dispatch(SCOPE, launch=worker, now=10))
        key = worker.call_args.args[0]
        self.assertRegex(key, "^Auto[0-9a-f]{32}$")
        self.assertEqual(restarted.get(key)["progress"], {
            "automatic": True, "pinned_at_receipt": True, "head": info["head"], "base": info["base"]})
        restarted.finish(key, "보류")
        self.assertFalse(restarted.enqueue_auto(SCOPE, 5, info))
        self.assertEqual(restarted.get(key)["state"], "ready")
        for change in ({"head": "d" * 40}, {"base": "c" * 40}):
            self.assertTrue(restarted.enqueue_auto(SCOPE, 5, {**info, **change}))
        with self.assertRaises(ReleaseError):
            restarted.enqueue_auto(SCOPE, 5, {**info, "head": "main"})
        with self.assertRaises(ValueError):
            restarted.enqueue_auto(SCOPE, 5, {**info, "merged": True})

    def test_auto_report_is_top_level_and_lost_slack_response_reconciles_channel(self):
        self.queue.enqueue_auto(SCOPE, 5, self.inspect.return_value)
        worker, client = Mock(), Mock()
        self.queue.dispatch(SCOPE, launch=worker, now=1)
        key = worker.call_args.args[0]
        self.queue.finish(key, "자동 운영 반영 완료")
        client.chat_postMessage.side_effect = OSError("lost response")
        self.assertTrue(self.queue.deliver(client, SCOPE, 10))
        post = client.chat_postMessage.call_args.kwargs
        self.assertNotIn("thread_ts", post)
        self.assertEqual(post["channel"], SCOPE["channel_id"])
        stamp = "1900000000.000100"
        matched = {"bot_id": SCOPE["bot_id"], "ts": stamp, "metadata": post["metadata"]}
        client.conversations_history.side_effect = [
            {"messages": [{**matched, "thread_ts": "1800000000.000001"}, {**matched, "bot_id": "other"}],
             "response_metadata": {"next_cursor": "next"}},
            {"messages": [{**matched, "metadata": {}}, matched]}]
        restarted = ReleaseQueue(self.path)
        self.assertTrue(restarted.deliver(client, SCOPE, 60))
        self.assertEqual(restarted.get(key)["posted"], stamp)
        self.assertEqual(restarted.get(key)["state"], "sent")
        self.assertEqual(client.conversations_history.call_count, 2)
        client.conversations_replies.assert_not_called()
        client.chat_postMessage.assert_called_once()

    def test_hold_reports_are_one_per_gate_and_do_not_block_later_success_on_the_same_commit(self):
        info, worker, client = self.inspect.return_value, Mock(), Mock()
        self.assertTrue(self.queue.report_hold(SCOPE, 5, info, "tests", "최종 커밋 시험 실패"))
        reopened = ReleaseQueue(self.path)
        self.assertFalse(reopened.report_hold(SCOPE, 5, info, "tests", "같은 확인 내용"))
        self.assertFalse(reopened.dispatch(SCOPE, launch=worker, now=10))
        worker.assert_not_called()
        client.chat_postMessage.return_value = {"channel": SCOPE["channel_id"], "ts": "1900000000.000111"}
        self.assertTrue(reopened.deliver(client, SCOPE, 12))
        args = client.chat_postMessage.call_args.kwargs
        self.assertNotIn("thread_ts", args)
        self.assertIn("최종 커밋 시험 실패", args["text"])
        self.assertIn("Agent_Builder", args["text"])
        self.assertIn("/pull/5/checks", args["text"])
        report = args["metadata"]["event_payload"]["request"]
        self.assertTrue(report.startswith("AutoHold"))
        self.assertEqual(reopened.get(report)["state"], "sent")
        self.assertTrue(reopened.report_hold(SCOPE, 5, info, "protected", "보호 승인 대기"))
        self.assertTrue(reopened.deliver(client, SCOPE, 13))
        self.assertEqual(client.chat_postMessage.call_args.kwargs["thread_ts"], "1900000000.000111")
        self.assertTrue(reopened.enqueue_auto(SCOPE, 5, info))
        self.assertTrue(reopened.dispatch(SCOPE, launch=worker, now=15))
        self.assertNotEqual(worker.call_args.args[0], report)
        self.assertEqual(reopened.get(worker.call_args.args[0])["progress"]["automatic"], True)

    def test_retry_notice_and_outcome_share_one_thread_after_uncertain_delivery(self):
        self.queue.enqueue_auto(SCOPE, 5, self.inspect.return_value)
        launch, client = Mock(), Mock()
        self.queue.dispatch(SCOPE, launch=launch, now=1)
        event = launch.call_args.args[0]
        self.assertTrue(self.queue.defer(event, now=10, notice="재시도 1회 안내"))
        client.chat_postMessage.side_effect = TimeoutError()
        self.assertTrue(self.queue.deliver(client, SCOPE, 15))
        marker = client.chat_postMessage.call_args.kwargs["metadata"]
        restarted = ReleaseQueue(self.path)
        restarted.dispatch(SCOPE, launch=launch, now=130)
        self.assertTrue(restarted.defer(event, now=135, notice="두 번째 확인"))
        restarted.dispatch(SCOPE, launch=launch, now=435)
        restarted.finish(event, "원격 병합·작업자 재연결 확인")
        # The retry acknowledgement may have reached Slack before its response was lost.
        self.assertFalse(restarted.deliver(client, SCOPE, 59))
        root_ts = "1900000000.000110"
        client.conversations_history.return_value = {"messages": [
            {"bot_id": SCOPE["bot_id"], "ts": root_ts, "metadata": marker}]}
        self.assertTrue(restarted.deliver(client, SCOPE, 60))
        client.chat_postMessage.side_effect = None
        client.chat_postMessage.return_value = {"channel": SCOPE["channel_id"], "ts": "1900000000.000115"}
        self.assertTrue(restarted.deliver(client, SCOPE, 61))
        self.assertEqual(client.chat_postMessage.call_count, 2)
        self.assertEqual(client.chat_postMessage.call_args.kwargs["thread_ts"], root_ts)
        self.assertEqual(client.chat_postMessage.call_args.kwargs["text"], "원격 병합·작업자 재연결 확인")
        self.assertFalse(restarted.deliver(client, SCOPE, 120))

    def test_bounded_post_merge_retry_precedes_newer_jobs_and_resumes_original_windows_checkpoint(self):
        worker = Mock()
        self.queue.enqueue_auto(SCOPE, 5, self.inspect.return_value)
        self.queue.dispatch(SCOPE, launch=worker, now=1)
        key = worker.call_args.args[0]
        progress = self.queue.get(key)["progress"]
        progress.update(merge_sha="c" * 40, windows={"finished": ["Project_Manager"]})
        self.queue.checkpoint(key, progress)
        self.assertTrue(self.queue.defer(key, now=10))
        self.assertTrue(self.queue.enqueue_auto(SCOPE, 6, self.inspect.return_value))
        reopened = ReleaseQueue(self.path)
        self.assertFalse(reopened.dispatch(SCOPE, launch=worker, now=120))
        self.assertTrue(reopened.dispatch(SCOPE, launch=worker, now=130))
        self.assertEqual(worker.call_args.args, (key,))
        self.assertEqual(reopened.get(key)["progress"]["windows"], progress["windows"])
        self.assertTrue(reopened.defer(key, now=135))
        self.assertTrue(reopened.dispatch(SCOPE, launch=worker, now=435))
        self.assertTrue(reopened.defer(key, now=440))
        self.assertTrue(reopened.dispatch(SCOPE, launch=worker, now=1340))
        self.assertFalse(reopened.defer(key, now=1345))
        reopened.finish(key, "운영 반영 보류")
        self.assertTrue(reopened.dispatch(SCOPE, launch=worker, now=1350))
        self.assertNotEqual(worker.call_args.args, (key,))

    def test_pending_gate_yields_to_ready_work_without_using_transient_retry_budget(self):
        info, worker = self.inspect.return_value, Mock()
        self.queue.enqueue_auto(SCOPE, 5, info)
        self.queue.dispatch(SCOPE, launch=worker, now=1)
        waiting = worker.call_args.args[0]
        self.assertTrue(self.queue.defer(waiting, pending=True, now=2))
        self.assertEqual(self.queue.get(waiting)["state"], "queued")
        self.queue.enqueue_auto(SCOPE, 5, {**info, "head": "c" * 40})
        self.queue.dispatch(SCOPE, launch=worker, now=3)
        other = worker.call_args.args[0]
        self.assertNotEqual(waiting, other)
        self.queue.finish(other, "처리")
        for now in (122, 242, 362, 482, 602):
            self.assertTrue(self.queue.dispatch(SCOPE, launch=worker, now=now))
            self.assertEqual(worker.call_args.args[0], waiting)
            self.assertTrue(self.queue.defer(waiting, pending=True, now=now))
        self.assertTrue(self.queue.dispatch(SCOPE, launch=worker, now=722))
        self.assertTrue(self.queue.defer(waiting, now=722))
        self.assertEqual(self.queue.get(waiting)["progress"]["transient_retries"], 1)
        self.queue.accept(envelope(), SCOPE)
        self.assertTrue(self.queue.dispatch(SCOPE, launch=worker, now=725))
        self.assertFalse(self.queue.defer("Ev1", pending=True, now=726))

    def test_external_verified_report_delivers_once_and_cannot_dispatch(self):
        from Agent.Project_Lead.release_windows import ROLES

        progress = {"head": "a" * 40, "local": "b" * 40, "merge_sha": "b" * 40,
                    "approval_source": "Codex user instruction", "verified": True,
                    "workers": [{"role": role, "workers": 1, "connected": True} for role in ROLES]}
        ts = "1800000000.123456"
        key = self.queue.report_completed(SCOPE, 5, ts, ts, progress, "운영 반영 완료")
        self.assertEqual(key, self.queue.report_completed(SCOPE, 5, ts, ts, progress, "운영 반영 완료"))
        self.assertEqual("ready", self.queue.get(key)["state"])
        self.assertFalse(self.queue.dispatch(SCOPE, launch=Mock(), now=100))
        self.queue.accept(envelope(), SCOPE)
        self.assertEqual(progress, self.queue.previous(5, "Ev1"))
        with self.assertRaises(ValueError):
            self.queue.report_completed(SCOPE, 5, ts, ts, {**progress, "verified": False}, "보류")

    def test_native_owner_only_and_deduplicate_aliases(self):
        ev = envelope(text="<@U123> PR 5번 운영에 반영해줘", thread_ts="1800000000.000000")
        ev["event"]["blocks"] = [{"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": [
            {"type": "user", "user_id": "U123"}, {"type": "text", "text": " PR 5번 운영에 반영해줘"}]}]}]
        self.assertTrue(self.queue.accept(ev, SCOPE))
        ev["event_id"] = "EvAlso"
        ev["event"]["type"] = "app_mention"
        self.assertTrue(self.queue.accept(ev, SCOPE))
        self.assertIsNone(self.queue.get("EvAlso"))
        stored = self.queue.get("Ev1")
        self.assertEqual((stored["thread"], stored["pr"], stored["state"]), ("1800000000.000000", 5, "queued"))
        self.assertEqual(stored["progress"], {"pinned_at_receipt": True, "head": "a" * 40, "base": "b" * 40})
        self.inspect.assert_called_once_with(5)
        for changes in ({"bot_id": "B123"}, {"app_id": "A123"}, {"bot_profile": {}}, {"user": "U999"},
                        {"channel": "C701"}, {"team": "T101"}, {"subtype": "message_changed"},
                        {"edited": {}}, {"hidden": True}, {"files": [{"id": "F100"}]},
                        {"thread_ts": "1990000000.000001"}):
            with self.subTest(changes=changes):
                self.assertFalse(self.queue.accept(envelope(**changes), SCOPE))
        for changes in ({"team_id": "T101"}, {"api_app_id": "A000"}, {"event_id": "invalid"}):
            self.assertFalse(self.queue.accept({**envelope(), **changes}, SCOPE))
        self.inspect.assert_called_once()

    def test_later_pr_changes_or_lookup_failures_hold_the_original_request(self):
        self.inspect.return_value["updated_at"] = "2031-01-01T00:00:00Z"
        self.assertTrue(self.queue.accept(envelope(), SCOPE))
        self.assertEqual("ready", self.queue.get("Ev1")["state"])
        self.assertEqual({}, self.queue.get("Ev1")["progress"])
        self.assertIn("PR이 갱신", self.queue.get("Ev1")["result"])
        self.inspect.side_effect = TimeoutError("network")
        self.assertTrue(self.queue.accept(envelope(2), SCOPE))
        self.assertIn("버전을 확인", self.queue.get("Ev2")["result"])
        self.assertTrue(self.queue.accept(envelope(2), SCOPE))
        self.assertEqual(self.inspect.call_count, 2)
        spawn = Mock()
        self.assertFalse(self.queue.dispatch(SCOPE, launch=spawn, now=100))
        spawn.assert_not_called()

    def test_same_second_holds_open_pr_and_merged_pr_can_be_pinned(self):
        from datetime import datetime, timezone

        self.inspect.return_value["updated_at"] = datetime.fromtimestamp(1900000000, timezone.utc).isoformat()
        self.queue.accept(envelope(), SCOPE)
        self.assertEqual("ready", self.queue.get("Ev1")["state"])
        self.inspect.return_value["merged"] = True
        self.queue.accept(envelope(2), SCOPE)
        self.assertEqual("queued", self.queue.get("Ev2")["state"])

    def test_interrupted_receipt_cannot_be_merged_after_restarting(self):
        self.inspect.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.queue.accept(envelope(), SCOPE)
        self.assertEqual(self.queue.get("Ev1")["state"], "pinning")
        self.inspect.side_effect = None
        reopened = ReleaseQueue(self.path)
        self.assertTrue(reopened.accept(envelope(), SCOPE))
        self.inspect.assert_called_once()
        self.assertFalse(reopened.dispatch(SCOPE, launch=Mock(), now=self.queue.get("Ev1")["due"] + 1))
        self.assertEqual(self.queue.get("Ev1")["state"], "ready")

    def test_socket_routes_owner_release_before_general_chat(self):
        service, socket, hello, valid = Mock(), Mock(), Mock(), Mock()
        service.scope = SCOPE
        socket.socket_mode_request_listeners = []
        runtime = self.path.parent
        (runtime / "stop").touch()

        def native_request():
            for seq, text in ((1, TEXT), (2, "다음 회의에서 비교할 안건을 정하자.")):
                request = SimpleNamespace(type="events_api", payload=envelope(seq, text=text), envelope_id=str(seq))
                socket.socket_mode_request_listeners[0](socket, request)

        socket.connect.side_effect = native_request
        with (patch("Agent.Project_Coach.slack_runtime.socket_client", return_value=(socket, hello, valid)),
              patch("Agent.Common.workspace_tools.WorkspaceTools") as docs,
              patch("Agent.Common.mention_meeting.MentionMeeting") as mentions):
            docs.return_value.accept.return_value = False
            mentions.return_value.accept.return_value = False
            connect(service, "test", runtime, listening=True, role="Project_Lead")
        self.assertEqual(self.queue.get("Ev1")["pr"], 5)
        self.assertIsNone(self.queue.get("Ev2"))
        self.assertEqual(service.receive.call_count, 1)
        self.assertEqual(service.receive.call_args.args[0]["event_id"], "Ev2")
        self.assertEqual(docs.return_value.accept.call_count, 1)
        self.assertEqual(socket.send_socket_mode_response.call_count, 2)

    def test_questions_negation_quotes_and_attachments_are_not_commands(self):
        for text in ("PR #5를 운영에 반영하지 마", "PR #5를 운영에 반영하면 어떻게 돼?",
                     "PR #5를 운영에 반영했어?", "PR #5 운영에 반영해줘?", "PR #5를 누가 승인했어?",
                     "> " + TEXT, "`" + TEXT + "`", "PR #5를 운영에 반영해줘\n단, 아직 기다려",
                     TEXT + " <https://example.org|자료>", "<@U999> " + TEXT):
            with self.subTest(text=text):
                self.assertFalse(self.queue.accept(envelope(text=text), SCOPE))
        for section in ("rich_text_quote", "rich_text_preformatted"):
            ev = envelope(blocks=[{"type": "rich_text", "elements": [
                {"type": section, "elements": [{"type": "text", "text": TEXT}]}]}])
            self.assertFalse(self.queue.accept(ev, SCOPE))
        for element in ({"type": "text", "text": TEXT, "style": {"code": True}},
                        {"type": "link", "url": "https://example.org", "text": TEXT},
                        {"type": "text", "text": "아직 보류"}):
            ev = envelope(blocks=[{"type": "rich_text", "elements": [
                {"type": "rich_text_section", "elements": [element]}]}])
            self.assertFalse(self.queue.accept(ev, SCOPE))

    def test_lost_child_restarts_same_work_and_next_request_sees_previous_result(self):
        self.queue.accept(envelope(), SCOPE)
        self.queue.accept(envelope(2), SCOPE)
        spawn = Mock()
        self.assertTrue(self.queue.dispatch(SCOPE, launch=spawn, now=100))
        self.queue.checkpoint("Ev1", {"head": "abc", "step": "sync"})
        reopened = ReleaseQueue(self.path)
        self.assertFalse(reopened.dispatch(SCOPE, launch=spawn, now=110))
        with single_instance(self.path.with_suffix(".lock")):
            self.assertFalse(reopened.dispatch(SCOPE, launch=spawn, now=140))
        self.assertTrue(reopened.dispatch(SCOPE, launch=spawn, now=150))
        self.assertEqual([args[0][0] for args in spawn.call_args_list], ["Ev1", "Ev1"])
        self.assertEqual(reopened.get("Ev1")["progress"]["step"], "sync")
        reopened.checkpoint("Ev1", {"head": "abc", "verified": True})
        reopened.finish("Ev1", "완료")
        self.assertTrue(reopened.dispatch(SCOPE, launch=spawn, now=160))
        self.assertEqual(spawn.call_args.args, ("Ev2",))
        self.assertEqual(reopened.previous(5, "Ev2"), {"head": "abc", "verified": True})
        self.assertIsNone(reopened.previous(6, "Ev2"))
        changed_scope = {**SCOPE, "user_id": "U777"}
        reopened.accept(envelope(3, user="U777"), changed_scope)
        self.assertIsNone(reopened.previous(5, "Ev3"))
        reopened.accept(envelope(4), SCOPE)
        self.assertEqual(reopened.previous(5, "Ev4"), {"head": "abc", "verified": True})

    def test_lost_slack_response_reconciles_original_thread_after_restart(self):
        self.queue.accept(envelope(thread_ts="1800000000.000000"), SCOPE)
        self.queue.dispatch(SCOPE, launch=Mock(), now=1)
        self.queue.finish("Ev1", "운영 반영 완료")
        client = Mock()
        posts = []

        def post(**args):
            posts.append(args)
            raise OSError("simulated response loss")

        client.chat_postMessage.side_effect = post
        self.assertTrue(self.queue.deliver(client, SCOPE, 10))
        after_restart = ReleaseQueue(self.path)
        self.assertFalse(after_restart.deliver(client, {**SCOPE, "user_id": "U999"}, 80))
        self.assertFalse(after_restart.deliver(client, SCOPE, 20))
        client.conversations_replies.side_effect = [
            {"messages": [{"bot_id": "B000", "ts": "1900000001.000001", "thread_ts": "1800000000.000000",
                           "metadata": posts[0]["metadata"]}], "response_metadata": {"next_cursor": "next"}},
            {"messages": [{"bot_id": "B123", "ts": "1900000001.000002", "thread_ts": "1800000000.000000",
                           "metadata": posts[0]["metadata"]}]}]
        self.assertTrue(after_restart.deliver(client, SCOPE, 80))
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["thread_ts"], "1800000000.000000")
        self.assertEqual(after_restart.get("Ev1")["posted"], "1900000001.000002")
        self.assertFalse(after_restart.deliver(client, SCOPE, 200))

    def test_missing_slack_post_retries_with_same_id_only_after_thread_lookup(self):
        self.queue.accept(envelope(), SCOPE)
        self.queue.dispatch(SCOPE, launch=Mock(), now=1)
        self.queue.finish("Ev1", "운영 반영 완료")
        client = Mock()
        client.chat_postMessage.side_effect = [OSError("simulated loss before write"),
                                               {"channel": "C700", "ts": "1900000002.000001"}]
        client.conversations_replies.return_value = {"messages": []}
        self.assertTrue(self.queue.deliver(client, SCOPE, 100))
        self.assertTrue(self.queue.deliver(client, SCOPE, 150))
        self.assertEqual(self.queue.get("Ev1")["state"], "sent")
        first, second = client.chat_postMessage.call_args_list
        self.assertEqual(first.kwargs["client_msg_id"], second.kwargs["client_msg_id"])


if __name__ == "__main__":
    unittest.main()
