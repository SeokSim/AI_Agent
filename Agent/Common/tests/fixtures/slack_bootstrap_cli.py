"""Process fixture for the Slack CLI's deployed metadata and credential hook."""

import json
import os
from pathlib import Path
import subprocess
import sys


_, command, *args = sys.argv
assert command == "deploy" and "--force" not in args and "--token" not in args
assert not any(name in os.environ for name in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_CLI_XAPP"))
stage = Path.cwd()
attempts = stage / "fixture-attempts.json"
history = json.loads(attempts.read_text()) if attempts.exists() else []
history.append(args)
attempts.write_text(json.dumps(history))
scenario = os.environ.get("AI_AGENT_BOOTSTRAP_FIXTURE", "success")
if scenario == "login":
    print("not logged in")
    sys.exit(1)
if scenario == "unknown":
    print("unknown failure")
    sys.exit(1)

team_id = args[args.index("--team") + 1]
target = args[args.index("--app") + 1]
app_id = "A20" if target == "deployed" else target
assert target == "deployed" or args[args.index("--manifest-source") + 1] == "remote"
descriptor = subprocess.check_output([sys.executable, "hook.py", "hooks"], text=True)
hooks = json.loads(descriptor)["hooks"]
assert set(hooks) == {"get-manifest", "deploy"}
manifest = json.loads(subprocess.check_output([sys.executable, "hook.py", "manifest"], text=True))
assert manifest["display_information"]["name"] == "Test_Role"
(stage / ".slack/apps.json").write_text(json.dumps({"apps": {team_id: {"app_id": app_id, "team_id": team_id}}}))
if scenario == "pending":
    print("Your request to install the app is pending")
    sys.exit(0)

env = {**os.environ, "SLACK_BOT_TOKEN": "xoxb-fixture-only", "SLACK_APP_TOKEN": "xapp-fixture-only"}
sys.exit(subprocess.call([sys.executable, "hook.py", "seal"], env=env))
