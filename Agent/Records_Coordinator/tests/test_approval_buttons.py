"""Exercise protected approvals from the Slack button down to all record destinations."""

from copy import deepcopy
import json
import sqlite3
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from Agent.Records_Coordinator.approval_buttons import button_receipt_key, prompt_fingerprint
from Agent.Records_Coordinator.contracts import CHANGE, Uncertain, digest
from Agent.Records_Coordinator.git_records import GitError
from Agent.Records_Coordinator.slack_runtime import Slack, approval_message, connect
from Agent.Records_Coordinator.tests import test_code_history_destinations as destinations
from Agent.Records_Coordinator.tests import test_records_coordinator as fixtures


class ButtonSlack(fixtures.FakeSlack):
    """Capture the actual Block Kit message the recorder would send."""
    post = Slack.post

    def __init__(self, scope):
        super().__init__()
        self.scope = scope.slack
        self.legacy_channel_retired = True
        self.client = Mock()
        self.client.chat_postMessage.side_effect = self.capture

    def capture(self, **message):
        posted = dict(message, ts=fixtures.ts(9000 + len(self.posts)), bot_id=self.bot,
                      app_id=self.scope["app_id"], type="message")
        self.posts.append(posted)
        self.add(posted)
        return {"channel": posted["channel"], "ts": posted["ts"]}


