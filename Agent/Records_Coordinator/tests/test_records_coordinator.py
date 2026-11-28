"""Exercise the full worker using real Git objects, SQLite, and simulated service ports."""

from dataclasses import replace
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
from Agent.Records_Coordinator.notion import Notion, paragraph, save_managed_page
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

    def post(self, thread, text, key, *, channel=None):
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
        self.assertIsNone(api.locate("RC-CEXAMPLE-1000000000.000002", title))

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
