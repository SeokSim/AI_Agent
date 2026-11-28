import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from Agent.Agent_Builder import main as builder


class BuilderTests(unittest.TestCase):
    scope = {"team_id": "T1", "app_id": "A1", "user_id": "U1",
             "bot_user_id": "U2", "channel_id": "C1"}

    def event(self, index, thread=None, user="U1"):
        ts = f"1700000000.{index:06}"
        return {"event_id": f"Ev{index}", "team_id": "T1", "type": "event_callback", "api_app_id": "A1",
                "event": {"type": "message", "user": user, "channel": "C1", "ts": ts,
                          "thread_ts": thread or ts, "text": f"idea {index}"}}

    def test_same_thread_history_and_replay_after_restart(self):
        received = []

        def model(text, history):
            received.append((text, [turn["text"] for turn in history]))
            return "설계 초안"

        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "test.sqlite3"
            service = builder.BuilderService(builder.Store(db), None, None, self.scope, model)
            first = self.event(1)
            first["event"]["files"] = [{"id": "FTEST"}]
            self.assertFalse(service.receive(self.event(4, user="U2")))
            for event in (first, self.event(2), self.event(3, thread=first["event"]["ts"])):
                self.assertTrue(service.receive(event))
                self.assertTrue(service.analyze_next())
            reopened = builder.BuilderService(builder.Store(db), None, None, self.scope, model)
            self.assertFalse(reopened.receive(first))
        first_text, first_history = received[0]
        self.assertTrue(first_text.startswith("idea 1\n"))
        self.assertIn("자료 읽기", first_text)
        self.assertEqual(first_history, [])
        self.assertEqual(received[1:], [("idea 2", []), ("idea 3", ["idea 1"])])

    def test_codex_subprocess_uses_role_model_without_service_credentials(self):
        credentials = {"BUILDER_SLACK_BOT_TOKEN": "fixture", "BUILDER_SLACK_APP_TOKEN": "fixture",
                       "GOOGLE_APPLICATION_CREDENTIALS": "fixture", "OPENAI_API_KEY": "fixture"}
        event = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "설계 초안"}})
        with (patch.dict(os.environ, credentials), patch.object(builder.shutil, "which", return_value="codex.exe"),
              patch.object(builder.subprocess, "run", side_effect=[
                  CompletedProcess([], 0, "Logged in using ChatGPT", ""),
                  CompletedProcess([], 0, event, ""),
              ]) as run):
            self.assertEqual(builder.codex_reply("설계해 줘", [], Path.cwd()), "설계 초안")
        args = run.call_args.args[0]
        self.assertEqual(args[args.index("-m") + 1], "gpt-6.2-sol")
        self.assertIn('model_reasoning_effort="xhigh"', args)
        prompt = run.call_args.kwargs["input"]
        self.assertIn((builder.ROOT / "OPERATIONS.md").read_text(encoding="utf-8-sig").strip(), prompt)
        self.assertIn(builder.GUIDE.read_text(encoding="utf-8-sig").strip(), prompt)
        for call in run.call_args_list:
            self.assertTrue(set(credentials).isdisjoint(call.kwargs["env"]))
