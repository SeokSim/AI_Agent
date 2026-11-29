import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from Agent.Common.slack_settings import read_settings
from Agent.Project_Lead.release_approvals import ApprovalPending, _approved, _check_commit, _human_approval_code, check_recorded
from Agent.Project_Lead.release_git import BRANCH, ReleaseError, ReleaseGit
from Agent.Project_Lead.tests.test_release_git import git, identity
from Agent.Records_Coordinator.contracts import CHANGE, Change, Scope, digest


SETTINGS = """
[slack]
team_id="TTEST"
app_id="ARECORD"
channel_id="CRECORD"
channel_name="agent-records"
user_id="UOWNER"
[records]
approved=true
review_branch="codex/records-review"
spreadsheet_id="example_sheet_identifier"
sheet_tab="History"
notion_parent_id="00000000000000000000000000000001"
[change_history]
channel_id="CHISTORY"
channel_name="code-history"
notion_data_source_id="00000000000000000000000000000002"
[change_history.senders.BROLE]
role="Agent_Builder"
app_id="ABUILDER"
paths=["Agent/"]
"""


class ApprovalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        repo = Path(temp.name)
        git(repo, "init", "-q", "-b", "main")
        identity(repo)
        git(repo, "commit", "--allow-empty", "-qm", "base")
        cls.base = git(repo, "rev-parse", "HEAD")
        cls.repo = ReleaseGit(repo)
        config = repo / "settings.toml"
        config.write_text(SETTINGS, encoding="utf-8")
        cls.scope = Scope.read(read_settings(repo))
        cls.items = []
        parent = cls.base
        for n, (name, body) in enumerate((("helper.py", "x = 1\n"), ("check.py", "permissions = {}\n"),
                                          ("OPERATIONS.md", "approved guide\n")), start=1):
            path = "Agent/" + name
            (repo / path).parent.mkdir(exist_ok=True)
            (repo / path).write_text(body, encoding="utf-8")
            git(repo, "add", "--", path)
            git(repo, "commit", "-qm", "snapshot")
            source = git(repo, "rev-parse", "HEAD")
            key = f"Agent_Builder-{n}"
            notice = dict(id=key, base=parent, source=source, role="Agent_Builder",
                          paths=[dict(path=path, kind="A")], summary="change", verification="tests passed",
                          reviewed_for_private_data=True)
            version = Change.parse(notice, cls.scope.change_history.senders["BROLE"]).version
            git(repo, "commit", "-q", "--amend", "-m", "reviewed", "-m",
                f"Records-Change-Id: {key}\nRecords-Version: {version}")
            sha = git(repo, "rev-parse", "HEAD")
            state = dict(bot="BROLE", channel="CHISTORY", history_scope=cls.scope.change_history.version,
                         scope=cls.scope.version, completed=True, pushed=True, row=n + 1, sheet_verified=True,
                         history_notion_source=cls.scope.change_history.notion_data_source_id, notion_verified=True,
                         sha=sha, version=version, event=f"Ev{n}", thread=f"170000000{n}.000001",
                         notice_ts=f"170000000{n}.000001", notice=notice)
            if n > 1:
                state["approval"] = digest([version, f"refs/heads/{BRANCH}", parent])[:24]
            cls.items.append(state)
            parent = sha
        git(repo, "commit", "--allow-empty", "-qm", "direct push")
        cls.manual = git(repo, "rev-parse", "HEAD")

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        role = self.root / "Agent/Records_Coordinator"
        runtime = role / ".runtime"
        runtime.mkdir(parents=True)
        (role / "settings.toml").write_text(SETTINGS, encoding="utf-8")
        self.db = sqlite3.connect(runtime / "state.sqlite3")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE state(kind TEXT, id TEXT, snapshot TEXT, PRIMARY KEY(kind,id));
            CREATE TABLE inbox(id TEXT PRIMARY KEY, scope TEXT, done INTEGER, payload TEXT);
        """)
        for state in self.items:
            self.save_state(state)
            origin = dict(bot_id=state["bot"], sender_app="ABUILDER", channel=state["channel"],
                          history_scope=state["history_scope"], ts=state["notice_ts"], resolve=True,
                          metadata=dict(event_type=CHANGE, event_payload=state["notice"]))
            self.save_event(state["event"], origin)
            if state.get("approval"):
                self.save_event("reply" + state["event"], self.approval(state))
        self.db.commit()

    def approval(self, state):
        return dict(user="UOWNER", channel=state["channel"], history_scope=state["history_scope"],
                    thread_ts=state["thread"], ts=state["thread"][:-1] + "2",
                    text=f"승인 {state['notice']['id']} {state['approval']}")

    def save_state(self, state):
        self.db.execute("INSERT OR REPLACE INTO state VALUES('change',?,?)",
                        (state["notice"]["id"], json.dumps(state)))
        self.db.commit()

    def save_event(self, key, payload, done=1):
        self.db.execute("INSERT OR REPLACE INTO inbox VALUES(?,?,?,?)",
                        (key, self.scope.version, done, json.dumps(payload)))
        self.db.commit()

    def gate(self, head=None):
        return check_recorded(self.root, self.repo, self.base, head or self.items[-1]["sha"])

    def test_full_pr_with_content_and_path_approvals_repeats_read_only(self):
        before = self.db.total_changes
        self.assertIsNone(self.gate())
        self.assertIsNone(self.gate())
        self.assertEqual(before, self.db.total_changes)

    def test_direct_push_with_no_receipt_never_deploys(self):
        with self.assertRaisesRegex(ReleaseError, "변경 ID"):
            self.gate(self.manual)

    def test_trailers_alone_and_copied_receipt_cannot_authorize(self):
        state = self.items[0]
        self.db.execute("DELETE FROM state WHERE id=?", (state["notice"]["id"],))
        self.db.commit()
        with self.assertRaises(ApprovalPending):
            self.gate()
        self.save_state(dict(state, sha=self.manual))
        with self.assertRaisesRegex(ReleaseError, "기록 커밋"):
            self.gate()

    def test_wrong_channel_sender_or_source_event_cannot_authorize(self):
        state = self.items[0]
        for patch in ({"channel": "COTHER"}, {"bot": "BOTHER"}, {"history_scope": "old"},
                      {"version": "a" * 64}, {"restricted": True}, {"event": "EvMissing"}):
            with self.subTest(patch=patch):
                self.save_state(dict(state, **patch))
                with self.assertRaises(ReleaseError):
                    self.gate()

    def test_git_alone_and_partial_service_writes_wait_for_completion(self):
        state = self.items[0]
        for patch in ({"pushed": False}, {"completed": False}, {"row": None}, {"notion_verified": False}):
            self.save_state(dict(state, **patch))
            with self.assertRaises(ApprovalPending):
                self.gate()
        self.save_state(state)
        self.assertIsNone(self.gate())

    def test_approval_must_be_processed_by_same_owner_thread_and_version(self):
        for state in self.items[1:]:
            key = "reply" + state["event"]
            reply = self.approval(state)
            for patch in ({"thread_ts": self.items[0]["thread"]}, {"user": "UOTHER"},
                          {"text": reply["text"] + " extra"}, {"bot_id": "BOTHER"}, {"channel": "COTHER"},
                          {"history_scope": "old"}, {"ts": state["notice_ts"]}):
                self.save_event(key, dict(reply, **patch))
                with self.assertRaises(ApprovalPending):
                    self.gate()
            self.save_event(key, reply, done=0)
            with self.assertRaises(ApprovalPending):
                self.gate()
            self.save_event(key, reply)
            self.save_state(dict(state, approval="f" * 24))
            with self.assertRaisesRegex(ReleaseError, "부모"):
                self.gate()
            self.save_state(state)

    def test_protected_change_cannot_be_imported_without_an_approval(self):
        state = self.items[1]
        self.save_state({k: v for k, v in state.items() if k != "approval"})
        with self.assertRaisesRegex(ReleaseError, "보호 변경"):
            self.gate()

    def button_receipt(self, state):
        self.db.execute("DELETE FROM inbox WHERE id=?", ("reply" + state["event"],))
        channel, thread, token = state["channel"], state["thread"], state["approval"]
        key = state["notice"]["id"]
        prompt_key = digest([state["scope"], channel, thread, f"approval:{key}:{token}"])[:24]
        prompt_ts = thread[:-1] + "2"
        info = {"change_id": key, "version": state["version"], "token": token}
        fingerprint = digest(["original approval prompt", prompt_key])
        prompt = dict(scope=state["scope"], channel=channel, thread=thread, sent=prompt_ts, approval_button=info,
                      prompt_fingerprint=fingerprint)
        click_id = "Button" + digest([state["scope"], state["history_scope"], channel, thread, prompt_key, "UOWNER"])
        click = dict(approval_button={**info, "action_id": "records.approve_change.v1", "team_id": "TTEST",
                                     "app_id": "ARECORD", "prompt_key": prompt_key, "prompt_ts": prompt_ts,
                                     "prompt_fingerprint": fingerprint},
                     user="UOWNER", channel=channel, thread_ts=thread, ts=thread[:-1] + "3",
                     history_scope=state["history_scope"])
        self.db.execute("INSERT INTO state VALUES('reply',?,?)", (prompt_key, json.dumps(prompt)))
        audit = {"event": click_id, "ts": click["ts"], "status": "accepted"}
        self.db.execute("INSERT INTO state VALUES('approval_click',?,?)",
                        (click_id + ":" + click["ts"], json.dumps(audit)))
        self.save_event(click_id, click)
        return prompt_key, prompt, click_id, click

    def test_button_and_comment_receipts_can_authorize_same_review_branch(self):
        self.button_receipt(self.items[1])
        before = self.db.total_changes
        self.assertIsNone(self.gate())
        self.assertIsNone(self.gate())
        self.assertEqual(before, self.db.total_changes)

    def test_button_must_bind_sent_prompt_owner_and_current_change(self):
        state = self.items[1]
        parent = self.items[0]["sha"]
        change = Change.parse(state["notice"], self.scope.change_history.senders[state["bot"]])
        prompt_key, prompt, click_id, click = self.button_receipt(state)
        def verify():
            _approved(self.db, self.scope, state, change, self.repo, parent, state["sha"])
        verify()
        for patch in ({"team_id": "TOTHER"}, {"app_id": "AOTHER"}, {"action_id": "other"}, {"version": "0" * 64},
                      {"change_id": "other"}, {"token": digest(["different test revision"])[:24]},
                      {"prompt_ts": state["notice_ts"]},
                      {"prompt_key": "0" * 24}, {"prompt_fingerprint": digest(["altered prompt"])}):
            with self.subTest(action=patch):
                self.save_event(click_id, {**click, "approval_button": {**click["approval_button"], **patch}})
                with self.assertRaises(ApprovalPending):
                    verify()
        for patch in ({"ts": prompt["sent"]}, {"user": "UOTHER"}, {"channel": "COTHER"}, {"thread_ts": "other"},
                      {"history_scope": "old"}, {"text": self.approval(state)["text"]}, {"bot_id": "BOTHER"}):
            with self.subTest(envelope=patch):
                self.save_event(click_id, {**click, **patch})
                with self.assertRaises(ApprovalPending):
                    verify()
        self.save_event(click_id, self.approval(state))
        with self.assertRaises(ApprovalPending):
            verify()
        self.save_event(click_id, click, done=0)
        with self.assertRaises(ApprovalPending):
            verify()
        self.save_event(click_id, click)
        audit_id = click_id + ":" + click["ts"]
        audit = {"event": click_id, "ts": click["ts"], "status": "accepted"}
        for patch in ({"status": "resumed"}, {"status": "duplicate"}, {"event": "other"}, {"ts": prompt["sent"]}):
            self.db.execute("UPDATE state SET snapshot=? WHERE kind='approval_click' AND id=?",
                            (json.dumps({**audit, **patch}), audit_id))
            with self.subTest(audit=patch), self.assertRaises(ApprovalPending):
                verify()
        self.db.execute("UPDATE state SET snapshot=? WHERE kind='approval_click' AND id=?", (json.dumps(audit), audit_id))
        for patch in ({"scope": "old"}, {"thread": "other"}, {"channel": "COTHER"}, {"sent": None},
                      {"sent": state["notice_ts"]}, {"approval_button": {}}, {"prompt_fingerprint": None}):
            with self.subTest(prompt=patch):
                self.db.execute("UPDATE state SET snapshot=? WHERE kind='reply' AND id=?",
                                (json.dumps({**prompt, **patch}), prompt_key))
                with self.assertRaises(ApprovalPending):
                    verify()
        self.db.execute("DELETE FROM state WHERE kind='reply' AND id=?", (prompt_key,))
        with self.assertRaises(ApprovalPending):
            verify()

    def test_existing_receipts_keep_original_authorization_after_publisher_paths_expand(self):
        config = self.root / "Agent/Records_Coordinator/settings.toml"
        config.write_text(SETTINGS.replace('paths=["Agent/"]', 'paths=["Agent/","new-guide.md"]'),
                          encoding="utf-8")
        latest = Scope.read(read_settings(config.parent))
        self.assertNotEqual(self.scope.change_history.version, latest.change_history.version)
        self.assertIsNone(self.gate())
        state = self.items[1]
        self.save_event("reply" + state["event"], dict(self.approval(state), history_scope=latest.change_history.version))
        with self.assertRaises(ApprovalPending):
            self.gate()
        self.save_event("reply" + state["event"], self.approval(state))
        self.save_state(dict(state, completed=False))
        with self.assertRaises(ApprovalPending):
            self.gate()

    def test_content_approval_requires_user_evidence_for_effective_files(self):
        state = self.items[1].copy()
        path = state["notice"]["paths"][0]["path"]
        blob = git(self.repo.root, "rev-parse", state["sha"] + ":" + path)
        code = digest([state["version"], "refs/heads/" + BRANCH, {path: (None, ("100644", blob))}])[:24]
        state.update(approval=code, git_approval=code)
        self.save_state(state)
        with self.assertRaises(ApprovalPending):
            self.gate()
        self.save_event("reply" + state["event"], self.approval(state))
        self.assertIsNone(self.gate())
        self.button_receipt(state)
        self.assertIsNone(self.gate())
        self.save_state({**state, "git_target_changed": True})
        with self.assertRaises(ReleaseError):
            self.gate()

    def test_integrated_recorder_click_passes_independent_commit_gate(self):
        from Agent.Records_Coordinator.tests.test_approval_buttons import ApprovalButtons

        fixture = ApprovalButtons()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        first = fixture.record.worker.intake_button(fixture.click(9500))
        self.assertIn("접수", first[0])
        fixture.record.worker.intake_button(fixture.click(9501))
        fixture.drain()
        fixture.assert_recorded_once()
        record = fixture.record
        state = fixture.state()
        parent = git(record.remote, "rev-parse", state["sha"] + "^")
        repo = ReleaseGit(record.remote)
        with record.store.connection() as db:
            _check_commit(db, record.scope, repo, state["sha"], parent)
            db.execute("DELETE FROM state WHERE kind='approval_click' AND json_extract(snapshot,'$.status')='accepted'")
            with self.assertRaises(ApprovalPending):
                _check_commit(db, record.scope, repo, state["sha"], parent)

    def test_migration_binds_actual_git_modes_blobs_and_original_approval_tip(self):
        work = self.root / "path-history"
        work.mkdir()
        git(work, "init", "-q", "-b", "main")
        identity(work)
        for path in ("changed", "removed", "script"):
            (work / path).write_text("before", encoding="utf-8")
        git(work, "add", ".")
        git(work, "commit", "-qm", "initial")
        base = git(work, "rev-parse", "HEAD")
        (work / "added").write_text("new", encoding="utf-8")
        (work / "changed").write_text("after", encoding="utf-8")
        (work / "removed").unlink()
        git(work, "add", "-A")
        git(work, "update-index", "--chmod=+x", "script")
        git(work, "commit", "-qm", "approved change")
        source = git(work, "rev-parse", "HEAD")
        paths = {"added": "A", "changed": "M", "removed": "D", "script": "M"}
        change = Change(source, base, "guide", paths, "Agent_Builder", "guide", "tested", True)
        before = git(work, "rev-parse", base + ":changed")
        after = git(work, "rev-parse", source + ":changed")
        created = git(work, "rev-parse", source + ":added")
        versions = {"added": (None, ("100644", created)), "changed": (("100644", before), ("100644", after)),
                    "removed": (("100644", before), None), "script": (("100644", before), ("100755", before))}
        branch = "refs/heads/" + BRANCH
        effective = digest([change.version, branch, versions])[:24]
        human = digest([change.version, branch, base])[:24]
        migrated = dict(approval=human, git_approval=effective, git_approval_legacy_parent=base)
        repo = ReleaseGit(work)
        git(work, "switch", "--detach", base)
        (work / "unrelated").write_text("independent", encoding="utf-8")
        git(work, "add", "unrelated")
        git(work, "commit", "-qm", "independent change")
        parent = git(work, "rev-parse", "HEAD")
        git(work, "cherry-pick", source)
        sha = git(work, "rev-parse", "HEAD")
        self.assertEqual(human, _human_approval_code(repo, parent, sha, migrated, change))
        self.assertEqual(effective, _human_approval_code(repo, parent, sha,
                                                        dict(approval=effective, git_approval=effective), change))
        for wrong in ({"script": (("100644", before), ("100644", before))},
                      {"changed": (("100644", after), ("100644", before))}, {"removed": (None, None)},
                      {"added": (None, ("100644", before))}):
            with self.subTest(wrong=wrong), self.assertRaises(ReleaseError):
                code = digest([change.version, branch, {**versions, **wrong}])[:24]
                _human_approval_code(repo, parent, sha, dict(approval=code, git_approval=code), change)
        for patch in ({"git_approval_legacy_parent": None}, {"git_approval_legacy_parent": source},
                      {"approval": effective}, {"git_approval": human}, {"git_target_changed": True}):
            with self.subTest(patch=patch), self.assertRaises(ReleaseError):
                _human_approval_code(repo, parent, sha, {**migrated, **patch}, change)
        git(work, "switch", "--detach", parent)
        (work / "changed").write_text("conflict", encoding="utf-8")
        git(work, "add", "changed")
        git(work, "commit", "-qm", "changed an approved file")
        git(work, "revert", "--no-edit", "HEAD")
        restored = git(work, "rev-parse", "HEAD")
        git(work, "cherry-pick", source)
        with self.assertRaises(ReleaseError):
            _human_approval_code(repo, restored, git(work, "rev-parse", "HEAD"), migrated, change)

    def test_migrated_user_comment_survives_independent_push_in_recorder_and_gate(self):
        from Agent.Records_Coordinator.git_records import GitError
        from Agent.Records_Coordinator.tests.test_approval_buttons import ApprovalButtons

        fixture = ApprovalButtons()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        record = fixture.record
        state = fixture.state()
        key, channel = fixture.notice["id"], record.scope.change_history.channel
        # This receipt was waiting for the owner's reply before the version format changed.
        effective = state["approval"]
        original = digest([state["version"], record.git.ref, record.base])[:24]
        record.store.put("change", key, {**state, "approval": original})
        with patch.object(record.git, "push", side_effect=GitError("temporary test interruption")):
            record.emit(9500, thread=1, channel=channel, text=f"승인 {key} {original}")
        record.advance_review("docs/other.md")
        record.restart()
        record.emit(9501, thread=1, channel=channel, text=f"재시도 {key}")
        state = fixture.state()
        self.assertTrue(state["completed"])
        self.assertEqual((state["approval"], state["git_approval"], state["git_approval_legacy_parent"]),
                         (original, effective, record.base))
        parent = git(record.remote, "rev-parse", state["sha"] + "^")
        self.assertNotEqual(parent, record.base)
        with record.store.connection() as db:
            _check_commit(db, record.scope, ReleaseGit(record.remote), state["sha"], parent)
            db.execute("DELETE FROM inbox WHERE json_extract(payload,'$.text')=?",
                       (f"승인 {key} {original}",))
            with self.assertRaises(ApprovalPending):
                _check_commit(db, record.scope, ReleaseGit(record.remote), state["sha"], parent)

    def test_old_message_origin_requires_original_app_and_current_path_authorization(self):
        state = self.items[0]
        config = self.root / "Agent/Records_Coordinator/settings.toml"
        config.write_text(SETTINGS.replace('paths=["Agent/"]', 'paths=["Agent/","new-guide.md"]'),
                          encoding="utf-8")
        original = json.loads(self.db.execute("SELECT payload FROM inbox WHERE id=?", (state["event"],)).fetchone()[0])
        self.save_event(state["event"], {k: v for k, v in original.items() if k not in ("resolve", "sender_app")})
        with self.assertRaisesRegex(ReleaseError, "원래 Slack 앱"):
            self.gate()
        self.save_event("twin", dict(original, sender_app="AOTHER"))
        with self.assertRaisesRegex(ReleaseError, "원래 Slack 앱"):
            self.gate()
        self.save_event("twin", original)
        self.assertIsNone(self.gate())
        config.write_text(SETTINGS.replace('paths=["Agent/"]', 'paths=["new-guide.md"]'), encoding="utf-8")
        with self.assertRaises(ReleaseError):
            self.gate()