class ApprovalButtons(unittest.TestCase):
    def setUp(self):
        self.record = fixtures.WorkerTests()
        self.addCleanup(self.record.doCleanups)
        destinations.Destinations.setUp(self.record)
        self.record.slack = ButtonSlack(self.record.scope)
        self.record.restart()
        self.notice = self.record.change(self.record.snapshot(["Agent/main.py"]),
                                         paths=[{"path": "Agent/main.py", "kind": "M"}])
        self.record.emit(1, bot=fixtures.BOT, channel=fixtures.HISTORY, payload=(CHANGE, self.notice))
        self.assertEqual(self.state()["status"], "승인 대기")
        self.use_prompt(self.record.slack.posts[0])

    def use_prompt(self, message):
        self.prompt = message
        actions, = [block for block in self.prompt["blocks"] if block["type"] == "actions"]
        self.block_id = actions["block_id"]
        self.button, = actions["elements"]
        self.assertEqual(self.button["text"]["text"], "이 변경 승인")

    def state(self):
        return self.record.store.get("change", self.notice["id"])

    def click(self, index):
        return {"type": "block_actions", "api_app_id": "ATEST", "team": {"id": "TTEST"},
                "user": {"id": fixtures.USER, "team_id": "TTEST"}, "channel": {"id": fixtures.HISTORY},
                "container": {"type": "message", "channel_id": fixtures.HISTORY,
                              "message_ts": self.prompt["ts"], "is_ephemeral": False},
                "message": deepcopy(self.prompt),
                "actions": [{**deepcopy(self.button), "block_id": self.block_id, "action_ts": fixtures.ts(index)}]}

    def drain(self):
        while self.record.worker.process() or self.record.worker.deliver():
            pass

    def button_events(self):
        with self.record.store.connection() as db:
            rows = db.execute("SELECT payload FROM inbox WHERE json_type(payload, '$.approval_button')='object'")
            return [json.loads(row[0]) for row in rows]

    def assert_recorded_once(self, *, sheet_write_attempts=1, review_commits=1, notice_index=1):
        record = self.record
        state = self.state()
        self.assertTrue(state["completed"] and state["sheet_verified"] and state["notion_verified"])
        self.assertEqual(fixtures.git(record.remote, "rev-parse", "codex/records-review"), state["sha"])
        self.assertEqual(fixtures.git(record.remote, "rev-list", "--count", "main..codex/records-review"),
                         str(review_commits))
        self.assertEqual(sum(row[-1] == self.notice["id"] for row in record.sheets.values), 1)
        self.assertEqual(record.sheets.writes, sheet_write_attempts)
        self.assertEqual(len(record.notion.rows), 1)
        self.assertEqual(record.notion.rows[0]["id"], state["notion_page"])
        self.assertEqual(record.slack.reactions, [(fixtures.HISTORY, fixtures.ts(notice_index))])

    def test_new_approval_fallback_matches_slack_at_1024_characters(self):
        key = self.button["value"]
        text = "\n".join(
            ["[승인 대기건] 승인으로 반영할 변경", "원문 : https://example.com/source"]
            + [f"검토 대상 파일 {i}" for i in range(13)] + ["승인 fixture " + "a" * 24])
        text = text.ljust(1024, "x")
        original = approval_message(text, key)
        rendered = approval_message(text, key, single_line_fallback=True)

        self.assertEqual((len(original["text"]), original["text"].count("\n")), (1024, 15))
        self.assertEqual(rendered["text"], original["text"].replace("\n", " "))
        self.assertEqual(rendered["blocks"], original["blocks"])

    def test_legacy_prompt_fingerprint_is_preserved_on_readback(self):
        key = self.button["value"]
        legacy = self.record.store.get("reply", key)
        legacy.pop("single_line_fallback")
        original = approval_message(legacy["text"], key)
        legacy["prompt_fingerprint"] = prompt_fingerprint(original)
        self.record.store.put("reply", key, legacy)
        previous = deepcopy(legacy)

        self.record.worker.confirm_approval_prompt(key, legacy, self.prompt)
        self.assertEqual(legacy, previous)
        feedback, thread = self.record.worker.intake_button(self.click(9500))
        self.assertIn("안내가 처음 보낸 내용과 달라", feedback)
        self.assertIn("댓글", feedback)
        self.assertEqual(thread, fixtures.ts(1))
        self.assertEqual(self.record.store.get("reply", key), previous)
        self.assertFalse(self.button_events())

    def test_retry_two_clicks_and_restart_produce_one_record(self):
        key = self.button["value"]
        reply = self.record.store.get("reply", key)
        original = approval_message(reply["text"], key)
        self.assertIn("\n", original["text"])
        self.assertEqual(self.prompt["text"], original["text"].replace("\n", " "))
        self.assertEqual(self.prompt["blocks"], original["blocks"])
        first = self.click(9500)
        # Slack uses spaces in fallback text and fills presentation defaults.
        first["message"]["text"] = first["message"]["text"].replace("\n", " ")
        first["message"]["blocks"][0]["block_id"] = "slackGenerated"
        first["message"]["blocks"][-1]["elements"][0]["text"]["emoji"] = True
        feedback, thread = self.record.worker.intake_button(first)
        self.assertIn("접수", feedback)
        self.assertEqual(thread, fixtures.ts(1))
        self.assertEqual((self.record.sheets.writes, len(self.record.notion.rows)), (0, 0))
        # Slack redelivery reuses the action timestamp. A second human click has a new timestamp.
        self.record.worker.intake_button(first)
        self.record.worker.intake_button(self.click(9501))
        self.record.restart()
        self.record.worker.intake_button(self.click(9502))
        event, = self.button_events()
        self.assertEqual((event["channel"], event["thread_ts"], event["user"]),
                         (fixtures.HISTORY, fixtures.ts(1), fixtures.USER))
        self.assertEqual(event["approval_button"]["prompt_ts"], self.prompt["ts"])
        self.assertEqual(event["approval_button"]["token"], self.state()["approval"])
        self.assertNotIn("text", event)
        self.drain()
        self.record.worker.intake_button(self.click(9503))
        self.drain()
        self.assert_recorded_once()
        receipts = [message for message in self.record.slack.posts if "[승인 접수]" in message["text"]]
        completed = [message for message in self.record.slack.posts if "[기록 완료]" in message["text"]]
        self.assertEqual([message["thread_ts"] for message in receipts], [fixtures.ts(1)])
        self.assertEqual([message["thread_ts"] for message in completed], [fixtures.ts(1)])
        clicks = {item["ts"]: item["status"] for _, item in self.record.store.states("approval_click")}
        self.assertEqual(clicks, {fixtures.ts(9500): "accepted", fixtures.ts(9501): "duplicate",
                                  fixtures.ts(9502): "duplicate", fixtures.ts(9503): "completed"})

    def test_legacy_comment_and_button_share_the_record(self):
        token = self.state()["approval"]
        command = f"승인 {self.notice['id']} {token}"
        self.assertIn(command, self.prompt["text"])
        self.record.emit(9500, thread=1, text=command, channel=fixtures.HISTORY)
        self.record.worker.intake_button(self.click(9501))
        self.drain()
        self.assert_recorded_once()

    def test_retry_comment_resumes_approved_git_push_after_restart(self):
        self.record.worker.intake_button(self.click(9500))
        with patch.object(self.record.git, "push", side_effect=GitError("remote temporarily unavailable")) as push:
            self.drain()
        push.assert_called_once()
        self.assertEqual(self.state()["status"], "Git 기록 대기")
        self.assertEqual((self.record.sheets.writes, self.record.notion.rows, self.record.slack.reactions), (0, [], []))
        self.record.restart()
        self.record.emit(9501, thread=1, text=f"재시도 {self.notice['id']}", channel=fixtures.HISTORY)
        self.assert_recorded_once()
        self.assertEqual(len(self.button_events()), 1)

    def test_new_click_resumes_failed_sheets_write_from_same_git_commit(self):
        self.record.sheets.fail_write = True
        self.record.worker.intake_button(self.click(9500))
        self.drain()
        first = self.state()
        self.assertEqual(first["status"], "시트 기록 대기")
        self.assertEqual(fixtures.git(self.record.remote, "rev-parse", "codex/records-review"), first["sha"])
        self.assertEqual((len(self.record.sheets.values), self.record.notion.rows, self.record.slack.reactions),
                         (1, [], []))
        self.record.restart()
        self.record.worker.intake_button(self.click(9500))
        self.assertIsNone(self.record.store.next(), "Slack redelivery must not retry a finished job")
        self.record.worker.intake_button(self.click(9501))
        self.record.worker.intake_button(self.click(9501))
        self.drain()
        self.assertEqual(first["sha"], self.state()["sha"])
        self.assert_recorded_once(sheet_write_attempts=2)
        self.assertEqual(len(self.button_events()), 1)
        clicks = {item["ts"]: item["status"] for _, item in self.record.store.states("approval_click")}
        self.assertEqual(clicks, {fixtures.ts(9500): "accepted", fixtures.ts(9501): "resumed"})

    def test_button_accepts_the_same_target_after_unrelated_branch_progress(self):
        token = self.state()["approval"]
        parallel = self.record.advance_review("docs/other.md")
        self.record.worker.intake_button(self.click(9500))

        self.drain()

        state = self.state()
        self.assertEqual((token, token), (state["approval"], state["git_approval"]))
        self.assertEqual(parallel, fixtures.git(self.record.remote, "rev-parse", state["sha"] + "^"))
        self.assert_recorded_once(review_commits=2)

    def test_button_cannot_restore_revoked_approval_after_a_file_conflict(self):
        self.record.advance_review("Agent/main.py")
        self.record.worker.intake_button(self.click(9500))
        self.drain()
        conflict = self.state()
        self.assertTrue(conflict["git_target_changed"])
        self.assertNotIn("approval", conflict)
        self.assertNotIn("git_approval", conflict)
        self.assertNotIn("재시도", self.record.slack.posts[-1]["text"])

        checkout = self.record.work / "other-publisher"
        fixtures.git(checkout, "revert", "--no-edit", "HEAD")
        fixtures.git(checkout, "push", "origin", f"HEAD:{self.record.git.ref}")
        reverted = fixtures.git(checkout, "rev-parse", "HEAD")
        self.record.restart()
        feedback, thread = self.record.worker.intake_button(self.click(9501))
        self.assertIn("재통지", feedback)
        self.assertEqual(thread, fixtures.ts(1))
        self.drain()
        self.assertEqual(reverted, fixtures.git(self.record.remote, "rev-parse", self.record.git.ref))
        self.assertEqual((0, [], []), (self.record.sheets.writes, self.record.notion.rows, self.record.slack.reactions))

    def test_legacy_button_keeps_the_original_approval_after_push_failure(self):
        state = self.state()
        normalized = state["approval"]
        legacy = digest([state["version"], self.record.git.ref, self.record.base])[:24]
        state["approval"] = legacy
        self.record.store.put("change", self.notice["id"], state)
        button = {"change_id": self.notice["id"], "version": state["version"], "token": legacy}
        self.record.worker.notify(fixtures.ts(1), f"approval:{self.notice['id']}:{legacy}",
                                  f"승인 {self.notice['id']} {legacy}", channel=fixtures.HISTORY, approval_button=button)
        self.drain()
        self.use_prompt(self.record.slack.posts[-1])
        self.record.worker.intake_button(self.click(9500))
        with patch.object(self.record.git, "push", side_effect=GitError("temporary push error")):
            self.drain()
        self.assertEqual(self.record.base, self.state()["git_approval_legacy_parent"])
        self.record.advance_review("docs/other.md")
        self.record.restart()
        self.record.worker.intake_button(self.click(9501))

        self.drain()

        state = self.state()
        self.assertEqual((legacy, normalized, self.record.base),
                         (state["approval"], state["git_approval"], state["git_approval_legacy_parent"]))
        self.assertEqual(legacy, self.button_events()[0]["approval_button"]["token"])
        self.assert_recorded_once(review_commits=2)

    def test_missing_initial_click_proof_does_not_authorize_a_queued_button(self):
        self.record.worker.intake_button(self.click(9500))
        job = self.record.store.next()
        with self.record.store.connection() as db:
            db.execute("DELETE FROM state WHERE kind='approval_click'")

        # The production loop delivers before processing. A missing audit record must
        # still prevent an unposted receipt from claiming that work is underway.
        self.assertTrue(self.record.worker.deliver())
        self.drain()

        receipt = self.record.store.get("reply", button_receipt_key(job["id"]))
        self.assertTrue(receipt["cancelled"])
        self.assertNotIn("sent", receipt)
        self.assertNotIn("git_approval", self.state())
        self.assertIn("접수 정보", self.record.slack.posts[-1]["text"])
        self.assertFalse(any("[승인 접수]" in msg["text"] for msg in self.record.slack.posts))
        feedback, thread = self.record.worker.intake_button(self.click(9501))
        self.assertIn(f"승인 {self.notice['id']} {self.state()['approval']}", feedback)
        self.assertEqual(thread, fixtures.ts(1))
        self.assertEqual((0, [], []), (self.record.sheets.writes, self.record.notion.rows, self.record.slack.reactions))

    def test_already_sent_receipt_is_preserved_when_click_proof_is_lost(self):
        self.record.worker.intake_button(self.click(9500))
        job = self.record.store.next()
        self.assertTrue(self.record.worker.deliver())
        receipt_key = button_receipt_key(job["id"])
        original = self.record.store.get("reply", receipt_key)
        self.assertIn("sent", original)
        with self.record.store.connection() as db:
            db.execute("DELETE FROM state WHERE kind='approval_click'")

        self.drain()

        self.assertEqual(original, self.record.store.get("reply", receipt_key))
        self.assertTrue(any("[승인 접수]" in msg["text"] for msg in self.record.slack.posts))
        self.assertIn("접수 정보", self.record.slack.posts[-1]["text"])
        self.assertEqual((0, [], []), (self.record.sheets.writes, self.record.notion.rows, self.record.slack.reactions))

    def recover_lost_prompt(self, normalize):
        self.notice = {**self.notice, "id": "fixture-recovered-prompt", "summary": "승인 안내 응답 유실 시험"}
        original_post = self.record.slack.capture

        def post_and_lose_response(**message):
            normalize(message)
            original_post(**message)
            raise Uncertain("Slack response lost")

        with patch.object(self.record.slack.client, "chat_postMessage", side_effect=post_and_lose_response):
            self.record.emit(2, bot=fixtures.BOT, channel=fixtures.HISTORY, payload=(CHANGE, self.notice))
        self.use_prompt(self.record.slack.posts[-1])
        key = self.button["value"]
        old = self.record.store.get("reply", key)
        self.assertTrue(old["attempted"])
        self.assertNotIn("sent", old)
        self.assertNotEqual(prompt_fingerprint(self.prompt), old["prompt_fingerprint"])
        feedback, thread = self.record.worker.intake_button(self.click(9499))
        self.assertIn("발송 결과를 확인 중", feedback)
        self.assertIn(f"승인 {self.notice['id']} {self.state()['approval']}", feedback)
        self.assertEqual(thread, fixtures.ts(2))
        self.assertFalse(self.button_events())
        self.record.store.put("reply", key, {**old, "next": 0})
        self.record.restart()
        self.drain()
        recovered = self.record.store.get("reply", key)
        self.assertEqual(recovered["sent"], self.prompt["ts"])
        self.assertEqual(2, len(self.record.slack.posts), "recovery must locate the existing prompt instead of reposting")
        return old, recovered

    def test_recovered_prompt_accepts_automatic_slack_formatting(self):
        def normalized(message):
            rich = message["blocks"][0]
            section = rich["elements"][0]["elements"]
            link = next(item for item in section if item["type"] == "link")
            url = link["url"]
            message["text"] = message["text"].replace(url, f"<{url}>", 1)
            rich["block_id"] = "slack-generated"
            link.pop("text")
            text = section[0]["text"]
            section[:1] = [{**section[0], "text": text[:5]}, {**section[0], "text": text[5:]}]

        _, recovered = self.recover_lost_prompt(normalized)
        self.assertEqual(recovered["prompt_fingerprint"], prompt_fingerprint(self.prompt))
        feedback, _ = self.record.worker.intake_button(self.click(9500))
        self.assertIn("접수", feedback)
        self.drain()
        self.assert_recorded_once(notice_index=2)

    def test_recovered_prompt_keeps_original_fingerprint_when_link_is_changed(self):
        def revised(message):
            elements = message["blocks"][0]["elements"][0]["elements"]
            link = next(item for item in elements if item["type"] == "link")
            link["url"] = "https://example.com/different"

        old, recovered = self.recover_lost_prompt(revised)
        self.assertEqual(old["prompt_fingerprint"], recovered["prompt_fingerprint"])
        command = f"승인 {self.notice['id']} {self.state()['approval']}"
        feedback, thread = self.record.worker.intake_button(self.click(9500))
        self.assertIn(command, feedback)
        self.assertEqual(thread, fixtures.ts(2))
        self.assertFalse(self.button_events())
        self.assertEqual(0, self.record.sheets.writes)
        self.record.emit(9501, thread=2, text=command, channel=fixtures.HISTORY)
        self.assert_recorded_once(notice_index=2)

    def test_recovered_prompt_does_not_adopt_human_edited_message(self):
        def edited(message):
            elements = message["blocks"][0]["elements"][0]["elements"]
            url = next(item["url"] for item in elements if item["type"] == "link")
            message["text"] = message["text"].replace(url, f"<{url}>", 1)
            message["edited"] = {"user": fixtures.USER, "ts": fixtures.ts(9400)}

        old, recovered = self.recover_lost_prompt(edited)
        self.assertEqual(old["prompt_fingerprint"], recovered["prompt_fingerprint"])
        feedback, thread = self.record.worker.intake_button(self.click(9500))
        self.assertIn(f"승인 {self.notice['id']} {self.state()['approval']}", feedback)
        self.assertEqual(thread, fixtures.ts(2))
        self.assertFalse(self.button_events())
        self.assertEqual(0, self.record.sheets.writes)

    def test_button_intake_storage_failure_explains_how_to_resume(self):
        with patch.object(self.record.store, "receive_button", side_effect=sqlite3.OperationalError("busy")):
            feedback, thread = self.record.worker.intake_button(self.click(9500))
        self.assertIn("저장하지 못했습니다", feedback)
        self.assertIn("다시 누르거나", feedback)
        self.assertEqual(thread, fixtures.ts(1))
        self.assertFalse(self.button_events())
        self.record.worker.intake_button(self.click(9500))
        self.drain()
        self.assert_recorded_once()

    def test_restricted_button_keeps_approval_for_the_same_notion_destination(self):
        relative = "docs/OPERATIONS.md"
        (self.record.shared / relative).write_text("restricted fixture\n", encoding="utf-8")
        self.notice = destinations.Destinations.prepare(self.record, relative, restricted=True)
        self.record.emit(2, bot=fixtures.BOT, channel=fixtures.HISTORY, payload=(CHANGE, self.notice))
        self.use_prompt(self.record.slack.posts[-1])
        token = self.state()["approval"]
        self.record.worker.intake_button(self.click(9500))
        with patch("Agent.Records_Coordinator.slack_runtime.read_private", side_effect=OSError("unavailable")):
            self.drain()
        self.assertEqual(self.state()["restricted_approval"], token)
        self.assertEqual(self.record.sheets.writes, 0)

        self.record.restart()
        self.record.emit(9501, thread=2, text=f"재시도 {self.notice['id']}", channel=fixtures.HISTORY)

        state = self.state()
        self.assertTrue(state["restricted_approved"] and state["completed"] and state["notion_verified"])
        self.assertNotIn("git_approval", state)
        self.assertNotIn("sha", state)
        self.assertEqual(fixtures.git(self.record.remote, "for-each-ref", "--format=%(refname)"), "refs/heads/main")
        self.assertEqual((1, 1, [(fixtures.HISTORY, fixtures.ts(2))]),
                         (self.record.sheets.writes, len(self.record.notion.rows), self.record.slack.reactions))

    def test_edited_fallback_text_and_visible_blocks_cannot_authorize(self):
        for alteration in ("edited", "text", "blocks", "link", "button label"):
            with self.subTest(alteration=alteration):
                payload = self.click(9500)
                message = payload["message"]
                if alteration == "edited":
                    message["edited"] = {"user": fixtures.USER, "ts": fixtures.ts(9400)}
                elif alteration == "text":
                    message["text"] = "다른 변경 승인 요청"
                elif alteration == "blocks":
                    message["blocks"][0]["elements"] = [
                        {"type": "rich_text_section", "elements": [{"type": "text", "text": "다른 변경 승인 요청"}]}]
                elif alteration == "link":
                    elements = message["blocks"][0]["elements"][0]["elements"]
                    link = next(item for item in elements if item["type"] == "link")
                    link["url"] = "https://example.com/other-source"
                else:
                    message["blocks"][-1]["elements"][0]["text"]["text"] = "다른 변경 승인"
                feedback, thread = self.record.worker.intake_button(payload)
                self.assertIn("안내가 처음 보낸 내용과 달라", feedback)
                self.assertIn("댓글", feedback)
                self.assertEqual(thread, fixtures.ts(1))
                self.assertFalse(self.button_events())
        self.drain()
        self.assertEqual(self.state()["status"], "승인 대기")
        self.assertEqual((self.record.sheets.writes, self.record.notion.rows, self.record.slack.reactions), (0, [], []))

    def test_other_user_channel_or_prompt_and_stale_button_do_not_record(self):
        invalid = [("team", "id", "TOTHER"), ("user", "id", "UOTHER"),
                   ("channel", "id", "COTHER"), ("container", "channel_id", "COTHER"),
                   ("container", "message_ts", fixtures.ts(777)), ("message", "thread_ts", fixtures.ts(777)),
                   ("message", "bot_id", "BANOTHER"), ("actions", "action_id", "another.action"),
                   ("actions", "value", "0" * 24), ("actions", "block_id", "different-block")]
        for section, field, value in invalid:
            with self.subTest(section=section, field=field):
                payload = self.click(9500)
                target = payload[section][0] if section == "actions" else payload[section]
                target[field] = value
                self.record.worker.intake_button(payload)
                self.assertFalse(self.button_events())
        wrong_app = self.click(9501)
        wrong_app["api_app_id"] = "AOTHER"
        self.record.worker.intake_button(wrong_app)
        state = self.state()
        state["approval"] = "f" * 24
        self.record.store.put("change", self.notice["id"], state)
        self.record.worker.intake_button(self.click(9502))
        self.drain()
        self.assertFalse(self.button_events())
        self.assertFalse(self.state().get("completed"))
        self.assertEqual((self.record.sheets.writes, self.record.notion.rows, self.record.slack.reactions), (0, [], []))

    def test_socket_confirms_receipt_before_running_record_job(self):
        socket = Mock(message_listeners=[], socket_mode_request_listeners=[])
        slack = self.record.slack
        order = []
        both_receipts = Event()
        socket.send_socket_mode_response.side_effect = lambda value: order.append(("ack", value))

        def receive_feedback(**fields):
            order.append(("ephemeral", fields))
            if sum(kind == "ephemeral" for kind, _ in order) == 2:
                both_receipts.set()
            return {"ok": True}

        slack.client.chat_postEphemeral.side_effect = receive_feedback

        def click_while_connected():
            socket.message_listeners[0](socket, {"type": "hello", "connection_info": {"app_id": "ATEST"}}, "")
            for index in (9500, 9501):
                frame = SimpleNamespace(type="interactive", payload=self.click(index),
                                        envelope_id=f"envelope-{index}", accepts_response_payload=True)
                socket.socket_mode_request_listeners[0](socket, frame)
            (self.record.runtime / "stop").touch()

        socket.connect.side_effect = click_while_connected
        with (patch("slack_sdk.socket_mode.SocketModeClient", return_value=socket),
              patch("Agent.Common.mention_meeting.MentionMeeting"),
              patch("Agent.Records_Coordinator.slack_runtime.SlackReceipts")):
            connect(slack, "fixture", "ATEST", self.record.runtime, self.record.worker)
        self.assertTrue(both_receipts.wait(3), "Both clicks should promptly receive Slack feedback")
        acks = [entry for kind, entry in order if kind == "ack"]
        self.assertEqual([a.envelope_id for a in acks], ["envelope-9500", "envelope-9501"])
        self.assertEqual(order[0][0], "ack")
        private = [fields for kind, fields in order if kind == "ephemeral"]
        self.assertTrue(all((row["user"], row["channel"], row["thread_ts"]) ==
                            (fixtures.USER, fixtures.HISTORY, fixtures.ts(1)) for row in private))
        feedback = [row["text"] for row in private]
        self.assertTrue(any("접수" in text for text in feedback), feedback)
        self.assertTrue(any("이미" in text for text in feedback), feedback)
        self.assertEqual(self.record.sheets.writes, 0)
        self.assertEqual(len(self.button_events()), 1)
        self.drain()
        self.assert_recorded_once()
