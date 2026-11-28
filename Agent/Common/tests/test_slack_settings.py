import json
from pathlib import Path
import tempfile
import unittest

from Agent.Common.slack_settings import read_settings, read_slack_settings, write_slack_settings
from Agent.Common.slack_bootstrap import BootstrapError, installation_manifest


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

    def test_manifest_uses_only_senders_in_target_workspace(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            role = root / "Records_Coordinator"
            role.mkdir()
            path = role / "slack-manifest.json"
            fixed = {"app_id": "*", "event_type": "records_change_v1"}
            template = {"settings": {"event_subscriptions": {"metadata_subscriptions": [
                fixed, {"app_id": "A0000000006", "event_type": "lead_meeting_record_request_v1"}]}}}
            path.write_text(json.dumps(template), encoding="utf-8")

            def entries(team):
                return installation_manifest(role, team)["settings"]["event_subscriptions"]["metadata_subscriptions"]

            self.assertEqual(entries("T123"), [fixed])
            peer = root / "Project_Lead"
            peer.mkdir()
            (peer / "settings.toml").write_text('[slack]\nteam_id="T123"\napp_id="A123"\n', encoding="utf-8")
            self.assertEqual(entries("T123"), [fixed, {"app_id": "A123", "event_type": "lead_meeting_record_request_v1"}])
            self.assertEqual(entries("T456"), [fixed])
            (peer / "settings.toml").write_text('[slack]\nteam_id="T123"\napp_id="*"\n', encoding="utf-8")
            with self.assertRaisesRegex(BootstrapError, "manifest_needs_review"):
                entries("T123")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), template)

    def test_manifest_without_registered_senders_omits_only_the_metadata_filters(self):
        with tempfile.TemporaryDirectory() as folder:
            role = Path(folder) / "Project_Coach"
            role.mkdir()
            events = {"bot_events": ["message.groups", "message_metadata_posted"], "metadata_subscriptions": [
                {"app_id": "A0000000006", "event_type": "lead_meeting_role_request_v1"}]}
            (role / "slack-manifest.json").write_text(json.dumps({"settings": {"event_subscriptions": events}}),
                                                     encoding="utf-8")
            resolved = installation_manifest(role, "T123")
            self.assertEqual(resolved["settings"]["event_subscriptions"], {"bot_events": events["bot_events"]})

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
