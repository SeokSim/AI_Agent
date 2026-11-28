import json
import os
from pathlib import Path
from subprocess import CompletedProcess
import sys
import tempfile
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from Agent.Common import slack_bootstrap as bootstrap


FIXTURE = Path(__file__).with_name("fixtures") / "slack_bootstrap_cli.py"


@unittest.skipUnless(os.name == "nt", "Windows PowerShell and DPAPI")
class BootstrapTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.role = Path(temp.name) / "Test_Role"
        self.role.mkdir()
        self.settings = self.role / "settings.toml"
        self.settings.write_text('[extra]\nvalue = "keep"\n')
        self.before = self.settings.read_bytes()
        self.stage = self.role / ".runtime/slack-bootstrap"
        self.stage.mkdir(parents=True)
        self.target = self.role / ".runtime/slack/tokens.dpapi.json"
        self.binding = {"team_id": "T10", "channel_id": "C30", "channel_name": "test-role", "user_id": "U40",
                        "bot_key": "ROLE_SLACK_BOT_TOKEN", "app_key": "ROLE_SLACK_APP_TOKEN", "python": sys.executable,
                        "token_file": str(self.target)}
        (self.role / "slack-manifest.json").write_text(json.dumps({"display_information": {"name": self.role.name},
            "features": {"bot_user": {"display_name": self.role.name}}, "settings": {"socket_mode_enabled": True}}))
        self.execute = bootstrap.execute
        self.credentials = bootstrap.credential_action

    def launch(self, scenario="success", validation=None, *, new_app=False):
        def run(command, **options):
            if command[0] == "fixture-cli":
                return self.execute([sys.executable, str(FIXTURE), *command[1:]], **options)
            return self.execute(command, **options)

        def credentials(action, path, binding, *, scope_file=None):
            if action != "Verify":
                return self.credentials(action, path, binding, scope_file=scope_file)
            self.assertEqual(bootstrap.read_json(scope_file), {"team_id": "T10", "app_id": "A20",
                             "channel_id": "C30", "channel_name": "test-role", "user_id": "U40"})
            self.assertEqual(self.credentials("Inspect", path, binding).returncode, 0)
            payload = {"status": validation} if validation else {"bot_user_id": "U50"}
            return CompletedProcess([], bool(validation), json.dumps(payload), "")

        with (patch.object(bootstrap, "cli_path", return_value="fixture-cli"), patch.object(bootstrap, "execute", run),
              patch.object(bootstrap, "credential_action", credentials),
              patch.dict(os.environ, {"AI_AGENT_BOOTSTRAP_FIXTURE": scenario, "SLACK_APP_TOKEN": "unexpected-inherited"})):
            return bootstrap.install(self.role, self.target, self.binding, new_app=new_app)

    def attempts(self):
        return bootstrap.read_json(self.stage / "fixture-attempts.json")

    def test_approval_and_membership_then_reuse_encrypted_credentials(self):
        pending = self.launch("pending", new_app=True)
        self.assertEqual(pending, {"status": "approval_pending", "ready": False, "app_id": "A20"})
        self.assertFalse(self.target.exists())
        self.assertEqual(self.settings.read_bytes(), self.before)
        invite = self.launch(validation="channel_membership_required")
        self.assertEqual(invite, {"status": "channel_membership_required", "ready": False, "app_id": "A20"})
        self.assertFalse(self.target.exists())
        self.assertEqual(self.settings.read_bytes(), self.before)
        self.assertIn("A20", self.attempts()[1])
        self.assertIn("remote", self.attempts()[1])
        self.assertEqual(self.launch()["status"], "saved")
        settings = tomllib.loads(self.settings.read_text())
        self.assertEqual(settings["extra"]["value"], "keep")
        self.assertEqual(settings["slack"]["bot_user_id"], "U50")
        protected = self.target.read_bytes()
        self.assertNotIn(b"fixture-only", protected)
        self.assertEqual(set(json.loads(protected)), {self.binding["bot_key"], self.binding["app_key"]})
        self.assertEqual(self.launch()["status"], "existing_credentials")
        self.assertEqual(self.target.read_bytes(), protected)
        self.assertEqual(len(self.attempts()), 2)

    def test_unknown_failure_retains_settings_and_blocks_duplicate(self):
        self.assertEqual(self.launch("unknown", new_app=True)["status"], "registration_needs_review")
        self.assertEqual(self.launch("unknown", new_app=True)["status"], "registration_needs_review")
        self.assertEqual(len(self.attempts()), 1)
        self.assertEqual(self.settings.read_bytes(), self.before)
        self.assertFalse(self.target.exists())

    def test_login_can_resume_without_reconfirming_app(self):
        self.assertEqual(self.launch("login", new_app=True)["status"], "login_required")
        self.assertEqual(self.launch()["status"], "saved")
        self.assertEqual(len(self.attempts()), 2)

    def test_mismatched_credentials_stay_staged(self):
        outcome = self.launch(validation="app_mismatch", new_app=True)
        self.assertEqual(outcome, {"status": "app_mismatch", "ready": False, "app_id": "A20"})
        self.assertFalse(self.target.exists())
        self.assertEqual(self.settings.read_bytes(), self.before)

    def test_missing_cli_and_known_existing_app(self):
        with patch.object(bootstrap, "cli_path", return_value=None):
            self.assertEqual(bootstrap.install(self.role, self.target, self.binding, new_app=True)["status"], "cli_unavailable")
        with self.settings.open("a") as handle:
            handle.write('\n[slack]\napp_id = "A99"\n')
        self.assertEqual(self.launch(new_app=True)["status"], "existing_app_needs_secrets")

    def test_desktop_alias_is_not_executed(self):
        alias = self.role / "WindowsApps" / "Slack.exe"
        alias.parent.mkdir()
        alias.touch()
        with patch.object(bootstrap, "execute") as run:
            self.assertIsNone(bootstrap.cli_path(str(alias)))
            run.assert_not_called()

    def test_official_slackcli_version_follows_desktop_alias(self):
        alias = self.role / "WindowsApps" / "Slack.exe"
        alias.parent.mkdir()
        alias.touch()
        real = self.role / "slackcli.exe"
        real.touch()
        with (patch.object(bootstrap.shutil, "which", side_effect=(str(alias), str(real))),
              patch.object(bootstrap, "execute", return_value=CompletedProcess([], 0, "Using slackcli v4.14.0", "")) as run):
            self.assertEqual(bootstrap.cli_path(), str(real.resolve()))
            self.assertEqual(run.call_args.args[0][0], str(real.resolve()))


