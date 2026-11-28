"""Exercise destination routing, recovered writes and remote record cardinality."""

from dataclasses import replace
import json
import unittest
from unittest.mock import patch

from Agent.Common.publish_code_change import prepare_notice
from Agent.Records_Coordinator.change_history import history_row, read_private, save_notion_row
from Agent.Records_Coordinator.contracts import CHANGE, Change, ChangeHistory, Review, Uncertain
from Agent.Records_Coordinator.history_body import block, change_body, save_body, signature
from Agent.Records_Coordinator.role_handbook import managed_toggle, owned_revision
from Agent.Records_Coordinator.tests import test_records_coordinator as fixtures
from Agent.Records_Coordinator.tests.test_role_handbook import Board


class NotionHistory:
    def __init__(self):
        self.rows = []
        self.blocks = {}
        self.lose_create = False
        self.lose_append = False

    def children(self, page):
        return iter(self.blocks[page])

    def request(self, method, path, data):
        if method == "PATCH" and path.startswith("blocks/"):
            items = self.blocks[path.split("/")[1]]
            for item in data["children"]:
                items.append(dict(item, id=f"block-{len(items)}"))
            if self.lose_append:
                self.lose_append = False
                raise Uncertain("lost append")
            return {}
        if method == "PATCH" and path.startswith("pages/"):
            page = next(row for row in self.rows if row["id"] == path.split("/")[1])
            page["properties"].update(data["properties"])
            return page
        if path.endswith("/query"):
            filter_ = data["filter"]
            attr = filter_["property"]
            kind = "title" if attr == "제목" else "rich_text"
            rule, value = next(iter(filter_[kind].items()))
            found = []
            for page in self.rows:
                text = "".join(t["text"]["content"] for t in page["properties"][attr][kind])
                if (rule == "equals" and text == value) or (rule == "starts_with" and text.startswith(value)):
                    found.append(page)
            return {"results": found, "has_more": False}
        assert (method, path) == ("POST", "pages")
        page = {"id": f"page-{len(self.rows) + 1}", "properties": data["properties"]}
        self.rows.append(page)
        self.blocks[page["id"]] = []
        if self.lose_create:
            self.lose_create = False
            raise Uncertain("lost response")
        return page


