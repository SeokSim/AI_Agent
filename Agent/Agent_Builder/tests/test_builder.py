import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import builder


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
            self.assertFalse(service.receive(self.event(4, user="U2")))
            for event in (first, self.event(2), self.event(3, thread=first["event"]["ts"])):
                self.assertTrue(service.receive(event))
                self.assertTrue(service.analyze_next())
            reopened = builder.BuilderService(builder.Store(db), None, None, self.scope, model)
            self.assertFalse(reopened.receive(first))
        self.assertEqual(received, [("idea 1", []), ("idea 2", []), ("idea 3", ["idea 1"])])

    def test_role_credentials_stay_out_of_codex_subprocess(self):
        credentials = {"BUILDER_SLACK_BOT_TOKEN": "fixture", "BUILDER_SLACK_APP_TOKEN": "fixture",
                       "GOOGLE_APPLICATION_CREDENTIALS": "fixture", "OPENAI_API_KEY": "fixture"}
        with patch.dict(os.environ, credentials):
            self.assertTrue(set(credentials).isdisjoint(builder.model_environment()))
