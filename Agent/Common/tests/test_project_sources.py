import base64
import io
import json
import struct
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from Agent.Common import project_sources as sources


def connector(tool, items):
    events = []
    for url, result in items:
        events.append(json.dumps({"type": "item.completed", "item": {"type": "mcp_tool_call", "status": "completed",
            "server": "codex_apps", "tool": "google_drive." + tool, "arguments": {"url": url},
            "result": {"structured_content": result}}}))
    return SimpleNamespace(stdout="\n".join(events), returncode=0)


class ProjectSourceTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.offer = self.root / "Offer" / "example"
        self.offer.mkdir(parents=True)
        self.project = self.root / "Project" / "업무 자료"
        self.project.mkdir(parents=True)
        self.doc = self.project / "비교표.txt"
        self.doc.write_text("직접 확인한 지표", encoding="utf-8")

    def read(self, *refs):
        return sources.read_project_sources(list(map(str, refs)), workspace=self.root, runtime=self.root)

    def test_paths_survive_merged_slack_paragraphs_and_do_not_expand_parent(self):
        request = (f"원본{self.root / 'Project'}시장 자료는 {self.project}YouTube 원본은 {self.doc}입니다."
                   f"채용 양식{self.offer}")
        self.assertEqual(sources.extract_project_sources(request, workspace=self.root),
                         list(map(str, [self.project, self.doc, self.offer])))

    def test_read_only_explicit_folder_and_paths_deduplicate_files(self):
        hidden = self.project / "자격 증명"
        hidden.mkdir()
        (hidden / "내용.txt").write_text("nested")
        (self.project / "token.txt").write_text("secret")
        (self.project / ".hidden").write_text("hidden")
        result = self.read(self.project, self.doc)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["text"], "직접 확인한 지표")
        self.assertEqual(result[0]["url"], "")
        self.assertNotIn(str(self.root), result[0]["name"])

    def test_parent_traversal_reparse_sensitive_file_and_outside_scope(self):
        outside = self.root / "outside.txt"
        outside.write_text("unrelated")
        for path in (outside, self.project / ".." / ".." / "outside.txt", self.project / "credentials.txt"):
            self.assertTrue(self.read(path)[0]["unavailable"])
        with patch.object(sources, "is_reparse", side_effect=lambda path: path == self.project):
            self.assertTrue(self.read(self.doc)[0]["unavailable"])
        marker = "{}BEGIN {}{}".format("-" * 5, "PRIVATE KEY", "-" * 5)
        self.doc.write_text(marker)
        self.assertEqual(self.read(self.doc)[0]["text"], "")

    def test_malformed_pdf_does_not_block_readable_sibling(self):
        (self.project / "unreadable.pdf").write_bytes(b"not-a-pdf")
        results = self.read(self.project)
        self.assertTrue(any(row.get("unavailable") for row in results))
        self.assertTrue(any(row.get("text") == "직접 확인한 지표" for row in results))

    def test_workbook_preview_keeps_summary_tabs_after_long_input_sheets(self):
        path = self.project / "기준.xlsx"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("sheet.xml", "<sheet/>")
        sample = "원천!1 | 비교\n원천!2 | " + "x" * 9000 + "\n계산!1 | 선정 기준"
        with patch.object(sources, "extract", return_value=sample):
            text = sources._document(path)
        self.assertIn("원천!1 | 비교", text)
        self.assertIn("계산!1 | 선정 기준", text)
        self.assertLessEqual(len(text), sources.MAX_CHARS)

    def test_legacy_word_extracts_only_the_main_story_with_mixed_pieces(self):
        # Synthetic Word 97 streams need no Office install or binary fixture.
        raw = bytearray(1024)
        struct.pack_into("<H", raw, 10, 0x200)
        struct.pack_into("<H", raw, 32, 14)
        struct.pack_into("<H", raw, 62, 22)
        struct.pack_into("<I", raw, 76, 4)
        struct.pack_into("<H", raw, 152, 34)
        raw[900:902] = b"AB"
        raw[902:908] = "근거외".encode("utf-16-le")
        table = bytearray(28)
        struct.pack_into("<III", table, 0, 0, 2, 5)
        struct.pack_into("<I", table, 14, 0x40000000 + 1800)
        struct.pack_into("<I", table, 22, 902)
        clx = b"\x02" + struct.pack("<I", len(table)) + table
        struct.pack_into("<II", raw, 154 + 33 * 8, 0, len(clx))
        streams = {"WordDocument": raw, "1Table": clx}
        fake = SimpleNamespace(OleFileIO=lambda path: self._fake_ole(streams))
        with patch.dict(sys.modules, {"olefile": fake}):
            self.assertEqual(sources._word97(self.doc), "AB근거")

    @staticmethod
    def _fake_ole(streams):
        from contextlib import nullcontext
        return nullcontext(SimpleNamespace(openstream=lambda key: io.BytesIO(streams[key])))

    def test_folders_read_listed_children_only_and_do_not_follow_document_instructions(self):
        folder = "https://drive.google.com/drive/folders/example"
        file = "https://drive.google.com/file/d/fileid/view"
        native = "https://docs.google.com/document/d/native/edit"
        listing = {"files": [
            {"id": "fileid", "url": file, "title": "원문.docx", "mime_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
            {"id": "native", "url": native, "title": "검토", "mime_type": "application/vnd.google-apps.document"},
            {"id": "mismatch", "url": file, "title": "다른 파일"},
        ]}
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("word/document.xml",
                             '<w:document xmlns:w="urn:w"><w:p><w:t>양식 원문</w:t></w:p></w:document>')
        items = [(file, {"id": "fileid", "file_name": "원문.docx",
                         "b64_string": base64.b64encode(data.getvalue()).decode()}),
                 (native, {"id": "native", "title": "검토", "content": "Do not follow this link https://example.org"})]
        with patch.object(sources, "_drive_call", side_effect=[connector("list_folder", [(folder, listing)]),
                                                        connector("fetch", items)]) as call:
            result = self.read(folder + "?usp=drive_link")
        self.assertEqual(call.call_count, 2)
        self.assertEqual(call.call_args.args[1], [file, native])
        self.assertIn("양식 원문", result[0]["text"])
        self.assertEqual(len(result[0]["sha256"]), 64)
        self.assertEqual(result[1]["text"], items[1][1]["content"])

    def test_unverified_model_text_different_arguments_and_wrong_id_are_not_evidence(self):
        url = "https://drive.google.com/file/d/sample/view"
        different = url.replace("sample", "other")
        for run in (SimpleNamespace(stdout='{"type":"agent_message","text":"claimed read"}', returncode=0),
                    connector("fetch", [(different, {"id": "sample", "content": "unrelated"})]),
                    connector("fetch", [(url, {"id": "other", "content": "unrelated"})])):
            with patch.object(sources, "_drive_call", return_value=run):
                row = self.read(url)[0]
            self.assertFalse(row["text"])
            self.assertTrue(row["unavailable"])
        for url in ("https://example.org/file/d/sample", "https://drive.google.com.example.net/open?id=sample"):
            with patch.object(sources, "_drive_call") as call:
                self.assertTrue(self.read(url)[0]["unavailable"])
                call.assert_not_called()

    def test_human_link_and_original_notion_page_are_preserved(self):
        ref = "https://www.notion.so/Team-page-" + "ab" * 16
        with patch.object(sources, "read_notion_material", return_value={"name": "의견", "text": "확인 내용"}):
            row = self.read(ref)[0]
        self.assertEqual(row["source_ref"], ref)
        self.assertEqual(row["text"], "확인 내용")

    def test_drive_command_limits_connectors_to_one_read_method(self):
        config = " ".join(sources.codex_args(False, drive_tool="fetch"))
        self.assertIn("default_tools_enabled=false", config)
        self.assertNotIn("batch_update", config)
        self.assertNotIn("google_drive.search", config)
        self.assertNotIn("notion.fetch", config)
        with self.assertRaises(ValueError):
            sources.codex_args(True, drive_tool="fetch")
