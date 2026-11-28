import json
from pathlib import Path
import tempfile
import unittest

from Agent.Common.slack_settings import read_settings, read_slack_settings, write_slack_settings


class SlackSettingsTest(unittest.TestCase):
    values = {"team_id": "T123", "app_id": "A456", "channel_id": "C789", "user_id": "U123"}

    def test_role_manifests_include_requested_shared_scopes_and_events(self):
        roles_dir = Path(__file__).resolve().parents[2]
        requested = {"groups:read", "groups:history", "metadata.message:read", "reactions:read", "reactions:write",
                     "app_mentions:read", "chat:write", "files:read", "files:write"}
        events = {"message.groups", "message_metadata_posted", "reaction_added", "app_mention"}
        manifests = sorted(roles_dir.glob("*/slack-manifest.json"))
        self.assertEqual(len(manifests), 8)
        for path in manifests:
            with self.subTest(role=path.parent.name):
                manifest = json.loads(path.read_text(encoding="utf-8-sig"))
                scopes = set(manifest["oauth_config"]["scopes"]["bot"])
                self.assertTrue(requested <= scopes)
                self.assertEqual("groups:write" in scopes, path.parent.name == "Project_Lead")
                settings = manifest["settings"]
                self.assertTrue(settings["socket_mode_enabled"])
                subscriptions = settings["event_subscriptions"]
                self.assertTrue(events <= set(subscriptions["bot_events"]))
                metadata = subscriptions["metadata_subscriptions"]
                pairs = {(pair["app_id"], pair["event_type"]) for pair in metadata}
                self.assertEqual(len(pairs), len(metadata))
                self.assertTrue(0 < len(pairs) <= 20)
                self.assertNotIn(("*", "*"), pairs)
                if path.parent.name == "Records_Coordinator":
                    self.assertIn(("*", "records_change_v1"), pairs)
                    self.assertIn(("*", "records_meeting_question_v1"), pairs)

    def test_prefers_toml_and_keeps_legacy_json_as_fallback(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            runtime = directory / ".runtime"
            runtime.mkdir()
            previous = runtime / "settings.json"
            previous.write_text(json.dumps(self.values), encoding="utf-8")
            self.assertEqual(read_slack_settings(directory), self.values)
            canonical = directory / "settings.toml"
            current = {**self.values, "app_id": "A789"}
            write_slack_settings(canonical, current, create_only=True)
            self.assertEqual(read_slack_settings(directory), current)
            self.assertFalse(write_slack_settings(canonical, self.values, create_only=True))
            self.assertEqual(json.loads(previous.read_text(encoding="utf-8")), self.values)

    def test_updates_slack_id_without_changing_other_settings(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            path = directory / "settings.toml"
            prior = (
                "# existing comment\n"
                "[slack]\napp_id = 'A456' # old bot\nchannel_id='C789'\nuser_id='U123'\n"
                "[google]\nspreadsheet_id = 'example'\n"
            )
            path.write_text(prior, encoding="utf-8")
            self.assertTrue(write_slack_settings(path, {"app_id": "A789"}))
            self.assertEqual(read_slack_settings(directory)["app_id"], "A789")
            self.assertEqual(read_settings(directory)["google"], {"spreadsheet_id": "example"})
            self.assertIn('app_id = "A789" # old bot', path.read_text(encoding="utf-8"))

    def test_invalid_canonical_values_do_not_fall_back_to_json(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            (directory / "settings.json").write_text(json.dumps(self.values), encoding="utf-8")
            (directory / "settings.toml").write_text("[slack]\napp_id = 'invalid'\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "app_id"):
                read_slack_settings(directory)
