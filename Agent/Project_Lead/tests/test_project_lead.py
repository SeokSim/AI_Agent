import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


WORKSPACE = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(WORKSPACE))
from Agent.Project_Lead import slack_runtime as lead
from Agent.Project_Lead.codex_model import CodexLead
from Agent.Project_Lead.storage import Store


SCOPE = {
    "team_id": "T123",
    "app_id": "A123",
    "channel_id": "C123",
    "user_id": "U123",
    "bot_user_id": "U456",
    "bot_id": "B456",
}


def message(number, text, parent=None):
    event = {
        "type": "message",
        "ts": f"1900000000.{number:06d}",
        "channel": SCOPE["channel_id"],
        "user": SCOPE["user_id"],
        "text": text,
    }
    if parent is not None:
        event["thread_ts"] = parent["event"]["ts"]
    return {
        "type": "event_callback",
        "team_id": SCOPE["team_id"],
        "api_app_id": SCOPE["app_id"],
        "event_id": f"Ev{number}",
        "event": event,
    }


class LeadConversationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.database = Path(temp.name) / "state.sqlite3"
        self.web = Mock()
        self.web.chat_postMessage.return_value = {"ts": "1900000099.000001"}
        self.model = Mock()
        self.reopen()

    def reopen(self):
        self.store = Store(self.database)
        self.store.bind(SCOPE)
        self.store.recover()
        self.service = lead.Service(self.store, self.web, SCOPE, self.model)

    def drain(self):
        while self.service.post_next(100):
            pass

    def test_direct_request_and_thread_followup_survive_restart(self):
        first = message(1, "<@U456> A에 4시간 쓰기로 확정했어")
        other = message(2, "별개 안건 B를 비교해 줘")
        followup = message(3, "이번 주에는 2시간만 쓸 수 있어", parent=first)
        self.model.ask.side_effect = [
            {"reply": "A 결정을 기록했습니다.", "confirmed_decisions": ["A에 4시간"]},
            {"reply": "B는 검토 중입니다.", "confirmed_decisions": []},
            {"reply": "A의 범위를 2시간으로 조정합니다.", "confirmed_decisions": ["A에 2시간"]},
        ]
        for item in (first, other):
            self.assertTrue(self.service.receive(item))
            self.assertTrue(self.service.process_next())
            self.drain()
        self.reopen()
        self.assertTrue(self.service.receive(followup))
        self.assertFalse(self.service.receive(followup))
        self.assertFalse(self.service.receive({**followup, "event_id": "EvAnotherDelivery"}))
        self.assertTrue(self.service.process_next())
        self.assertFalse(self.service.process_next())
        self.drain()
        calls = self.model.ask.call_args_list
        self.assertEqual(len(calls), 3)
        self.assertNotIn("<@U456>", calls[0].args[0])
        self.assertEqual(calls[1].args[1], [])
        self.assertEqual(calls[1].args[2], [])
        self.assertEqual(calls[2].args[2], ["A에 4시간"])
        history = calls[2].args[1]
        self.assertEqual([turn["text"] for turn in history], ["A에 4시간 쓰기로 확정했어"])
        self.assertIn("A 결정을 기록했습니다.", json.dumps(history, ensure_ascii=False))
        replies = [c.kwargs for c in self.web.chat_postMessage.call_args_list]
        followup_reply, = [r for r in replies if "A의 범위를 2시간으로 조정합니다." in r["text"]]
        self.assertEqual(followup_reply["thread_ts"], first["event"]["ts"])
        self.assertIn("A에 2시간", followup_reply["text"])
        self.assertNotIn("A에 4시간", followup_reply["text"])
        self.assertTrue(all(r["channel"] == SCOPE["channel_id"] for r in replies))

    def test_other_identities_and_bot_events_do_not_enter_queue(self):
        for target, change in (
            ("envelope", {"team_id": "TOTHER"}),
            ("envelope", {"api_app_id": "AOTHER"}),
            ("event", {"channel": "COTHER"}),
            ("event", {"user": "UOTHER"}),
            ("event", {"user": SCOPE["bot_user_id"]}),
            ("event", {"bot_id": SCOPE["bot_id"]}),
            ("event", {"subtype": "message_changed"}),
        ):
            with self.subTest(target=target, change=change):
                envelope = message(1, "합성 요청")
                (envelope["event"] if target == "event" else envelope).update(change)
                self.assertFalse(self.service.receive(envelope))
        self.assertFalse(self.service.process_next())
        self.assertFalse(self.service.post_next(100))
        self.model.ask.assert_not_called()

    def test_unknown_delivery_blocks_its_thread_until_confirmed(self):
        first = message(1, "발표 준비")
        self.model.ask.side_effect = [
            {"reply": "첫 답변", "confirmed_decisions": []},
            {"reply": "후속 답변", "confirmed_decisions": []},
            {"reply": "다른 답변", "confirmed_decisions": []},
        ]
        for item in (first, message(2, "기한 변경", first), message(3, "별도 발표")):
            self.service.receive(item)
            self.service.process_next()
        self.web.chat_postMessage.side_effect = [TimeoutError(), {"ts": "1900000099.000003"}]
        self.assertTrue(self.service.post_next(100))
        self.reopen()
        self.assertTrue(self.service.post_next(100))
        self.assertEqual(self.web.chat_postMessage.call_args.kwargs["text"], "다른 답변")
        self.assertFalse(self.service.post_next(100))
        issue, = self.store.report()["delivery_issues"]
        self.assertEqual((issue["thread"], issue["state"]), (first["event"]["ts"], "unknown"))
        self.store.resolve(issue["id"], "1900000099.000001")
        self.web.chat_postMessage.side_effect = None
        self.assertTrue(self.service.post_next(100))
        self.assertEqual(self.web.chat_postMessage.call_args.kwargs["text"], "후속 답변")
        self.assertFalse(self.service.post_next(100))

    def test_confirmed_decision_outlives_recent_messages(self):
        first = message(1, "이번 주 1순위는 발표로 확정할게")
        decided = ["1순위 발표"]
        self.model.ask.return_value = {"reply": "발표 안건 접수", "confirmed_decisions": decided}
        self.service.receive(first)
        self.service.process_next()
        for i in range(2, 23):
            self.service.receive(message(i, f"추가 질문 {i}", first))
            self.service.process_next()
        self.reopen()
        self.service.receive(message(23, "다음 단계는?", first))
        self.service.process_next()
        _, history, checkpoint = self.model.ask.call_args.args
        self.assertEqual(checkpoint, decided)
        self.assertNotIn(first["event"]["text"], [turn["text"] for turn in history])

    def test_old_drafts_are_scrubbed_with_pending_delivery_and_decisions_intact(self):
        first = message(1, "처음 요청의 초안")
        first["event"].update(subtype="file_share", files=[{"id": "FFIRST"}])
        confirmed = ["A만 착수"]
        self.model.ask.return_value = {"reply": "처음 답변의 초안", "confirmed_decisions": confirmed}
        self.assertTrue(self.service.receive(first))
        self.assertTrue(self.service.process_next())
        self.drain()

        long_reply = "분할 답글" * 1000
        second = message(2, "긴 초안 요청", first)
        self.model.ask.return_value = {"reply": long_reply, "confirmed_decisions": confirmed}
        self.service.receive(second)
        self.service.process_next()
        self.web.chat_postMessage.side_effect = TimeoutError()
        self.assertTrue(self.service.post_next(100))
        self.web.chat_postMessage.side_effect = None
        for index in range(3, 10):
            self.model.ask.return_value = {"reply": f"제안 {index}", "confirmed_decisions": confirmed}
            self.service.receive(message(index, f"다음 요청 {index}", first))
            self.service.process_next()
        with self.store.db() as db:
            old = dict(db.execute("SELECT text, reply, files, materials FROM requests WHERE ts=?",
                                  (first["event"]["ts"],)).fetchone())
            for value in ("처음 요청의 초안", "처음 답변의 초안", "FFIRST"):
                self.assertNotIn(value, str(old))
            self.assertFalse(db.execute("SELECT 1 FROM outbox WHERE state='sent' AND body<>''").fetchone())
            # Older installs could still have delivered payloads and inline evidence in retained rows.
            db.execute("UPDATE requests SET text='legacy-text', reply='legacy-reply', files='[\"FLEGACY\"]', "
                       "materials='[\"legacy-material\"]' WHERE ts=?", (first["event"]["ts"],))
            db.execute("UPDATE outbox SET body='legacy-sent' WHERE request_ts=? AND state='sent'",
                       (first["event"]["ts"],))
        self.reopen()
        self.assertFalse(self.service.receive(first))
        with self.store.db() as db:
            checkpoint = db.execute("SELECT checkpoint FROM threads WHERE root=?",
                                    (first["event"]["ts"],)).fetchone()[0]
            self.assertEqual(json.loads(checkpoint)["confirmed_decisions"], confirmed)
            old = dict(db.execute("SELECT text, reply, files, materials FROM requests WHERE ts=?",
                                  (first["event"]["ts"],)).fetchone())
            self.assertNotIn("legacy", str(old).lower())
            self.assertFalse(db.execute("SELECT 1 FROM outbox WHERE body='legacy-sent'").fetchone())
            pieces = db.execute("SELECT state, body FROM outbox WHERE request_ts=? ORDER BY part",
                                (second["event"]["ts"],)).fetchall()
        self.assertEqual(pieces[0]["state"], "unknown")
        self.assertGreater(len(pieces), 1)
        self.assertTrue(all(part["state"] == "pending" for part in pieces[1:]))
        issue, = self.store.report()["delivery_issues"]
        self.assertFalse(self.service.post_next(100))
        self.store.resolve(issue["id"], None)
        self.web.chat_postMessage.reset_mock()
        self.drain()
        sent = [call.kwargs["text"] for call in self.web.chat_postMessage.call_args_list]
        self.assertEqual(sent[:len(pieces)], [part["body"] for part in pieces])
        payload = "".join(part["body"].partition("\n")[2] for part in pieces)
        self.assertIn(long_reply, payload)
        with self.store.db() as db:
            recent = [r["text"] for r in db.execute(
                "SELECT text FROM requests WHERE text<>'' ORDER BY ts")]
            self.assertEqual(recent, [f"다음 요청 {i}" for i in range(4, 10)])
            self.assertFalse(db.execute("SELECT 1 FROM outbox WHERE body<>''").fetchone())

    def test_model_failure_keeps_previous_confirmed_decisions(self):
        first = message(1, "이번 주 발표안 A 착수 확정")
        confirmed = ["발표안 A 착수"]
        self.model.ask.side_effect = [
            {"reply": "발표안 A로 진행합니다.", "confirmed_decisions": confirmed},
            RuntimeError("synthetic failure"),
            {"reply": "다음 단계입니다.", "confirmed_decisions": confirmed},
        ]
        for item in (first, message(2, "범위를 줄이는 안이 있을까?", first)):
            self.service.receive(item)
            self.service.process_next()
            self.drain()
        self.reopen()
        self.service.receive(message(3, "이어서 설명해 줘", first))
        self.service.process_next()
        self.assertEqual(self.model.ask.call_args.args[2], confirmed)


