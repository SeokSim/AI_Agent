"""Read the recorder's local receipts before releasing a records-review PR."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3

from Agent.Common.slack_settings import read_settings
from Agent.Records_Coordinator.contracts import CHANGE, IDENTIFIER, TS, Change, Review, Scope, digest, fits, requires_review
from Agent.Records_Coordinator.git_records import PERMISSION_TEXT
from Agent.Records_Coordinator.meetings import metadata

from .release_git import BRANCH, ReleaseError, checked_sha


class ApprovalPending(ReleaseError):
    """The same head can become eligible when Records_Coordinator finishes."""


def _trailer(message, name, pattern):
    values = [line.removeprefix(name + ": ") for line in message.splitlines() if line.startswith(name + ":")]
    if len(values) != 1 or not fits(pattern, values[0]):
        raise ReleaseError("검토 브랜치에 기록 담당의 변경 ID·버전을 확인할 수 없는 커밋이 있습니다.")
    return values[0]


def _receipt(db, scope, key, version, sha):
    history = scope.change_history
    row = db.execute("SELECT snapshot FROM state WHERE kind='change' AND id=?", (key,)).fetchone()
    if not row:
        raise ApprovalPending(f"{sha[:12]}의 #code-history 기록을 기다립니다.")
    state = json.loads(row[0])
    sender = history.senders.get(state.get("bot"))
    original_scope = state.get("history_scope")
    if (state.get("scope") != scope.version or not fits(r"[0-9a-f]{64}", original_scope)
            or state.get("channel") != history.channel or not sender or state.get("restricted")):
        raise ReleaseError(f"{sha[:12]}의 변경 통지 대상·발신 역할이 운영 기록과 다릅니다.")
    change = Change.parse(state["notice"], sender)
    if (not isinstance(change, Change) or change.id != key or change.version != version
            or state.get("version") != version or state.get("sha") not in (None, sha)):
        raise ReleaseError(f"{sha[:12]}의 원래 변경 ID·내용·기록 커밋이 일치하지 않습니다.")
    original = db.execute("SELECT payload,done FROM inbox WHERE scope=? AND id=?",
                          (scope.version, state["event"])).fetchone()
    event = json.loads(original[0]) if original else {}
    if (event.get("bot_id") != state["bot"] or event.get("channel") != history.channel
            or event.get("history_scope") != original_scope or not fits(TS, state.get("thread"))
            or not fits(TS, event.get("ts")) or event["ts"] != state.get("notice_ts")
            or metadata(event) != (CHANGE, state["notice"])
            or (event.get("resolve") and event.get("sender_app") != sender.app_id)
            or (not event.get("resolve") and event.get("thread_ts", event["ts"]) != state["thread"])):
        raise ReleaseError(f"{sha[:12]}의 #code-history 원문과 발신 기록을 대조할 수 없습니다.")
    if (state.get("sha") != sha or state.get("pushed") is not True or state.get("completed") is not True
            or type(state.get("row")) is not int or state["row"] < 2
            or (state.get("history_notion_source") and
                (state.get("sheet_verified") is not True or state.get("notion_verified") is not True))):
        raise ApprovalPending(f"{sha[:12]}의 Git·변경 이력 기록이 완료되기를 기다립니다.")
    if original_scope != history.version:
        # A later publisher/path addition does not invalidate an already completed
        # notice. Records only processes events in the history scope stamped at intake.
        # A regular message omits sender_app; its metadata twin identifies the app.
        if not original[1]:
            raise ApprovalPending("이전 등록 범위에서 원래 변경 통지의 처리가 완료되기를 기다립니다.")
        if not event.get("resolve"):
            twins = db.execute("""
                SELECT payload FROM inbox WHERE scope=? AND done=1
                AND json_extract(payload,'$.ts')=? AND json_extract(payload,'$.resolve')=1
                """, (scope.version, state["notice_ts"]))
            events = (json.loads(raw) for (raw,) in twins)
            if not any(twin.get("channel") == history.channel and twin.get("history_scope") == original_scope
                       and twin.get("bot_id") == state["bot"] and twin.get("sender_app") == sender.app_id
                       and metadata(twin) == (CHANGE, state["notice"]) for twin in events):
                raise ReleaseError("이전 등록 범위에서 원래 Slack 앱으로 수신된 통지를 검증할 수 없습니다.")
    return state, change


def _button_approved(db, scope, state, change, token):
    channel, thread, user = state["channel"], state["thread"], scope.slack["user_id"]
    history = state["history_scope"]
    prompt_key = digest([scope.version, channel, thread, f"approval:{change.id}:{token}"])[:24]
    click_id = "Button" + digest([scope.version, history, channel, thread, prompt_key, user])
    row = db.execute("""
        SELECT i.payload, s.snapshot, a.snapshot
        FROM inbox AS i JOIN state AS s ON s.kind='reply' AND s.id=?
        JOIN state AS a ON a.kind='approval_click' AND a.id=i.id || ':' || json_extract(i.payload,'$.ts')
        WHERE i.id=? AND i.scope=? AND i.done=1
        """, (prompt_key, click_id, scope.version)).fetchone()
    if not row:
        return False
    click, prompt, audit = (json.loads(raw) for raw in row)
    expected = {"change_id": change.id, "version": change.version, "token": token}
    sent = prompt.get("sent")
    fingerprint = prompt.get("prompt_fingerprint")
    if (prompt.get("scope") != scope.version or prompt.get("thread") != thread or prompt.get("channel") != channel
            or prompt.get("approval_button") != expected or not fits(TS, sent)
            or not fits(r"[0-9a-f]{64}", fingerprint)):
        return False
    button = {**expected, "action_id": "records.approve_change.v1", "team_id": scope.slack["team_id"],
              "app_id": scope.slack["app_id"], "prompt_key": prompt_key, "prompt_ts": sent,
              "prompt_fingerprint": fingerprint}
    return (audit == {"event": click_id, "ts": click.get("ts"), "status": "accepted"}
            and click.get("approval_button") == button and click.get("channel") == channel
            and click.get("user") == user and click.get("thread_ts") == thread and click.get("history_scope") == history
            and not any(key in click for key in ("text", "bot_id", "app_id", "sender_app", "bot_profile"))
            and fits(TS, click.get("ts")) and state["notice_ts"] < sent < click["ts"])


def _human_approval_code(repo, parent, sha, state, change):
    """Rebuild the effective change from Git and return the code the person actually approved."""
    branch = "refs/heads/" + BRANCH
    human = state.get("approval")
    if state.get("git_target_changed") or not fits(r"[0-9a-f]{24}", human):
        raise ReleaseError("보호 변경의 유효한 승인 기록이 없습니다.")
    migration_parent = state.get("git_approval_legacy_parent")
    if "git_approval" not in state and migration_parent is None:
        if human == digest([change.version, branch, parent])[:24]:
            return human
        raise ReleaseError("보호 변경의 승인 버전과 검토 커밋의 부모가 일치하지 않습니다.")

    transitions = {path: tuple(item if item[0] != "000000" else None for item in pair)
                   for path, pair in repo._changed(parent, sha).items()}
    content_code = digest([change.version, branch, transitions])[:24]
    if state.get("git_approval") != content_code or transitions.keys() != change.paths.keys():
        raise ReleaseError("보호 변경의 파일 내용·모드가 실제 승인된 전후 버전과 다릅니다.")
    if migration_parent is None and human == content_code:
        return human

    # A prior-format reply binds one original review tip. Trace that actual tip forward only
    # when every approved path stayed untouched, even if later commits restored its bytes.
    if (not fits(r"[0-9a-f]{40}", migration_parent)
            or human != digest([change.version, branch, migration_parent])[:24]
            or not repo._ancestor(change.base, migration_parent) or not repo._ancestor(migration_parent, parent)
            or repo._run("rev-list", "--full-history", "-1", f"{migration_parent}..{parent}", "--", *change.paths)):
        raise ReleaseError("이전 보호 승인 시점부터 검토 커밋의 부모까지 같은 변경인지 검증할 수 없습니다.")
    return human


def _approved(db, scope, state, change, repo, parent, sha):
    token = _human_approval_code(repo, parent, sha, state, change)
    replies = db.execute("""
        SELECT payload FROM inbox WHERE done=1 AND scope=? AND id NOT LIKE 'Button%'
        AND json_extract(payload, '$.thread_ts')=? AND json_extract(payload, '$.channel')=?
        AND json_extract(payload, '$.user')=?
        """, (scope.version, state["thread"], state["channel"], scope.slack["user_id"]))
    for (raw,) in replies:
        reply = json.loads(raw)
        if ("approval_button" not in reply and reply.get("history_scope") == state["history_scope"]
                and fits(TS, reply.get("ts"))
                and reply["ts"] > state["notice_ts"] and not any(reply.get(field) for field in
                                                                ("bot_id", "app_id", "sender_app", "bot_profile"))
                and isinstance(reply.get("text"), str)
                and reply["text"].split() == ["승인", change.id, token]):
            return
    if not _button_approved(db, scope, state, change, token):
        raise ApprovalPending("보호 변경의 원래 스레드에서 지정 사용자의 승인 처리가 끝나기를 기다립니다.")


def _check_commit(db, scope, repo, sha, parent):
    message = repo._run("show", "-s", "--format=%B", sha).decode()
    key = _trailer(message, "Records-Change-Id", IDENTIFIER)
    version = _trailer(message, "Records-Version", r"[0-9a-f]{64}")
    state, change = _receipt(db, scope, key, version, sha)
    names = repo._run("diff-tree", "--no-commit-id", "-r", "--name-status", "--no-renames",
                      "-z", parent, sha, "--").decode().split("\0")[:-1]
    paths = dict(zip(names[1::2], names[::2], strict=True))
    if paths != change.paths:
        raise ReleaseError(f"{sha[:12]}의 변경 파일과 #code-history 통지의 범위가 다릅니다.")
    protected = any(requires_review(path, kind) for path, kind in paths.items())
    if not protected:
        delta = repo._run("diff", "--no-ext-diff", "--no-textconv", "--unified=0", parent, sha, "--")
        protected = PERMISSION_TEXT.search(delta.decode("utf-8", "replace")) is not None
    if protected or state.get("approval") or state.get("git_approval") or state.get("git_target_changed"):
        _approved(db, scope, state, change, repo, parent, sha)


def check_recorded(root, repo, base, head):
    """Verify every incoming commit against one consistent read of the recorder's DB."""
    base, head = checked_sha(base), checked_sha(head)
    role = Path(root) / "Agent" / "Records_Coordinator"
    db_uri = (role / ".runtime" / "state.sqlite3").resolve().as_uri() + "?mode=ro"
    try:
        scope = Scope.read(read_settings(role))
        if (not scope.approved or scope.review_branch != BRANCH or not scope.change_history
                or scope.change_history.name != "code-history"):
            raise ReleaseError("기록 담당의 운영 모드와 #code-history 검토 브랜치 설정을 확인해 주세요.")
        commits = repo._run("rev-list", "--parents", "--reverse", f"{base}..{head}", "--").decode().splitlines()
        if not commits:
            raise ReleaseError("검토할 새 기록 커밋이 없습니다.")
        with closing(sqlite3.connect(db_uri, uri=True, timeout=5)) as db:
            db.execute("BEGIN")
            for commit in commits:
                hashes = commit.split()
                if len(hashes) != 2:
                    raise ReleaseError("검토 브랜치에 개별 변경 기록으로 대조할 수 없는 병합 또는 루트 커밋이 있습니다.")
                _check_commit(db, scope, repo, checked_sha(hashes[0]), checked_sha(hashes[1]))
    except (OSError, sqlite3.Error, Review, ValueError, TypeError, KeyError, AttributeError) as error:
        raise ReleaseError("기록 담당의 설정·원문 수신함·변경 기록을 읽어 검증할 수 없습니다.") from error
