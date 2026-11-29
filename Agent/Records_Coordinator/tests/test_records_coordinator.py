"""Exercise the full worker using real Git objects, SQLite, and simulated service ports."""

from dataclasses import replace
from itertools import product
import logging
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from Agent.Records_Coordinator import main as entry
from Agent.Records_Coordinator.codex_model import Model, OPERATIONS, STRING, schema
from Agent.Records_Coordinator.contracts import CHANGE, QUESTION, ChangeHistory, Review, Scope, Uncertain, digest
from Agent.Records_Coordinator.git_records import GitError, GitRecords
from Agent.Records_Coordinator.meetings import permalink
from Agent.Records_Coordinator.meeting_catalog import approve_catalog, historical_original, recover_meeting, require_catalog
from Agent.Records_Coordinator.notion import DiscussionPage, Notion, paragraph, save_managed_page, stored_text
from Agent.Records_Coordinator.sheets import HEADERS, Sheets
from Agent.Records_Coordinator.slack_runtime import RECEIPT, Slack, Worker, connect
from Agent.Records_Coordinator.storage import Store, worker_lock


CHANNEL = "CTEST"
USER = "UTEST"
BOT = "BROLE"
HISTORY = "CHISTORY"
FOLDER = Path(__file__).resolve().parents[1]


def git(folder, *args):
    result = subprocess.run(["git", "-C", str(folder), *args], capture_output=True)
    if result.returncode:
        raise AssertionError(result.stderr.decode(errors="replace"))
    return result.stdout.decode().strip()


def ts(index):
    return f"1795801000.{index:06}"


class FakeSlack:
    channel, bot, user = CHANNEL, "BOWN", "UOWN"

    def __init__(self):
        self.messages, self.posts = {}, []
        self.lose_reply = False
        self.reactions = []

    def add(self, event):
        self.messages.setdefault(event.get("thread_ts", event["ts"]), []).append(event)

    def thread(self, key, *, channel=None):
        for thread, messages in self.messages.items():
            if channel is not None:
                messages = [row for row in messages if row.get("channel", self.channel) == channel]
            if thread == key or any(row["ts"] == key for row in messages):
                return iter(messages.copy())
        return iter([])

    def post(self, thread, text, key, *, channel=None, approval_button=None, single_line_fallback=False):
        channel = channel or self.channel
        reply = {"ts": ts(9000 + len(self.posts)), "thread_ts": thread, "text": text,
                 "channel": channel, "bot_id": self.bot,
                 "metadata": {"event_type": RECEIPT, "event_payload": {"id": key}}}
        self.posts.append(reply)
        self.add(reply)
        if self.lose_reply:
            self.lose_reply = False
            raise Uncertain("Slack response lost")
        return {"channel": channel, "ts": reply["ts"]}

    def check_change_history(self, history):
        assert history.channel == HISTORY

    def mark_complete(self, channel, message_ts):
        self.reactions.append((channel, message_ts))
        return True


class FakeSheets(Sheets):
    def __init__(self):
        self.values = [HEADERS]
        self.fail_get = 0
        self.fail_write = False
        self.lose_write = False
        self.writes = 0
        self.capacity = 1000

    def request(self, method, cells, **options):
        if method == "GET":
            if self.fail_get:
                self.fail_get -= 1
                raise RuntimeError("Sheets unavailable")
            return {"values": self.values.copy()}
        self.writes += 1
        if self.fail_write:
            self.fail_write = False
            raise RuntimeError("Sheets write failed")
        number = int(cells.split(":")[0][1:])
        self.values += [[] for _ in range(number - len(self.values))]
        self.values[number - 1] = options["json"]["values"][0]
        if self.lose_write:
            self.lose_write = False
            raise Uncertain("Sheets response lost")
        return {}


class FakeNotion:
    def __init__(self):
        self.pages, self.creates, self.updates = {}, 0, 0
        self.lose_create = False
        self.lose_update = False

    def locate(self, key, title=None, page_id=None):
        return self.pages.get(key)

    def create(self, key, title, content):
        self.creates += 1
        self.pages[key] = (key, "https://example.com/notion/" + key, key + "-block", content)
        if self.lose_create:
            self.lose_create = False
            raise Uncertain("Notion response lost")

    def update(self, block, content):
        self.updates += 1
        key = block.removesuffix("-block")
        self.pages[key] = (*self.pages[key][:3], content)
        if self.lose_update:
            self.lose_update = False
            raise Uncertain("Notion update response lost")


class FakeModel:
    def change(self, change):
        return {"summary": change.summary, "commit": "Update reviewed records"}

    def decision(self, question, reply):
        state = "deferred" if reply.startswith("보류") else "confirmed" if reply.startswith("확정") else "unclear"
        return {"state": state, "quote": reply}

    def minutes(self, title, sources):
        items = []
        for source in sources:
            if " · " in source["text"]:
                section, quote = source["text"].split(" · ", 1)
                items.append({"section": section, "source": source["ts"], "quote": quote, "text": quote})
        return {"summary": f"{title}의 주요 검토 항목을 함께 논의했다.", "items": items}