class LeadModelTests(unittest.TestCase):
    def test_slack_uses_registered_model_guide_and_thread_inputs(self):
        role = WORKSPACE / "Agent/Project_Lead"
        config = tomllib.loads((WORKSPACE / ".codex/agents/project_lead.toml").read_text(encoding="utf-8-sig"))
        guide = (role / "OPERATIONS.md").read_text(encoding="utf-8-sig")
        reply = {"reply": "확정했습니다.", "confirmed_decisions": ["4시간 승인"]}
        completed = {"type": "item.completed",
                     "item": {"type": "agent_message", "text": json.dumps(reply, ensure_ascii=False)}}
        credentials = {"LEAD_SLACK_BOT_TOKEN": "xoxb-test", "LEAD_SLACK_APP_TOKEN": "xapp-test",
                       "OPENAI_API_KEY": "synthetic-key"}
        with patch.dict(os.environ, credentials), \
                patch("subprocess.run", return_value=subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(completed), stderr="")) as run:
            adapter = CodexLead(executable="codex-test")
            response = adapter.ask("3시간으로 바꿔 줘", [{"text": "지난 발표 요청"}], ["4시간 승인"])
        self.assertEqual(response, reply)
        args = run.call_args.args[0]
        self.assertIn(config["model"], args)
        self.assertTrue(any("model_reasoning_effort" in arg and config["model_reasoning_effort"] in arg
                            for arg in args))
        params = run.call_args.kwargs
        for source in (guide.strip(), "3시간으로 바꿔 줘", "지난 발표 요청", "4시간 승인"):
            self.assertIn(source, params["input"])
        self.assertTrue(credentials.keys().isdisjoint(params["env"]))


