"""Collect file-policy evidence and keep review decisions across Codex runs."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import subprocess
import sys
import tempfile
import tomllib


ROOT = Path(__file__).resolve().parents[2]
ROLE_DIR = Path("Agent/Policy_Manager")
POLICY = "파일_운영기준.md"
AUDIT = "에이전트_파일점검.md"
ROOT_DOCUMENTS = ["AGENTS.md", "README.md", POLICY, "Agent/에이전트_설계기준.md", ".codex/config.example.toml"]
PUBLIC_SUFFIXES = {".md", ".py", ".ps1", ".toml", ".json", ".txt", ".yaml", ".yml"}
PRIVATE_NAMES = re.compile(r"(^settings\.(toml|json)$|credentials?|secrets?|service[-_]account|^\.env)", re.I)
ROLE_NAME = re.compile(r"[A-Z][A-Za-z0-9]*(?:_[A-Z][A-Za-z0-9]*)*")
PYTHON_NAME = re.compile(r"[a-z][a-z0-9_]*\.py")
CALL_NAME = re.compile(r"[a-z][a-z0-9_]*")
CLASSES = ("violation", "justified_exception", "policy_gap", "observation")
PROPOSAL_FIELDS = ("reason", "scope", "rule", "exceptions", "impact", "verification")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def eligible(path):
    if path.as_posix() in ROOT_DOCUMENTS:
        return True
    if path.parts[:2] == (".codex", "agents"):
        return len(path.parts) == 3 and path.suffix == ".toml"
    if path.parts[0] != "Agent" or len(path.parts) < 3:
        return False
    if any(part.startswith(".") or part == "__pycache__" for part in path.parts[1:]):
        return False
    if path.parts[2:4] == ("tests", "fixtures"):
        return False
    if path.name == "test_secrets.ps1":
        return True
    return path.suffix in PUBLIC_SUFFIXES and not PRIVATE_NAMES.search(path.name)


def inventory(root):
    result = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--",
         "Agent", ".codex/agents", *ROOT_DOCUMENTS],
        cwd=root, capture_output=True, check=True,
    )
    files = {}
    for name in sorted(set(result.stdout.decode("utf-8").split("\0")) - {""}):
        relative = PurePosixPath(name)
        if not eligible(relative):
            continue
        path = root / relative
        if path.is_symlink() or not path.resolve().is_relative_to(root) or not path.is_file():
            continue
        files[name] = digest(path.read_bytes())
    return files


def findings(root, files):
    roles = {}
    for name in files:
        parts = PurePosixPath(name).parts
        if parts[0] == "Agent" and len(parts) > 2 and parts[1] != "Common":
            roles.setdefault(parts[1], set()).add(name)

    for role, paths in sorted(roles.items()):
        folder = f"Agent/{role}"
        if not ROLE_NAME.fullmatch(role):
            yield role, "role_directory_name", [folder], [POLICY]
        expected = ["README.md", "OPERATIONS.md"]
        has_python = any(PurePosixPath(path).parent.as_posix() == folder and path.endswith(".py") for path in paths)
        has_slack = any(f"{folder}/{name}" in paths for name in ("manage.ps1", "slack-manifest.json"))
        if has_python or has_slack:
            expected.append("VERIFICATION.md")
        if has_python:
            expected.append("main.py")
        if has_slack:
            expected.extend(["manage.ps1", "slack-manifest.json"])
        for filename in expected:
            path = f"{folder}/{filename}"
            if path not in paths:
                yield role, "missing_file", [path], [POLICY, AUDIT]
        for path in sorted(paths):
            basename = PurePosixPath(path).name
            if path.endswith(".py") and not PYTHON_NAME.fullmatch(basename):
                yield role, "python_file_name", [path], [POLICY]

    for path in files:
        if not path.startswith(".codex/agents/"):
            continue
        call_name = PurePosixPath(path).stem
        try:
            declared = tomllib.loads((root / path).read_text(encoding="utf-8-sig")).get("name")
        except (tomllib.TOMLDecodeError, UnicodeError):
            yield call_name, "invalid_codex_toml", [path], [POLICY]
            continue
        if not CALL_NAME.fullmatch(call_name) or declared != call_name:
            yield call_name, "codex_name_mismatch", [path], [POLICY]


SCHEMA = """
CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, digest TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs (id INTEGER PRIMARY KEY, observed_at TEXT NOT NULL, source TEXT NOT NULL,
    file_count INTEGER NOT NULL, change_count INTEGER NOT NULL, added_cases INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS cases (id TEXT PRIMARY KEY, observed_at TEXT NOT NULL, run_id INTEGER NOT NULL,
    scope TEXT NOT NULL, signal TEXT NOT NULL, details TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
    classification TEXT, review TEXT, decision TEXT, publication TEXT);
CREATE TABLE IF NOT EXISTS decisions (id INTEGER PRIMARY KEY, case_id TEXT NOT NULL,
    decided_at TEXT NOT NULL, decision TEXT NOT NULL, reason TEXT NOT NULL);
"""


@contextmanager
def database(root):
    runtime = root / ROLE_DIR / ".runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(runtime / "state.sqlite3", timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        connection.executescript(SCHEMA)
        connection.execute("BEGIN IMMEDIATE")
        with connection:
            yield connection
    finally:
        connection.close()


def insert_case(db, run_id, scope, signal, details):
    case_id = digest(dumps([scope, signal, details]).encode("utf-8"))[:20]
    inserted = db.execute("""
        INSERT OR IGNORE INTO cases (id, observed_at, run_id, scope, signal, details)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (case_id, now(), run_id, scope, signal, dumps(details))).rowcount
    db.execute("UPDATE cases SET active = 1 WHERE id = ?", (case_id,))
    return inserted


