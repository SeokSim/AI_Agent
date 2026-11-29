import json
from contextlib import redirect_stderr
from io import StringIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from Agent.Common.slack_receipts import SlackReceipts
from Agent.Policy_Manager.codex_model import CodexPolicy
from Agent.Policy_Manager import slack_runtime
from Agent.Policy_Manager.slack_runtime import Service
from Agent.Project_Lead.storage import Store


SCOPE = {"team_id": "T1", "app_id": "A1", "channel_id": "C1", "user_id": "U1", "bot_user_id": "U2"}


def event(number, text, *, thread=None, user="U1", channel="C1"):
    ts = f"1795796000.{number:06d}"
    message = {"type": "message", "user": user, "channel": channel, "ts": ts, "text": text}
    if thread:
        message["thread_ts"] = thread
    return {"type": "event_callback", "team_id": "T1", "api_app_id": "A1", "event_id": f"Ev{number}", "event": message}


class SlackPolicyTests(unittest.TestCase):
    def test_authorized_thread_context_and_duplicate_delivery(self):
        with TemporaryDirectory() as work:
            store = Store(Path(work) / "state.sqlite3", conversation_receipts=False)
            model = Mock()
            model.ask.side_effect = ["공통 설정 안내", "문단 구조 안내", "새 안건"]
            service = Service(store, Mock(), SCOPE, model)
            service.receipts = SlackReceipts(work, service.client, SCOPE)
            service.client.chat_postMessage.return_value = {"ts": "1795796100.000001"}
            first = event(1, "설정이 어디에 있나요?")
            thread = first["event"]["ts"]
            self.assertFalse(service.receive(event(4, "다른 사용자", user="U3")))
            self.assertFalse(service.receive(event(5, "다른 채널", channel="C9")))
            self.assertTrue(service.receive(first))
            self.assertFalse(service.receive(first))
            self.assertTrue(service.receipts.post_next())
            self.assertFalse(service.receipts.post_next())
            notice = service.client.chat_postMessage.call_args.kwargs
            self.assertEqual(notice["thread_ts"], thread)
            self.assertIn("운영 기준", notice["text"])
            model.ask.assert_not_called()
            self.assertTrue(service.process_next())
            self.assertTrue(service.receive(event(2, "Markdown은요?", thread=thread)))
            self.assertTrue(service.process_next())
            self.assertTrue(service.receive(event(3, "새 주제")))
            self.assertTrue(service.process_next())
            self.assertEqual(model.ask.call_args_list[1].args[1][0]["reply"], "공통 설정 안내")
            self.assertEqual(model.ask.call_args_list[2].args[1], [])
            with store.db() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM outbox WHERE thread=?", (thread,)).fetchone()[0], 2)
                self.assertEqual(db.execute("SELECT count(*) FROM lead_receipts").fetchone()[0], 0)

    def test_model_uses_current_policy_and_read_only_cli(self):
        model = CodexPolicy(executable="codex.exe")
        answer = {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps({"reply": "공통 기준"})}}
        model.run = Mock(return_value=Mock(returncode=0, stdout=json.dumps(answer)))
        self.assertEqual(model.ask("현재 정책은?", []), "공통 기준")
        args, _, _, prompt = model.run.call_args.args
        self.assertIn("read-only", args)
        self.assertIn("mcp_servers={}", args)
        data = json.loads(prompt.split("\n\n", 1)[1])
        self.assertIn("파일_운영기준.md", data["policy_sources"])
        for source in ("Agent/Policy_Manager/OPERATIONS.md", "Agent/Common/MEETING_WORKFLOW.md"):
            self.assertEqual(data["policy_sources"][source], (model.workspace / source).read_text(encoding="utf-8-sig"))
        self.assertEqual(data["current_request"], "현재 정책은?")
        self.assertTrue({"POLICY_SLACK_BOT_TOKEN", "POLICY_SLACK_APP_TOKEN"}.isdisjoint(model.environment))

    def test_worker_is_visible_to_stop_during_startup(self):
        args = SimpleNamespace(slack_command="serve", codex=None)
        with TemporaryDirectory() as work:
            runtime = Path(work)
            pid = runtime / "worker.pid"
            seen = []

            def stop_during_identity(_settings):
                seen.append(pid.read_text(encoding="ascii") if pid.exists() else None)
                (runtime / "stop").touch()
                return Mock(), "mock-app-token", SCOPE

            with (patch.object(slack_runtime, "RUNTIME", runtime),
                  patch.object(slack_runtime, "read_settings", return_value={"slack": {}}),
                  patch.object(slack_runtime, "identify", side_effect=stop_during_identity),
                  patch.object(slack_runtime, "CodexPolicy"),
                  patch.object(slack_runtime, "connect") as connect):
                self.assertEqual(slack_runtime.run(args), 0)
            self.assertEqual(seen, [str(os.getpid())])
            self.assertFalse(pid.exists())
            connect.assert_not_called()

    def test_failed_worker_start_cleans_up_pid(self):
        args = SimpleNamespace(slack_command="serve", codex=None)
        with TemporaryDirectory() as work:
            runtime = Path(work)
            with (patch.object(slack_runtime, "RUNTIME", runtime),
                  patch.object(slack_runtime, "read_settings", side_effect=ValueError("가상 설정 오류")),
                  redirect_stderr(StringIO())):
                self.assertEqual(slack_runtime.run(args), 1)
            self.assertFalse((runtime / "worker.pid").exists())
