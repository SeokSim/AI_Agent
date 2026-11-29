import unittest

from Agent.Common.meeting_role_papers import (blocks_match, create_paper, labelled_paragraph,
                                             matching_papers, paper_blocks, paper_content, paper_title)
from Agent.Common.tests.test_mention_meeting import MemoryNotion
from Agent.Records_Coordinator.contracts import Review
from Agent.Records_Coordinator.notion import rich_text


class RolePaperTest(unittest.TestCase):
    notion_url = "https://app.notion.com/p/" + "a" * 32
    docs_url = "https://docs.google.com/document/d/example/edit?mode=review&tab=t.0"
    entry = {
        "kind": "material", "project": "문서 프로젝트", "topic": "후속 검토",
        "role": "Position_Analyst", "heading": "운영 근거 비교", "missing": "자료 확인",
        "body": ("## 관찰 결과\n- 검토 의견\n\n| 경험 | 확인 범위 |\n| --- | --- |\n| 운영 | 제한 사용 |"
                 "\n\n추가로 필요한 자료\n자료 확인\n\n근거\n"
                 f"<{notion_url}|운영 기록> — 사용 범위 확인\n[검토본]({docs_url}) — 본문 비교"),
    }

    def setUp(self):
        self.notion = MemoryNotion()
        self.parent = "b" * 32
        self.notion.pages[self.parent] = ("회의록", "회람 자료")
        self.notion.sections[self.parent] = []

    def test_native_structure_and_known_titles_survive_readback(self):
        expected = paper_blocks(self.entry)
        page = create_paper(self.notion, self.parent, self.entry)["id"]
        actual = self.notion.children(page)
        kinds = [block["type"] for block in actual]
        self.assertEqual(kinds.count("heading_2"), 4)
        self.assertIn("heading_3", kinds)
        self.assertIn("bulleted_list_item", kinds)
        table = next(block for block in actual if block["type"] == "table")
        self.assertEqual(table["table"]["table_width"], 2)
        self.assertEqual(len(self.notion.children(table["id"])), 2)
        toggle = next(block for block in actual if block["type"] == "toggle")
        evidence = [block["bulleted_list_item"]["rich_text"][0]["text"]
                    for block in self.notion.children(toggle["id"])]
        self.assertEqual(evidence, [{"content": "운영 기록", "link": {"url": self.notion_url}},
                                    {"content": "검토본", "link": {"url": self.docs_url}}])
        self.assertTrue(blocks_match(self.notion, actual, expected))
        self.assertEqual(matching_papers(self.notion, self.parent, set(), self.entry, page), [page])
        self.notion.children(toggle["id"])[0]["bulleted_list_item"]["rich_text"][0]["text"]["link"] = {
            "url": self.docs_url}
        self.assertFalse(blocks_match(self.notion, actual, expected))
        with self.assertRaises(Review):
            matching_papers(self.notion, self.parent, set(), self.entry, page)

    def test_existing_legacy_paper_can_be_reconciled(self):
        page = self.notion.request("POST", "pages", {
            "parent": {"page_id": self.parent},
            "properties": {"title": {"title": rich_text(paper_title(self.entry))}},
            "children": [labelled_paragraph(name, detail) for name, detail in paper_content(self.entry)],
        })["id"]
        self.assertEqual(matching_papers(self.notion, self.parent, set(), self.entry), [page])

    def test_malformed_table_keeps_source_text(self):
        body = "| 관찰 결과 |\n| --- | --- |\n| 일부 |"
        blocks = paper_blocks({**self.entry, "body": body, "missing": ""})
        paragraphs = [block["paragraph"]["rich_text"] for block in blocks if block["type"] == "paragraph"]
        self.assertTrue(any(any(part["text"]["content"] == body for part in spans) for spans in paragraphs))

    def test_table_preserves_title_link_and_escaped_separator_inside_cells(self):
        body = ("| 자료 | 확인 범위 |\n| --- | --- |\n"
                rf"| <{self.notion_url}|운영 기록> | 적용 범위 \| 일부 확인 |")
        blocks = paper_blocks({**self.entry, "body": body, "missing": ""})
        table = next(block["table"] for block in blocks if block["type"] == "table")
        self.assertEqual(table["table_width"], 2)
        title, comment = table["children"][1]["table_row"]["cells"]
        self.assertEqual(title[0]["text"], {"content": "운영 기록", "link": {"url": self.notion_url}})
        self.assertEqual(comment[0]["text"]["content"], "적용 범위 | 일부 확인")
