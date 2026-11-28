import json
import unittest
from unittest.mock import patch

from Agent.Common.tests import test_mention_meeting as fixture


class ReviewHandoffTest(unittest.TestCase):
    def setUp(self):
        self.meeting = fixture.MeetingTest()
        builder = {"app_id": "A3", "bot_id": "B3", "bot_user_id": "U3"}
        self.enterContext(patch.dict(fixture.ROLES, Agent_Builder=builder))
        self.meeting.setUp()
        self.addCleanup(self.meeting.doCleanups)
        config = json.loads(self.meeting.registry.read_text())
        config["chatgpt_review"] = {"channel_id": "C1", "app_id": "A4"}
        self.meeting.registry.write_text(json.dumps(config))
        self.meeting.person("검토 결과 인계 회의")
        self.source = self.meeting.person("<@U1> 자료를 읽고 인계 기준을 검토해 줘.",
                                          ts=fixture.SECOND, thread=fixture.ROOT)
        self.source["app_id"] = "A4"
        self.questions = {"Agent_Builder": "구현 인계에 필요한 근거는 무엇인가요?",
                          "Policy_Manager": "자료 개정 후 어떤 범위를 다시 검토해야 하나요?"}

    def replay(self, engine):
        return engine.replay_review("C1", fixture.ROOT, fixture.SECOND, self.questions)

    def test_one_replay_calls_two_registered_roles_and_returns_two_document_links(self):
        meeting = self.meeting
        lead = meeting.engine()
        self.assertTrue(self.replay(lead))
        self.assertFalse(self.replay(lead))
        self.assertTrue(lead.accept(meeting.event(self.source)))
        meeting.pump(meeting.engine())
        handoff, = meeting.client.posts
        self.assertEqual(handoff["metadata"]["event_payload"]["review_roles"], list(self.questions))
        self.assertEqual(handoff["thread_ts"], fixture.ROOT)
        notion = fixture.MemoryNotion()
        seen = {}
        from Agent.Common.meeting_material import source_material
        def read_synthetic_material(messages, client, channel, runtime, executable, previous):
            return source_material(messages, client, channel, runtime, executable)
        self.enterContext(patch("Agent.Common.mention_meeting.source_material", read_synthetic_material))
        for role, question in self.questions.items():
            identity = fixture.ROLES[role]
            engine = meeting.engine(role)
            self.assertIn(f"<@{identity['bot_user_id']}> {question}", handoff["text"])
            notify = {"type": "message_metadata_posted", "team_id": "T1", "app_id": "A1",
                      "channel_id": "C1", "message_ts": handoff["ts"], "metadata": handoff["metadata"]}
            self.assertTrue(engine.accept(meeting.event(notify, identity["app_id"])))
            self.assertTrue(engine.accept(meeting.event(handoff, identity["app_id"])))
            meeting.client.identity = identity
            call_count = len(meeting.calls)
            self.assertTrue(engine.process_next())
            self.assertEqual(len(meeting.calls), call_count)
            self.assertTrue(engine.process_next())
            self.assertIn("담당 질문을 받았습니다.", meeting.client.posts[-1]["text"])
            def research(author, guide, data, schema):
                seen[author] = data["요청"]
                return {"topic": "검토 결과 인계", "heading": author, "body": "확인한 기준",
                        "summary": "기준을 확인했습니다.", "missing": "",
                        "evidence": [{"source": 0, "quote": "검토 결과 인계 회의"}]}
            engine.research = research
            self.assertTrue(engine.process_next())
            self.assertTrue(meeting.documents.publish("T1", notion, lambda row: True))
            meeting.pump(engine)
        self.assertEqual(seen, self.questions)
        self.assertFalse(self.replay(meeting.engine()))
        meeting.pump(meeting.engine())
        self.assertEqual(len(meeting.client.posts), 5)
        results = [m for m in meeting.client.posts if m["metadata"]["event_payload"]["stage"] == "result"]
        self.assertEqual({m["app_id"] for m in results}, {"A2", "A3"})
        self.assertTrue(all("https://www.notion.so/" in m["text"] and m["thread_ts"] == fixture.ROOT
                            for m in results))
        self.assertEqual(len(notion.pages), 1)

    def test_replay_and_multi_handoff_require_exact_source_sender_mentions_and_scope(self):
        lead = self.meeting.engine()
        self.source["edited"] = {"user": fixture.HUMAN}
        self.assertFalse(self.replay(lead))
        del self.source["edited"]
        with patch.object(lead, "formal_thread", return_value=True):
            self.assertFalse(self.replay(lead))
        with self.assertRaises(ValueError):
            lead.replay_review("C1", fixture.ROOT, fixture.SECOND, {"Project_Manager": "검토해 주세요."})
        self.assertTrue(self.replay(lead))
        self.meeting.pump(lead)
        handoff, = self.meeting.client.posts
        policy = self.meeting.engine("Policy_Manager")
        self.assertTrue(policy.accept(self.meeting.event(handoff, "A2")))
        # No visible role mention, or one supplied by an unrelated participant, is insufficient.
        for change in ({"text": handoff["text"].replace("<@U2>", "Policy_Manager")},
                       {**fixture.ROLES["Agent_Builder"], "user": "U3"}):
            bad = {**handoff, **change}
            self.meeting.client.messages[-1] = bad
            self.assertIsNone(policy.prepare({"channel": "C1", "ts": handoff["ts"], "thread": fixture.ROOT,
                                              "response": None}, *policy.audience("C1")))
        self.meeting.client.messages[-1] = handoff
        self.source["app_id"] = "A5"
        self.meeting.pump(policy)
        self.assertEqual(self.meeting.client.posts, [handoff])