class WorkerTests(unittest.TestCase):
    def setUp(self):
        runtime = FOLDER / ".runtime"
        runtime.mkdir(exist_ok=True)
        temporary = TemporaryDirectory(dir=runtime)
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.remote = self.work / "remote.git"
        self.shared = self.work / "shared"
        self.runtime = self.work / "runtime"
        for folder in (self.remote, self.shared, self.runtime):
            folder.mkdir()
        git(self.remote, "init", "--bare", "--initial-branch=main")
        git(self.shared, "init", "--initial-branch=main")
        git(self.shared, "config", "user.name", "Records test")
        git(self.shared, "config", "user.email", "tester@example.com")
        for path in ("docs/log.md", "docs/other.md", "Agent/main.py", "Project/tracked.md"):
            destination = self.shared / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text("base\n", encoding="utf-8")
        git(self.shared, "add", ".")
        git(self.shared, "commit", "-m", "Test baseline")
        self.base = git(self.shared, "rev-parse", "HEAD")
        git(self.shared, "push", str(self.remote), "main")
        self.scope = Scope.read({"slack": {"team_id": "TTEST", "app_id": "ATEST", "channel_id": CHANNEL,
                                          "channel_name": "agent-records", "user_id": USER},
                                 "records": {"approved": True, "review_branch": "codex/records-review",
                                             "spreadsheet_id": "example_dedicated_sheet_id", "sheet_tab": "기록",
                                             "notion_parent_id": "00000000-0000-0000-0000-000000000001"},
                                 "senders": {BOT: {"role": "Project_Lead", "paths": ["docs/", "Agent/"]}}})
        self.slack, self.sheets, self.model, self.notion = FakeSlack(), FakeSheets(), FakeModel(), FakeNotion()
        self.git = GitRecords(self.shared, self.runtime, self.scope.review_branch, remote=str(self.remote))
        self.restart()

    def restart(self):
        self.store = Store(self.runtime / "state.sqlite3")
        self.worker = Worker(self.scope, self.store, self.slack, self.git, self.sheets, self.model, self.notion)

    def snapshot(self, paths):
        for path in paths:
            with (self.shared / path).open("a", encoding="utf-8") as file:
                file.write("updated for test\n")
        git(self.shared, "add", "--", *paths)
        git(self.shared, "commit", "-m", "Project Lead test source")
        return git(self.shared, "rev-parse", "HEAD")

    def advance_review(self, path):
        checkout = self.work / "other-publisher"
        if not checkout.exists():
            git(self.work, "clone", "--quiet", str(self.remote), str(checkout))
            git(checkout, "config", "user.name", "Other test publisher")
            git(checkout, "config", "user.email", "publisher@example.com")
        with (checkout / path).open("a", encoding="utf-8") as file:
            file.write("parallel change\n")
        git(checkout, "add", "--", path)
        git(checkout, "commit", "-m", "Parallel review change")
        git(checkout, "push", "origin", f"HEAD:{self.git.ref}")
        return git(checkout, "rev-parse", "HEAD")

    def emit(self, index, *, thread=None, text="", payload=None, bot=None, event=None, channel=CHANNEL, team="TTEST",
             app="AROLE"):
        raw = {"type": "message", "channel": channel, "ts": ts(index), "text": text, "user": USER}
        if thread is not None:
            raw["thread_ts"] = ts(thread)
        if payload:
            raw["metadata"] = {"event_type": payload[0], "event_payload": payload[1]}
        if bot:
            raw.update(bot_id=bot, user=self.slack.user if bot == self.slack.bot else "UBOT", app_id=app)
        self.slack.add(raw)
        wrapper = {"type": "event_callback", "api_app_id": "ATEST", "team_id": team,
                   "event_id": event or f"Ev{index}", "event": raw}
        self.worker.intake(wrapper)
        while self.worker.process() or self.worker.deliver():
            pass
        return wrapper

    def change(self, source, paths=None):
        return {"id": "test-one", "role": "Project_Lead", "base": self.base, "source": source,
                "paths": paths or [{"path": "docs/log.md", "kind": "M"}], "summary": "시험 문서 설명을 갱신했다.",
                "verification": "가상 텍스트 확인", "reviewed_for_private_data": True, "test": True}

    def connect_history(self):
        previous_version = self.scope.version
        self.scope = replace(self.scope, change_history=ChangeHistory.read({
            "channel_id": HISTORY, "channel_name": "code-history", "senders": {
                BOT: {"role": "Project_Lead", "app_id": "AROLE", "paths": ["docs/", "Agent/"]},
            },
        }))
        self.assertEqual(previous_version, self.scope.version)
        self.restart()

    def test_code_history_rejects_self_publisher_and_marks_another_role_after_confirmation(self):
        self.connect_history()
        notice = self.change(self.snapshot(["docs/log.md"]))
        own = {**notice, "role": "Records_Coordinator"}
        self.emit(1, bot="BOWN", app="ATEST", payload=(CHANGE, own), channel=HISTORY)
        self.emit(2, bot=BOT, app="ATEST", payload=(CHANGE, notice), channel=HISTORY)
        self.emit(3, bot=BOT, payload=(CHANGE, notice), channel=CHANNEL)
        metadata = {"type": "message_metadata_posted", "channel_id": HISTORY, "team_id": "TTEST",
                    "message_ts": ts(1), "bot_id": "BOWN", "app_id": "ATEST",
                    "metadata": {"event_type": CHANGE, "event_payload": own}}
        self.worker.intake({"type": "event_callback", "api_app_id": "ATEST", "team_id": "TTEST",
                            "event_id": "EvOwnMetadata", "event": metadata})
        self.assertFalse(self.worker.process())
        self.emit(4, text="회의록 등록", channel=HISTORY)
        self.assertIsNone(self.store.get("change", own["id"]))
        self.assertEqual((0, 0, 0), (self.sheets.writes, len(self.slack.reactions), self.notion.creates))
        self.sheets.fail_write = True
        self.emit(5, bot=BOT, payload=(CHANGE, notice), channel=HISTORY)
        self.assertEqual("시트 기록 대기", self.store.get("change", notice["id"])["status"])
        self.assertFalse(self.slack.reactions)
        self.emit(6, thread=5, text="재시도 test-one")
        self.assertEqual("시트 기록 대기", self.store.get("change", notice["id"])["status"])
        self.restart()
        self.emit(7, thread=5, text="재시도 test-one", channel=HISTORY)
        self.assertIn("✅", self.slack.posts[-1]["text"])
        self.assertEqual(HISTORY, self.slack.posts[-1]["channel"])
        remote = git(self.remote, "rev-parse", "codex/records-review")
        self.assertEqual(remote, self.store.get("change", notice["id"])["sha"])
        self.assertEqual([(HISTORY, ts(5))], self.slack.reactions)
        self.emit(8, bot=BOT, payload=(CHANGE, notice), channel=HISTORY)
        self.assertEqual([(HISTORY, ts(5))], self.slack.reactions)
        self.assertEqual(1, sum(row[-1] == notice["id"] for row in self.sheets.values))

    def test_previous_completed_history_remains_queryable_after_publisher_change(self):
        self.connect_history()
        origin = f"https://app.slack.com/archives/{HISTORY}/p{ts(1).replace('.', '')}"
        past = {"scope": self.scope.version, "history_scope": "previous-publishers", "channel": HISTORY,
                "thread": ts(1), "bot": "BOWN", "slack_url": origin, "pushed": True, "sha": self.base,
                "completed": True, "status": "기록 완료"}
        self.store.put("change", "prior-change", past)
        with patch.object(self.git, "prepare") as prepare:
            self.emit(2, thread=1, text="재시도 prior-change", channel=HISTORY)
            self.assertIn("기록 완료", self.slack.posts[-1]["text"])
            self.emit(3, text="상태 prior-change", channel=HISTORY)
            self.assertIn(origin, self.slack.posts[-1]["text"])
            prepare.assert_not_called()
        self.assertEqual(past, self.store.get("change", "prior-change"))
        self.assertEqual((0, []), (self.sheets.writes, self.slack.reactions))

    def test_history_accepts_metadata_event_and_keeps_receipt_on_missing_reaction_scope(self):
        from slack_sdk.errors import SlackApiError

        self.emit(1, text="회의록 기존 회의")
        meeting = self.store.get("meeting", ts(1))
        self.connect_history()
        self.assertEqual(meeting, self.store.get("meeting", ts(1)))
        data = self.change(self.snapshot(["docs/log.md"]))
        wire = {"event_type": CHANGE, "event_payload": data}
        self.slack.add({"ts": ts(2), "channel": HISTORY, "bot_id": BOT, "app_id": "AROLE", "metadata": wire})
        message = {"type": "message_metadata_posted", "channel_id": HISTORY, "team_id": "TTEST",
                   "message_ts": ts(2), "bot_id": BOT, "app_id": "AROLE", "metadata": wire}
        self.worker.intake({"type": "event_callback", "api_app_id": "ATEST", "team_id": "TTEST",
                            "event_id": "Ev2", "event": message})
        class Response(dict):
            status_code = 200

        with patch.object(self.slack, "mark_complete", side_effect=SlackApiError("denied", Response(error="missing_scope"))):
            while self.worker.process() or self.worker.deliver():
                pass
        self.assertEqual("기록 완료", self.store.get("change", data["id"])["status"])
        self.assertIn("✅", self.slack.posts[-1]["text"])
        key, receipt = next((key, reply) for key, reply in self.store.states("reply") if reply.get("mark_ts"))
        self.assertFalse(receipt.get("reaction_done"))
        receipt["next"] = 0
        self.store.put("reply", key, receipt)
        self.restart()
        self.assertTrue(self.worker.deliver())
        self.assertEqual([(HISTORY, ts(2))], self.slack.reactions)
        self.assertEqual(1, self.sheets.writes)
        self.assertEqual(1, sum("✅" in row["text"] for row in self.slack.posts))
        self.emit(3, thread=1, text="회의록 상태")
        self.assertIn(meeting["url"], self.slack.posts[-1]["text"])

    def test_history_invalid_notice_replies_once_across_message_and_metadata_events(self):
        self.connect_history()
        data = {**self.change(self.base), "paths": []}
        wire = {"event_type": CHANGE, "event_payload": data}
        with patch.object(self.git, "prepare") as prepare:
            self.emit(1, bot=BOT, app="AROLE", payload=(CHANGE, data), channel=HISTORY)
            self.restart()
            event = {"type": "message_metadata_posted", "channel_id": HISTORY, "team_id": "TTEST",
                     "message_ts": ts(1), "bot_id": BOT, "app_id": "AROLE", "metadata": wire}
            self.worker.intake({"type": "event_callback", "api_app_id": "ATEST", "team_id": "TTEST",
                                "event_id": "EvMetadataNotice", "event": event})
            while self.worker.process() or self.worker.deliver():
                pass
            prepare.assert_not_called()
        self.assertEqual(0, self.sheets.writes)
        self.assertIsNone(self.store.get("change", data["id"]))
        self.assertEqual(1, len(self.slack.posts))
        self.assertIn("변경 경로를 1~40개", self.slack.posts[0]["text"])

    def test_git_sheet_reply_duplicates_and_shared_index(self):
        source = self.snapshot(["docs/log.md"])
        (self.shared / "docs/other.md").write_text("staged independent\n", encoding="utf-8")
        git(self.shared, "add", "docs/other.md")
        (self.shared / "notes.txt").write_text("untracked independent", encoding="utf-8")
        before = git(self.shared, "status", "--porcelain")
        metadata = self.change(source)
        event = self.emit(1, payload=(CHANGE, metadata), bot=BOT)
        self.worker.intake(event)
        self.assertFalse(self.worker.process())
        self.emit(2, payload=(CHANGE, metadata), bot=BOT)
        state = self.store.get("change", "test-one")
        self.assertEqual("기록 완료", state["status"])
        self.assertEqual(2, state["row"])
        self.assertEqual(state["sha"], git(self.remote, "rev-parse", "codex/records-review"))
        self.assertEqual(self.base, git(self.remote, "rev-parse", "main"))
        self.assertEqual("docs/log.md", git(self.remote, "diff", "--name-only", self.base, state["sha"]))
        self.assertEqual(before, git(self.shared, "status", "--porcelain"))
        self.assertEqual(1, self.sheets.writes)
        self.assertEqual(ts(1), self.slack.posts[0]["thread_ts"])
        self.assertIn("[시험]", self.sheets.values[1][2])
        self.assertIn("기록 완료", self.slack.posts[0]["text"])
        self.emit(3, payload=(CHANGE, {**metadata, "summary": "다른 변경 버전"}), bot=BOT)
        self.assertIn("다른 변경 버전", self.slack.posts[-1]["text"])

    def test_wrong_workspace_unregistered_self_and_tracked_exclusion(self):
        source = self.snapshot(["Project/tracked.md"])
        data = self.change(source, [{"path": "Project/tracked.md", "kind": "M"}])
        self.emit(1, bot="BAD", payload=(CHANGE, data))
        self.emit(2, bot=self.slack.bot, payload=(CHANGE, data))
        self.emit(3, bot=BOT, payload=(CHANGE, data), team="TOTHER")
        self.emit(4, bot=BOT, payload=(CHANGE, data), channel="COTHER")
        self.emit(5, bot=BOT, text="일반 봇 대화")
        self.assertFalse(self.slack.posts)
        self.emit(6, bot=BOT, payload=(CHANGE, data))
        self.assertIn("제외", self.slack.posts[-1]["text"])
        self.assertEqual(0, self.sheets.writes)

    def test_mixed_snapshot_and_later_same_file_edit(self):
        source = self.snapshot(["docs/log.md", "docs/other.md"])
        self.emit(1, bot=BOT, payload=(CHANGE, self.change(source)))
        self.assertIn("다른 작업을 분리", self.slack.posts[-1]["text"])
        git(self.shared, "reset", "--hard", self.base)
        source = self.snapshot(["docs/log.md"])
        (self.shared / "docs/log.md").write_text("unrelated staged work", encoding="utf-8")
        git(self.shared, "add", "docs/log.md")
        path = self.shared / "docs/log.md"
        path.write_bytes(b"base\nupdated for test\n")
        self.emit(2, bot=BOT, payload=(CHANGE, {**self.change(source), "id": "test-two"}))
        self.assertIn("스테이징에 다른 작업", self.slack.posts[-1]["text"])
        git(self.shared, "reset", "HEAD", "--", "docs/log.md")
        path.write_text("new content after notice", encoding="utf-8")
        self.emit(3, bot=BOT, payload=(CHANGE, {**self.change(source), "id": "test-three"}))
        self.assertIn("같은 파일이 통지 원본과 다릅니다", self.slack.posts[-1]["text"])
        self.assertEqual(0, self.sheets.writes)

    def test_merged_checkout_accepts_exact_common_tree_but_rejects_other_staged_content(self):
        path = self.shared / "docs/log.md"
        git(self.shared, "switch", "-c", "review-fixture")
        common = self.snapshot(["docs/log.md"])
        git(self.shared, "switch", "main")
        git(self.shared, "merge", "--no-ff", "--no-edit", "review-fixture")
        main = git(self.shared, "rev-parse", "HEAD")
        git(self.shared, "switch", "review-fixture")
        self.base = self.snapshot(["docs/log.md"])
        git(self.shared, "push", str(self.remote), f"HEAD:refs/heads/{self.scope.review_branch}")
        source = self.snapshot(["docs/log.md"])
        wanted = path.read_bytes()
        git(self.shared, "switch", "main")
        self.assertEqual(common, git(self.shared, "merge-base", main, self.base))
        self.assertEqual(git(self.shared, "rev-parse", common + "^{tree}"), git(self.shared, "rev-parse", "HEAD^{tree}"))
        notice = self.change(source)

        git(self.shared, "switch", "-c", "nonmatching-tree")
        self.snapshot(["docs/other.md"])
        path.write_bytes(wanted)
        self.emit(1, bot=BOT, payload=(CHANGE, {**notice, "id": "different-tree"}))
        self.assertIn("스테이징에 다른 작업", self.slack.posts[-1]["text"])

        git(self.shared, "switch", "main")
        path.write_bytes(b"intentionally staged\n")
        git(self.shared, "add", "docs/log.md")
        path.write_bytes(wanted)
        self.emit(2, bot=BOT, payload=(CHANGE, {**notice, "id": "different-index"}))
        self.assertIn("스테이징에 다른 작업", self.slack.posts[-1]["text"])
        git(self.shared, "restore", "--staged", "--", "docs/log.md")
        before = git(self.shared, "ls-files", "--stage")
        self.emit(3, bot=BOT, payload=(CHANGE, notice))
        state = self.store.get("change", notice["id"])
        self.assertEqual("기록 완료", state["status"])
        self.assertEqual(state["sha"], git(self.remote, "rev-parse", self.scope.review_branch))
        self.assertEqual(before, git(self.shared, "ls-files", "--stage"))
        self.assertEqual(main, git(self.shared, "rev-parse", "main"))

    def test_sensitive_version_and_same_thread_approval(self):
        source = self.snapshot(["Agent/main.py"])
        self.emit(1, bot=BOT, payload=(CHANGE, self.change(source, [{"path": "Agent/main.py", "kind": "M"}])))
        state = self.store.get("change", "test-one")
        self.assertEqual("승인 대기", state["status"])
        self.assertIn("Agent/main.py (M)", self.slack.posts[-1]["text"])
        self.emit(2, thread=1, text="승인 test-one " + "0" * 24)
        self.emit(3, text="승인 test-one " + state["approval"])
        self.assertEqual(0, self.sheets.writes)
        self.emit(4, thread=1, text="승인 test-one " + state["approval"])
        self.assertEqual("기록 완료", self.store.get("change", "test-one")["status"])

    def test_unchanged_target_keeps_approval_when_review_branch_advances(self):
        self.connect_history()
        git(self.shared, "push", str(self.remote), f"{self.base}:{self.git.ref}")
        notice = self.change(self.snapshot(["Agent/main.py"]), [{"path": "Agent/main.py", "kind": "M"}])
        self.emit(1, bot=BOT, payload=(CHANGE, notice), channel=HISTORY)
        approval = self.store.get("change", notice["id"])["approval"]
        parallel = self.advance_review("docs/other.md")

        self.emit(2, thread=1, text=f"승인 test-one {approval}", channel=HISTORY)

        state = self.store.get("change", notice["id"])
        self.assertEqual(("기록 완료", approval), (state["status"], state["git_approval"]))
        self.assertEqual(parallel, git(self.remote, "rev-parse", state["sha"] + "^"))
        self.assertEqual("Agent/main.py", git(self.remote, "diff", "--name-only", parallel, state["sha"]))
        self.assertEqual(1, sum("[승인 대기건]" in post["text"] for post in self.slack.posts))
        self.assertEqual(1, self.sheets.writes)

    def test_accepted_approval_survives_push_race_and_restart(self):
        notice = self.change(self.snapshot(["Agent/main.py"]), [{"path": "Agent/main.py", "kind": "M"}])
        self.emit(1, bot=BOT, payload=(CHANGE, notice))
        approval = self.store.get("change", notice["id"])["approval"]
        push = self.git.push

        def concurrent_push(*args):
            self.advance_review("docs/other.md")
            push(*args)

        with patch.object(self.git, "push", side_effect=concurrent_push):
            self.emit(2, thread=1, text=f"승인 test-one {approval}")
        pending = self.store.get("change", notice["id"])
        self.assertEqual(("Git 기록 대기", approval), (pending["status"], pending["git_approval"]))
        self.assertEqual(0, self.sheets.writes)
        parallel = git(self.remote, "rev-parse", self.git.ref)

        self.restart()
        self.emit(3, thread=1, text="재시도 test-one")

        state = self.store.get("change", notice["id"])
        self.assertEqual("기록 완료", state["status"])
        self.assertEqual(parallel, git(self.remote, "rev-parse", state["sha"] + "^"))
        self.assertEqual(1, sum("[승인 대기건]" in post["text"] for post in self.slack.posts))
        self.assertEqual(1, self.sheets.writes)

    def test_approval_reply_survives_a_review_fetch_race(self):
        notice = self.change(self.snapshot(["Agent/main.py"]), [{"path": "Agent/main.py", "kind": "M"}])
        self.emit(1, bot=BOT, payload=(CHANGE, notice))
        approval = self.store.get("change", notice["id"])["approval"]
        git_run = self.git.run

        def run_with_advance(work, *args, **kwargs):
            if args == ("fetch", "--no-tags", self.git.remote, self.git.ref):
                # A ref lookup and its fetch now see different revisions.
                self.advance_review("docs/other.md")
            return git_run(work, *args, **kwargs)

        git(self.shared, "push", str(self.remote), f"{self.base}:{self.git.ref}")
        with patch.object(self.git, "run", side_effect=run_with_advance):
            self.emit(2, thread=1, text=f"승인 test-one {approval}")
        pending = self.store.get("change", notice["id"])
        self.assertEqual(("Git 기록 대기", approval), (pending["status"], pending["git_approval"]))
        self.assertEqual(0, self.sheets.writes)

        self.restart()
        self.emit(3, thread=1, text="재시도 test-one")
        self.assertEqual("기록 완료", self.store.get("change", notice["id"])["status"])
        self.assertEqual(1, sum("[승인 대기건]" in post["text"] for post in self.slack.posts))
        self.assertEqual(1, self.sheets.writes)

    def test_changed_target_needs_a_revised_notice_and_new_approval(self):
        self.connect_history()
        path = "Agent/main.py"
        paths = [{"path": path, "kind": "M"}]
        original = self.change(self.snapshot([path]), paths)
        self.emit(1, bot=BOT, payload=(CHANGE, original), channel=HISTORY)
        original_code = self.store.get("change", original["id"])["approval"]
        parallel = self.advance_review(path)

        self.emit(2, thread=1, text=f"승인 test-one {original_code}", channel=HISTORY)
        self.assertEqual("확인 필요", self.store.get("change", original["id"])["status"])
        self.assertIn("재통지", self.slack.posts[-1]["text"])
        self.assertEqual(parallel, git(self.remote, "rev-parse", self.git.ref))
        self.assertEqual(0, self.sheets.writes)

        git(self.shared, "fetch", str(self.remote), self.git.ref)
        git(self.shared, "switch", "-c", "revised-notice", parallel)
        revised = {**self.change(self.snapshot([path]), paths), "id": "test-revised", "base": parallel}
        self.emit(3, bot=BOT, payload=(CHANGE, revised), channel=HISTORY)
        revised_code = self.store.get("change", revised["id"])["approval"]
        self.assertNotEqual(original_code, revised_code)

        self.emit(4, thread=3, text=f"승인 test-revised {original_code}", channel=HISTORY)
        self.assertEqual("승인 대기", self.store.get("change", revised["id"])["status"])
        self.assertEqual(0, self.sheets.writes)
        self.emit(5, thread=3, text=f"승인 test-revised {revised_code}", channel=HISTORY)
        state = self.store.get("change", revised["id"])
        self.assertEqual("기록 완료", state["status"])
        published = git(self.remote, "show", f"{state['sha']}:{path}").splitlines()
        self.assertEqual(["base", "parallel change", "updated for test"], published)
        self.assertEqual(1, self.sheets.writes)

    def test_observed_target_conflict_requires_new_notice_even_after_revert(self):
        self.connect_history()
        path = "Agent/main.py"
        notice = self.change(self.snapshot([path]), [{"path": path, "kind": "M"}])
        self.emit(1, bot=BOT, payload=(CHANGE, notice), channel=HISTORY)
        old_code = self.store.get("change", notice["id"])["approval"]
        self.advance_review(path)

        self.emit(2, thread=1, text=f"승인 test-one {old_code}", channel=HISTORY)

        conflict = self.store.get("change", notice["id"])
        self.assertEqual("확인 필요", conflict["status"])
        self.assertTrue(conflict["git_target_changed"])
        self.assertNotIn("approval", conflict)
        self.assertNotIn("git_approval", conflict)

        checkout = self.work / "other-publisher"
        git(checkout, "revert", "--no-edit", "HEAD")
        git(checkout, "push", "origin", f"HEAD:{self.git.ref}")
        restored = git(checkout, "rev-parse", "HEAD")
        self.restart()

        self.emit(3, thread=1, text="재시도 test-one", channel=HISTORY)
        self.emit(4, thread=1, text=f"승인 test-one {old_code}", channel=HISTORY)

        self.assertEqual(restored, git(self.remote, "rev-parse", self.git.ref))
        self.assertEqual(0, self.sheets.writes)
        self.assertIn("재통지", self.slack.posts[-1]["text"])

    def test_legacy_pending_code_is_accepted_at_its_original_tip(self):
        notice = self.change(self.snapshot(["Agent/main.py"]), [{"path": "Agent/main.py", "kind": "M"}])
        self.emit(1, bot=BOT, payload=(CHANGE, notice))
        state = self.store.get("change", notice["id"])
        current_code = state["approval"]
        state["approval"] = digest([state["version"], self.git.ref, self.base])[:24]
        self.assertNotEqual(current_code, state["approval"])
        self.store.put("change", notice["id"], state)
        self.restart()

        self.emit(2, thread=1, text=f"승인 test-one {state['approval']}")

        state = self.store.get("change", notice["id"])
        self.assertEqual(("기록 완료", current_code), (state["status"], state["git_approval"]))
        self.assertEqual(self.base, state["git_approval_legacy_parent"])
        self.assertEqual(1, self.sheets.writes)

    def test_legacy_approval_preserves_original_parent_across_unrelated_retry(self):
        notice = self.change(self.snapshot(["Agent/main.py"]), [{"path": "Agent/main.py", "kind": "M"}])
        self.emit(1, bot=BOT, payload=(CHANGE, notice))
        state = self.store.get("change", notice["id"])
        current_code = state["approval"]
        legacy = digest([state["version"], self.git.ref, self.base])[:24]
        state["approval"] = legacy
        self.store.put("change", notice["id"], state)

        with patch.object(self.git, "push", side_effect=GitError("temporary push error")):
            self.emit(2, thread=1, text=f"승인 test-one {legacy}")
        migrated = self.store.get("change", notice["id"])
        self.assertEqual((legacy, current_code, self.base),
                         (migrated["approval"], migrated["git_approval"], migrated["git_approval_legacy_parent"]))
        parallel = self.advance_review("docs/other.md")
        self.restart()
        self.emit(3, thread=1, text=f"승인 test-one {legacy}")

        completed = self.store.get("change", notice["id"])
        self.assertEqual(("기록 완료", legacy, current_code, self.base),
                         (completed["status"], completed["approval"], completed["git_approval"],
                          completed["git_approval_legacy_parent"]))
        self.assertEqual(parallel, git(self.remote, "rev-parse", completed["sha"] + "^"))
        self.assertEqual(1, self.sheets.writes)

    def test_migrated_legacy_approval_expires_if_target_changed_between_parents(self):
        path = "Agent/main.py"
        notice = self.change(self.snapshot([path]), [{"path": path, "kind": "M"}])
        self.emit(1, bot=BOT, payload=(CHANGE, notice))
        state = self.store.get("change", notice["id"])
        state["approval"] = digest([state["version"], self.git.ref, self.base])[:24]
        self.store.put("change", notice["id"], state)
        with patch.object(self.git, "push", side_effect=GitError("temporary push error")):
            self.emit(2, thread=1, text=f"승인 test-one {state['approval']}")
        self.advance_review(path)
        checkout = self.work / "other-publisher"
        git(checkout, "revert", "--no-edit", "HEAD")
        git(checkout, "push", "origin", f"HEAD:{self.git.ref}")
        restored = git(checkout, "rev-parse", "HEAD")

        self.emit(3, thread=1, text="재시도 test-one")

        conflict = self.store.get("change", notice["id"])
        self.assertTrue(conflict["git_target_changed"])
        self.assertNotIn("git_approval_legacy_parent", conflict)
        self.assertNotIn("git_approval", conflict)
        self.assertNotIn("approval", conflict)
        self.assertEqual(restored, git(self.remote, "rev-parse", self.git.ref))
        self.assertEqual(0, self.sheets.writes)

    def test_approved_deletion_publishes_only_deleted_path(self):
        git(self.shared, "rm", "docs/log.md")
        git(self.shared, "commit", "-m", "Test deletion")
        source = git(self.shared, "rev-parse", "HEAD")
        self.emit(1, bot=BOT, payload=(CHANGE, self.change(source, [{"path": "docs/log.md", "kind": "D"}])))
        approval = self.store.get("change", "test-one")["approval"]
        self.emit(2, thread=1, text=f"승인 test-one {approval}")
        state = self.store.get("change", "test-one")
        self.assertEqual("기록 완료", state["status"])
        self.assertEqual("D\tdocs/log.md", git(self.remote, "diff", "--name-status", self.base, state["sha"]))

    def test_git_success_sheet_failure_and_lost_response_restart(self):
        source = self.snapshot(["docs/log.md"])
        self.sheets.fail_get = 1
        self.emit(1, bot=BOT, payload=(CHANGE, self.change(source)))
        first = self.store.get("change", "test-one")
        self.assertEqual("시트 기록 대기", first["status"])
        self.assertEqual(first["sha"], git(self.remote, "rev-parse", "codex/records-review"))
        self.restart()
        self.sheets.lose_write = True
        self.emit(2, thread=1, text="재시도 test-one")
        self.assertEqual("시트 기록 대기", self.store.get("change", "test-one")["status"])
        self.restart()
        self.emit(3, thread=1, text="재시도 test-one")
        self.assertEqual("기록 완료", self.store.get("change", "test-one")["status"])
        self.assertEqual(1, self.sheets.writes)
        self.assertEqual(first["sha"], git(self.remote, "rev-parse", "codex/records-review"))

    def test_lost_git_checkpoint_and_slack_post_reconcile(self):
        source = self.snapshot(["docs/log.md"])
        data = self.change(source)
        original = self.git.publish

        def lose_push(*args):
            self.git.publish = original
            original(*args)
            raise RuntimeError("Git response lost")

        self.git.publish = lose_push
        self.emit(1, bot=BOT, payload=(CHANGE, data))
        initial = git(self.remote, "rev-parse", "codex/records-review")
        self.assertEqual("Git 기록 대기", self.store.get("change", "test-one")["status"])
        self.restart()
        self.slack.lose_reply = True
        self.emit(2, thread=1, text="재시도 test-one")
        for key, entry in self.store.states("reply"):
            if entry.get("attempted") and not entry.get("sent"):
                entry["next"] = 0
                self.store.put("reply", key, entry)
        self.assertTrue(self.worker.deliver())
        self.assertEqual(initial, self.store.get("change", "test-one")["sha"])
        self.assertEqual(1, self.sheets.writes)
        self.assertEqual(1, sum("기록 완료" in row["text"] for row in self.slack.posts))

    def test_unverified_git_sha_never_completes_until_confirmed(self):
        source = self.snapshot(["docs/log.md"])
        confirm = self.git.confirm
        with patch.object(self.git, "confirm", side_effect=GitError("Git confirmation unavailable")) as unavailable:
            self.emit(1, bot=BOT, payload=(CHANGE, self.change(source)))
            remote_sha = git(self.remote, "rev-parse", "codex/records-review")
            state = self.store.get("change", "test-one")
            self.assertEqual("Git 기록 대기", state["status"])
            self.assertNotIn("sha", state)
            # Prior versions could persist a SHA and completion before confirming the remote.
            state.update(sha=remote_sha, completed=True, status="기록 완료")
            self.store.put("change", "test-one", state)
            self.restart()
            self.emit(2, thread=1, text="상태 test-one")
            self.assertIn("Git 기록 대기", self.slack.posts[-1]["text"])
            self.emit(3, thread=1, text="재시도 test-one")
            self.assertEqual(0, self.sheets.writes)
            self.assertEqual(2, unavailable.call_count)
            self.assertFalse(any("기록 완료" in post["text"] for post in self.slack.posts))
        with patch.object(self.git, "confirm", wraps=confirm) as confirmed:
            self.emit(4, thread=1, text="재시도 test-one")
        confirmed.assert_called_once_with(remote_sha)
        recorded = self.store.get("change", "test-one")
        self.assertEqual(("기록 완료", remote_sha, 1), (recorded["status"], recorded["sha"], self.sheets.writes))

    def test_reserved_sheet_row_survives_second_change(self):
        source = self.snapshot(["docs/log.md"])
        self.sheets.fail_write = True
        self.emit(1, bot=BOT, payload=(CHANGE, self.change(source)))
        self.assertEqual(2, self.store.get("change", "test-one")["row"])
        git(self.shared, "switch", "--detach", self.base)
        second = self.snapshot(["docs/other.md"])
        metadata = self.change(second, [{"path": "docs/other.md", "kind": "M"}])
        self.emit(2, bot=BOT, payload=(CHANGE, {**metadata, "id": "test-two"}))
        self.assertEqual(3, self.store.get("change", "test-two")["row"])
        self.emit(3, thread=1, text="재시도 test-one")
        self.assertEqual(["test-one", "test-two"], [row[5] for row in self.sheets.values[1:]])

    def test_three_long_meetings_and_same_page_decisions(self):
        for trial in range(3):
            start = 100 + trial * 100
            names = ("일정 우선순위", "권한 승인 범위", "문서 검토 방식")
            agenda = names[trial]
            self.emit(start, text=f"회의록 [시험] {agenda}")
            source = "사전 검토에서 데이터 누락을 발견했고 확인 절차를 늘리는 데 2일이 필요하다. " * 120
            disagreement = "일정 유지 측은 새로운 승인 없이 병행 검토를 진행하길 원한다. " * 90
            self.emit(start + 1, thread=start, text=f"의견과 근거 · {source}", bot=BOT)
            self.emit(start + 2, thread=start, text=f"주요 이견 · {disagreement}")
            self.emit(start + 3, thread=start, text="후속 작업 · 검토 담당 Project_Lead, 기한 2026-12-03")
            question = f"{agenda}의 검토 기한을 확정할까요?"
            self.emit(start + 4, thread=start, text=question, bot=BOT,
                      payload=(QUESTION, {"id": "schedule", "question": question}))
            key = f"RC-{CHANNEL}-{ts(start)}"
            page = self.notion.pages[key]
            self.assertIn(f"미결 사항\n• {question}", page[3])
            self.assertIn("확정 결정\n미정", page[3])
            self.assertIn(source.strip(), page[3])
            self.assertIn(disagreement.strip(), page[3])
            self.assertIn("2026-12-03", page[3])
            self.emit(start + 5, thread=start, text="확정합니다. 첫 검토 기한은 12월 3일입니다.")
            self.emit(start + 6, thread=start, text="결정 schedule 확정합니다. 기한을 12월 4일로 변경합니다.")
            updated = self.notion.pages[key]
            self.assertEqual(page[:3], updated[:3])
            self.assertIn(f"확정 결정\n• {question} · 확정합니다. 기한을 12월 4일로 변경합니다.", updated[3])
            self.assertIn(f"결정 변경 이력\n• {question} · 확정 · 확정합니다. 첫 검토 기한은 12월 3일입니다.", updated[3])
        self.assertEqual(3, self.notion.creates)

    def test_notion_lost_create_response_reconciles_existing_page(self):
        self.notion.lose_create = True
        self.emit(1, text="회의록 [시험] Notion 응답 끊김")
        self.restart()
        self.emit(2, thread=1, text="회의록 재시도")
        self.assertFalse(self.store.get("meeting", ts(1))["pending"])
        self.assertEqual(1, self.notion.creates)
        self.assertEqual(0, self.notion.updates)

    def test_deleted_question_cannot_confirm_from_saved_state(self):
        self.emit(1, text="회의록 [시험] 질문 원문 대조")
        question = "시험 기한을 언제로 정할까요?"
        self.emit(2, thread=1, text=question, bot=BOT,
                  payload=(QUESTION, {"id": "schedule", "question": question, "thread_ts": ts(1)}))
        rows = self.slack.messages[ts(1)]
        rows[:] = [message for message in rows if message["ts"] != ts(2)]
        previous = self.notion.updates
        self.emit(3, thread=1, text="결정 schedule 확정합니다. 12월 3일입니다.")
        self.assertIn("결정 질문 원문을 다시 확인", self.slack.posts[-1]["text"])
        self.assertEqual(previous, self.notion.updates)
        self.assertEqual({}, self.store.get("meeting", ts(1))["decisions"])

    def test_edited_answer_is_rechecked_after_classification(self):
        self.emit(1, text="회의록 [시험] 답변 원문 대조")
        question = "시험 기한을 언제로 정할까요?"
        self.emit(2, thread=1, text=question, bot=BOT,
                  payload=(QUESTION, {"id": "schedule", "question": question}))

        def classify(_question, reply):
            raw = next(message for message in self.slack.messages[ts(1)] if message["ts"] == ts(3))
            raw["text"] = "보류합니다."
            return {"state": "confirmed", "quote": reply}

        previous = self.notion.updates
        with patch.object(self.model, "decision", side_effect=classify):
            self.emit(3, thread=1, text="확정합니다. 12월 3일입니다.")
        self.assertIn("사용자 답변 원문을 다시 확인", self.slack.posts[-1]["text"])
        self.assertEqual(previous, self.notion.updates)
        self.assertEqual({}, self.store.get("meeting", ts(1))["decisions"])

    def test_lost_notion_update_preserves_latest_decision(self):
        self.emit(1, text="회의록 [시험] 갱신 응답 끊김")
        question = "시험 기한을 언제로 정할까요?"
        self.emit(2, thread=1, text=question, bot=BOT,
                  payload=(QUESTION, {"id": "schedule", "question": question, "thread_ts": ts(1)}))
        self.notion.lose_update = True
        self.emit(3, thread=1, text="확정합니다. 12월 3일입니다.")
        key = f"RC-{CHANNEL}-{ts(1)}"
        original = self.notion.pages[key]
        self.assertTrue(self.store.get("meeting", ts(1))["pending"])
        self.restart()
        self.emit(4, thread=1, text="결정 schedule 확정합니다. 12월 4일입니다.")
        final = self.notion.pages[key]
        self.assertEqual(original[:3], final[:3])
        self.assertIn(f"확정 결정\n• {question} · 확정합니다. 12월 4일입니다.", final[3])
        self.assertIn(f"결정 변경 이력\n• {question} · 확정 · 확정합니다. 12월 3일입니다.", final[3])
        self.assertFalse(self.store.get("meeting", ts(1))["pending"])

    def test_slack_metadata_socket_event_uses_original_thread(self):
        source = self.snapshot(["docs/log.md"])
        self.emit(1, text="변경 시험")
        raw = {"ts": ts(2), "thread_ts": ts(1), "text": "[시험] 변경 통지", "bot_id": BOT, "app_id": "AROLE",
               "metadata": {"event_type": CHANGE, "event_payload": {**self.change(source), "thread_ts": ts(1)}}}
        self.slack.add(raw)
        event = {"type": "message_metadata_posted", "channel_id": CHANNEL, "team_id": "TTEST",
                 "message_ts": ts(2), "metadata": raw["metadata"], "bot_id": BOT, "app_id": "AROLE"}
        self.worker.intake({"type": "event_callback", "api_app_id": "ATEST", "team_id": "TTEST",
                            "event_id": "Ev2", "event": event})
        while self.worker.process() or self.worker.deliver():
            pass
        self.assertEqual(ts(1), self.store.get("change", "test-one")["thread"])
        self.assertIn("기록 완료", self.slack.posts[-1]["text"])