def scope_for(path):
    parts = PurePosixPath(path).parts
    if parts[0] == "Agent" and len(parts) > 2:
        return parts[1]
    if parts[:2] == (".codex", "agents"):
        return PurePosixPath(path).stem
    return "workspace"


def search_cases(db, where, params=()):
    records = []
    for row in db.execute(f"SELECT * FROM cases WHERE {where} ORDER BY run_id, scope, id", params):
        record = dict(row)
        for field in ("details", "review"):
            if record[field] is not None:
                record[field] = json.loads(record[field])
        records.append(record)
    return records


def scan(root, db, source):
    current = inventory(root)
    previous = dict(db.execute("SELECT path, digest FROM files"))
    initialized = db.execute("SELECT 1 FROM runs LIMIT 1").fetchone() is not None
    changes = {}
    if initialized:
        for path in sorted(previous.keys() | current.keys()):
            before, after = previous.get(path), current.get(path)
            if before != after:
                changes.setdefault(scope_for(path), []).append({"path": path, "before": before, "after": after})
    run_id = db.execute("INSERT INTO runs VALUES (NULL, ?, ?, ?, ?, 0)",
                        (now(), source, len(current), sum(map(len, changes.values())))).lastrowid
    if not initialized:
        for scope in sorted({scope_for(path) for path in current}):
            paths = [path for path in current if scope_for(path) == scope]
            insert_case(db, run_id, scope, "baseline", {"paths": paths})
    added_cases = db.execute("SELECT count(*) FROM cases WHERE run_id = ?", (run_id,)).fetchone()[0]
    for scope, items in changes.items():
        added_cases += insert_case(db, run_id, scope, "files_changed", {"changes": items})

    db.execute("UPDATE cases SET active = 0 WHERE signal NOT IN ('baseline', 'files_changed')")
    for scope, signal, paths, references in findings(root, current):
        context = [f"Agent/{scope}/{name}" for name in ("README.md", "OPERATIONS.md", "main.py", "manage.ps1")]
        evidence = {path: current.get(path) for path in sorted(set(paths + context))}
        details = {"paths": paths, "references": references, "evidence": evidence}
        added_cases += insert_case(db, run_id, scope, signal, details)

    db.execute("DELETE FROM files")
    db.executemany("INSERT INTO files VALUES (?, ?)", current.items())
    db.execute("UPDATE runs SET added_cases = ? WHERE id = ?", (added_cases, run_id))
    return {
        "run": dict(db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()),
        "pending": search_cases(db, "active = 1 AND classification IS NULL AND decision IS NULL"),
        "active_findings": search_cases(db, "active = 1 AND signal NOT IN ('baseline', 'files_changed') AND classification IS NOT NULL"),
        "prior_decisions": [dict(row) for row in db.execute("""
            SELECT c.id, c.scope, c.signal, c.active, c.classification, c.decision, d.reason
            FROM cases c JOIN decisions d ON d.id = (SELECT max(id) FROM decisions WHERE case_id = c.id)
            ORDER BY d.id DESC
        """)],
    }


def review_case(db, case_id, review):
    if review.get("classification") not in CLASSES:
        raise ValueError(f"classification must be one of {CLASSES}")
    if not isinstance(review.get("evidence"), list) or not review["evidence"] or not all(
        isinstance(item, str) and item.strip() for item in review["evidence"]
    ):
        raise ValueError("evidence must be a list of file paths and relevant facts")
    if not isinstance(review.get("reason"), str) or not review["reason"].strip():
        raise ValueError("reason is required")
    if review["classification"] == "policy_gap":
        proposal = review.get("proposal", {})
        if any(not isinstance(proposal.get(key), str) or not proposal[key].strip() for key in PROPOSAL_FIELDS):
            raise ValueError(f"a policy proposal requires {PROPOSAL_FIELDS}")
    updated = db.execute("""
        UPDATE cases SET classification = ?, review = ?
        WHERE id = ? AND active = 1 AND classification IS NULL AND decision IS NULL
    """, (review["classification"], dumps(review), case_id)).rowcount
    if not updated:
        raise ValueError("case is unknown, inactive, decided, or already reviewed")
    return {"recorded": case_id}


