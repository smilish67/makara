import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from makara.hooks import handle
from makara.client import Client

class HookTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.home=Path(self.tmp.name)
        (self.home/'capture.json').write_text(json.dumps({'projects':{'/allowed':{'enabled':True,'scope':'projects/demo','allowed_providers':['openai','honcho']}}}))
    def test_capture_is_local_idempotent_and_scoped(self):
        event={'cwd':'/allowed','session_id':'session','turn_id':'one','hook_event_name':'UserPromptSubmit','prompt':'Synthetic interest, not a goal'}
        with patch.object(Client,'request',side_effect=AssertionError('Capture must not access network')):
            handle(self.home,event);handle(self.home,event)
            handle(self.home,dict(event,cwd='/private'))
        jobs=list((self.home/'outbox').rglob('*.json'))
        self.assertEqual(len(jobs),1)
        item=json.loads(jobs[0].read_text())
        self.assertEqual(item['data']['allowed_providers'],['openai','honcho'])
        self.assertTrue(item['data']['text'].startswith('[user]'))
    def test_agy_model_calls_capture_one_input_and_keep_real_resubmissions(self):
        event = dict(cwd='/allowed', conversationId='s', hookEventName='PreInvocation',
                     lastUserInput='same words')
        for n in (0, 1, 2, 3, 0, 1):
            handle(self.home, dict(event, invocationNum=n))
        handle(self.home, dict(event, invocationNum=0, lastUserInput='another request'))
        handle(self.home, dict(event, invocationNum=0, conversationId='other session'))
        jobs = [json.loads(p.read_text())['data'] for p in (self.home/'outbox').rglob('*.json')]
        self.assertEqual(len(jobs), 4)
        self.assertEqual(len({j['conversation']['turn_id'] for j in jobs}), 4)

    def test_tool_output_is_not_captured(self):
        handle(self.home,{'cwd':'/allowed','hook_event_name':'PostToolUse','tool_response':'secret'})
        self.assertFalse((self.home/'outbox').exists())

    def test_private_session_excludes_user_reply_and_later_turns(self):
        event={'cwd':'/allowed','session_id':'one','hook_event_name':'UserPromptSubmit','prompt':'[비공개] synthetic'}
        handle(self.home,event)
        handle(self.home,dict(event,hook_event_name='Stop',last_assistant_message='synthetic reply'))
        handle(self.home,dict(event,prompt='later'))
        self.assertFalse((self.home/'outbox').exists())
        handle(self.home,dict(event,session_id='two',prompt='ordinary'))
        self.assertEqual(len(list((self.home/'outbox').rglob('*.json'))),1)
    def test_unregistered_session_reports_missing_capture_without_storing(self):
        with patch.object(Client,'request',side_effect=AssertionError('Unregistered project must not access service')):
            result=handle(self.home,{'cwd':'/private','hook_event_name':'SessionStart'})
        self.assertIn('자동 저장되지 않습니다',result['systemMessage'])
        self.assertFalse((self.home/'outbox').exists())
    def test_children_require_explicit_policy_and_exclude_siblings(self):
        event={'cwd':'/allowed/sub','hook_event_name':'UserPromptSubmit','prompt':'test'}
        handle(self.home,event)
        self.assertFalse((self.home/'outbox').exists())
        p=self.home/'capture.json';policy=json.loads(p.read_text())
        policy['projects']['/allowed']['include_children']=True
        p.write_text(json.dumps(policy))
        handle(self.home,event)
        handle(self.home,dict(event,cwd='/allowed-sibling'))
        self.assertEqual(len(list((self.home/'outbox').rglob('*.json'))),1)
    def test_antigravity_pre_invocation_and_session_start(self):
        unregistered=handle(self.home,{'cwd':'/private','hookEventName':'SessionStart'})
        self.assertIn('injectSteps',unregistered)
        self.assertIn('자동 저장되지 않습니다',unregistered['injectSteps'][0]['systemMessage']['systemMessage'])
        event={'cwd':'/allowed','conversationId':'conv-1','invocationNum':2,'hookEventName':'PreInvocation','lastUserInput':'Hello Antigravity'}
        with patch.object(Client,'request',side_effect=AssertionError('Capture must not access network')):
            result=handle(self.home,event)
            handle(self.home,event)
        self.assertEqual(result,{})
        jobs=list((self.home/'outbox').rglob('*.json'))
        self.assertEqual(len(jobs),1)
        item=json.loads(jobs[0].read_text())
        conversation=item['data']['conversation']
        self.assertEqual((conversation['session_id'],conversation['role']),('conv-1','user'))
        self.assertTrue(conversation['turn_id'])  # A Makara turn ID; invocationNum restarts per model call.


