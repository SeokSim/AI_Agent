import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Agent.Common import project_draft as draft
from Agent.Common.meeting_material import MissingMaterial


class ProjectDraftTests(unittest.TestCase):
    folder = "https://drive.google.com/drive/folders/" + "folderExample"

    def test_folder_requires_authenticated_write_instruction_and_bound_destination(self):
        source = "새 Google Docs를 작성할 위치<" + self.folder + ">"
        self.assertEqual(draft.draft_destination(source, [self.folder]), self.folder)
        for denied in ("Google Docs를 읽어 줘. " + self.folder,
                       source + "\nGoogle Docs 작성은 하지 마.",
                       "새 Google Docs로 복사해줘. 참고할 곳 " + self.folder):
            self.assertEqual(draft.draft_destination(denied, [self.folder]), "")
        self.assertFalse(draft.draft_destination(source, []))

    @staticmethod
    def document(value, *, marked=False):
        parts = value.partition(draft.MARK) if marked else (value,)
        index, elements = 1, []
        for part in (*parts, "\n"):
            style = {"foregroundColor": {"color": {"rgbColor": {"red": 1}}}} if part == draft.MARK else {}
            elements.append({"startIndex": index, "textRun": {"content": part, "textStyle": style}})
            index += draft._units(part)
        node = {"startIndex": 1, "endIndex": index, "paragraph": {"elements": elements}}
        return {"documentId": "draftExample", "revisionId": "rev1",
                "body": {"content": [{"table": {"tableRows": [{"tableCells": [{"content": [node]}]}]}}]}}

    def test_utf16_tables_missing_text_styled_red(self):
        read, _ = draft._paragraphs(self.document("예시"))
        value = "🙂 실제로 수행한 분석 내용을 확인된 자료에 근거해 정리하였습니다. " + draft.MARK
        changes, checks = draft._edits(read, [{"index": 1, "text": value}])
        self.assertEqual(changes[-1]["updateTextStyle"]["range"]["startIndex"], 1 + draft._units(value.partition(draft.MARK)[0]))
        self.assertTrue(draft._matches(draft._paragraphs(self.document(value, marked=True))[0], checks))
        self.assertFalse(draft._matches(draft._paragraphs(self.document(value))[0], checks))

    def test_write_receipt_and_uncertain_import_no_duplicate(self):
        text = "실제 역할 검토에서 확인한 업무 판단과 구현 결과를 정리했습니다."
        for fail_import, fail_edit in [(False, False), (True, False), (False, True)]:
            with self.subTest(fail_import=fail_import, fail_edit=fail_edit), tempfile.TemporaryDirectory() as tmp:
                calls, content = [], ["예시"]
                def service(tool, args, *_):
                    calls.append(tool)
                    if tool == "import_document":
                        if fail_import:
                            raise MissingMaterial("응답 유실")
                        return {"id": "draftExample"}
                    if tool == "get_file_metadata":
                        return {"id": "draftExample", "mime_type": draft.NATIVE, "parent_ids": ["folderExample"], "title": "예시 — 검토본"}
                    if tool == "get_document":
                        return self.document(content[0])
                    self.assertEqual(args["write_control"], {"requiredRevisionId": "rev1"})
                    content[0] = text
                    if fail_edit:
                        raise MissingMaterial("응답 유실")
                    return {}
                kwargs = dict(folder=self.folder, refs=[self.folder], sources=[], project_name="예시", assignment="agenda1:Writer", runtime=Path(tmp))
                with patch.object(draft, "_call", side_effect=service), patch.object(draft, "_template", return_value=Path("form.doc")), patch(
                        "Agent.Common.mention_meeting.structured", return_value={"changes": [{"index": 1, "text": text}]}):
                    if fail_import or fail_edit:
                        with self.assertRaises(MissingMaterial):
                            draft.create_review_draft(**kwargs)
                    if fail_import:
                        with self.assertRaises(MissingMaterial):
                            draft.create_review_draft(**kwargs)
                    else:
                        proof = draft.create_review_draft(**kwargs)
                        self.assertEqual(proof, draft.create_review_draft(**kwargs))
                        self.assertTrue(proof["url"].endswith("/draftExample/edit"))
                    self.assertEqual(calls.count("import_document"), 1)
                    self.assertEqual(calls.count("batch_update_document"), int(not fail_import))
