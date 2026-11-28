"""Read the shared Slack settings schema and preserve earlier local layouts."""

import argparse
import json
from pathlib import Path
import re
import sys
import tomllib
from tempfile import NamedTemporaryFile


SLACK_IDS = {
    "app_id": r"A[A-Z0-9]+",
    "channel_id": r"[CG][A-Z0-9]+",
    "user_id": r"[UW][A-Z0-9]+",
    "team_id": r"T[A-Z0-9]+",
    "bot_user_id": r"[UW][A-Z0-9]+",
}


def read_settings(role_dir, *, require_slack=False):
    values = tomllib.loads((role_dir / "settings.toml").read_text(encoding="utf-8-sig"))
    if require_slack:
        _validate_slack(values.get("slack"))
    return values


def _validate_slack(values):
    if not isinstance(values, dict):
        raise ValueError("settings.toml의 [slack] 설정을 확인하세요.")
    for key, pattern in SLACK_IDS.items():
        if key not in values and key in {"team_id", "bot_user_id"}:
            continue
        value = values.get(key)
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            raise ValueError(f"Slack {key} 설정값을 확인하세요.")
    if "channel_name" in values:
        name = values["channel_name"]
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9_-]+", name):
            raise ValueError("Slack channel_name 설정값을 확인하세요.")
    return values


def read_slack_settings(role_dir, runtime=None):
    """Prefer TOML. Earlier JSON is read only when there is no TOML."""
    if (role_dir / "settings.toml").is_file():
        return read_settings(role_dir, require_slack=True)["slack"]
    runtime = role_dir / ".runtime" if runtime is None else runtime
    for legacy in (runtime / "settings.json", role_dir / "settings.json", runtime / "slack-defaults.json"):
        if legacy.is_file():
            return _validate_slack(json.loads(legacy.read_text(encoding="utf-8-sig")))
    raise ValueError("역할 폴더의 settings.example.toml을 settings.toml로 복사하고 [slack]을 설정하세요.")


def _slack_text(values):
    fields = [f"{key} = {json.dumps(values[key], ensure_ascii=False)}" for key in (*SLACK_IDS, "channel_name") if key in values]
    return "[slack]\n" + "\n".join(fields) + "\n"


def write_slack_settings(path, updates, *, create_only=False):
    """Update the Slack section without rewriting the role's other settings."""
    before = path.read_text(encoding="utf-8-sig") if path.is_file() else None
    if create_only and before is not None:
        return False
    original = tomllib.loads(before).get("slack", {}) if before is not None else {}
    values = _validate_slack({**original, **updates})
    block = _slack_text(values)
    remaining = before or ""
    if original:
        # Replace known keys in-place to retain other keys, comments and sections.
        match = re.search(r"(?ms)^\[slack\][^\n]*\n(?P<body>.*?)(?=^\[|\Z)", remaining)
        if not match:
            raise ValueError("settings.toml의 [slack] 위치를 확인하세요.")
        body = match["body"]
        for key in (*SLACK_IDS, "channel_name"):
            if key not in updates or updates[key] == original.get(key):
                continue
            literal = json.dumps(values[key])
            expression = rf'(?m)^([ \t]*{key}[ \t]*=[ \t]*)(?:"[^"\n]*"|\'[^\'\n]*\')'
            body, changed = re.subn(expression, lambda m: m[1] + literal, body, count=1)
            if not changed:
                body = f"{key} = {literal}\n" + body
        after = remaining[:match.start("body")] + body + remaining[match.end("body"):]
    else:
        after = (remaining.rstrip() + "\n\n" if remaining else "") + block
    if before == after:
        return False
    tomllib.loads(after)
    temp_path = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
            temp_path = Path(output.name)
            output.write(after)
        if before is None:
            temp_path.rename(path)  # Do not overwrite a newly created config on Windows.
        else:
            if path.read_text(encoding="utf-8-sig") != before:
                raise ValueError("설정이 다른 곳에서 변경됐습니다. 다시 확인하세요.")
            temp_path.replace(path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["read", "write"])
    parser.add_argument("role_dir", type=Path)
    args = parser.parse_args()
    if args.action == "read":
        print(json.dumps(read_slack_settings(args.role_dir)))
    else:
        write_slack_settings(args.role_dir / "settings.toml", json.load(sys.stdin))


if __name__ == "__main__":
    main()
