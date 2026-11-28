from copy import deepcopy
from pathlib import Path
import subprocess
import tempfile
import unittest

from Agent.Records_Coordinator.contracts import Review, Uncertain
from Agent.Records_Coordinator.git_records import GitRecords
from Agent.Records_Coordinator.notion import rich_text
from Agent.Records_Coordinator.role_handbook import (
    display_source, guide_card, managed_toggle, plain, sync_changed_guides,
)


class Board:
    def __init__(self):
        self.items, self.contents, self.writes = {}, {"page": []}, 0
        self.append("page", {"type": "paragraph", "paragraph": {"rich_text": rich_text("내 메모")}})
        self.append("page", {"type": "heading_2", "heading_2": {"rich_text": rich_text("정책·지침 변경 이력")}})
        self.append("page", {"type": "child_database", "child_database": {"title": "이력 보기"}})
        self.lose_response = False

    def append(self, parent, raw, after=None):
        item = deepcopy(raw)
        kind = item["type"]
        children = item[kind].pop("children", [])
        item["id"] = str(len(self.items) + 1)
        self.items[item["id"]] = item
        siblings = self.contents.setdefault(parent, [])
        index = siblings.index(after) + 1 if after else len(siblings)
        siblings.insert(index, item["id"])
        for child in children:
            self.append(item["id"], child)
        return item["id"]

    def children(self, parent):
        return [deepcopy(self.items[i]) for i in self.contents.get(parent, [])]

    def request(self, method, route, data=None):
        if route.startswith("data_sources/"):
            return {"results": [{"id": "page", "properties": {
                "역할·기준": {"title": rich_text("Project_Coach")}}}]}
        _, ident, *tail = route.split("/")
        if method == "GET":
            return self.items[ident]
        self.writes += 1
        if tail:
            after = data.get("after")
            for item in data["children"]:
                after = self.append(ident, item, after)
        else:
            self.items[ident].update(deepcopy(data))
        if self.lose_response:
            self.lose_response = False
            raise Uncertain("response lost")
        return {}


class RoleHandbookTests(unittest.TestCase):
    path = "Agent/Project_Coach/OPERATIONS.md"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.board = Board()
        self.file = self.root / self.path
        self.file.parent.mkdir(parents=True)
        self.git("init", "--quiet")
        self.git("config", "user.email", "test@example.org")
        self.git("config", "user.name", "test")
        self.first = self.commit("# 운영지침\n\n1. 첫 번째 기준\n")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.root), *args], stderr=subprocess.DEVNULL)

    def commit(self, content):
        if content is not None:
            self.file.write_text(content, encoding="utf-8")
        else:
            self.file.unlink()
        self.git("add", "-A")
        self.git("commit", "--quiet", "-m", "revision")
        return self.git("rev-parse", "HEAD").decode().strip()

    def sync(self, rev, kind="M"):
        return sync_changed_guides(self.board, "source", self.root, rev, {self.path: kind})

    def body(self):
        toggle = managed_toggle(self.board.children("page"), self.path)
        ident = self.board.contents[toggle["id"]][0]
        return self.board.items[ident]["paragraph"]["rich_text"]

    def test_update_and_replay_with_handwritten_blocks(self):
        self.sync(self.first)
        self.assertEqual([b["type"] for b in self.board.children("page")],
                         ["paragraph", "toggle", "heading_2", "child_database"])
        rev = self.commit("# 운영지침\n\n새 기준\n")
        self.file.write_text("커밋되지 않은 편집", encoding="utf-8")
        self.sync(rev)
        self.assertIn("새 기준", plain(self.body()))
        self.assertNotIn("커밋되지 않은", plain(self.body()))
        count = self.board.writes
        self.sync(self.first)
        self.sync(rev)
        self.assertEqual(count, self.board.writes)
        self.assertIn("새 기준", plain(self.body()))

    def test_delete_rename_and_lost_response(self):
        self.board.lose_response = True
        with self.assertRaises(Uncertain):
            self.sync(self.first)
        self.sync(self.first)
        self.assertEqual(self.board.writes, 1)
        new_path = "Agent/Project_Coach/SLACK.md"
        self.file.rename(self.root / new_path)
        self.git("add", "-A")
        self.git("commit", "--quiet", "-m", "rename")
        rev = self.git("rev-parse", "HEAD").decode().strip()
        sync_changed_guides(self.board, "source", self.root, rev, {self.path: "D", new_path: "A"})
        self.assertIn("삭제됨", plain(self.body()))
        self.assertIsNotNone(managed_toggle(self.board.children("page"), new_path))
        self.sync(self.first)
        self.assertIn("삭제됨", plain(self.body()))

    def test_hand_edit_is_preserved(self):
        self.sync(self.first)
        self.body()[0]["text"]["content"] = "사람이 쓴 메모"
        with self.assertRaises(Review):
            self.sync(self.commit("새 운영지침"))
        self.assertIn("사람이 쓴 메모", plain(self.body()))

    def test_whitelist_and_sanitization(self):
        for path in ("Agent/Project_Coach/settings.toml", "Agent/Project_Coach/.runtime/notes.md",
                     "Agent/Project_Coach/tests/fixtures/qa.md", ".codex/config.toml", "Project/data.md"):
            self.assertIsNone(guide_card(path))
        self.assertEqual(guide_card(".codex/agents/project_coach.toml"), "Project_Coach")
        self.assertEqual(guide_card("Agent/Common/PROJECT_WORK.md"), "공통 작성 기준")
        source = "C:\\Users\\unit\\Desktop\nhttps://app.slack.com/archives/C1234567890/p1234567890123456?limit=2"
        rev = self.commit(source)
        view = display_source(GitRecords(self.root, self.root, "codex/records-review"), rev, self.path)
        self.assertNotIn("unit", view)
        self.assertNotIn("C1234567890", view)
        self.assertNotIn("limit", view)

    def test_example_identifiers_remain_valid_placeholders(self):
        dummy = "00000000-0000-0000-0000-000000000001"
        private = "77777777-abcd-1234-abcd-123456789abc"
        example = self.file.with_name("settings.example.toml")
        example.write_text(f'data_source_id = "{dummy}"\nother = "{private}"\n', encoding="utf-8")
        rev = self.commit("운영지침")
        view = display_source(GitRecords(self.root, self.root, "codex/records-review"), rev,
                              "Agent/Project_Coach/settings.example.toml")
        self.assertIn(dummy, view)
        self.assertNotIn(private, view)
