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
                return {"topic": "검토 결과 인계", "heading": author, "body": "인계 전에 원본 문서의 검토 범위를 확인합니다.",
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
        self.assertTrue(all("https://app.notion.com/p/" in m["text"] and m["thread_ts"] == fixture.ROOT
                            for m in results))
        self.assertEqual(len(notion.pages), 3)
        root, = (key for key in notion.pages if notion.parents[key] == notion.parent)
        self.assertEqual(sum(notion.parents[key] == root for key in notion.pages), 2)

        # Each participant reads both separate Notion bodies, then posts one
        # comparison after every original has been shared. A restarted role
        # adopts its posted comparison if Slack lost the delivery response.
        fetched = []
        def read(page_id, url, runtime, executable):
            key = page_id.replace("-", "")
            fetched.append(key)
            self.assertEqual(notion.parents[key], root)
            body = " ".join(fixture.stored_text(block) for block in notion.sections[key])
            return {"name": notion.pages[key][0], "text": body, "url": url}
        with patch("Agent.Common.meeting_peer_review.read_notion_material", side_effect=read):
            for role in self.questions:
                meeting.client.identity = fixture.ROLES[role]
                engine = meeting.engine(role)
                with engine.db() as db:
                    db.execute("UPDATE turns SET due=0 WHERE state='peers'")
                def compare(author, guide, data, schema):
                    other, = set(data["자료"]) - {author}
                    self.assertIn("원본 문서의 검토 범위", data["자료"][other]["text"])
                    return {"assessment": "인계 전에 대상 문서를 대조합니다.",
                            "evidence": [{"author": other, "quote": "인계 전에 원본 문서의 검토 범위를 확인합니다.",
                                          "impact": "인계 기준을 좁혔습니다."}]}
                engine.research = compare
                self.assertTrue(engine.process_next())
                meeting.client.drop_response = role == "Agent_Builder"
                self.assertTrue(engine.process_next())
                meeting.client.drop_response = False
                engine = meeting.engine(role)
                with engine.db() as db:
                    db.execute("UPDATE turns SET due=0")
                meeting.pump(engine)
                self.assertTrue(meeting.documents.publish("T1", notion, lambda row: True))
                with engine.db() as db:
                    db.execute("UPDATE turns SET due=0")
                meeting.pump(engine)
        reviews = [m for m in meeting.client.posts if m["metadata"]["event_payload"]["stage"] == "peer_review"]
        self.assertEqual(len(fetched), 4)
        self.assertEqual(len(reviews), 2)
        for msg in reviews:
            self.assertIn("인계 기준을 좁혔습니다", msg["text"])
            self.assertEqual(len(msg["metadata"]["event_payload"]["sources"]), 1)
        self.assertEqual(len(notion.pages), 3)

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

    def test_ordinary_request_can_open_reviews_and_chat_only_never_starts_a_round(self):
        meeting = self.meeting
        lead = meeting.engine()
        meeting.answer.update(review_requests=[{"role": role, "question": question}
                                               for role, question in self.questions.items()])
        self.assertTrue(lead.accept(meeting.event(self.source)))
        meeting.pump(lead)
        data = meeting.client.posts[-1]["metadata"]["event_payload"]
        self.assertEqual(data["review_roles"], list(self.questions))
        self.assertEqual(data["origin"], self.source["ts"])
        message = meeting.person("<@U1> 채팅에서만 바로 의견을 말해줘.", ts=fixture.THIRD, thread=fixture.ROOT)
        self.assertTrue(lead.accept(meeting.event(message)))
        meeting.pump(lead)
        self.assertNotIn("review_roles", meeting.client.posts[-1]["metadata"]["event_payload"])

    def test_peer_report_requires_each_distinct_original_and_quote(self):
        from Agent.Common.meeting_material import MissingMaterial
        from Agent.Common.meeting_peer_review import compare_papers
        mapping = {role: {"url": "https://app.notion.com/p/" + digit*32}
                   for role, digit in zip(self.questions, ("1","2"))}
        def source(page_id, url, runtime, executable):
            return {"text": "두 번 확인한 운영 기록", "name": "검토지", "url": url}
        with patch("Agent.Common.meeting_peer_review.read_notion_material", side_effect=source):
            for evidence in ([], [{"author": "Policy_Manager", "quote": "Slack에만 있는 말", "impact": "재검토"}]):
                with self.subTest(evidence=evidence), self.assertRaises(MissingMaterial):
                    compare_papers("Agent_Builder", mapping, "인계", ".", None,
                                   lambda *a: {"assessment": "검토 결과", "evidence": evidence})
            with self.assertRaises(MissingMaterial):
                compare_papers("Agent_Builder", dict.fromkeys(mapping, mapping["Agent_Builder"]), "인계", ".", None, None)

    def test_peer_excerpt_excludes_short_fragments_headers_and_unrelated_template_text(self):
        from Agent.Common.meeting_peer_review import evidence_excerpt
        source = {"name": "개발 문서 인계 조건에 관한 의견",
                  "text": "**프로젝트 : 공동 프로젝트 명칭 및 인계 기준**\n"
                          "개발 문서 인계 조건에 관한 의견\n"
                          "검토 범위가 바뀌면 담당자가 원문을 다시 읽습니다.\n"
                          "이 검토에서 별도로 제기된 사항이 없습니다."}
        for quote in ("원문", "다시 읽습니다", "공동 프로젝트 명칭 및 인계 기준", source["name"],
                      "이 검토에서 별도로 제기된 사항이 없습니다."):
            with self.subTest(quote=quote):
                self.assertIsNone(evidence_excerpt(quote, source))
        quote = "검토 범위가 바뀌면 담당자가 원문을 다시 읽습니다."
        self.assertEqual(evidence_excerpt(quote, source), quote)

    def recover_lost_peer_reply(self, change):
        from Agent.Common.mention_meeting import scope_stamp
        role = "Agent_Builder"
        meeting = self.meeting
        engine = meeting.engine(role)
        meeting.client.identity = fixture.ROLES[role]
        row = {"ts": fixture.SECOND, "thread": fixture.ROOT}
        stamp = scope_stamp(*engine.audience("C1"))
        answer = engine.followup(row, "근거 : 동료가 확인한 운영 기준을 함께 적용합니다.", "peer_review", "archive_peer")
        answer["_peer_doc"] = {"kind": "peer_review", "topic": "인계", "heading": "검토",
                               "body": answer["text"], "summary": "동료 근거 확인", "missing": ""}
        with engine.db() as db:
            db.execute("INSERT INTO turns(app,team,channel,ts,thread,state,response) VALUES(?,?,?,?,?,'ready',?)",
                       ("A3", "T1", "C1", row["ts"], row["thread"], json.dumps([stamp, answer])))
        meeting.client.drop_response = True
        self.assertTrue(engine.process_next())
        meeting.client.drop_response = False
        post = meeting.client.posts[0]
        if change == "duplicate":
            meeting.client.messages.append({**post, "ts": "1795839245.000001"})
        elif change == "edited":
            post["edited"] = {"ts": "1795839245.000001"}
        elif change == "text":
            post["text"] = "원문과 다른 회신"
        elif change == "blocks":
            post["blocks"] = []
        elif change == "metadata":
            post["metadata"]["event_payload"]["to"] = "Policy_Manager"
        elif change == "deleted":
            meeting.client.messages[-1] = {"type": "message", "subtype": "message_deleted", "hidden": True,
                "ts": post["ts"], "thread_ts": row["thread"], "previous_message": post}
        elif change == "original":
            post["blocks"][0]["block_id"] = "slack-generated-id"
        elif change == "scope":
            # Each otherwise matching post has either a different author, channel or thread.
            meeting.client.messages[-1] = {**post, "channel": "C5"}
            meeting.client.messages.append({**post, "thread_ts": fixture.THIRD})
            meeting.client.messages.append({**post, **fixture.POLICY, "user": fixture.POLICY["bot_user_id"]})
        engine = meeting.engine(role)
        for _ in range(3 if change == "scope" else 1):
            with engine.db() as db:
                db.execute("UPDATE turns SET due=0")
            self.assertTrue(engine.process_next())
        with engine.db() as db:
            entry = db.execute("SELECT state,response FROM turns").fetchone()
        _, saved = json.loads(entry["response"])
        self.assertEqual(len(meeting.client.posts), 1)
        if change == "original":
            self.assertEqual(entry["state"], "archiving")
            self.assertEqual(saved["_post_ts"], post["ts"])
            with patch.object(meeting.documents, "submit", wraps=meeting.documents.submit) as submit:
                self.assertTrue(engine.process_next())
                submit.assert_called_once_with("T1", "C1", row["thread"], post["ts"], role, stamp, answer["_peer_doc"])
        else:
            self.assertEqual(entry["state"], "delivery_review")
            self.assertIn("_delivery_review", saved)
            self.assertNotIn("_post_ts", saved)
            with patch.object(meeting.documents, "submit") as submit:
                self.assertFalse(meeting.engine(role).process_next())
                submit.assert_not_called()
        self.assertEqual(len(meeting.client.posts), 1)

    def test_lost_peer_reply_accepts_one_exact_original(self):
        self.recover_lost_peer_reply("original")

    def test_lost_peer_reply_stops_on_duplicate(self):
        self.recover_lost_peer_reply("duplicate")

    def test_lost_peer_reply_stops_on_edited_original_even_with_same_content(self):
        self.recover_lost_peer_reply("edited")

    def test_lost_peer_reply_stops_on_changed_text(self):
        self.recover_lost_peer_reply("text")

    def test_lost_peer_reply_stops_on_changed_display_blocks(self):
        self.recover_lost_peer_reply("blocks")

    def test_lost_peer_reply_stops_on_changed_metadata(self):
        self.recover_lost_peer_reply("metadata")

    def test_lost_peer_reply_stops_on_deleted_original(self):
        self.recover_lost_peer_reply("deleted")

    def test_lost_peer_reply_checks_author_thread_and_channel_and_bounds_read_retries(self):
        self.recover_lost_peer_reply("scope")

    def test_missing_or_spoofed_document_share_never_starts_comparison(self):
        meeting = self.meeting
        engine = meeting.engine("Agent_Builder")
        row = {"ts": fixture.SECOND, "channel": "C1", "team": "T1", "thread": fixture.ROOT}
        answer = {"_peers": list(self.questions), "_started": 1}
        papers = [{"role": role, "url": "https://app.notion.com/p/" + digit*32, "ts": row["ts"]}
                  for role, digit in zip(self.questions, ("1","2"))]
        for paper in papers:
            role = paper["role"]
            ident = fixture.ROLES[role]
            meeting.client.messages.append({**ident, "user": ident["bot_user_id"], "ts": fixture.THIRD,
                "thread_ts": fixture.ROOT, "text": paper["url"], "metadata": {"event_type": "agent_meeting_opinion_v1",
                "event_payload": {"stage": "result", "trigger": row["ts"], "thread": fixture.ROOT}}})
        meeting.client.messages[-1]["app_id"] = "AOTHER"
        with patch.object(engine.documents, "saved_papers", return_value=papers), \
                patch("Agent.Common.mention_meeting.compare_papers") as compare:
            state, result, _ = engine.peer_turn(row, engine.audience("C1"), answer)
            self.assertEqual(state, "ready")
            self.assertEqual(result["metadata"]["event_payload"]["stage"], "peer_wait")
            self.assertIn("Policy_Manager", result["text"])
            meeting.person("회의록 정리해 줘", ts="1795839250.000000", thread=fixture.ROOT)
            _, result, _ = engine.peer_turn(row, engine.audience("C1"), result)
            self.assertEqual(result["metadata"]["event_payload"]["stage"], "peer_incomplete")
            compare.assert_not_called()
