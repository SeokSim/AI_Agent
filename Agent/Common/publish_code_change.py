"""Send one reviewed Git change to the approved Slack code-history channel."""

import argparse
from contextlib import closing
from hashlib import file_digest, sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import sqlite3
import sys
import tomllib


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from Agent.Common.slack_reply import slack_reply
from Agent.Records_Coordinator.change_history import permitted_file, prepare_private
from Agent.Records_Coordinator.contracts import CHANGE, SHA, Change, Review, Sender, fits, repo_path
from Agent.Records_Coordinator.git_records import MAX_FILE_BYTES, TEXT_NAMES, TEXT_TYPES, GitError, GitRecords, internal_links, safe_text


ROLES = ("Agent_Builder", "Project_Lead", "Project_Manager", "Position_Analyst", "Project_Coach",
         "Application_Writer", "Policy_Manager")


def record_config(root, role):
    agent = root / "Agent"
    records = tomllib.loads((agent / "Records_Coordinator/settings.toml").read_text(encoding="utf-8-sig"))
    scope = tomllib.loads((agent / role / "settings.toml").read_text(encoding="utf-8-sig"))["slack"]
    history = records.get("change_history", {})
    matching = [(bot, item) for bot, item in history.get("senders", {}).items() if item.get("role") == role]
    if (len(matching) != 1 or matching[0][1].get("app_id") != scope["app_id"]
            or not fits(r"[CG][A-Z0-9]+", history.get("channel_id"))
            or history.get("channel_name") != "code-history"):
        raise Review("등록된 #code-history 발신 역할과 Slack 앱을 확인해 주세요.")
    if scope["team_id"] != records["slack"]["team_id"]:
        raise Review("역할과 코드 기록 담당의 Slack 워크스페이스가 다릅니다.")
    bot, item = matching[0]
    return history, scope["team_id"], bot, Sender(role, tuple(item["paths"]))


def inspect_paths(git, base, paths, sender, restricted):
    if not 1 <= len(paths) <= 40 or len({p.casefold() for p in paths}) != len(paths):
        raise Review("담당 변경에 속하는 파일 경로를 1~40개, 한 번씩 지정해 주세요.")
    files, private = {}, []
    for path in paths:
        repo_path(path)
        safe_text(path)
        if not permitted_file(path, sender):
            raise Review("등록된 역할의 소스·문서·예시 설정 경로만 지정해 주세요.")
        target = git.shared
        for part in path.split("/"):
            target /= part
            if target.is_symlink() or target.is_junction():
                raise Review("링크나 Windows 연결 지점은 기록할 수 없습니다.")
        if target.exists() and not target.is_file():
            raise Review("폴더 대신 변경한 일반 파일 경로를 지정해 주세요.")
        tracked = git.tree(git.shared, base, path)
        text_type = target.suffix.lower() in TEXT_TYPES or target.name.lower() in TEXT_NAMES
        if target.is_file() and text_type and target.stat().st_size > 2 * MAX_FILE_BYTES:
            raise Review("변경 파일이 검토 가능한 텍스트 크기를 초과했습니다.")
        content = target.read_bytes() if target.is_file() and text_type else None
        links = []
        if content is not None:
            try:
                body = content.decode("utf-8-sig")
            except UnicodeError:
                raise Review("UTF-8 텍스트 파일을 확인하세요.") from None
            if "\0" in body:
                raise Review("텍스트 파일에 바이너리 데이터가 있습니다.")
            safe_text(body, allow_internal_links=True)
            links = internal_links(body)
        if restricted or links or not text_type or (not target.is_file() and not tracked):
            fingerprint = sha256(content).hexdigest() if content is not None else None
            if content is None and target.is_file():
                with target.open("rb") as stream:
                    fingerprint = file_digest(stream, "sha256").hexdigest()
            private.append({"path": path, "tracked": bool(tracked), "fingerprint": fingerprint, "links": links})
        else:
            files[path] = (tracked, content)
    if files and private:
        raise Review("Git 공유 파일과 제한 자료의 경로를 두 건으로 나누어 주세요.")
    return files, private