class ScopeVerificationTests(unittest.TestCase):
    def test_workspace_app_channel_and_socket_identity(self):
        scope = {"team_id": "T10", "app_id": "A20", "channel_id": "C30", "channel_name": "test-role", "user_id": "U40"}
        client = Mock()
        client.auth_test.return_value = {"team_id": "T10", "bot_id": "B50", "user_id": "U50"}
        client.bots_info.return_value = {"bot": {"app_id": "A20", "user_id": "U50"}}
        client.conversations_info.return_value = {"channel": {"name": "test-role", "is_private": True}}
        client.conversations_members.return_value = {"members": ["U40", "U50"]}
        socket = Mock(message_listeners=[])
        app_id = "A20"

        def hello():
            socket.message_listeners[-1](socket, {"type": "hello", "connection_info": {"app_id": app_id}}, "")

        socket.connect.side_effect = hello
        modules = {"slack_sdk": SimpleNamespace(WebClient=Mock(return_value=client)),
                   "slack_sdk.errors": SimpleNamespace(SlackApiError=type("SlackApiError", (Exception,), {})),
                   "slack_sdk.socket_mode": SimpleNamespace(SocketModeClient=Mock(return_value=socket))}
        with patch.dict(sys.modules, modules):
            self.assertEqual(bootstrap.verify_tokens(scope), "U50")
            socket.close.assert_called_once()
            app_id = "A99"
            with self.assertRaisesRegex(bootstrap.BootstrapError, "socket_app_mismatch"):
                bootstrap.verify_tokens(scope)
            with self.assertRaisesRegex(bootstrap.BootstrapError, "channel_mismatch"):
                bootstrap.verify_tokens({**scope, "channel_name": "other"})
            with self.assertRaisesRegex(bootstrap.BootstrapError, "app_mismatch"):
                bootstrap.verify_tokens({**scope, "app_id": "A99"})
            with self.assertRaisesRegex(bootstrap.BootstrapError, "workspace_or_bot_mismatch"):
                bootstrap.verify_tokens({**scope, "team_id": "T99"})
