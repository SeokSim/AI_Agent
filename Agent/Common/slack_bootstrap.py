"""Bind a newly authorized Slack installation to an existing Windows worker format."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import tomllib

if __package__:
    from .slack_settings import SLACK_IDS, write_slack_settings
else:
    from slack_settings import SLACK_IDS, write_slack_settings


SCRIPT = Path(__file__).resolve()
POWERSHELL = SCRIPT.with_name("SlackCredentials.ps1")
SLACK_TOKENS = ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN")
# Public sender IDs in the role manifests, documented in the workspace README.
MANIFEST_SENDERS = {
    "A0000000001": "Agent_Builder", "A0000000002": "Application_Writer",
    "A0000000003": "Policy_Manager", "A0000000004": "Position_Analyst",
    "A0000000005": "Project_Coach", "A0000000006": "Project_Lead",
    "A0000000007": "Project_Manager", "A0000000008": "Records_Coordinator",
}


class BootstrapError(Exception):
    pass


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        pending = Path(file.name)
        file.write(data)
    try:
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def write_json(path, value):
    atomic_write(path, json.dumps(value, ensure_ascii=False).encode("utf-8"))


def scoped_environment():
    return {k: v for k, v in os.environ.items() if not re.search(r"(?:^|_)SLACK_", k.upper())}


def execute(command, *, work=None, env=None, timeout=90):
    return subprocess.run(command, cwd=work, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False)


def credential_action(action, path, binding, *, scope_file=None):
    powershell = shutil.which("pwsh.exe") or "powershell.exe"
    command = [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
               str(POWERSHELL), "-Action", action, "-TokenFile", str(path), "-BotKey", binding["bot_key"],
               "-AppKey", binding["app_key"]]
    if scope_file is not None:
        command += ["-Python", binding["python"], "-Verifier", str(SCRIPT), "-ScopeFile", str(scope_file)]
    env = scoped_environment()
    if action == "Seal":
        env.update({name: os.environ.get(name, "") for name in SLACK_TOKENS})
    return execute(command, env=env, timeout=90)


def cli_path(explicit=None):
    choices = (explicit,) if explicit else (shutil.which("slack.exe"), shutil.which("slackcli.exe"))
    for candidate in filter(None, choices):
        path = Path(candidate).resolve()
        if any(part.casefold() == "windowsapps" for part in path.parts) or not path.is_file() or path.suffix.lower() != ".exe":
            continue
        try:
            reply = execute([str(path), "version", "--skip-update", "--no-color"], env=scoped_environment(), timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if reply.returncode == 0 and re.search(r"(?im)^Using\s+slack(?:cli)?(?:\.exe)?\s+v?\d+\.\d+\.\d+\b", reply.stdout):
            return str(path)
    return None


def registered_app(stage, team_id):
    path = stage / ".slack/apps.json"
    if not path.exists():
        return None
    apps = read_json(path).get("apps", {})
    if not apps:
        return None
    app = apps.get(team_id)
    if len(apps) != 1 or not app or app.get("team_id") != team_id or app.get("IsDev") or app.get("enterprise_id"):
        raise BootstrapError("cli_registration_mismatch")
    app_id = app.get("app_id", "")
    if not re.fullmatch(SLACK_IDS["app_id"], app_id):
        raise BootstrapError("cli_registration_mismatch")
    return app_id


def installation_manifest(role, team_id):
    manifest = read_json(role / "slack-manifest.json")
    events = manifest.get("settings", {}).get("event_subscriptions", {})
    if "metadata_subscriptions" not in events:
        return manifest
    subscriptions = []
    for entry in events["metadata_subscriptions"]:
        sender = MANIFEST_SENDERS.get(entry["app_id"])
        if sender:
            path = role.parent / sender / "settings.toml"
            if not path.is_file():
                continue
            scope = tomllib.loads(path.read_text(encoding="utf-8-sig")).get("slack", {})
            app_id = scope.get("app_id", "")
            if scope.get("team_id") != team_id or not app_id:
                continue
            if (not isinstance(app_id, str) or not re.fullmatch(SLACK_IDS["app_id"], app_id)
                    or app_id in MANIFEST_SENDERS or app_id == "AEXAMPLE"):
                raise BootstrapError("manifest_needs_review")
            entry = {**entry, "app_id": app_id}
        if entry in subscriptions:
            raise BootstrapError("manifest_needs_review")
        subscriptions.append(entry)
    if subscriptions:
        events["metadata_subscriptions"] = subscriptions
    else:
        del events["metadata_subscriptions"]
    return manifest


def prepare(stage, manifest, binding):
    slack_dir = stage / ".slack"
    slack_dir.mkdir(exist_ok=True)
    write_json(slack_dir / "config.json", {"manifest": {"source": "local"}})
    write_json(slack_dir / "hooks.json", {"hooks": {"get-hooks": "python hook.py hooks"}})
    write_json(stage / "manifest.json", manifest)
    atomic_write(stage / "hook.py", f"import runpy\nimport sys\nsys.path.insert(0, {str(SCRIPT.parent)!r})\nrunpy.run_path({str(SCRIPT)!r}, run_name='__main__')\n".encode("utf-8"))
    write_json(stage / "binding.json", binding)


def hook(command):
    stage = Path.cwd()
    if command == "hooks":
        print(json.dumps({"runtime": "python", "hooks": {"get-manifest": "python hook.py manifest",
                                                          "deploy": "python hook.py seal"}}))
    elif command == "manifest":
        print(json.dumps(read_json(stage / "manifest.json")))
    elif command == "seal":
        binding = read_json(stage / "binding.json")
        app = registered_app(stage, binding["team_id"])
        if not app or (binding.get("app_id") and binding["app_id"] != app):
            raise BootstrapError("cli_registration_mismatch")
        path = stage / "candidate.dpapi.json"
        if not path.exists() and credential_action("Seal", path, binding).returncode:
            raise BootstrapError("credential_handoff_failed")
    return 0


def verify_tokens(scope):
    from slack_sdk import WebClient
    from slack_sdk.errors import SlackApiError
    from slack_sdk.socket_mode import SocketModeClient

    bot_token, app_token = (os.environ.get(name, "") for name in SLACK_TOKENS)
    client = WebClient(token=bot_token, timeout=10, retry_handlers=[])
    auth = client.auth_test()
    bot_user = auth.get("user_id")
    if (auth.get("team_id") != scope["team_id"] or not auth.get("bot_id") or not bot_user
            or bot_user == scope["user_id"] or scope.get("bot_user_id", bot_user) != bot_user):
        raise BootstrapError("workspace_or_bot_mismatch")
    bot = client.bots_info(bot=auth["bot_id"])["bot"]
    if bot.get("app_id") != scope["app_id"] or bot.get("user_id") != bot_user:
        raise BootstrapError("app_mismatch")
    try:
        channel = client.conversations_info(channel=scope["channel_id"])["channel"]
        if (channel.get("name") != scope["channel_name"] or not channel.get("is_private")
                or any(channel.get(k) for k in ("is_archived", "is_shared", "is_ext_shared", "is_org_shared"))):
            raise BootstrapError("channel_mismatch")
        remaining = {bot_user, scope["user_id"]}
        cursor = None
        while remaining:
            page = client.conversations_members(channel=scope["channel_id"], cursor=cursor, limit=200)
            remaining.difference_update(page["members"])
            cursor = page.get("response_metadata", {}).get("next_cursor")
            if not cursor and remaining:
                raise BootstrapError("channel_membership_required")
    except SlackApiError as exc:
        if exc.response.get("error") in {"channel_not_found", "not_in_channel"}:
            raise BootstrapError("channel_membership_required") from None
        raise

    hello = threading.Event()
    observed_app = []
    socket = SocketModeClient(app_token=app_token, web_client=client, auto_reconnect_enabled=False, concurrency=1)

    def handshake(_socket, frame, _raw):
        if frame.get("type") == "hello":
            observed_app.append((frame.get("connection_info") or {}).get("app_id"))
            hello.set()

    socket.message_listeners.append(handshake)
    try:
        socket.connect()
        if not hello.wait(15) or observed_app[0] != scope["app_id"]:
            raise BootstrapError("socket_app_mismatch")
    finally:
        socket.close()
    return bot_user


@contextmanager
def registration_lock(stage):
    import msvcrt

    stage.mkdir(parents=True, exist_ok=True)
    with (stage / "bootstrap.lock").open("a+b") as file:
        file.seek(0)
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise BootstrapError("registration_in_progress") from None
        try:
            yield
        finally:
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)


def result(status, app_id=None):
    output = {"status": status, "ready": status in {"saved", "existing_credentials"}}
    if app_id:
        output["app_id"] = app_id
    return output


def finish(role, stage, target, binding, app, before):
    scope = {key: binding[key] for key in ("team_id", "channel_id", "channel_name", "user_id")}
    scope["app_id"] = app
    path = stage / "verify.json"
    write_json(path, scope)
    candidate = stage / "candidate.dpapi.json"
    checked = credential_action("Verify", candidate, binding, scope_file=path)
    try:
        verification = json.loads(checked.stdout)
    except ValueError:
        return result("credential_verification_failed", app)
    if checked.returncode:
        status = verification.get("status")
        known = {"credential_verification_failed", "workspace_or_bot_mismatch", "app_mismatch", "channel_mismatch",
                 "channel_membership_required", "socket_app_mismatch"}
        return result(status if status in known else "credential_verification_failed", app)
    bot_user = verification.get("bot_user_id", "")
    if not re.fullmatch(SLACK_IDS["bot_user_id"], bot_user) or bot_user == scope["user_id"]:
        return result("credential_verification_failed", app)
    scope["bot_user_id"] = bot_user
    settings = role / "settings.toml"
    if (settings.read_bytes() if settings.exists() else None) != before or target.exists():
        return result("local_configuration_changed", app)
    configured = (tomllib.loads(before.decode("utf-8-sig")).get("slack", {}) if before else {})
    if any(key in configured and configured[key] != value for key, value in scope.items()):
        return result("local_configuration_changed", app)
    # Settings alone never enable Check/Start. Publish the DPAPI file last, without replacing a prior file.
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=stage) as work:
        revised = Path(work) / settings.name
        if before is not None:
            revised.write_bytes(before)
        write_slack_settings(revised, scope)
        after = revised.read_bytes()
        if (settings.read_bytes() if settings.exists() else None) != before or target.exists():
            return result("local_configuration_changed", app)
        if after != before:
            if before is None:
                revised.rename(settings)
            else:
                revised.replace(settings)
        try:
            candidate.rename(target)
        except OSError:
            if after != before and settings.is_file() and settings.read_bytes() == after:
                if before is None:
                    settings.unlink()
                else:
                    atomic_write(settings, before)
            return result("credential_commit_failed", app)
    return result("saved", app)


def install(role, target, binding, *, new_app=False, explicit_cli=None):
    stage = role / ".runtime/slack-bootstrap"
    settings = role / "settings.toml"
    before = settings.read_bytes() if settings.exists() else None
    scoped = tomllib.loads(before.decode("utf-8-sig")).get("slack", {}) if before else {}
    for key in ("team_id", "channel_id", "channel_name", "user_id"):
        if key in scoped and scoped[key] != binding[key]:
            return result("local_configuration_mismatch")
    known = scoped.get("app_id")
    if known and not re.fullmatch(SLACK_IDS["app_id"], known):
        return result("local_configuration_mismatch")
    if target.exists():
        valid = known and all(scoped.get(key) == binding[key] for key in ("team_id", "channel_name", "channel_id", "user_id"))
        if valid and credential_action("Inspect", target, binding).returncode == 0:
            return result("existing_credentials", known)
        return result("existing_credentials_need_review", known)

    binding_path = stage / "binding.json"
    if binding_path.exists():
        saved = read_json(binding_path)
        if any(saved.get(key) != value for key, value in binding.items() if key != "python"):
            return result("registration_scope_mismatch", known)
    app = registered_app(stage, binding["team_id"])
    state_path = stage / "attempt.json"
    state = read_json(state_path) if state_path.exists() else {}
    if known and known != app:
        return result("existing_app_needs_secrets", known)
    if app and not state:
        return result("existing_app_needs_secrets", app)
    for legacy in (role / "settings.json", role / ".runtime/settings.json", role / ".runtime/slack-defaults.json"):
        if legacy.is_file() and not state:
            return result("legacy_configuration_needs_review")
    if (stage / "candidate.dpapi.json").is_file():
        return finish(role, stage, target, binding, app, before) if app else result("registration_needs_review")
    retry = (state.get("status"), bool(app)) in {
        ("approval_pending", True), ("approval_required", True), ("login_required", False),
    }
    if state and not retry:
        return result("registration_needs_review", app)
    if not state and not new_app:
        return result("new_app_confirmation_required")

    program = cli_path(explicit_cli)
    if not program:
        return result("cli_unavailable", app)
    manifest_path = role / "slack-manifest.json"
    manifest = installation_manifest(role, binding["team_id"])
    setup = manifest.get("settings", {})
    if (manifest.get("display_information", {}).get("name") != role.name
            or manifest.get("features", {}).get("bot_user", {}).get("display_name") != role.name
            or setup.get("socket_mode_enabled") is not True or setup.get("token_rotation_enabled")
            or setup.get("org_deploy_enabled") or manifest.get("oauth_config", {}).get("scopes", {}).get("user")):
        return result("manifest_needs_review", app)
    fingerprint = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    if state and state.get("manifest_sha256") != fingerprint:
        return result("manifest_changed", app)
    prepare(stage, manifest, binding)
    write_json(state_path, {"status": "attempted", "manifest_sha256": fingerprint})
    command = [program, "deploy", "--team", binding["team_id"], "--app", app or "deployed", "--hide-triggers",
               "--skip-update", "--no-color"]
    if app:
        command += ["--manifest-source", "remote"]
    try:
        env = scoped_environment()
        env["PATH"] = str(Path(binding["python"]).parent) + os.pathsep + env.get("PATH", "")
        completed = execute(command, work=stage, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return result("registration_needs_review", registered_app(stage, binding["team_id"]))
    app = registered_app(stage, binding["team_id"])
    if app and (stage / "candidate.dpapi.json").is_file():
        if completed.returncode:
            return result("registration_needs_review", app)
        return finish(role, stage, target, binding, app, before)
    diagnostics = (completed.stdout + "\n" + completed.stderr).lower()
    if app and ("request to install the app is pending" in diagnostics or "install_request_pending" in diagnostics):
        write_json(state_path, {"status": "approval_pending", "manifest_sha256": fingerprint})
        return result("approval_pending", app)
    if app and ("declined to send a request to an admin" in diagnostics or "install_request_not_sent" in diagnostics):
        write_json(state_path, {"status": "approval_required", "manifest_sha256": fingerprint})
        return result("approval_required", app)
    if not app and re.search(r"not logged in|no auth session|credentials_not_found|no_auth|slack_auth", diagnostics):
        write_json(state_path, {"status": "login_required", "manifest_sha256": fingerprint})
        return result("login_required")
    return result("registration_needs_review", app)


def main():
    if os.name != "nt":
        print(json.dumps(result("windows_required")))
        return 1
    try:
        if len(sys.argv) == 2 and sys.argv[1] in {"hooks", "manifest", "seal"}:
            return hook(sys.argv[1])
        if len(sys.argv) == 3 and sys.argv[1] == "_verify":
            print(json.dumps({"bot_user_id": verify_tokens(read_json(Path(sys.argv[2])))}))
            return 0
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("role", type=Path)
        parser.add_argument("--team-id", required=True)
        parser.add_argument("--channel-id", required=True)
        parser.add_argument("--channel-name", required=True)
        parser.add_argument("--user-id", required=True)
        parser.add_argument("--token-file", type=Path, required=True, help="path under the role's .runtime")
        parser.add_argument("--bot-key", required=True)
        parser.add_argument("--app-key", required=True)
        parser.add_argument("--slack-cli")
        parser.add_argument("--new-app", action="store_true", help="a new app is authorized and no matching app exists")
        args = parser.parse_args()
        role = args.role.resolve(strict=True)
        target = (role / args.token_file).resolve()
        runtime = (role / ".runtime").resolve()
        stage = runtime / "slack-bootstrap"
        if (not runtime.is_relative_to(role) or not target.is_relative_to(runtime) or stage.resolve() != stage
                or target.is_relative_to(stage) or target.suffix != ".json"
                or target.name in {"settings.json", "slack-defaults.json"}):
            raise BootstrapError("invalid_token_destination")
        binding = {key: getattr(args, key) for key in ("team_id", "channel_id", "channel_name", "user_id", "bot_key", "app_key")}
        binding["python"] = sys.executable
        for key, pattern in SLACK_IDS.items():
            if key in binding and not re.fullmatch(pattern, binding[key]):
                raise BootstrapError("invalid_target")
        if (not re.fullmatch(r"[a-z0-9_-]+", binding["channel_name"])
                or not re.fullmatch(r"[A-Z][A-Z0-9_]*BOT_TOKEN", binding["bot_key"])
                or not re.fullmatch(r"[A-Z][A-Z0-9_]*APP_TOKEN", binding["app_key"])):
            raise BootstrapError("invalid_target")
        binding["token_file"] = str(target)
        with registration_lock(stage):
            output = install(role, target, binding, new_app=args.new_app, explicit_cli=args.slack_cli)
    except BootstrapError as error:
        output = result(str(error))
    except Exception:
        output = result("credential_verification_failed" if sys.argv[1:2] == ["_verify"] else "bootstrap_failed")
    print(json.dumps(output))
    return 0 if output["ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