class NotionContractTests(unittest.TestCase):
    def test_first_home_approval_waits_for_legacy_decisions_and_role_submissions(self):
        from Agent.Common.meeting_documents import MeetingDocuments
        config = tomllib.loads((FOLDER / "settings.example.toml").read_text(encoding="utf-8"))
        config["records"].update(approved=True, meeting_data_source_id="0"*31 + "2")
        scope = Scope.read(config)
        with TemporaryDirectory() as directory:
            store = Store(Path(directory) / "records.sqlite3")
            docs = MeetingDocuments(Path(directory) / "documents.sqlite3")
            store.receive("pending", scope.version, {"lead_record": {"thread_ts": ts(1)}})
            with self.assertRaises(Review):
                approve_catalog(scope, store, docs.path, scope.meeting_data_source_id)
            self.assertIsNone(store.get("catalog_approval", "meetings"))
            require_catalog(replace(scope, meeting_data_source_id=None), store)
            store.finish("pending")
            submission = docs.submit(scope.slack["team_id"], "CDEMO", ts(1), ts(2), "Project_Coach", "test", {})
            with self.assertRaises(Review):
                approve_catalog(scope, store, docs.path, scope.meeting_data_source_id)
            self.assertIsNone(store.get("catalog_approval", "meetings"))
            with docs.db() as db:
                db.execute("UPDATE submissions SET state='saved' WHERE id=?", (submission,))
            approve_catalog(scope, store, docs.path, scope.meeting_data_source_id)
            require_catalog(scope, Store(store.path))

    def test_recover_existing_page_append_retries_only_the_missing_original_block(self):
        import json
        from Agent.Common.meeting_documents import MeetingDocuments, save_section
        config = tomllib.loads((FOLDER / "settings.example.toml").read_text(encoding="utf-8"))
        config["records"].update(approved=True, meeting_data_source_id="0"*31 + "2")
        scope = Scope.read(config)
        channel, thread = "CDEMO", ts(1)
        key, source = f"RC-{channel}-{thread}", permalink(channel, thread)
        footer = "\n\n회의 원문\n" + source
        title = "원본 검토 — 회의 자료와 회의록"
        decision, paper = "핵심 요약\nA" + footer, title + footer
        entry = {"role": "Project_Coach", "heading": "검토", "body": "근거 자료"}
        role_body = "Project_Coach · 검토\n근거 자료"

        for lane in ("decision", "paper", "role_section"):
            for applied in (False, True):
                with self.subTest(lane=lane, applied=applied), TemporaryDirectory() as directory:
                    store = Store(Path(directory) / "records.sqlite3")
                    docs = MeetingDocuments(Path(directory) / "documents.sqlite3")
                    approve_catalog(scope, store, docs.path, scope.meeting_data_source_id)
                    store.put("meeting_original", source, {"page": "page", "catalog": scope.meeting_data_source_id})
                    api = Notion(scope.notion_parent, "example", scope.meeting_data_source_id)
                    api.catalog_store = store
                    saved = {"id": "page", "url": "page-url", "parent": {"type": "data_source_id",
                             "data_source_id": scope.meeting_data_source_id}, "properties": {"원본 URL": {"url": source}}}
                    blocks = ["사람이 작성한 앞선 결과"]
                    if lane != "decision" or applied:
                        blocks.append(decision)
                    if lane != "paper" or applied:
                        blocks.append(paper)
                    if lane == "role_section" and applied:
                        blocks.append(role_body)
                    def children(_):
                        return [{"id": str(n), "type": "paragraph", "paragraph": {"rich_text": [{"plain_text": text}]}}
                                for n, text in enumerate(blocks)]
                    def request(method, path, data=None):
                        if (method, path) == ("GET", "pages/page"):
                            return saved
                        if (method, path) == ("PATCH", "blocks/page/children"):
                            rich = data["children"][0]["paragraph"]["rich_text"]
                            blocks.append("".join(span["text"]["content"] for span in rich))
                            return {}
                        self.fail((method,path))
                    api.children, api.request = children, Mock(side_effect=request)
                    state = {"page": "page", "title": title}
                    if lane == "decision":
                        state.update(adding_managed=True, content=decision)
                        store.put("lead_meeting", key, state)
                    else:
                        if lane == "paper":
                            state.update(adding_managed=True, content=paper)
                        else:
                            state.update(adding_section="opinion", entries={"opinion": entry}, written=digest(paper))
                        doc_key = (scope.slack["team_id"], channel, thread)
                        submission = docs.submit(*doc_key, ts(2), "Project_Coach", "test", {"topic": title})
                        with docs.db() as db:
                            db.execute("INSERT INTO pages VALUES(?,?,?,?)", (*doc_key, json.dumps(state)))
                            db.execute("UPDATE submissions SET state='blocked',error=? WHERE id=?",
                                       ("Notion의 회의 페이지 또는 역할 자료 생성 여부를 확인해야 합니다.", submission))
                    if not applied:
                        with self.assertRaises(Review):
                            recover_meeting(scope, store, api, docs.path, source, confirm_absent=False)
                    recover_meeting(scope, store, api, docs.path, source, confirm_absent=not applied)
                    before = len(blocks)
                    if lane == "decision":
                        state = store.get("lead_meeting", key)
                        run = lambda: save_managed_page(api, key, "결정", decision, state, lambda: None)
                    else:
                        with docs.db() as db:
                            state = json.loads(db.execute("SELECT data FROM pages").fetchone()[0])
                        self.assertEqual("pending", docs.receipt(submission)["state"])
                        if lane == "paper":
                            port = DiscussionPage(api, title, source, state)
                            run = lambda: save_managed_page(port, source, title, paper, state, lambda: None)
                        else:
                            run = lambda: save_section(api, state, "opinion", entry, lambda: None)
                    run()
                    run()
                    self.assertEqual(before + int(not applied), len(blocks))
                    self.assertEqual("page", state["page"])
                    self.assertIn("사람이 작성한 앞선 결과", blocks)
                    self.assertNotIn("retry_managed", state)
                    self.assertNotIn("retry_section", state)

    def test_catalog_change_needs_target_bound_approval_and_drained_old_work(self):
        config = tomllib.loads((FOLDER / "settings.example.toml").read_text(encoding="utf-8"))
        config["records"].update(approved=True, meeting_data_source_id="0"*31 + "2")
        scope = Scope.read(config)
        other = replace(scope, meeting_data_source_id="00000000-0000-0000-0000-000000000003")
        with TemporaryDirectory() as directory:
            store = Store(Path(directory) / "records.sqlite3")
            queue = Path(directory) / "papers.sqlite3"
            with self.assertRaises(Review):
                require_catalog(scope, store)
            approve_catalog(scope, store, queue, scope.meeting_data_source_id)
            require_catalog(scope, Store(store.path))
            store.put("meeting_original", "original", {"creating": True, "catalog": scope.meeting_data_source_id})
            with self.assertRaises(Review):
                require_catalog(other, store)
            with self.assertRaises(Review):
                require_catalog(replace(scope, meeting_data_source_id=None), store)
            with self.assertRaises(Review):
                approve_catalog(other, store, queue, other.meeting_data_source_id, scope.meeting_data_source_id)
            store.put("meeting_original", "original", {"page": "old-page", "catalog": scope.meeting_data_source_id})
            with self.assertRaises(Review):
                approve_catalog(other, store, queue, other.meeting_data_source_id)
            approve_catalog(other, store, queue, other.meeting_data_source_id, scope.meeting_data_source_id)
            require_catalog(other, store)
            self.assertEqual("old-page", store.get("meeting_original", "original")["page"])
            self.assertEqual(scope.version, other.version)

    def test_operator_absence_releases_one_source_and_wakes_its_paper_and_decision_queues(self):
        from Agent.Common.meeting_documents import MeetingDocuments
        config = tomllib.loads((FOLDER / "settings.example.toml").read_text(encoding="utf-8"))
        config["records"].update(approved=True, meeting_data_source_id="0"*31 + "2")
        scope = Scope.read(config)
        channel, thread = "CDEMO", ts(1)
        source = permalink(channel, thread)
        key = f"RC-{channel}-{thread}"
        with TemporaryDirectory() as directory:
            store = Store(Path(directory) / "records.sqlite3")
            docs = MeetingDocuments(Path(directory) / "documents.sqlite3")
            approve_catalog(scope, store, docs.path, scope.meeting_data_source_id)
            store.receive("event", scope.version, {"lead_record": {"channel_id": channel, "thread_ts": thread}})
            store.delay("event", 10**11)
            team = scope.slack["team_id"]
            submit = docs.submit(team, channel, thread, ts(2), "Project_Coach", "test", {"topic": "review"})
            peer = docs.submit(team, channel, ts(3), ts(4), "Project_Coach", "test", {"topic": "other"})
            with docs.db() as db:
                db.execute("INSERT INTO pages VALUES(?,?,?,?)", (team,channel,thread,'{"creating":true}'))
                db.execute("UPDATE submissions SET state='blocked',error=?",
                           ("Notion의 회의 페이지 또는 역할 자료 생성 여부를 확인해야 합니다.",))
            api = Notion(scope.notion_parent, "example", scope.meeting_data_source_id)
            api.catalog_store = store
            api.locate = Mock(return_value=None)
            api.create = Mock(side_effect=Uncertain("unknown"))
            state = {}
            body = "핵심 요약\n범위\n\n회의 원문\n" + source
            with self.assertRaises(Uncertain):
                save_managed_page(api, key, "안건", body, state, lambda: None)
            with self.assertRaises(Review):
                recover_meeting(scope, store, api, docs.path, source, confirm_absent=False)
            with self.assertRaises(Review):
                recover_meeting(scope, store, api, docs.path, permalink(channel, ts(3)), confirm_absent=True)
            self.assertIsNone(store.next())
            recover_meeting(scope, store, api, docs.path, source, confirm_absent=True)
            self.assertEqual("pending", docs.receipt(submit)["state"])
            self.assertEqual("blocked", docs.receipt(peer)["state"])
            self.assertEqual("event", store.next()["id"])
            with self.assertRaises(Uncertain):
                save_managed_page(api, key, "안건", body, state, lambda: None)
            with self.assertRaises(Uncertain):
                save_managed_page(api, key, "안건", body, {}, lambda: None)
            self.assertEqual(2, api.create.call_count)
            api.locate.return_value = ("original", "page-url", None, None)
            recover_meeting(scope, store, api, docs.path, source, confirm_absent=True)
            self.assertEqual("original", store.get("meeting_original", source)["page"])
            self.assertNotIn("retry_authorized", store.get("meeting_original", source))

    def test_catalog_configuration_preserves_existing_records_scope(self):
        config = tomllib.loads((FOLDER / "settings.example.toml").read_text(encoding="utf-8"))
        previous = Scope.read(config)
        source = "00000000000000000000000000000002"
        config["records"]["meeting_data_source_id"] = source
        current = Scope.read(config)
        self.assertEqual(previous.version, current.version)
        self.assertEqual("00000000-0000-0000-0000-000000000002", current.meeting_data_source_id)
        config["records"]["meeting_data_source_id"] = config["records"]["notion_parent_id"]
        with self.assertRaises(ValueError):
            Scope.read(config)

    def test_one_home_row_for_role_documents_and_decisions_in_both_orders(self):
        parent = "00000000-0000-0000-0000-000000000001"
        catalog = "00000000-0000-0000-0000-000000000002"
        stamp = ts(1)
        source = permalink(CHANNEL, stamp)
        key = f"RC-{CHANNEL}-{stamp}"
        footer = "\n\n회의 원문\n" + source
        title = "자료 선정"
        discussion_title = "어떤 자료부터 볼까요 — 회의 자료와 회의록"
        first = "핵심 요약\n기존 범위\n\n확정 결정\nv1 · A" + footer
        second = "핵심 요약\n새 범위\n\n확정 결정\nv2 · B\n\n결정 변경 이력\nv1 · A\nv2 · B" + footer
        evidence = discussion_title + "\n\n역할별 검토 자료\n코치 의견과 자료" + footer

        def readable(block_id, value):
            for span in value["paragraph"]["rich_text"]:
                span["plain_text"] = span["text"]["content"]
            return {"id": block_id, **value}

        for location, paper_first in product((catalog, None), (False, True)):
            with self.subTest(location=location, paper_first=paper_first):
                api = Notion(parent, "example", location)
                directory = TemporaryDirectory()
                self.addCleanup(directory.cleanup)
                ledger = Path(directory.name) / "state.sqlite3"
                api.catalog_store = Store(ledger)
                api.meeting_team = "TTEST"
                pages, blocks = {}, {}
                query_visible = True
                def request(method, path, data=None):
                    if path.endswith("/query"):
                        self.assertIn({"property": "원본 URL", "url": {"equals": source}}, data["filter"]["or"])
                        return {"results": list(pages.values()) if query_visible else []}
                    if method == "POST" and path == "pages":
                        self.assertFalse(pages, "a second page was created")
                        p = data["properties"]
                        if location:
                            self.assertEqual({"type": "data_source_id", "data_source_id": catalog}, data["parent"])
                            self.assertEqual(("회의", "운영 자료", source), (p["일정 구분"]["select"]["name"],
                                             p["표시"]["select"]["name"], p["원본 URL"]["url"]))
                        else:
                            self.assertEqual({"type": "page_id", "page_id": parent}, data["parent"])
                        pages["page"] = {"id": "page", "parent": data["parent"], "properties": p, "url": "test-page"}
                        blocks["first"] = readable("first", data["children"][0])
                        raise Uncertain("created, acknowledgement lost")
                    if method == "GET" and path == "pages/page":
                        return pages["page"]
                    if path == "blocks/page/children":
                        self.assertNotIn("added", blocks, "second managed section was duplicated")
                        blocks["added"] = readable("added", data["children"][0])
                        raise Uncertain("appended, acknowledgement lost")
                    if method == "PATCH" and path.startswith("blocks/"):
                        target = path.removeprefix("blocks/")
                        self.assertIn(target, blocks)
                        blocks[target] = readable(target, data)
                        return {}
                    self.fail((method, path))

                records, papers = {}, {}
                api.request = Mock(side_effect=request)
                def children(target):
                    if target == parent:
                        return [{"id": "page", "type": "child_page", "child_page": {
                            "title": p["properties"]["title"]["title"][0]["text"]["content"]}}
                            for p in pages.values() if not location and query_visible]
                    return list(blocks.values())
                api.children = children
                paper = DiscussionPage(api, discussion_title, source, papers)
                def decision(value):
                    save_managed_page(api, key, title, value, records, lambda: None)
                def submission():
                    save_managed_page(paper, source, discussion_title, evidence, papers, lambda: None)
                actions = (submission, lambda: decision(first)) if paper_first else (lambda: decision(first), submission)
                with self.assertRaises(Uncertain):
                    actions[0]()
                query_visible = False
                api.catalog_store = Store(ledger)
                with self.assertRaises(Uncertain):
                    actions[1]()
                query_visible = True
                actions[0]()
                with self.assertRaises(Uncertain):
                    actions[1]()
                actions[1]()
                blocks["editor"] = readable("editor", paragraph("사람이 남긴 확인 사항"))
                decision(second)
                decision(second)
                submission()
                self.assertEqual("page", records["page"])
                self.assertEqual("page", papers["page"])
                self.assertEqual(evidence, paper.locate(source)[3])
                self.assertEqual(second, api.locate(key, title, "page")[3])
                self.assertEqual("사람이 남긴 확인 사항", stored_text(blocks["editor"]))
                self.assertEqual(not location, any(source in stored_text(block) for block in blocks.values()))
                self.assertEqual(3, len(blocks))
                self.assertEqual({"page": "page", "team": "TTEST", "parent": parent, "catalog": location},
                                 api.catalog_store.get("meeting_original", source))
                api.meeting_team = "TOTHER"
                with self.assertRaises(Review):
                    decision(second)

    def test_parent_mode_recovery_requires_original_workspace_location_and_one_absence_confirmation(self):
        config = tomllib.loads((FOLDER / "settings.example.toml").read_text(encoding="utf-8"))
        config["records"]["approved"] = True
        scope = Scope.read(config)
        self.assertIsNone(scope.meeting_data_source_id)
        source, key = permalink(CHANNEL, ts(1)), f"RC-{CHANNEL}-{ts(1)}"
        with TemporaryDirectory() as directory:
            store = Store(Path(directory) / "records.sqlite3")
            queue = Path(directory) / "documents.sqlite3"
            api = Notion(scope.notion_parent, "example")
            api.catalog_store, api.meeting_team = store, scope.slack["team_id"]
            api.locate = Mock(return_value=None)
            api.create = Mock(side_effect=Uncertain("unknown"))
            def create():
                save_managed_page(api, key, "범위 선택", "핵심 요약\nA\n\n회의 원문\n" + source, {}, lambda: None)
            with self.assertRaises(Uncertain):
                create()
            other = replace(scope, slack={**scope.slack, "team_id": "TOTHER"})
            with self.assertRaises(Review):
                recover_meeting(other, store, api, queue, source, confirm_absent=True)
            moved = Notion("00000000-0000-0000-0000-000000000042", "example")
            with self.assertRaises(Review):
                recover_meeting(scope, store, moved, queue, source, confirm_absent=True)
            with self.assertRaises(Review):
                recover_meeting(scope, store, api, queue, source, confirm_absent=False)
            with self.assertRaises(Uncertain):
                create()
            self.assertEqual(1, api.create.call_count)
            recover_meeting(scope, store, api, queue, source, confirm_absent=True)
            with self.assertRaises(Uncertain):
                create()
            with self.assertRaises(Uncertain):
                create()
            self.assertEqual(2, api.create.call_count)

    def test_parent_mode_reads_pre_binding_checkpoints_before_adopting_or_creating(self):
        from Agent.Common.meeting_documents import MeetingDocuments
        config = tomllib.loads((FOLDER / "settings.example.toml").read_text(encoding="utf-8"))
        config["records"]["approved"] = True
        scope = Scope.read(config)
        stamp = ts(1)
        source, key = permalink(CHANNEL, stamp), f"RC-{CHANNEL}-{stamp}"
        with TemporaryDirectory() as directory:
            store = Store(Path(directory) / "records.sqlite3")
            docs = MeetingDocuments(Path(directory) / "documents.sqlite3")
            api = Notion(scope.notion_parent, "example")
            api.catalog_store, api.meeting_team = store, scope.slack["team_id"]
            api.original_history = lambda url: historical_original(scope, store, docs.path, url)
            api.locate, api.create = Mock(return_value=None), Mock()
            body = "핵심 요약\n결정\n\n회의 원문\n" + source
            with docs.db() as db:
                db.execute("INSERT INTO pages VALUES(?,?,?,?)",
                           (api.meeting_team, CHANNEL, stamp, '{"creating":true}'))
            def save(state):
                save_managed_page(api, key, "첫 결정", body, state, lambda: None)
            with self.assertRaises(Uncertain):
                save({})
            api.create.assert_not_called()
            store.put("meeting_original", source, {})
            with docs.db() as db:
                db.execute("UPDATE pages SET data=?", ('{"page":"old-paper"}',))
            store.put("lead_meeting", key, {"page": "old-decision"})
            with self.assertRaises(Review):
                save({})
            store.put("lead_meeting", key, {})
            # The parent's listing can lag while the old role queue still has a verified id.
            api.locate.side_effect = lambda _key, _title, page=None: (
                ("old-paper", "original", "decision-block", body) if page == "old-paper" else None)
            state = {}
            save(state)
            self.assertEqual("old-paper", state["page"])
            self.assertEqual("old-paper", store.get("meeting_original", source)["page"])
            api.create.assert_not_called()

    def test_existing_original_can_move_without_changing_ids_or_adopting_an_index_row(self):
        parent = "00000000-0000-0000-0000-000000000001"
        catalog = "00000000-0000-0000-0000-000000000002"
        api = Notion(parent, "example", catalog)
        source = permalink(CHANNEL, ts(1))
        key = f"RC-{CHANNEL}-{ts(1)}"
        value = "핵심 요약\n당시 결정\n\n회의 원문\n" + source
        original = {"id": "original", "parent": {"page_id": parent}, "url": "test-page"}
        index = {"id": "index", "parent": {"data_source_id": catalog}, "url": "test-index",
                 "properties": {"원본 URL": {"url": "test-page"}}}
        rows = [index]
        old = [{"type": "child_page", "id": "original", "child_page": {"title": "예전 제목"}}]
        sections = {"original": [{"id": "main", "type": "paragraph", "paragraph": {"rich_text": [{"plain_text": value}]}}],
                    "index": [{"type": "link_to_page", "id": "link"}], parent: old}
        api.children = lambda target: sections[target]
        def get(method, path, data=None):
            if path.endswith("/query"):
                return {"results": rows}
            return {"pages/original": original, "pages/index": index}[path]
        api.request = get
        paper = DiscussionPage(api, "다른 표시 제목 — 회의 자료와 회의록", source, {})
        self.assertEqual(("original", "test-page", None, None), paper.locate(source))
        old.clear()
        original.update(parent={"type": "data_source_id", "data_source_id": catalog},
                        properties={"원본 URL": {"url": source}})
        rows.append(original)
        self.assertEqual(("original", "test-page", "main", value), api.locate(key, "예전 제목", "original"))
        self.assertEqual("original", paper.locate(source)[0])
        # Another page explicitly claiming this source cannot be silently adopted as its original.
        index["properties"]["원본 URL"]["url"] = source
        with self.assertRaises(Review):
            paper.locate(source)
    def test_saved_identity_survives_rename_and_preserves_editorial_sections(self):
        parent = "00000000-0000-0000-0000-000000000001"
        api = Notion(parent, "example")
        stamp = "1000000000.000001"
        key, source = f"RC-{CHANNEL}-{stamp}", permalink(CHANNEL, stamp)
        title, page, block = "시스템 운영 기준 개정", "saved-page", "saved-block"
        legacy = "회의록 식별자 " + key + "\n이전 결정"
        linked = "<https://app.notion.com/p/" + "a"*32 + "|검토 근거>"
        final = f"확정 결정\nv2 · 수정\n{linked}\n\n회의 원문\n{source}"
        store = {page: [
            {"id": "notes", "type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "담당자 검토와 근거"}]}},
            {"id": block, "type": "paragraph", "paragraph": {"rich_text": [{"plain_text": legacy}]}}]}
        api.children = lambda identifier: store[identifier]
        def request(method, path, data=None):
            if method == "GET":
                self.assertEqual("pages/" + page, path)
                return {"id": page, "url": "https://example.com/meeting", "parent": {"page_id": parent}}
            self.assertEqual(("PATCH", "blocks/" + block), (method, path))
            store[page][1]["paragraph"]["rich_text"] = [
                {**item, "plain_text": item["text"]["content"]} for item in data["paragraph"]["rich_text"]]
        api.request = Mock(side_effect=request)
        state = {"page": page, "written": digest(legacy)}
        for _ in range(2):
            save_managed_page(api, key, title, final, state, lambda: None)
        self.assertEqual(1, sum(args[0] == "PATCH" for args, kwargs in api.request.call_args_list))
        self.assertEqual(final, api.locate(key, title, page)[3])
        self.assertEqual("담당자 검토와 근거", store[page][0]["paragraph"]["rich_text"][0]["plain_text"])
        store[parent] = [{"id": page, "type": "child_page", "child_page": {"title": title}}]
        self.assertEqual(page, api.locate(key, title)[0])
        self.assertEqual(page, DiscussionPage(api, "참여자 검토 — 회의 자료와 회의록", source, {}).locate(source)[0])
        self.assertIsNone(api.locate("RC-CEXAMPLE-1000000000.000002", title))
        wrong = permalink(CHANNEL, ts(9))
        for body in ("참고할 다른 회의\n회의 원문\n" + source, "핵심 요약\n다른 회의\n회의 원문\n" + wrong):
            store[page][1]["paragraph"]["rich_text"] = [{"plain_text": body}]
            self.assertIsNone(api.locate(key, title))

    def test_single_worker_lock_and_release(self):
        with TemporaryDirectory(dir=FOLDER / ".runtime") as directory:
            path = Path(directory) / "worker.lock"
            with worker_lock(path), self.assertRaises(Review), worker_lock(path):
                pass
            with worker_lock(path):
                pass

    def test_create_encodes_long_page_as_one_managed_block(self):
        notion = Notion("00000000-0000-0000-0000-000000000001", "example")
        calls = []
        notion.request = lambda *args: calls.append(args)
        content = "회의록 식별자 RC-test\n" + "자료" * 2200
        notion.create("RC-test", "[시험] 내용", content)
        method, path, data = calls[0]
        self.assertEqual(("POST", "pages"), (method, path))
        self.assertEqual([paragraph(content)], data["children"])
        self.assertEqual(content, "".join(x["text"]["content"] for x in data["children"][0]["paragraph"]["rich_text"]))


class EntryTests(unittest.TestCase):
    def test_both_official_locations_use_the_same_durable_original_store(self):
        settings = tomllib.loads((FOLDER / "settings.example.toml").read_text(encoding="utf-8"))
        settings["records"]["approved"] = True
        for is_catalog in (False, True):
            if is_catalog:
                settings["records"]["meeting_data_source_id"] = "00000000000000000000000000000002"
            with self.subTest(is_catalog=is_catalog), TemporaryDirectory() as directory, patch.multiple(
                    entry, RUNTIME=Path(directory), LOG=logging.Logger("records-test"),
                    RotatingFileHandler=Mock(return_value=logging.NullHandler()),
                    read_settings=Mock(return_value=settings), Slack=Mock(), Model=Mock(), connect=Mock(),
                    require_catalog=Mock(), Sheets=Mock(), Notion=Mock(), GitRecords=Mock(), Worker=Mock(),
                    value=Mock(return_value="example")):
                self.assertEqual(0, entry.main(["serve", "--codex", "example-codex"]))
                worker_args = entry.Worker.call_args.args
                self.assertIs(worker_args[6], entry.Notion.return_value)
                self.assertIs(worker_args[6].catalog_store, worker_args[1])
                self.assertEqual(settings["slack"]["team_id"], worker_args[6].meeting_team)

    def test_meeting_mention_in_both_worker_modes_stays_out_of_official_records(self):
        for workspace_only in (True, False):
            with self.subTest(workspace_only=workspace_only), TemporaryDirectory() as directory:
                runtime = Path(directory)
                slack = Mock(user="UOWN", scope={"team_id": "TTEST", "app_id": "ATEST",
                                                "user_id": USER, "channel_id": CHANNEL})
                worker = None if workspace_only else Mock()
                if worker:
                    worker.deliver.return_value = worker.process.return_value = False
                socket = Mock(message_listeners=[], socket_mode_request_listeners=[])
                payload = {"event": {"type": "app_mention", "text": "<@UOWN> 기록 기준을 설명해 줘"}}
                frame = SimpleNamespace(type="events_api", envelope_id="Etest", payload=payload)

                def startup():
                    socket.message_listeners[0](socket, {"type": "hello", "connection_info": {"app_id": "ATEST"}}, "")
                    socket.socket_mode_request_listeners[0](socket, frame)

                socket.connect.side_effect = startup
                with (patch("slack_sdk.socket_mode.SocketModeClient", return_value=socket),
                      patch("Agent.Common.mention_meeting.MentionMeeting") as make_mentions):
                    mentions = make_mentions.return_value
                    mentions.accept.return_value = True
                    def finish_mention():
                        (runtime / "stop").touch()
                        return True
                    mentions.process_next.side_effect = finish_mention
                    connect(slack, "xapp-test", "ATEST", runtime, worker, workspace_only=workspace_only)
                mentions.accept.assert_called_once_with(payload)
                mentions.process_next.assert_called_once()
                socket.send_socket_mode_response.assert_called_once()
                if worker:
                    worker.intake.assert_not_called()

    def test_history_configuration_rejects_records_role_and_app_as_publishers(self):
        values = tomllib.loads((FOLDER / "settings.example.toml").read_text(encoding="utf-8"))
        for role, app_id in (("Records_Coordinator", "AOTHER"), ("Agent_Builder", values["slack"]["app_id"])):
            with self.subTest(role=role):
                values["change_history"] = {"channel_id": HISTORY, "channel_name": "code-history",
                                            "senders": {BOT: {"role": role, "app_id": app_id, "paths": ["docs/"]}}}
                with self.assertRaisesRegex(ValueError, "기록 담당 외"):
                    Scope.read(values)

    def test_history_binds_verified_app_ids_across_slack_display_names(self):
        history = ChangeHistory.read({
            "channel_id": HISTORY, "channel_name": "code-history",
            "senders": {BOT: {"role": "Project_Manager", "app_id": "AROLE", "paths": ["Agent/Project_Manager/"]}},
        })
        slack = object.__new__(Slack)
        slack.bot, slack.user, slack.scope = "BOWN", "UOWN", {"user_id": USER}
        profile = {"id": BOT, "app_id": "AROLE", "name": "AI_Agent", "user_id": "UROLE"}
        slack.client = Mock()
        slack.client.bots_info.return_value = {"bot": profile}
        slack.client.conversations_history.return_value = {"messages": []}
        slack.check_project = Mock()
        slack.bind_change_history(history)
        slack.check_project.assert_called_once_with(HISTORY, USER, name="code-history",
                                                     allowed={USER, "UOWN", "UROLE"}, exact=True)
        profile["app_id"] = "AOTHER"
        with self.assertRaises(Review):
            slack.bind_change_history(history)

    def test_structured_slack_model_uses_local_operations(self):
        model = Model("example-codex")
        output = ('{"type":"item.completed","item":{"type":"agent_message",'
                  '"text":"{\\"summary\\":\\"example\\"}"}}')
        with patch.object(model, "run", return_value=SimpleNamespace(returncode=0, stdout=output)) as invoke:
            self.assertEqual({"summary": "example"}, model.ask("현재 요청", {}, schema({"summary": STRING})))
        prompt = invoke.call_args.kwargs["prompt"]
        self.assertIn(OPERATIONS.read_text(encoding="utf-8-sig"), prompt)
        self.assertIn("현재 요청", prompt)

    def test_workspace_only_does_not_open_official_store_or_ports(self):
        settings = tomllib.loads((FOLDER / "settings.example.toml").read_text(encoding="utf-8"))
        settings["records"]["approved"] = True
        with TemporaryDirectory() as directory, patch.multiple(
                entry, RUNTIME=Path(directory), LOG=logging.Logger("records-test"),
                RotatingFileHandler=Mock(return_value=logging.NullHandler()),
                read_settings=Mock(return_value=settings), Slack=Mock(), Model=Mock(), connect=Mock(),
                Store=Mock(), Sheets=Mock(), Notion=Mock(), GitRecords=Mock(), value=Mock(return_value="example")):
            self.assertEqual(0, entry.main(["serve", "--workspace-only", "--codex", "example-codex"]))
            self.assertTrue(entry.connect.call_args.kwargs["workspace_only"])
            self.assertIsNone(entry.connect.call_args.args[4])
            for port in (entry.Store, entry.Sheets, entry.Notion, entry.GitRecords.return_value.check):
                port.assert_not_called()


if __name__ == "__main__":
    unittest.main()
