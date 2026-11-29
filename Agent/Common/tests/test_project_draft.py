from contextlib import closing
from io import StringIO
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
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

    def test_projected_form_read_recovers_one_missing_receipt(self):
        document = self.document("회사 양식")
        document["tabs"] = [{"tabId": "main", "body": document.pop("body")}]
        with patch.object(draft, "_call", side_effect=[draft.DriveReadUncertain("조회 확인 대기"), document]) as call:
            paragraphs, revision = draft._read_form("draftExample", None, None)
        self.assertEqual(paragraphs[1][0], "회사 양식")
        self.assertEqual(revision, "rev1")
        self.assertEqual(call.call_args_list[0], call.call_args_list[1])
        self.assertEqual(call.call_args.args[:2], ("get_document", {"document_id": "draftExample", "fields": draft.FORM_FIELDS}))
        for part in ("documentId", "revisionId", "tabProperties/tabId", "tableRows", "tableCells", "foregroundColor",
                     "rows,columns", "rowSpan,columnSpan"):
            self.assertIn(part, draft.FORM_FIELDS)

    @staticmethod
    def merged_table(rows, columns):
        index, built = 3, []
        for cells in rows:
            out = []
            for text, height, width in cells:
                value = text + "\n"
                end = index + draft._units(value)
                item = {"startIndex": index, "endIndex": end,
                        "paragraph": {"elements": [{"startIndex": index, "textRun": {"content": value}}]}}
                out.append({"tableCellStyle": {"rowSpan": height, "columnSpan": width}, "content": [item]})
                index = end + 2
            built.append({"tableCells": out})
        table = {"rows": len(rows), "columns": columns, "tableRows": built}
        return {"documentId": "draftExample", "revisionId": "rev1",
                "tabs": [{"tabId": "main", "body": {"content": [{"table": table}]}}]}

    def test_full_merged_grid_keeps_journal_ordinals_but_forbids_covered_targets(self):
        owner, blank, other = ("원래 내용", 2, 1), ("", 1, 1), ("다음 항목", 1, 1)
        paragraphs, _ = draft._paragraphs(self.merged_table([[owner, other], [blank, other]] * 4, 2))
        ordered = sorted(paragraphs)
        self.assertEqual(len(ordered), 16)
        self.assertEqual([i for i, index in enumerate(ordered) if index in paragraphs.read_only], [2, 6, 10, 14])
        text = "확인된 원문에 따라 실제 수행 과정과 담당 범위를 정리했습니다."
        with self.assertRaises(MissingMaterial):
            draft._edits(paragraphs, [{"index": ordered[2], "text": text}])
        operations, checks = draft._edits(paragraphs, [{"index": ordered[3], "text": text}])
        self.assertEqual(checks, [(3, text)])
        self.assertEqual(operations[0]["insertText"]["location"], {"index": ordered[3], "tabId": "main"})
        start = ordered[3] + draft._units(text)
        self.assertEqual(operations[1]["deleteContentRange"]["range"],
                         {"startIndex": start, "endIndex": start + draft._units(other[0]), "tabId": "main"})

    def test_merged_rows_with_no_physical_placeholders_preserve_other_writable_cells(self):
        normal, merged = ("일반 항목", 1, 1), ("병합 원본", 2, 2)
        for first in ([merged, normal], [merged, ("", 1, 1), normal]):
            with self.subTest(physical=len(first)):
                paragraphs, _ = draft._paragraphs(self.merged_table([first, [normal], [normal] * 3], 3))
                self.assertEqual(len(paragraphs.read_only), len(first) - 2)
                self.assertEqual(len(paragraphs) - len(paragraphs.read_only), 6)
        ambiguous = self.merged_table([[merged, normal], [normal, normal], [normal] * 3], 3)
        paragraphs, _ = draft._paragraphs(ambiguous)
        self.assertEqual(paragraphs.read_only, set(paragraphs))

    def test_model_only_receives_cell_owners_in_an_imported_form(self):
        document = self.merged_table([[("표제", 2, 1), ("항목", 1, 1)], [("", 1, 1), ("내용", 1, 1)]], 2)
        paragraphs, _ = draft._paragraphs(document)
        allowed = {str(i) for i in paragraphs if i not in paragraphs.read_only}
        def generate(role, guide, context, *args, **kwargs):
            self.assertEqual(set(context["paragraphs"]), allowed)
            raise MissingMaterial("시험 종료")
        def service(tool, args, *_):
            if tool == "get_file_metadata":
                return {"id": "draftExample", "mime_type": draft.NATIVE, "parent_ids": ["folderExample"], "title": "예시 — 검토본"}
            self.assertEqual(tool, "get_document")
            return document
        with tempfile.TemporaryDirectory() as tmp:
            with closing(draft._db(tmp)) as db, db:
                db.execute("INSERT INTO drafts(assignment,folder,title,state,document) VALUES(?,?,?,?,?)",
                           ("a1", self.folder, "예시 — 검토본", "imported", "draftExample"))
            with patch.object(draft, "_call", side_effect=service), patch.object(draft, "_template"), patch(
                    "Agent.Common.mention_meeting.structured", side_effect=generate), self.assertRaisesRegex(MissingMaterial, "시험 종료"):
                draft.create_review_draft(folder=self.folder, refs=[self.folder], sources=[], project_name="예시",
                                          assignment="a1", runtime=Path(tmp))

    def test_form_read_stops_after_two_missing_receipts_and_rejects_unrelated_document(self):
        with patch.object(draft, "_call", side_effect=draft.DriveReadUncertain("조회 확인 대기")) as call:
            with self.assertRaises(MissingMaterial):
                draft._read_form("draftExample", None, None)
            self.assertEqual(call.call_count, 2)
        with patch.object(draft, "_call", return_value=self.document("회사 양식")) as call:
            with self.assertRaisesRegex(MissingMaterial, "일치하지 않습니다"):
                draft._read_form("wrongExample", None, None)
            call.assert_called_once()

    @staticmethod
    def read_session(tool, args, *, sandbox="readOnly", registration="codex_apps", tool_error=False):
        qualified = "google_drive." + tool
        replies = [{"id": 1, "result": {}},
                   {"id": 2, "result": {"thread": {"id": "exampleThread"}, "sandbox": {"type": sandbox}, "approvalPolicy": "never"}},
                   {"id": 3, "result": {"data": [{"name": registration, "environmentId": "exampleEnv", "tools": {qualified: {}}}]}},
                   {"id": 4, "result": {"structuredContent": {"id": "exampleDoc"}, "isError": tool_error}}]
        return SimpleNamespace(stdout=StringIO("\n".join(map(json.dumps, replies)) + "\n"), stdin=StringIO())

    def test_direct_metadata_only_invokes_registered_read_in_restricted_session(self):
        args = {"fileId": "exampleDoc", "fields": draft.METADATA_FIELDS}
        proc = self.read_session("get_file_metadata", args)
        result = draft._read_session(proc, "tmp", "get_file_metadata", args)
        self.assertEqual(result, {"id": "exampleDoc"})
        calls = [json.loads(line) for line in proc.stdin.getvalue().splitlines()]
        self.assertEqual([call["method"] for call in calls],
                         ["initialize", "initialized", "thread/start", "mcpServerStatus/list", "mcpServer/tool/call"])
        self.assertEqual(calls[-1]["params"], {"threadId": "exampleThread", "environmentId": "exampleEnv",
                         "server": "codex_apps", "tool": "google_drive.get_file_metadata", "arguments": args})
        for mismatch in ({"sandbox": "workspaceWrite"}, {"registration": "other"}):
            io = self.read_session("get_file_metadata", args, **mismatch)
            with self.assertRaises(MissingMaterial):
                draft._read_session(io, "tmp", "get_file_metadata", args)
            self.assertNotIn("mcpServer/tool/call", io.stdin.getvalue())

    def test_direct_reads_reject_other_files_fields_and_report_server_errors_once(self):
        bad = {"fileId": "exampleDoc", "fields": "permissions"}
        with patch.object(draft.subprocess, "Popen") as spawn, self.assertRaises(MissingMaterial):
            draft._direct_read("get_file_metadata", bad, None, None)
        spawn.assert_not_called()
        with tempfile.TemporaryDirectory() as tmp, patch.object(draft.subprocess, "Popen"), patch.object(
                draft, "_read_session", return_value={"documentId": "otherDoc"}), self.assertRaisesRegex(MissingMaterial, "식별자"):
            draft._direct_read("get_document", {"document_id": "exampleDoc", "fields": draft.FORM_FIELDS}, tmp, "codex")
        failure = self.read_session("get_document", {}, tool_error=True)
        with self.assertRaisesRegex(MissingMaterial, "조회 결과"):
            draft._read_session(failure, "tmp", "get_document", {})
        with patch.object(draft, "_call", side_effect=MissingMaterial("접근 상태")) as call:
            with self.assertRaises(MissingMaterial):
                draft._read_form("exampleDoc", None, None)
            call.assert_called_once()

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
                    self.assertNotIn("fields", args)
                    self.assertEqual(args["write_control"], {"requiredRevisionId": "rev1"})
                    content[0] = text
                    if fail_edit:
                        raise MissingMaterial("응답 유실")
                    return {}
                kwargs = dict(folder=self.folder, refs=[self.folder], sources=[], project_name="예시", assignment="agenda1:Writer", runtime=Path(tmp))
                with patch.object(draft, "_call", side_effect=service), patch.object(draft, "_template", return_value=Path("form.doc")), patch(
                        "Agent.Common.mention_meeting.structured", return_value={"changes": [{"index": 1, "text": text}]}):
                    if fail_import or fail_edit:
                        if fail_import:
                            with self.assertRaises(MissingMaterial):
                                draft.create_review_draft(**kwargs)
                        else:
                            self.assertTrue(draft.create_review_draft(**kwargs)["url"])
                    if fail_import:
                        with self.assertRaises(MissingMaterial):
                            draft.create_review_draft(**kwargs)
                    else:
                        proof = draft.create_review_draft(**kwargs)
                        self.assertEqual(proof, draft.create_review_draft(**kwargs))
                        self.assertTrue(proof["url"].endswith("/draftExample/edit"))
                    self.assertEqual(calls.count("import_document"), 1)
                    self.assertEqual(calls.count("batch_update_document"), int(not fail_import))

    def test_exact_tool_error_distinguishes_rejection_from_unconfirmed_write(self):
        with tempfile.TemporaryDirectory() as runtime, patch.object(draft, "Model") as model:
            args = {"document_id": "draftExample", "requests": []}
            for error, exact, reason in [("Rejected by user", True, "approval_denied"),
                                         ("HTTPError: 403: Forbidden", True, "write_rejected"),
                                         ("HTTPError: 400: Invalid requests[115].deleteContentRange: Invalid deletion range.",
                                          True, "invalid_deletion_range"),
                                         ("Connection timed out", True, None),
                                         ("Rejected by user", False, None)]:
                event = {"type": "item.completed", "item": {"type": "mcp_tool_call", "server": "codex_apps",
                         "tool": "google_drive.batch_update_document", "status": "failed",
                         "arguments": args if exact else {}, "error": {"message": error}}}
                model.return_value.run.return_value.stdout = json.dumps(event)
                with self.subTest(error=error, exact=exact), self.assertRaises(MissingMaterial) as err:
                    draft._call("batch_update_document", args, runtime, None)
                self.assertEqual(getattr(err.exception, "state", None), reason)

    def test_write_proof_is_saved_before_use_and_rejection_is_terminal(self):
        text = "실제 역할 검토에서 확인한 업무 판단과 구현 결과를 정리했습니다."
        for rejection in (None, "approval_denied", "write_rejected"):
            with self.subTest(rejection=rejection), tempfile.TemporaryDirectory() as tmp:
                with closing(draft._db(tmp)) as db, db:
                    db.execute("INSERT INTO drafts(assignment,folder,title,state,document) VALUES(?,?,?,?,?)",
                               ("a1", self.folder, "예시 — 검토본", "imported", "draftExample"))
                def service(tool, args, *_):
                    if tool == "get_file_metadata":
                        return {"id": "draftExample", "mime_type": draft.NATIVE, "parent_ids": ["folderExample"], "title": "예시 — 검토본"}
                    if tool == "get_document":
                        return self.document("예시")
                    self.assertEqual(tool, "batch_update_document")
                    with closing(draft._db(tmp)) as db:
                        row = db.execute("SELECT state, write_proof, checks FROM drafts").fetchone()
                    self.assertEqual(row["state"], "editing")
                    proof = json.loads(row["write_proof"])
                    self.assertEqual(proof["revision"], "rev1")
                    self.assertEqual(proof["targets"][0][:2], [0, 1])
                    self.assertNotEqual(proof["targets"][0][2], proof["targets"][0][3])
                    self.assertEqual(json.loads(row["checks"]), [[0, text]])
                    if rejection:
                        raise draft.DraftWriteRejected(rejection)
                    raise MissingMaterial("응답 유실")
                kwargs = dict(folder=self.folder, refs=[self.folder], sources=[], project_name="예시", assignment="a1", runtime=Path(tmp))
                with patch.object(draft, "_call", side_effect=service) as call, patch.object(draft, "_template"), patch(
                        "Agent.Common.mention_meeting.structured", return_value={"changes": [{"index": 1, "text": text}]}):
                    for _ in range(2):
                        with self.assertRaises(MissingMaterial) as err:
                            draft.create_review_draft(**kwargs)
                        self.assertEqual(getattr(err.exception, "state", None), rejection)
                        if not rejection:
                            self.assertIn("편집 전 버전과 대상 본문이 그대로", str(err.exception))
                    self.assertEqual(sum(c.args[0] == "batch_update_document" for c in call.call_args_list), 1)

    def test_legacy_editing_only_recovers_by_reading_all_intended_contents(self):
        text = "기존 변경안"
        with tempfile.TemporaryDirectory() as tmp:
            with closing(sqlite3.connect(Path(tmp) / "project-drafts.sqlite3")) as db, db:
                db.execute("CREATE TABLE drafts(assignment TEXT PRIMARY KEY,folder TEXT,title TEXT,state TEXT,document TEXT,checks TEXT)")
                db.execute("INSERT INTO drafts VALUES(?,?,?,?,?,?)", ("a1", self.folder, "예시 — 검토본", "editing", "draftExample", json.dumps([[0,text]])))
            current = ["예시"]
            def service(tool, args, *_):
                if tool == "get_file_metadata":
                    return {"id": "draftExample", "mime_type": draft.NATIVE, "parent_ids": ["folderExample"], "title": "예시 — 검토본"}
                self.assertEqual(tool, "get_document")
                return self.document(current[0])
            kwargs = dict(folder=self.folder, refs=[self.folder], sources=[], project_name="예시", assignment="a1", runtime=Path(tmp))
            with patch.object(draft, "_call", side_effect=service), patch.object(draft, "_template"):
                with self.assertRaisesRegex(MissingMaterial, "원래 문서 버전"):
                    draft.create_review_draft(**kwargs)
                current[0] = text
                self.assertTrue(draft.create_review_draft(**kwargs)["url"])
