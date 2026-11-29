from contextlib import closing
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from Agent.Common import project_draft as docs
from Agent.Common.meeting_material import MissingMaterial
from Agent.Common.project_draft_revision import continue_review_draft, revision_plan


class DraftRevisionTest(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.folder = "https://drive.google.com/drive/folders/demoFolder"
        self.old = "담당한 업무와 자료의 활용 범위를 구분하여 설명할 수 있도록 원래 작성 담당이 작성했던 서술형 문장입니다."
        self.new = "확인한 자료에 따라 수집 설계와 평가 기준의 실제 활용 범위를 구분했습니다."
        self.other = "이 문장은 사용자가 직접 고쳤으므로 기존 작성 담당은 이 문장을 수정할 권한이 없습니다."
        self.sources = [dict(name="주자료", text="수집 설계와 평가 기준의 활용을 문서에 정리했다.", primary=True)]
        self.params = dict(assignment="agenda:writer", request_id="revisionOne", folder=self.folder,
                           draft=dict(url="https://docs.google.com/document/d/testDoc/edit", title="검토본"),
                           instruction="검토 결과를 채택하고 작성을 진행해줘", sources=self.sources,
                           runtime=Path(temp), executable=None, generate=Mock(return_value=dict(changes=[dict(
                               number=0, text=self.new, source="주자료", quote="수집 설계와 평가 기준")])))
        self.values = [self.old, self.other, docs.MARK]
        self.initial = [[0, self.old], [1, self.old], [2, docs.MARK]]
        self.rev = "before"
        with closing(docs._db(temp)) as db, db:
            db.execute("INSERT INTO drafts(assignment,folder,title,state,document,checks) VALUES(?,?,?,?,?,?)",
                       ("agenda:writer", self.folder, "검토본", "verified", "testDoc", json.dumps(self.initial)))
        self.enterContext(patch.object(docs, "_read_form", side_effect=lambda *a, **k:(self.read(),self.rev)))
        self.write = self.enterContext(patch.object(docs, "_call", side_effect=self.apply))

    def read(self):
        output = docs.FormParagraphs("tab")
        at = 1
        for value in self.values:
            style = {"bold": True} if value != docs.MARK else {"foregroundColor":{"color":{"rgbColor":{"red":1}}}}
            output[at] = value, [{"content":value, "textStyle":style}]
            at += docs._units(value) + 1
        return output

    def apply(self, method, params, *args):
        self.assertEqual(method, "batch_update_document")
        self.assertEqual(params["write_control"]["requiredRevisionId"], self.rev)
        text = self.values[0]
        for request in params["requests"]:
            if "insertText" in request:
                edit = request["insertText"]
                at = edit["location"]["index"] - 1
                self.assertEqual(edit["location"]["tabId"], "tab")
                text = text[:at] + edit["text"] + text[at:]
            else:
                area = request["deleteContentRange"]["range"]
                self.assertLessEqual(area["endIndex"]-1, len(text))
                text = text[:area["startIndex"]-1] + text[area["endIndex"]-1:]
        self.values[0] = text
        self.rev = "after"
        raise MissingMaterial("write acknowledgement lost")

    def test_update_same_doc_verified_after_lost_response_and_replay(self):
        receipt = continue_review_draft(**self.params)
        self.assertEqual(continue_review_draft(**self.params), receipt)
        self.assertEqual(receipt, {**self.params["draft"], "revision":"after"})
        self.assertEqual(self.values, [self.new, self.other, docs.MARK])
        self.write.assert_called_once()
        self.params["generate"].assert_called_once()
        self.assertEqual(set(self.params["generate"].call_args.args[2]["문단"]), {"0"})
        with self.assertRaises(MissingMaterial):
            continue_review_draft(**{**self.params, "instruction":"different instruction"})
        self.assertIsNone(docs.verified_draft_revision(self.params["runtime"], "agenda:writer", self.folder, "other"))

    def test_scope_primary_evidence_and_protected_target_required(self):
        generate = self.params["generate"]
        for change in (dict(number=2, text=self.new, source="주자료", quote="수집 설계와 평가 기준"),
                       dict(number=0, text=self.new, source="보조", quote="검토 범위에 있는 다른 근거"),
                       dict(number=0, text=self.new, source="주자료", quote="확인하지 못한 근거"),
                       dict(number=0, text=self.old, source="주자료", quote="수집 설계와 평가 기준")):
            generate.return_value = dict(changes=[change])
            with self.subTest(change=change), self.assertRaises(MissingMaterial):
                revision_plan(self.read(), self.initial, "선택", [*self.sources,
                              dict(name="보조", text="검토 범위에 있는 다른 근거를 기록했다.")], generate)
        self.write.assert_not_called()

    def test_later_manual_change_is_not_overwritten_after_uncertain_write(self):
        self.write.side_effect = lambda *a: None
        with self.assertRaises(MissingMaterial):
            continue_review_draft(**self.params)
        self.values[0], self.rev = self.other, "userRevision"
        with self.assertRaises(MissingMaterial):
            continue_review_draft(**self.params)
        self.write.assert_called_once()
        self.assertEqual(self.values[0], self.other)