class Destinations(unittest.TestCase):
    restart = fixtures.WorkerTests.restart
    snapshot = fixtures.WorkerTests.snapshot
    connect_history = fixtures.WorkerTests.connect_history
    emit = fixtures.WorkerTests.emit
    change = fixtures.WorkerTests.change

    def setUp(self):
        fixtures.WorkerTests.setUp(self)
        self.connect_history()
        self.scope = replace(self.scope, change_history=replace(self.scope.change_history,
                             notion_data_source_id="00000000-0000-0000-0000-000000000002"))
        self.sender = self.scope.change_history.senders[fixtures.BOT]
        self.notion = NotionHistory()
        self.restart()

    def prepare(self, path, **options):
        return prepare_notice(self.git, self.sender, base=self.base, source=None, paths=[path],
                              summary="역할 지침 개정", verification="검증 완료", **options)[0]

    def test_older_main_index_allows_notice_but_preserves_staged_conflicts(self):
        path = "docs/log.md"
        target = self.shared / path
        fixtures.git(self.shared, "switch", "-c", "fixture-review")
        target.write_text("기록된 이전 버전\n", encoding="utf8")
        fixtures.git(self.shared, "add", "--", path)
        fixtures.git(self.shared, "commit", "-m", "Previous review")
        self.base = fixtures.git(self.shared, "rev-parse", "HEAD")
        fixtures.git(self.shared, "push", str(self.remote), "HEAD:refs/heads/codex/records-review")
        fixtures.git(self.shared, "switch", "main")
        content = "이어서 반영할 버전\n"
        target.write_text(content, encoding="utf8")
        notice = self.prepare(path)
        self.emit(1, bot=fixtures.BOT, channel=fixtures.HISTORY, payload=(CHANGE, notice))
        self.assertTrue(self.store.get("change", notice["id"])["completed"])
        self.assertEqual("", fixtures.git(self.shared, "diff", "--cached", "--name-only"))
        target.write_text("별도 스테이징\n", encoding="utf8")
        fixtures.git(self.shared, "add", "--", path)
        target.write_text(content, encoding="utf8")
        with self.assertRaisesRegex(Review, "스테이징"):
            self.prepare(path)
        fixtures.git(self.shared, "commit", "-m", "Divergent local commit")
        with self.assertRaisesRegex(Review, "스테이징"):
            self.prepare(path)

    def test_notion_lost_response_restart_duplicate_and_daily_revision(self):
        path = self.shared / "docs/log.md"
        path.write_text("revision 1\n", encoding="utf8")
        notice = self.prepare("docs/log.md")
        self.notion.lose_create = True
        self.emit(1, bot=fixtures.BOT, channel=fixtures.HISTORY, payload=(CHANGE, notice))
        state = self.store.get("change", notice["id"])
        self.assertEqual("Notion 기록 대기", state["status"])
        self.assertEqual((1, 1, []), (len(self.notion.rows), self.sheets.writes, self.slack.reactions))
        self.restart()
        self.emit(2, thread=1, text="재시도 " + notice["id"], channel=fixtures.HISTORY)
        self.emit(3, bot=fixtures.BOT, channel=fixtures.HISTORY, payload=(CHANGE, notice))
        self.assertTrue(self.store.get("change", notice["id"])["notion_verified"])
        self.assertEqual((1, 1, 1), (len(self.notion.rows), self.sheets.writes, len(self.slack.reactions)))
        self.assertEqual("1", fixtures.git(self.remote, "rev-list", "--count", "main..codex/records-review"))
        (self.shared / "docs/other.md").write_text("revision 2\n", encoding="utf8")
        next_notice = self.prepare("docs/other.md")
        self.emit(4, bot=fixtures.BOT, channel=fixtures.HISTORY, payload=(CHANGE, next_notice))
        title = self.notion.rows[-1]["properties"]["제목"]["title"][0]["text"]["content"]
        self.assertTrue(title.endswith(" - 02"))

    def test_private_links_no_git_object_or_slack_url_and_deletion_history(self):
        path = self.shared / "docs/internal.md"
        url = "https://" + "app.notion.com/p/" + "a" * 32
        path.write_text("내부 자료 " + url + "?secret_share=example", encoding="utf8")
        with patch.object(self.git, "run", wraps=self.git.run) as calls:
            notice = self.prepare("docs/internal.md")
            self.assertFalse(any(c.args[1] in {"hash-object", "commit-tree", "write-tree", "add"}
                                 for c in calls.call_args_list))
        self.assertEqual(notice, self.prepare("docs/internal.md"))
        self.assertNotIn(url, json.dumps(notice))
        self.assertNotIn("internal.md", str(notice))
        self.emit(1, bot=fixtures.BOT, channel=fixtures.HISTORY, payload=(CHANGE, notice))
        state = self.store.get("change", notice["id"])
        self.assertTrue(state["completed"] and state["notion_verified"])
        self.assertNotIn("sha", state)
        self.assertIn(url, self.sheets.values[1][2])
        self.assertNotIn("secret_share", self.sheets.values[1][2])
        self.assertIn(url, str(self.notion.blocks))
        self.assertNotIn(url, str(self.notion.rows))
        self.assertNotIn(url, str(self.slack.posts))
        path.unlink()
        deletion = self.prepare("docs/internal.md")
        self.assertNotEqual(notice["id"], deletion["id"])
        self.assertEqual("D", read_private(self.shared, self.sender, Change.parse(deletion, self.sender))[0]["kind"])
        self.emit(2, bot=fixtures.BOT, channel=fixtures.HISTORY, payload=(CHANGE, deletion))
        approval = self.store.get("change", deletion["id"])["approval"]
        self.emit(3, thread=2, text=f"승인 {deletion['id']} {approval}", channel=fixtures.HISTORY)
        self.assertEqual(2, len(self.notion.rows))
        self.assertEqual(deletion, self.prepare("docs/internal.md"))
        self.assertEqual(2, self.sheets.writes)
        self.assertEqual("refs/heads/main", fixtures.git(self.remote, "for-each-ref", "--format=%(refname)"))

    def test_private_files_no_secrets_or_mixed_notifications(self):
        path = self.shared / "docs/log.md"
        path.write_text("token=" + '"' + "xoxb-" + "a" * 20 + '"', encoding="utf8")
        with self.assertRaises(Review):
            self.prepare("docs/log.md", restricted=True)
        path.write_text("https://" + "app.notion.com/p/" + "b" * 32, encoding="utf8")
        with self.assertRaisesRegex(Review, "두 건"):
            prepare_notice(self.git, self.sender, base=self.base, source=None,
                           paths=["docs/log.md", "docs/other.md"], summary="요약", verification="검증")
        path = self.shared / "docs/chart.xlsx"
        path.write_bytes(b"\x00\x01")
        notice = self.prepare("docs/chart.xlsx")
        entries = read_private(self.shared, self.sender, Change.parse(notice, self.sender))
        self.assertEqual((64, []), (len(entries[0]["fingerprint"]), entries[0]["links"]))

    def test_body_reconciles_lost_append_and_preserves_notes(self):
        path = self.shared / "docs/log.md"
        path.write_text("확인한 자료의 버전과 적용 근거를 본문에 남긴다.\n", encoding="utf8")
        notice = self.prepare("docs/log.md")
        change = Change.parse(notice, self.sender)
        self.notion.lose_append = True
        self.emit(1, bot=fixtures.BOT, channel=fixtures.HISTORY, payload=(CHANGE, notice))
        s = self.store.get("change", change.id)
        self.assertEqual("Notion 기록 대기", s["status"])
        page = self.notion.rows[0]["id"]
        note = dict(block("paragraph", "사람이 쓴 메모"), id="note")
        self.notion.blocks[page].append(note)
        self.restart()
        self.emit(2, thread=1, text="재시도 " + change.id, channel=fixtures.HISTORY)
        s = self.store.get("change", change.id)
        self.assertTrue(s["notion_verified"] and s["completed"])
        texts = [signature(b)[1] for b in self.notion.children(page)]
        self.assertEqual(1, texts.count("확인한 자료의 버전과 적용 근거를 본문에 남긴다."))
        self.assertEqual(1, texts.count("사람이 쓴 메모"))
        self.assertEqual(1, self.sheets.writes)
        expected = change_body(self.git, change, s["sha"])
        save_body(self.notion, page, expected, {}, lambda: None)
        self.assertEqual(len(texts), len(self.notion.blocks[page]))
        self.notion.blocks[page][1]["paragraph"]["rich_text"] = block("paragraph", "사용자 수정")["paragraph"]["rich_text"]
        with self.assertRaises(Review):
            save_body(self.notion, page, expected, s, lambda: None)

    def test_old_property_only_row_is_upgraded_in_place(self):
        (self.shared / "docs/log.md").write_text("새 지침 본문\n", encoding="utf8")
        change = Change.parse(self.prepare("docs/log.md"), self.sender)
        body = change_body(self.git, change, change.source)
        props = history_row(change, "2026-11-01", change.paths)
        legacy = "변경 안내\nM docs/log.md"
        page = self.notion.request("POST", "pages", {"properties": {
            **props, "변경 내용": {"rich_text": block("paragraph", legacy)["paragraph"]["rich_text"]}}})["id"]
        self.notion.blocks[page].append(dict(block("paragraph", "내 메모"), id="user"))
        s = {"notion_page": page, "notion_verified": True}
        for _ in range(2):
            save_notion_row(self.notion, "source", change.id, props, s, lambda: None, body=body,
                            legacy_details=legacy, verification=change.verification)
        self.assertEqual(page, s["notion_page"])
        self.assertEqual(len(body) + 1, len(self.notion.blocks[page]))
        self.assertEqual("user", self.notion.blocks[page][0]["id"])
        self.assertEqual(props["변경 내용"], self.notion.rows[0]["properties"]["변경 내용"])

    def test_worker_waits_for_role_card_at_pinned_destination_then_replays(self):
        history_id = self.scope.change_history.notion_data_source_id
        board_id = "00000000-0000-0000-0000-000000000003"
        cfg = {"channel_id": fixtures.HISTORY, "channel_name": "code-history",
               "notion_data_source_id": history_id, "handbook_data_source_id": board_id,
               "senders": {fixtures.BOT: {"role": "Project_Lead", "app_id": "AROLE", "paths": ["Agent/"]}}}
        self.scope = replace(self.scope, change_history=ChangeHistory.read(cfg))
        self.sender = self.scope.change_history.senders[fixtures.BOT]
        path = "Agent/Project_Coach/README.md"
        target = self.shared / path
        target.parent.mkdir()
        target.write_text("승인된 시작 안내\n", encoding="utf-8")
        notice = self.prepare(path)
        board = Board()
        board.lose_response = True
        history_request, history_children = self.notion.request, self.notion.children

        def request(method, endpoint, data=None):
            if endpoint.startswith("data_sources/" + board_id) or endpoint.startswith("blocks/page/"):
                return board.request(method, endpoint, data)
            return history_request(method, endpoint, data)

        def children(page):
            return board.children(page) if page == "page" or page in board.items else history_children(page)

        with patch.object(self.notion, "request", request), patch.object(self.notion, "children", children):
            self.restart()
            self.emit(1, bot=fixtures.BOT, channel=fixtures.HISTORY, payload=(CHANGE, notice))
            state = self.store.get("change", notice["id"])
            self.assertEqual((board_id, "Notion 기록 대기"), (state["history_handbook_source"], state["status"]))
            self.assertEqual((1, 1, 1, 0), (board.writes, len(self.notion.rows), self.sheets.writes,
                                           len(self.slack.reactions)))
            wrong = dict(cfg, handbook_data_source_id="00000000-0000-0000-0000-000000000004")
            self.scope = replace(self.scope, change_history=ChangeHistory.read(wrong))
            self.restart()
            self.emit(2, thread=1, text="재시도 " + notice["id"], channel=fixtures.HISTORY)
            self.assertFalse(self.store.get("change", notice["id"]).get("completed"))
            self.scope = replace(self.scope, change_history=ChangeHistory.read(cfg))
            self.restart()
            self.emit(3, thread=1, text="재시도 " + notice["id"], channel=fixtures.HISTORY)
            self.emit(4, bot=fixtures.BOT, channel=fixtures.HISTORY, payload=(CHANGE, notice))
            state = self.store.get("change", notice["id"])
            self.assertTrue(state.get("completed"))
            toggle = managed_toggle(board.children("page"), path)
            self.assertEqual(state["sha"], owned_revision(board.children(toggle["id"])[0], path))
            self.assertEqual((1, 1, 1, 1), (board.writes, len(self.notion.rows), self.sheets.writes,
                                           len(self.slack.reactions)))
