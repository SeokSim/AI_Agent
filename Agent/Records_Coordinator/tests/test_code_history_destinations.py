"""Exercise destination routing, recovered writes and remote record cardinality."""

from dataclasses import replace
import json
import unittest
from unittest.mock import patch

from Agent.Common.publish_code_change import prepare_notice
from Agent.Records_Coordinator.change_history import read_private
from Agent.Records_Coordinator.contracts import CHANGE, Change, Review, Uncertain
from Agent.Records_Coordinator.tests import test_records_coordinator as fixtures


class NotionHistory:
    def __init__(self):
        self.rows = []
        self.lose_create = False

    def request(self, method, path, data):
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
        self.assertIn(url, str(self.notion.rows))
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