def make_snapshot(git, base, files, sender):
    with TemporaryDirectory(prefix="ai-agent-code-index-") as work:
        index = Path(work) / "index"
        git.run(git.shared, "read-tree", base, index=index)
        entries = []
        for path, (tracked, content) in files.items():
            if content is None:
                mode, blob = "0", "0" * 40
            else:
                # Use precisely the inspected bytes, even if an editor saves during publication.
                blob = git.run(git.shared, "hash-object", "-w", "--path", path, "--stdin",
                               data=content, read=True).decode().strip()
                mode = tracked[0] if tracked else "100644"
            entries.append(f"{mode} {blob}\t{path}\0")
        git.run(git.shared, "update-index", "-z", "--index-info", index=index, data="".join(entries).encode())
        tree = git.run(git.shared, "write-tree", read=True, index=index).decode().strip()
        stamp = git.run(git.shared, "show", "-s", "--format=%cI", base, read=True).decode().strip()
        git.env.update(GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp,
                       GIT_AUTHOR_NAME=sender.role, GIT_COMMITTER_NAME=sender.role)
        return git.run(git.shared, "commit-tree", tree, "-p", base, "-m", f"Code history: {sender.role}",
                       read=True).decode().strip()


def prepare_notice(git, sender, *, base, source, paths, summary, verification, restricted=False):
    safe_text(summary)
    safe_text(verification)
    if restricted and source:
        raise Review("제한 기록에는 로컬 파일의 경로를 지정하세요.")
    if source and paths:
        raise Review("기존 원본 커밋과 변경 파일 목록 중 하나를 지정해 주세요.")
    if source:
        if not fits(SHA, source):
            raise Review("원본 커밋은 40자리 SHA로 지정해 주세요.")
        parents = git.run(git.shared, "rev-list", "--parents", "-n", "1", source, read=True).decode().split()
        if len(parents) != 2 or (base and base != parents[1]):
            raise Review("부모가 하나인 원본 커밋과 일치하는 기준을 지정해 주세요.")
        base = parents[1]
    else:
        base = base or git.run(git.shared, "rev-parse", "HEAD", read=True).decode().strip()
        if not fits(SHA, base):
            raise Review("기준 커밋은 40자리 SHA로 지정해 주세요.")
        files, private = inspect_paths(git, base, paths, sender, restricted)
        if private:
            payload = prepare_private(git.shared, sender, private, summary, verification)
            return payload, Change.parse(payload, sender).version
        source = make_snapshot(git, base, files, sender)
    changes = git.differences(git.shared, base, source)
    if paths and set(changes) - set(paths):
        raise Review("지정한 파일 밖의 변경이 함께 들어 있습니다.")
    payload = {"id": f"{sender.role}-{source[:24]}", "role": sender.role, "base": base, "source": source,
               "paths": [{"path": path, "kind": kind} for path, kind in sorted(changes.items())],
               "summary": summary, "verification": verification, "reviewed_for_private_data": True}
    change = Change.parse(payload, sender)
    git.verify_shared(git.shared, change, git.verify_source(git.shared, change))
    return payload, change.version


def check_slack(client, history, team, bot):
    channel = history["channel_id"]
    auth = client.auth_test()
    info = client.conversations_info(channel=channel)["channel"]
    if (auth.get("team_id") != team or auth.get("bot_id") != bot or not info.get("is_member")
            or info.get("id") != channel or info.get("name") != history["channel_name"] or not info.get("is_private")
            or any(info.get(flag) for flag in ("is_archived", "is_shared", "is_org_shared", "is_ext_shared"))):
        raise Review("발신 봇이 지정된 비공개 #code-history의 구성원인지 확인해 주세요.")