class ClaudeCodeHookTests(unittest.TestCase):
    """Claude Code payloads: prompt_id ties UserPromptSubmit to its Stop; no turn_id."""
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.home=Path(self.tmp.name)
        # The Codex plugin switch must not decide Claude Code capture.
        (self.home/'capture.json').write_text(json.dumps({'require_plugin':'makara@makara-local','projects':{'/allowed':{'enabled':True,'scope':'projects/demo','allowed_providers':['openai','honcho']}}}))
        patcher=patch.dict('os.environ',{'CODEX_HOME':str(self.home/'no-codex')});patcher.start();self.addCleanup(patcher.stop)

    def event(self, kind, prompt_id='p1', **fields):
        return dict(cwd='/allowed', session_id='s1', prompt_id=prompt_id, transcript_path='/x.jsonl',
                    permission_mode='default', hook_event_name=kind, **fields)

    def jobs(self):
        return [json.loads(p.read_text())['data'] for p in (self.home/'outbox').rglob('*.json')] if (self.home/'outbox').exists() else []

    def test_prompt_and_final_answer_share_a_turn(self):
        with patch.object(Client,'request',side_effect=AssertionError('Capture must not access network')):
            self.assertEqual(handle(self.home,self.event('UserPromptSubmit',prompt='Choose B for the cover'),host='claude-code'),{})
            handle(self.home,self.event('Stop',stop_hook_active=False,last_assistant_message='B fits the brief.'),host='claude-code')
            handle(self.home,self.event('Stop',stop_hook_active=True,last_assistant_message='B fits the brief.'),host='claude-code')
        jobs=sorted(self.jobs(),key=lambda j:j['conversation']['role'],reverse=True)
        self.assertEqual([j['text'] for j in jobs],['[user] Choose B for the cover','[assistant] B fits the brief.'])
        self.assertEqual({j['conversation']['turn_id'] for j in jobs},{'p1'})
        self.assertEqual({j['conversation']['session_id'] for j in jobs},{'s1'})

    def test_codex_plugin_switch_does_not_apply(self):
        (self.home/'no-codex').mkdir()
        (self.home/'no-codex/config.toml').write_text('[plugins."makara@makara-local"]\nenabled = false\n')
        handle(self.home,self.event('UserPromptSubmit',prompt='ordinary words'),host='claude-code')
        self.assertEqual(len(self.jobs()),1)
        handle(self.home,self.event('UserPromptSubmit',prompt_id='p2',prompt='codex words'))
        self.assertEqual(len(self.jobs()),1)

    def test_machine_prompts_and_their_answers_are_not_captured(self):
        prompts=['You are working inside Orca, a multi-agent IDE. You are a dispatched worker.\n=== TASK ===\nFix it',
                 'You have 2 orchestration messages. Run `orca orchestration check`.',
                 '<task-notification>\n<task-id>abc</task-id>\n<status>completed</status>\n</task-notification>',
                 '<system-reminder>harness note</system-reminder>',
                 '백그라운드 작업입니다. 아래 파일을 읽고 결과만 쓰세요.',
                 '{"event": "build.finished", "id": "x"}',
                 'This session is being continued from a previous conversation that ran out of context.']
        for index,prompt in enumerate(prompts):
            pid='m'+str(index)
            handle(self.home,self.event('UserPromptSubmit',prompt_id=pid,prompt=prompt),host='claude-code')
            handle(self.home,self.event('Stop',prompt_id=pid,last_assistant_message='Done: worker reply '+str(index)),host='claude-code')
        self.assertEqual(self.jobs(),[])
        handle(self.home,self.event('UserPromptSubmit',prompt_id='own',prompt='<system-reminder>x</system-reminder>내 결정은 B'),host='claude-code')
        self.assertEqual([j['text'] for j in self.jobs()],['[user] 내 결정은 B'])

    def test_private_marker_stops_the_rest_of_the_session(self):
        result=handle(self.home,self.event('UserPromptSubmit',prompt='[비공개] synthetic'),host='claude-code')
        self.assertIn('중지',result['systemMessage'])
        handle(self.home,self.event('Stop',last_assistant_message='reply'),host='claude-code')
        handle(self.home,self.event('UserPromptSubmit',prompt_id='p2',prompt='later'),host='claude-code')
        self.assertEqual(self.jobs(),[])

    def test_unlisted_project_is_not_captured(self):
        handle(self.home,dict(self.event('UserPromptSubmit',prompt='words'),cwd='/elsewhere'),host='claude-code')
        result=handle(self.home,dict(self.event('SessionStart',source='startup'),cwd='/elsewhere'),host='claude-code')
        self.assertEqual(self.jobs(),[])
        self.assertIn('자동 저장되지 않습니다',result['systemMessage'])

    def test_session_start_reads_with_the_claude_identity(self):
        (self.home/'agent-a.token').write_text('capture');(self.home/'agent-b.token').write_text('reader')
        seen=[]
        def request(client,action,data):
            seen.append((client.token_file.name,action))
            return {'documents':[{'key':'wiki'}]} if action=='context' else {'status':'empty'}
        with patch.object(Client,'request',autospec=True,side_effect=request):
            result=handle(self.home,self.event('SessionStart',source='startup'),host='claude-code',reader_token=self.home/'agent-b.token')
        out=result['hookSpecificOutput']
        self.assertEqual(out['hookEventName'],'SessionStart')
        self.assertIn('projects/demo',out['additionalContext'])
        self.assertIn('"wiki"',out['additionalContext'])
        self.assertEqual(seen,[('agent-b.token','context'),('agent-b.token','memory')])

    def test_session_start_fails_open(self):
        from makara.core import Error
        (self.home/'agent-b.token').write_text('reader')
        with patch.object(Client,'request',side_effect=Error(503,'down')):
            result=handle(self.home,self.event('SessionStart',source='startup'),host='claude-code',reader_token=self.home/'agent-b.token')
        self.assertIn('unavailable',result['systemMessage'])
        with patch.object(Client,'request',side_effect=Error(403,'no scope')):
            result=handle(self.home,self.event('SessionStart',source='startup'),host='claude-code',reader_token=self.home/'agent-b.token')
        self.assertIn('읽기 권한',result['systemMessage'])
        # The wiki still loads when only the optional memory layer fails.
        def request(action,data):
            if action=='memory':raise Error(403,'Scope not approved for Honcho')
            return {'documents':[]}
        with patch.object(Client,'request',side_effect=request):
            result=handle(self.home,self.event('SessionStart',source='startup'),host='claude-code',reader_token=self.home/'agent-b.token')
        self.assertIn('"unavailable"',result['hookSpecificOutput']['additionalContext'])

    def test_service_timeout_is_short(self):
        import time
        from makara import hooks
        self.assertLessEqual(hooks.REQUEST_TIMEOUT,3)
        (self.home/'agent-a.token').write_text('capture');(self.home/'agent-b.token').write_text('reader')
        started=time.monotonic()
        # Port 1 refuses at once; the hook answers without blocking the session.
        original=Client.__init__
        def init(client,home,token,port=18765,timeout=30):original(client,home,token,1,timeout)
        with patch.object(Client,'__init__',init):
            result=handle(self.home,self.event('SessionStart',source='startup'),host='claude-code',reader_token=self.home/'agent-b.token')
        self.assertIn('unavailable',result['systemMessage'])
        self.assertLess(time.monotonic()-started,5)

    def test_capture_does_not_wait_for_a_service_flush(self):
        import fcntl, time
        (self.home/'agent-a.token').write_text('capture')
        queue=Client(self.home,self.home/'agent-a.token').queue;queue.mkdir(parents=True)
        with (queue/'.lock').open('a') as held:
            fcntl.flock(held,fcntl.LOCK_EX)  # The service is sending queued items.
            started=time.monotonic()
            handle(self.home,self.event('UserPromptSubmit',prompt='words'),host='claude-code')
            handle(self.home,self.event('Stop',last_assistant_message='answer'),host='claude-code')
            self.assertLess(time.monotonic()-started,1)
        self.assertEqual(len(self.jobs()),2)

    def test_session_start_skips_registration_for_a_separate_reader(self):
        policy=json.loads((self.home/'capture.json').read_text());policy['mode']='all_projects'
        (self.home/'capture.json').write_text(json.dumps(policy))
        (self.home/'agent-a.token').write_text('capture');(self.home/'agent-b.token').write_text('reader')
        seen=[]
        def request(client,action,data):
            seen.append((client.token_file.name,action,data.get('scopes')));return {}
        with tempfile.TemporaryDirectory() as project, patch.object(Client,'request',autospec=True,side_effect=request):
            handle(self.home,dict(self.event('SessionStart',source='startup'),cwd=project),host='claude-code',reader_token=self.home/'agent-b.token')
            from makara.capture import project_scope
            self.assertEqual(seen[0],('agent-b.token','context',[project_scope(str(Path(project).resolve()))]))
        self.assertNotIn('capture-register',[a for _,a,_ in seen])
