import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from Agent.Common.slack_settings import read_settings
from Agent.Project_Lead.release_approvals import ApprovalPending, _approved, check_recorded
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
        prompt = dict(scope=state["scope"], channel=channel, thread=thread, sent=prompt_ts, approval_button=info)
        click_id = "Button" + digest([state["scope"], state["history_scope"], channel, thread, prompt_key, "UOWNER"])
        click = dict(approval_button={**info, "action_id": "records.approve_change.v1", "team_id": "TTEST",
                                     "app_id": "ARECORD", "prompt_key": prompt_key, "prompt_ts": prompt_ts},
                     user="UOWNER", channel=channel, thread_ts=thread, ts=thread[:-1] + "3",
                     history_scope=state["history_scope"])
        self.db.execute("INSERT INTO state VALUES('reply',?,?)", (prompt_key, json.dumps(prompt)))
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
            _approved(self.db, self.scope, state, change, parent)
        verify()
        for patch in ({"team_id": "TOTHER"}, {"app_id": "AOTHER"}, {"action_id": "other"}, {"version": "0" * 64},
                      {"change_id": "other"}, {"token": digest(["different test revision"])[:24]},
                      {"prompt_ts": state["notice_ts"]},
                      {"prompt_key": "0" * 24}):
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
        for patch in ({"scope": "old"}, {"thread": "other"}, {"channel": "COTHER"}, {"sent": None},
                      {"sent": state["notice_ts"]}, {"approval_button": {}}):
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