def publish(client, journal, history, bot, payload, version):
    channel, change_id = history["channel_id"], payload["id"]
    wire = {"event_type": CHANGE, "event_payload": payload}
    with closing(sqlite3.connect(journal, timeout=15)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS notices (
            channel TEXT, id TEXT, version TEXT, ts TEXT, PRIMARY KEY(channel, id))""")
        with db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute("SELECT version,ts FROM notices WHERE channel=? AND id=?", (channel, change_id)).fetchone()
            if prior and prior[0] != version:
                raise Review("이미 접수된 변경입니다. 처음 보낸 요약과 검증 결과를 사용해 주세요.")
            if not prior:
                db.execute("INSERT INTO notices VALUES (?,?,?,NULL)", (channel, change_id, version))
        if prior and prior[1]:
            return prior[1]
        if prior:
            ts = find_notice(client, channel, bot, wire)
        else:
            scope_text = ("제한 자료 · Sheets와 Notion에 기록" if payload.get("destination") == "restricted"
                          else "\n".join(f"• {item['kind']} {item['path']}" for item in payload["paths"]))
            text = (f"[기록 요청] {payload['summary']}\n담당 : {payload['role']}\n"
                    f"검증 결과 : {payload['verification']}\n자료 : {scope_text}")
            try:
                response = client.chat_postMessage(channel=channel, metadata=wire, unfurl_links=False, unfurl_media=False,
                                                   **slack_reply(text))
            except Exception as error:
                response = getattr(error, "response", None)
                code = response.get("error") if response is not None else None
                if code in {"ratelimited", "missing_scope", "not_in_channel", "channel_not_found",
                            "invalid_metadata", "invalid_blocks", "invalid_arguments"}:
                    with db:
                        db.execute("DELETE FROM notices WHERE channel=? AND id=? AND ts IS NULL", (channel, change_id))
                raise
            ts = response.get("ts") if response.get("channel") == channel else None
        if not fits(r"[0-9]{10,16}\.[0-9]{6}", ts):
            raise Review("Slack에서 게시 결과를 확인할 수 없습니다. 중복 방지를 위해 게시를 반복하지 않습니다.")
        with db:
            db.execute("UPDATE notices SET ts=? WHERE channel=? AND id=?", (ts, channel, change_id))
    return ts


def find_notice(client, channel, bot, wire):
    cursor = None
    seen = set()
    while True:
        page = client.conversations_history(channel=channel, limit=100, cursor=cursor, include_all_metadata=True)
        for event in page["messages"]:
            if event.get("bot_id") == bot and event.get("metadata") == wire:
                return event.get("ts")
        cursor = (page.get("response_metadata") or {}).get("next_cursor")
        if not cursor or cursor in seen:
            return None
        seen.add(cursor)


def main():
    from slack_sdk import WebClient
    from slack_sdk.errors import SlackApiError

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", choices=ROLES, required=True)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--base")
    parser.add_argument("--source")
    parser.add_argument("--summary")
    parser.add_argument("--verification")
    parser.add_argument("--reviewed", action="store_true")
    parser.add_argument("--restricted", action="store_true", help="지정 경로의 변경을 Git에서 제외하고 제한 이력에 기록")
    parser.add_argument("paths", nargs="*")
    args = parser.parse_args()
    try:
        history, team, bot, sender = record_config(ROOT, args.role)
        client = WebClient(token=os.environ["AI_AGENT_CODE_HISTORY_BOT_TOKEN"], timeout=15, retry_handlers=[])
        check_slack(client, history, team, bot)
        if args.check:
            print(f"{args.role}: #{history['channel_name']} 발신 봇·멤버십 확인")
            return 0
        if not (args.reviewed and args.summary and args.verification):
            raise Review("변경 요약과 검증 결과, 민감 자료 점검 여부가 필요합니다.")
        runtime = ROOT / "Agent/Common/.runtime"
        runtime.mkdir(exist_ok=True)
        git = GitRecords(ROOT, runtime, "code-history-local")
        payload, version = prepare_notice(git, sender, base=args.base, source=args.source, paths=args.paths,
                                          summary=args.summary, verification=args.verification, restricted=args.restricted)
        if payload.get("destination") == "restricted" and not history.get("notion_data_source_id"):
            raise Review("제한 자료를 보낼 승인된 Notion 변경 이력 원본을 먼저 설정하세요.")
        ts = publish(client, runtime / "code-history.sqlite3", history, bot, payload, version)
        print(f"{payload['id']} · https://app.slack.com/archives/{history['channel_id']}/p{ts.replace('.', '')}")
        return 0
    except SlackApiError as error:
        print(f"Slack 오류 · {error.response.get('error', 'unknown')}", file=sys.stderr)
    except (Review, GitError) as error:
        print(str(error), file=sys.stderr)
    except (KeyError, OSError, ValueError, sqlite3.Error):
        print("코드 이력의 로컬 설정 또는 연결을 확인해 주세요.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
