import json
import sqlite3
import unittest
from hashlib import sha256
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from Agent.Common.meeting_documents import MeetingDocuments
from Agent.Common.meeting_material import MissingMaterial
from Agent.Common.mention_meeting import MentionMeeting
from Agent.Common.project_sources import read_project_sources as read_folder_sources
from Agent.Common.tests.test_mention_meeting import MemoryNotion, Slack
from Agent.Common.tests.test_project_sources import connector
from Agent.Project_Lead.meeting_protocol import PROJECT_WORK_ROLES, ROLE_REQUEST, meta
from Agent.Project_Lead.meeting_store import SCHEMA


ANALYST, WRITER, LEAD = 'Position_Analyst', 'Application_Writer', 'Project_Lead'
ROLES = {role: dict(app_id=f'A{i}', bot_id=f'B{i}', bot_user_id=f'U{i}')
         for i, role in enumerate((LEAD, ANALYST, WRITER), start=1)}
CHANNEL, ROOT = 'CPROJECT', '1910000000.000001'
AGENDA = 'M-' + CHANNEL + '-' + ROOT.replace('.', '')


class ProjectWorkReceiverTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.projects = self.root / 'projects.sqlite3'
        self.registry = self.root / 'roles.json'
        self.registry.write_text(json.dumps(dict(team_id='T1', user_id='U99', roles=ROLES, channels={})))
        self.docs = MeetingDocuments(self.root / 'papers.sqlite3')
        self.slack, self.notion = Slack(), MemoryNotion()
        self.slack.conversations_members = lambda **k: {'members': ['U1', 'U2', 'U3', 'U99']}
        self.slack.messages.append(dict(channel=CHANNEL, ts=ROOT, user='U99', text='자료를 검토해 주세요.'))
        self.refs = ['Project/material.txt']
        self.project = dict(owner='U99', active_users=['U99'], roles=[ANALYST, WRITER], verified=ROLES)
        self.meeting = dict(project='PJ1', project_work=1, stage='roles', source_refs=self.refs,
                            requests={}, tasks={}, results={})
        with closing(sqlite3.connect(self.projects)) as db, db:
            db.executescript(SCHEMA)
            db.execute('INSERT INTO lead_projects VALUES(?,?,?,?,?,?)',
                       ('PJ1', 'T1', '자료 검토', CHANNEL, 'ready', json.dumps(self.project)))
        self.sources = [dict(name='원본', kind='local', url='', text='지정 원본의 검증용 문장입니다.', external=True)]
        self.read = self.enterContext(patch('Agent.Common.project_sources.read_project_sources', return_value=self.sources))
        self.generate = self.enterContext(patch('Agent.Common.meeting_receiver.structured', side_effect=self.analyze))

    @staticmethod
    def analyze(role, guide, context, spec, **kwargs):
        return dict(topic='프로젝트 자료 검토', heading='검토 결과', summary='기준을 나눠 반영했습니다.',
                    body='자료의 근거와 역할별 판단입니다.', gaps=[], disagreement='이견 없음', impact='결과를 확인함',
                    evidence=[dict(source=i, quote=s['text'][:10], basis='본문에서 확인한 업무 기준')
                              for i, s in enumerate(context['자료'])])

    def engine(self, role):
        return MentionMeeting(role, self.root / role, self.slack,
                              {**ROLES[role], 'team_id':'T1', 'user_id':'U99', 'channel_id':'CPRIVATE'},
                              registry_path=self.registry, projects_path=self.projects, documents=self.docs)

    def assign(self, role, *, depends=(), state='sent', suffix=''):
        key = 'R-' + ROLES[role]['app_id'] + suffix
        ts = f'{int(self.slack.messages[-1]["ts"].split(".")[0]) + 1}.000002'
        payload = dict(project_work=1, paper_workflow=1, project_id='PJ1', project_name='자료 검토',
                       agenda_id=AGENDA, agenda_title='원문 검토', thread_ts=ROOT, request_id=key, role=role,
                       recipient_app_id=ROLES[role]['app_id'], sender_role=LEAD, question='무엇이 필요한가요?',
                       constraints='원본을 기준으로 작성', expected='판단과 근거', delivery_id=key)
        msg = dict(channel=CHANNEL, type='message', ts=ts, thread_ts=ROOT, app_id='A1', bot_id='B1',
                   user='U1', text='검토 요청', metadata=meta(ROLE_REQUEST, **payload))
        self.slack.messages.append(msg)
        self.meeting['requests'][role] = dict(id=key, state='sent')
        self.meeting['tasks'][role] = dict(depends=list(depends))
        with closing(sqlite3.connect(self.projects)) as db, db:
            db.execute('INSERT OR REPLACE INTO lead_meetings VALUES(?,?,?,?)',
                       (AGENDA, CHANNEL, ROOT, json.dumps(self.meeting)))
            db.execute('INSERT INTO lead_outbox(delivery, channel, thread, text, metadata, state, slack_ts) '
                       'VALUES(?,?,?,?,?,?,?)', (key, CHANNEL, ROOT, '검토 요청', json.dumps(msg['metadata']), state,
                                                  ts if state=='sent' else None))
        return dict(type='event_callback', team_id='T1', api_app_id=ROLES[role]['app_id'], event=msg)

    def drain(self, engine):
        self.slack.identity = ROLES[engine.role]
        for _ in range(12):
            with engine.db() as db:
                db.execute(f'UPDATE {engine.project_receiver.table} SET due=0')
            worked = engine.process_next()
            self.docs.publish('T1', self.notion, lambda row: True)
            if not worked:
                return
        self.fail('참여 역할 작업이 완료되지 않았습니다.')

    def test_missing_socket_event_recovers_real_request_and_writer_reads_saved_analyst_page(self):
        event = self.assign(ANALYST)
        analyst = self.engine(ANALYST)
        self.drain(analyst)
        self.assertTrue(self.engine(ANALYST).accept(event))
        self.drain(analyst)
        self.assertEqual(len(self.slack.posts), 2)
        self.assertIn('[접수]', self.slack.posts[0]['text'])
        result = self.slack.posts[-1]['metadata']['event_payload']
        self.assertEqual(result['work_status'], 'ready')
        self.assertIn(result['paper_url'], self.slack.posts[-1]['text'])
        self.assertNotIn(self.sources[0]['text'], str(self.slack.posts))
        self.read.assert_called_once()
        self.assertEqual(self.read.call_args.args[0], self.refs)
        self.meeting['results'][ANALYST] = dict(paper_url=result['paper_url'], request_ts=event['event']['ts'])
        self.sources.append(dict(name='분석 결과', kind='notion', url=result['paper_url'],
                                 text='검증된 분석 자료의 내용입니다.', external=True))
        writer = self.engine(WRITER)
        self.assertTrue(writer.accept(self.assign(WRITER, depends=[ANALYST])))
        self.drain(writer)
        self.assertEqual(self.read.call_args.args[0], [result['paper_url'], *self.refs])
        self.assertEqual(len(self.slack.posts), 4)
        self.assertEqual(self.slack.posts[-1]['app_id'], ROLES[WRITER]['app_id'])
        self.assertEqual(self.slack.posts[-1]['thread_ts'], ROOT)

    def test_unreadable_source_gives_lead_a_blocked_result_without_fabricating_a_paper(self):
        self.read.return_value = [dict(name='원본', text='', unavailable='읽기 권한 없음')]
        agent = self.engine(ANALYST)
        agent.accept(self.assign(ANALYST))
        self.drain(agent)
        self.assertEqual(len(self.slack.posts), 2)
        data = self.slack.posts[-1]['metadata']['event_payload']
        self.assertEqual(data['work_status'], 'blocked')
        self.assertNotIn('paper_url', data)
        self.assertNotIn('첨부', self.slack.posts[-1]['text'])
        self.generate.assert_not_called()

    def test_delivery_race_waits_for_verified_lead_timestamp_and_rejects_substituted_assignment(self):
        agent = self.engine(ANALYST)
        event = self.assign(ANALYST, state='sending')
        msg = event['event']
        self.assertFalse(agent.accept({**event, 'event': {**msg, 'bot_id':'BOTHER'}}))
        replaced = {**msg['metadata']['event_payload'], 'sources':'an unapproved new source'}
        self.assertFalse(agent.accept({**event, 'event': {**msg, 'metadata':meta(ROLE_REQUEST, **replaced)}}))
        self.assertTrue(agent.accept(event))
        self.assertTrue(agent.process_next())
        self.read.assert_not_called()
        with closing(sqlite3.connect(self.projects)) as db, db:
            db.execute("UPDATE lead_outbox SET state='sent',slack_ts=?", (msg['ts'],))
        self.drain(agent)
        self.assertEqual(len(self.slack.posts), 2)

    def test_approved_kickoff_runs_real_lead_and_role_receivers_to_owner_question(self):
        from Agent.Project_Lead.meeting_protocol import QUESTION, RECORD_REQUEST
        from Agent.Project_Lead.tests.test_project_kickoff_work import KickoffWorkTests
        from Agent.Project_Lead.tests.test_meetings import ROLES as members, SCOPE

        scenario = KickoffWorkTests()
        scenario.setUp()
        self.addCleanup(scenario.doCleanups)
        case = scenario.case
        case.flow.documents = self.docs
        roster = {**members, LEAD: SCOPE}
        self.registry.write_text(json.dumps(dict(team_id=SCOPE['team_id'], user_id=SCOPE['user_id'],
                                                 roles=roster, channels={})))
        active = [LEAD]
        def post(**message):
            identity = roster[active[0]]
            ts = case.slack.timestamp()
            case.slack.posts.append({**message, 'ts':ts, 'type':'message', 'app_id':identity['app_id'],
                                     'bot_id':identity['bot_id'], 'user':identity['bot_user_id']})
            return {'ts':ts}
        case.slack.chat_postMessage = post
        _, root = scenario.kickoff()
        for role in (ANALYST, WRITER):
            active[0] = role
            engine = MentionMeeting(role, self.root / role, case.slack,
                {**SCOPE, **members[role], 'channel_id':'CPRIVATE'}, registry_path=self.registry,
                projects_path=case.path, documents=self.docs)
            call = next(p for p in case.posts(ROLE_REQUEST, root) if p['metadata']['event_payload']['role']==role)
            self.assertTrue(engine.accept(dict(type='event_callback', team_id=SCOPE['team_id'],
                                               api_app_id=members[role]['app_id'], event=call)))
            for _ in range(12):
                with engine.db() as db:
                    db.execute('UPDATE meeting_requests SET due=0')
                ran = engine.process_next()
                self.docs.publish(SCOPE['team_id'], self.notion, lambda r: True)
                if not ran:
                    break
            result = case.slack.posts[-1]
            data = result['metadata']['event_payload']
            self.assertEqual((data.get('work_status'), result['user']), ('ready', members[role]['bot_user_id']))
            self.assertIn(data['paper_url'], result['text'])
            if role == ANALYST:
                self.sources.append(dict(name='선행 역할 원본', kind='notion', url=data['paper_url'],
                                         external=True, text='승인된 프로젝트의 분석 결과입니다.'))
            active[0] = LEAD
            self.assertTrue(case.service.receive(dict(type='event_callback', event_id=f'Ev{case.slack.serial}', team_id=SCOPE['team_id'],
                                                      api_app_id=SCOPE['app_id'], event=result)))
            case.run_pending()
        self.assertEqual(set(case.meeting(root)['results']), {ANALYST, WRITER})
        self.assertEqual(len(case.posts(QUESTION, root)), 1)
        self.assertFalse(case.posts(RECORD_REQUEST, root))
        lead_mentions = MentionMeeting(LEAD, self.root / LEAD, case.slack, SCOPE, registry_path=self.registry,
                                      projects_path=case.path, documents=self.docs)
        discussion = case.payload('CNEW1', '<@ULEAD> 다른 선택지도 비교해줘', root)
        self.assertTrue(lead_mentions.accept(discussion))
        confirmed = case.payload('CNEW1', '<@ULEAD> A로 확정하자', root)
        self.assertFalse(lead_mentions.accept(confirmed))
        self.assertTrue(case.service.receive(confirmed))
        case.run_pending()
        self.assertEqual(len(case.meeting(root)['decision_log']), 1)

    def test_writer_uses_same_draft_assignment_after_a_new_request_in_the_same_agenda(self):
        self.meeting['draft_folder'] = 'https://drive.google.com/drive/folders/demoInput'
        draft = dict(title='검토용 초안', url='https://docs.google.com/document/d/demoDoc/edit')
        with patch('Agent.Common.project_draft.create_review_draft', side_effect=[MissingMaterial('본문 확인 대기'), draft]) as create:
            writer = self.engine(WRITER)
            for suffix in ('', '-again'):
                self.assertTrue(writer.accept(self.assign(WRITER, suffix=suffix)))
                self.drain(writer)
                if suffix:
                    self.assertIn(draft['url'], self.slack.posts[-1]['text'])
                else:
                    self.assertEqual(self.slack.posts[-1]['metadata']['event_payload']['work_status'], 'blocked')
            self.assertEqual([call.kwargs['assignment'] for call in create.call_args_list],
                             [AGENDA + ':Application_Writer'] * 2)
            self.assertEqual(create.call_args.kwargs['refs'], self.refs)
            self.assertEqual(self.generate.call_count, 2)
            with writer.db() as db:
                self.assertEqual(db.execute('SELECT COUNT(DISTINCT request_id) FROM project_writer_reviews').fetchone()[0], 2)

    def writer_final_case(self, *, include_folder=True, assignment=None):
        from Agent.Common import project_draft
        folder = 'https://drive.google.com/drive/folders/demoInput'
        self.meeting['draft_folder'] = folder
        self.refs.extend(['Project/자료' + str(i) for i in range(5)])
        if include_folder:
            self.refs.append(folder)
        analyst = self.engine(ANALYST)
        event = self.assign(ANALYST)
        analyst.accept(event)
        self.drain(analyst)
        url = self.slack.posts[-1]['metadata']['event_payload']['paper_url']
        self.meeting['results'][ANALYST] = dict(paper_url=url, request_ts=event['event']['ts'])
        notion = dict(name='선행 분석', kind='notion', url=url, external=True, text='자료에서 직접 확인한 추천 근거입니다.')
        self.read.return_value = [notion]
        writer = self.engine(WRITER)
        with closing(project_draft._db(self.root / WRITER)) as db, db:
            db.execute("INSERT INTO drafts(assignment,folder,title,state,document) VALUES(?,?,?,?,?)",
                       (assignment or AGENDA + ':' + WRITER, folder, '자료 검토 — 검토본', 'verified', 'exampleDoc'))
        loc = self.enterContext(patch('Agent.Common.project_draft._call', return_value={
            'id':'exampleDoc', 'title':'자료 검토 — 검토본', 'mime_type':project_draft.NATIVE, 'parent_ids':['demoInput']}))
        paragraphs = project_draft.FormParagraphs('exampleTab')
        paragraphs[1] = ('선행 분석을 바탕으로 작성한 실제 검토본입니다.', [])
        read_form = self.enterContext(patch('Agent.Common.project_draft._read_form', return_value=(paragraphs, 'rev')))
        create = self.enterContext(patch('Agent.Common.project_draft.create_review_draft'))
        return writer, url, loc, read_form, create

    def test_verified_writer_checks_two_live_sources_without_changing_original_scope(self):
        writer, url, loc, read_form, create = self.writer_final_case()
        originals = self.refs.copy()
        self.assertEqual(len(originals), 7)
        writer.accept(self.assign(WRITER, depends=[ANALYST]))
        self.drain(writer)
        self.assertEqual(self.read.call_args.args[0], [url])
        loc.assert_called_once()
        read_form.assert_called_once()
        create.assert_not_called()
        payload = self.slack.posts[-1]['metadata']['event_payload']
        self.assertEqual(payload['work_status'], 'ready')
        self.assertIn('exampleDoc', payload['draft_url'])
        analysis = self.generate.call_args.args[2]
        self.assertEqual([entry['kind'] for entry in analysis['자료']], ['notion', 'drive'])
        self.assertIn('다시 검토했다고 쓰지 않는다', analysis['요청'])
        with closing(sqlite3.connect(self.projects)) as db:
            saved = json.loads(db.execute('SELECT body FROM lead_meetings WHERE id=?', (AGENDA,)).fetchone()[0])
        self.assertEqual(saved['source_refs'], originals)

    def owner_action(self, role, kind, owner_ts, text, *, folder=None):
        first = self.meeting['requests'][role].copy()
        event = self.assign(role, depends=self.meeting['tasks'][role].get('depends', []), suffix='-next')
        msg = event['event']
        data = msg['metadata']['event_payload']
        data.update(work_action=kind, owner_ts=owner_ts)
        key = data['request_id']
        self.meeting.update(stage='decision' if kind=='revise_paper' else 'confirmed', question=dict(id='Q-current'))
        self.meeting['requests'][role] = first
        action = dict(role=role, action=kind, owner_ts=owner_ts, instruction=text, question_id='Q-current',
                      state='queued', source_refs=self.refs.copy(), draft_folder=folder,
                      paper_url=self.meeting['results'][role]['paper_url'])
        if kind=='continue_draft':
            action['document_url'] = 'https://docs.google.com/document/d/exampleDoc/edit'
        self.meeting['work_actions'] = {key:action}
        with closing(sqlite3.connect(self.projects)) as db, db:
            db.execute('UPDATE lead_meetings SET body=?', (json.dumps(self.meeting),))
            db.execute('UPDATE lead_outbox SET metadata=? WHERE delivery=?', (json.dumps(msg['metadata']),key))
        return event

    def test_decision_wait_role_revision_pins_owner_and_original_notion_page(self):
        engine = self.engine(ANALYST)
        first = self.assign(ANALYST)
        engine.accept(first)
        self.drain(engine)
        page = self.slack.posts[-1]['metadata']['event_payload']['paper_url']
        self.meeting['results'][ANALYST] = dict(paper_url=page, request_ts=first['event']['ts'])
        text = '제 담당 Notion 문서의 근거를 표로 비교해 주세요.'
        ts = str(int(self.slack.messages[-1]['ts'].split('.')[0])+1) + '.111111'
        owner = dict(channel=CHANNEL,thread_ts=ROOT,ts=ts,user='U99',text=text)
        self.slack.messages.append(owner)
        event = self.owner_action(ANALYST,'revise_paper',ts,text)
        self.assertTrue(engine.accept(event))
        self.read.return_value = [dict(name='원본 자료', kind='notion', url=page, text='담당 역할의 원래 판단과 근거입니다.', external=True)]
        self.slack.identity = ROLES[ANALYST]
        for _ in range(4):
            engine.process_next()
            with engine.db() as db:
                row = db.execute("SELECT state,response FROM meeting_requests WHERE request_id=?", ('R-A2-next',)).fetchone()
            if row and row['state']=='waiting_paper':
                break
        bundle = json.loads(row['response'])
        self.assertEqual((bundle['document']['revises_url'], bundle['document']['revision_instruction']), (page,text))
        self.assertEqual(bundle['reply']['metadata']['event_payload']['owner_ts'], ts)
        self.assertEqual(self.meeting['stage'],'decision')

    def test_acceptance_continues_existing_writer_doc_and_replies_once(self):
        engine, analyst_url, _, _, create = self.writer_final_case()
        initial = self.assign(WRITER, depends=[ANALYST])
        engine.accept(initial)
        self.drain(engine)
        writer_url = self.slack.posts[-1]['metadata']['event_payload']['paper_url']
        self.meeting['results'][WRITER] = dict(paper_url=writer_url, request_ts=initial['event']['ts'])
        self.slack.identity = ROLES[WRITER]
        ts = str(int(self.slack.messages[-1]['ts'].split('.')[0])+1) + '.111111'
        text = '해당 자료로 채택할게 작성을 진행해줘'
        self.slack.messages.append(dict(channel=CHANNEL,thread_ts=ROOT,ts=ts,user='U99',text=text))
        event = self.owner_action(WRITER,'continue_draft',ts,text,folder=self.meeting['draft_folder'])
        self.read.side_effect = lambda refs,**kw:[dict(name=u, kind='notion', url=u, text='담당 역할의 원문 검토 근거입니다.')
                                                  for u in refs if u in (writer_url, analyst_url)]
        receipt = dict(title='기존 검토본', url='https://docs.google.com/document/d/exampleDoc/edit', revision='newRev')
        with patch('Agent.Common.project_draft_revision.continue_review_draft', return_value=receipt) as revise:
            for _ in range(2):
                self.assertTrue(engine.accept(event))
                self.drain(engine)
            revise.assert_called_once()
            create.assert_not_called()
        replies = [p for p in self.slack.posts if p.get('metadata',{}).get('event_payload',{}).get('work_action')]
        self.assertEqual(len(replies),1)
        self.assertEqual((replies[0]['user'],replies[0]['thread_ts']),('U3',ROOT))
        final = replies[0]['metadata']['event_payload']
        self.assertEqual((final['draft_revision'],final['draft_url'],final['paper_url'],final['owner_ts']),
                         ('newRev',receipt['url'],writer_url,ts))

    def test_amended_primary_source_is_content_bound_before_revising(self):
        engine, analyst_url, _, _, _ = self.writer_final_case()
        initial = self.assign(WRITER, depends=[ANALYST])
        engine.accept(initial)
        self.drain(engine)
        writer_url = self.slack.posts[-1]['metadata']['event_payload']['paper_url']
        self.meeting['results'][WRITER] = dict(paper_url=writer_url, request_ts=initial['event']['ts'])
        pdf = self.root / 'Project' / 'main.pdf'
        pdf.parent.mkdir()
        pdf.write_bytes(b'%PDF verified test input')
        self.refs.append(str(pdf))
        ts = str(int(self.slack.messages[-1]['ts'].split('.')[0])+1) + '.111111'
        text = '이 자료로 채택할게 작성을 진행해줘'
        self.slack.messages.append(dict(channel=CHANNEL,thread_ts=ROOT,ts=ts,user='U99',text=text))
        event = self.owner_action(WRITER,'continue_draft',ts,text,folder=self.meeting['draft_folder'])
        key = event['event']['metadata']['event_payload']['request_id']
        action = self.meeting['work_actions'][key]
        action.update(primary_source_ref=str(pdf), primary_source_sha256=sha256(pdf.read_bytes()).hexdigest(),
                      source_authority='operator_amendment')
        with closing(sqlite3.connect(self.projects)) as db, db:
            db.execute('UPDATE lead_meetings SET body=?', (json.dumps(self.meeting),))
        material = dict(name='메인 PDF', kind='local', text='지정한 주자료의 실제 업무 내용입니다.', url='')
        self.read.side_effect = lambda refs,**kw:[material if u==str(pdf) else dict(
            name=u,kind='notion',url=u,text='확인된 역할의 판단과 과제별 근거입니다.') for u in refs]
        with patch('Agent.Common.project_sources.ROOT',self.root), patch(
                'Agent.Common.project_draft_revision.continue_review_draft', return_value=dict(
                    title='검토본',url=action['document_url'],revision='changed')) as revise:
            engine.accept(event)
            self.drain(engine)
        self.assertEqual(revise.call_args.kwargs['sources'][0], dict(material,primary=True))
        self.assertEqual(revise.call_args.kwargs['instruction'],text)
        self.assertEqual(self.read.call_args.args[0], [str(pdf)])

    def test_verified_draft_does_not_replace_missing_owner_folder_approval(self):
        writer, _, loc, read_form, create = self.writer_final_case(include_folder=False)
        writer.accept(self.assign(WRITER, depends=[ANALYST]))
        self.drain(writer)
        self.assertEqual(self.slack.posts[-1]['metadata']['event_payload']['work_status'], 'blocked')
        self.assertIn('원래 자료 목록', self.slack.posts[-1]['text'])
        loc.assert_not_called()
        read_form.assert_not_called()
        create.assert_not_called()

    def test_final_delivery_blocks_missing_dependency_and_never_recreates_document(self):
        writer, _, _, _, create = self.writer_final_case()
        self.read.return_value = [dict(name='읽기 오류', text='')]
        writer.accept(self.assign(WRITER, depends=[ANALYST]))
        self.drain(writer)
        self.assertEqual(self.slack.posts[-1]['metadata']['event_payload']['work_status'], 'blocked')
        self.assertIn('선행 담당자', self.slack.posts[-1]['text'])
        create.assert_not_called()

    def test_draft_from_another_agenda_cannot_trigger_shortened_source_check(self):
        writer, url, loc, read_form, create = self.writer_final_case(assignment='other-agenda:' + WRITER)
        create.side_effect = MissingMaterial('새 검토본 대기')
        writer.accept(self.assign(WRITER, depends=[ANALYST]))
        self.drain(writer)
        self.assertEqual(self.read.call_args.args[0], [url, *self.refs])
        loc.assert_not_called()
        read_form.assert_not_called()
        create.assert_called_once()

    def interrupted_writer(self):
        from Agent.Common import project_draft
        writer, _, _, _, create = self.writer_final_case(assignment='other-agenda:' + WRITER)
        self.read.return_value = [*self.read.return_value, *self.sources]
        self.generate.reset_mock()
        def write_before_interrupt(**kwargs):
            with writer.db() as db:
                paper = db.execute("SELECT phase,paper FROM project_writer_reviews").fetchone()
                self.assertEqual(paper['phase'], 'initial')
                self.assertEqual(json.loads(paper['paper'])[0]['summary'], '기준을 나눠 반영했습니다.')
            with closing(project_draft._db(self.root / WRITER)) as db, db:
                db.execute("INSERT INTO drafts(assignment,folder,title,state,document) VALUES(?,?,?,?,?)",
                           (kwargs['assignment'], kwargs['folder'], '자료 검토 — 검토본', 'verified', 'exampleDoc'))
            raise OSError('검토본 저장 후 작업자 중단')
        create.side_effect = write_before_interrupt
        writer.accept(self.assign(WRITER, depends=[ANALYST]))
        self.slack.identity = ROLES[WRITER]
        for _ in range(3):
            writer.process_next()
            if create.called:
                break
        create.assert_called_once()
        self.generate.assert_called_once()
        return self.engine(WRITER), create

    def test_saved_opinion_survives_worker_restart_and_notion_publish_retry(self):
        writer, create = self.interrupted_writer()
        children = self.notion.children
        failed = []
        def fail_once(parent):
            if not failed:
                failed.append(True)
                raise OSError('Notion 일시 중단')
            return children(parent)
        with patch.object(self.notion, 'children', side_effect=fail_once):
            for _ in range(18):
                with writer.db() as db:
                    db.execute('UPDATE meeting_requests SET due=0')
                writer.process_next()
                with self.docs.db() as db:
                    db.execute('UPDATE submissions SET due=0')
                self.docs.publish('T1', self.notion, lambda row: True)
                if self.slack.posts[-1].get('metadata', {}).get('event_payload', {}).get('draft_url'):
                    break
        self.assertEqual(len(failed), 1)
        self.generate.assert_called_once()
        create.assert_called_once()
        ready = [msg for msg in self.slack.posts if msg['app_id'] == ROLES[WRITER]['app_id']
                 and msg['metadata']['event_payload'].get('work_status') == 'ready']
        self.assertEqual(len(ready), 1)
        self.assertIn('paper_url', ready[0]['metadata']['event_payload'])

    def test_changed_source_at_the_same_location_never_reuses_saved_opinion_or_rewrites_docs(self):
        writer, create = self.interrupted_writer()
        self.read.return_value = [dict(self.read.return_value[0], text='같은 위치에 새로 편집된 담당자 기준입니다.'), *self.sources]
        self.drain(writer)
        self.assertEqual(self.generate.call_count, 2)
        self.assertEqual(self.slack.posts[-1]['metadata']['event_payload']['work_status'], 'blocked')
        self.assertIn('원본 내용이 바뀌었습니다', self.slack.posts[-1]['text'])
        create.assert_called_once()

    def folder_service(self, listing):
        def service(tool, urls, runtime, executable, *, folder_limit=7):
            if tool == 'list_folder':
                children = [dict(id=item, title='같은 제목', url='https://docs.google.com/document/d/' + item + '/edit')
                            for item in listing[:folder_limit]]
                return connector(tool, [(urls[0], {'files': children})])
            return connector(tool, [(url, dict(id=url.split('/')[-2], title='같은 제목', content='근거 자료 ' + url.split('/')[-2]))
                                    for url in urls])
        return self.enterContext(patch('Agent.Common.project_sources._drive_call', side_effect=service))

    def writer_with_three_folder_sources(self):
        folder = 'https://drive.google.com/drive/folders/demoInput'
        listing = ['inputOne', 'inputTwo', 'inputThree']
        self.folder_service(listing)
        reads = []
        def resolve(refs, **kwargs):
            rows = read_folder_sources([folder], **kwargs)
            reads.append([row['text'] for row in rows])
            return [*self.read.return_value, *rows]
        self.read.side_effect = resolve
        writer, create = self.interrupted_writer()
        listing.insert(0, 'exampleDoc')
        return writer, create, listing, reads

    def test_restarted_writer_preserves_three_folder_inputs_after_its_result_is_created(self):
        writer, create, _, reads = self.writer_with_three_folder_sources()
        first = reads[-1]
        self.drain(writer)
        self.assertEqual(len(first), 3)
        self.assertEqual(first, reads[-1])
        self.generate.assert_called_once()
        create.assert_called_once()
        self.assertEqual(self.slack.posts[-1]['metadata']['event_payload']['work_status'], 'ready')

    def test_user_file_added_alongside_own_result_invalidates_saved_opinion(self):
        writer, create, listing, reads = self.writer_with_three_folder_sources()
        listing.insert(1, 'userNew')
        self.drain(writer)
        self.assertIn('근거 자료 userNew', reads[-1])
        self.assertEqual(len(reads[-1]), 4)
        self.assertEqual(self.generate.call_count, 2)
        self.assertEqual(self.slack.posts[-1]['metadata']['event_payload']['work_status'], 'blocked')
        create.assert_called_once()

    def test_only_own_verified_id_is_excluded_before_folder_and_text_budgets(self):
        folder = 'https://drive.google.com/drive/folders/demoInput'
        listing = ['exampleDoc', 'inputOne', 'inputTwo', 'inputThree', 'userNew', 'inputFive', 'inputSix']
        call = self.folder_service(listing)
        kwargs = dict(runtime=self.root, verified_folder_output=(folder, 'exampleDoc'))
        rows = read_folder_sources([folder], **kwargs)
        self.assertEqual([row['url'].split('/')[-2] for row in rows], listing[1:])
        self.assertTrue(all(row['text'] for row in rows))
        self.assertEqual(call.call_args_list[0].kwargs['folder_limit'], 8)
        self.assertNotIn('exampleDoc', repr(call.call_args.args[1]))
        listing.append('inputSeven')
        self.assertTrue(any('일부' in row.get('unavailable', '') for row in read_folder_sources([folder], **kwargs)))
        other = 'https://drive.google.com/drive/folders/demoOther'
        self.assertTrue(any('exampleDoc' in row['url'] for row in read_folder_sources([other], **kwargs)))
        explicit = 'https://docs.google.com/document/d/exampleDoc/edit'
        self.assertEqual(read_folder_sources([explicit], **kwargs)[0]['url'], explicit)

    def test_unregistered_sender_and_revoked_membership_cannot_trigger_private_reads(self):
        role = self.engine(ANALYST)
        event = self.assign(ANALYST)
        self.assertTrue(role.accept(event))
        self.slack.conversations_members = lambda **kw: {'members':['U1','U2','U3','U99','UOUTSIDER']}
        self.drain(role)
        self.read.assert_not_called()
        self.assertFalse(self.slack.posts)

    def test_lost_reply_response_after_lead_advanced_recovers_once_without_rerunning_work(self):
        agent = self.engine(ANALYST)
        self.slack.identity = ROLES[ANALYST]
        agent.accept(self.assign(ANALYST))
        post = self.slack.chat_postMessage
        def lose_result(**message):
            response = post(**message)
            if message['metadata']['event_payload'].get('work_status') == 'ready':
                raise TimeoutError()
            return response
        self.slack.chat_postMessage = lose_result
        for _ in range(12):
            with agent.db() as db:
                db.execute('UPDATE meeting_requests SET due=0')
                if db.execute('SELECT state FROM meeting_requests').fetchone()[0] == 'unknown':
                    break
            agent.process_next()
            self.docs.publish('T1', self.notion, lambda row: True)
        self.meeting['stage'] = 'decision'
        with closing(sqlite3.connect(self.projects)) as db, db:
            db.execute('UPDATE lead_meetings SET body=?', (json.dumps(self.meeting),))
        agent = self.engine(ANALYST)
        self.drain(agent)
        with agent.db() as db:
            self.assertEqual(db.execute('SELECT state FROM meeting_requests').fetchone()[0], 'sent')
        self.assertEqual(len(self.slack.posts), 2)
        self.read.assert_called_once()

    def test_each_approved_substantive_role_handles_only_its_own_assignment(self):
        extra = {name: dict(app_id=f'A{i}', bot_id=f'B{i}', bot_user_id=f'U{i}')
                 for i, name in enumerate(sorted(PROJECT_WORK_ROLES - ROLES.keys()), start=10)}
        with patch.dict(ROLES, extra):
            self.project.update(roles=sorted(PROJECT_WORK_ROLES), verified=ROLES)
            self.registry.write_text(json.dumps(dict(team_id='T1', user_id='U99', roles=ROLES, channels={})))
            with closing(sqlite3.connect(self.projects)) as db, db:
                db.execute('UPDATE lead_projects SET body=?', (json.dumps(self.project),))
            self.slack.conversations_members = lambda **kw: {'members':['U99', *(m['bot_user_id'] for m in ROLES.values())]}
            engines = {role:self.engine(role) for role in PROJECT_WORK_ROLES}
            for role, engine in engines.items():
                event = self.assign(role)
                for other, receiver in engines.items():
                    self.assertEqual(receiver.accept({**event, 'api_app_id':ROLES[other]['app_id']}), role == other)
                self.drain(engine)
                self.assertEqual(self.slack.posts[-1]['metadata']['event_payload']['work_status'], 'ready')
                self.assertEqual(self.slack.posts[-1]['app_id'], ROLES[role]['app_id'])
        self.assertEqual(self.read.call_count, len(PROJECT_WORK_ROLES))