class LeadIdentityTests(unittest.TestCase):
    def test_dedicated_bot_private_channel_and_membership(self):
        config = {key: SCOPE[key] for key in ("app_id", "channel_id", "team_id", "user_id")}
        config["channel_name"] = "project-lead"
        api = Mock()
        api.auth_test.return_value = {
            "team_id": SCOPE["team_id"], "user_id": SCOPE["bot_user_id"], "bot_id": SCOPE["bot_id"],
        }
        bot = {"app_id": SCOPE["app_id"], "user_id": SCOPE["bot_user_id"]}
        channel = {"id": SCOPE["channel_id"], "name": "project-lead", "is_private": True}
        api.bots_info.return_value = {"bot": bot}
        api.conversations_info.return_value = {"channel": channel}
        api.conversations_members.return_value = {"members": [SCOPE["user_id"], SCOPE["bot_user_id"]]}
        test_tokens = {"LEAD_SLACK_BOT_TOKEN": "xoxb-test", "LEAD_SLACK_APP_TOKEN": "xapp-test"}
        with patch.dict(os.environ, test_tokens), patch("slack_sdk.WebClient", return_value=api):
            _, _, scope = lead.identify(config)
            self.assertEqual(scope["bot_user_id"], SCOPE["bot_user_id"])
        for method, response in (
            ("bots_info", {"bot": {**bot, "app_id": "AOTHER"}}),
            ("conversations_info", {"channel": {**channel, "is_private": False}}),
            ("conversations_members", {"members": [SCOPE["user_id"]]}),
        ):
            with self.subTest(method=method), patch.dict(os.environ, test_tokens), \
                    patch("slack_sdk.WebClient", return_value=api), \
                    patch.object(api, method, return_value=response):
                with self.assertRaises(ValueError):
                    lead.identify(config)


if __name__ == "__main__":
    unittest.main()