def decide(db, case_id, action, reason):
    cases = search_cases(db, "id = ?", (case_id,))
    if not cases or cases[0]["classification"] is None or not reason.strip():
        raise ValueError("a reviewed case and decision reason are required")
    if action == "reopen":
        if not cases[0]["active"]:
            raise ValueError("only an active case can be reopened")
        db.execute("UPDATE cases SET classification = NULL, review = NULL, decision = NULL WHERE id = ?", (case_id,))
    elif cases[0]["decision"] != action:
        db.execute("UPDATE cases SET decision = ? WHERE id = ?", (action, case_id))
    else:
        return {"decision_retained": case_id, "decision": action}
    db.execute("INSERT INTO decisions VALUES (NULL, ?, ?, ?, ?)", (case_id, now(), action, reason))
    return {"decided": case_id, "decision": action}


def publish_guidance(root, db, case_id, expected):
    cases = search_cases(db, "id = ?", (case_id,))
    if not cases or cases[0]["classification"] != "policy_gap":
        raise ValueError("a reviewed policy gap is required")
    case = cases[0]
    proposal = case["review"]["proposal"]
    if case["review"].get("publication") != "nonbinding_guidance" or case["decision"] in {"rejected", "deferred"}:
        raise ValueError("only eligible nonbinding guidance can be published by this command")
    path = root / POLICY
    if path.is_symlink():
        raise ValueError("policy document must be a regular worktree file")
    before = path.read_bytes()
    marker = f"<!-- Policy_Manager {case_id} -->"
    legacy_marker = f"<!-- Project_Policy_Manager {case_id} -->"
    if marker.encode("utf-8") in before or legacy_marker.encode("utf-8") in before:
        db.execute("UPDATE cases SET publication = ? WHERE id = ?", (POLICY, case_id))
        return {"already_published": case_id}
    if digest(before) != expected:
        raise ValueError("policy changed since review; inspect the current version before publishing")
    addition = (f"\n\n## 참고 안내\n\n{proposal['rule']}\n\n"
                f"적용 예시 — {proposal['scope']}\n\n예외 — {proposal['exceptions']}\n\n{marker}\n")
    after = before + addition.encode("utf-8")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        pending = Path(temporary.name)
        temporary.write(after)
    try:
        if path.read_bytes() != before:
            raise ValueError("policy changed during publication")
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)
    db.execute("UPDATE cases SET publication = ? WHERE id = ?", (POLICY, case_id))
    db.execute("UPDATE files SET digest = ? WHERE path = ? AND digest = ?", (digest(after), POLICY, expected))
    return {"published": case_id, "path": POLICY, "before": expected, "after": digest(after)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="separate Git worktree for tests")
    commands = parser.add_subparsers(dest="command", required=True)
    scan_parser = commands.add_parser("scan")
    scan_parser.add_argument("--source", choices=("manual", "scheduled", "test"), default="manual")
    commands.add_parser("status")
    case_parser = commands.add_parser("cases", help="read recorded reviews and decisions")
    case_parser.add_argument("--scope")
    record_parser = commands.add_parser("record", help="read one review as UTF-8 JSON on stdin")
    record_parser.add_argument("case_id")
    decision_parser = commands.add_parser("decide")
    decision_parser.add_argument("case_id")
    decision_parser.add_argument("action", choices=("accepted", "rejected", "deferred", "reopen"))
    decision_parser.add_argument("reason")
    publish_parser = commands.add_parser("publish-guidance")
    publish_parser.add_argument("case_id")
    publish_parser.add_argument("policy_sha256")
    slack_parser = commands.add_parser("slack", help="run the Policy_Manager Slack worker")
    slack_parser.add_argument("slack_command", choices=("serve", "check", "status", "resolve"))
    slack_parser.add_argument("--codex")
    slack_parser.add_argument("--post-id", type=int)
    delivery = slack_parser.add_mutually_exclusive_group()
    delivery.add_argument("--sent-ts")
    delivery.add_argument("--confirmed-absent", action="store_true")
    args = parser.parse_args()
    if args.command == "slack":
        if args.root.resolve() != ROOT:
            parser.error("the Slack worker uses the current role workspace")
        sys.path.insert(0, str(ROOT))
        from Agent.Policy_Manager.slack_runtime import run

        return run(args)
    root = args.root.resolve()
    try:
        with database(root) as db:
            if args.command == "scan":
                result = scan(root, db, args.source)
            elif args.command == "status":
                runs = [dict(row) for row in db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 10")]
                counts = [dict(row) for row in db.execute("""
                    SELECT classification, decision, count(*) AS count FROM cases GROUP BY classification, decision
                """)]
                result = {"runs": runs, "case_counts": counts}
            elif args.command == "cases":
                result = search_cases(db, "scope = ?", (args.scope,)) if args.scope else search_cases(db, "1 = 1")
            elif args.command == "record":
                result = review_case(db, args.case_id, json.load(sys.stdin.buffer))
            elif args.command == "decide":
                result = decide(db, args.case_id, args.action, args.reason)
            else:
                result = publish_guidance(root, db, args.case_id, args.policy_sha256.lower())
    except (ValueError, OSError, sqlite3.Error, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{error}\n")
    sys.stdout.reconfigure(encoding="utf-8")
    print(dumps(result))


if __name__ == "__main__":
    raise SystemExit(main())
