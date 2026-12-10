import json
import threading
import time
from unittest.mock import patch
import test_workflow
import unittest
from makara import memory

class MemoryTests(unittest.TestCase):
    def setUp(self):
        test_workflow.test_core.KnowledgeTests.setUp(self)
        self.store = test_workflow.KnowledgeStore(self.store.vault,self.store.private,{}, {})
        self.owner['provider']='openai'
        self.store.principals={'owner':self.owner}
        self.store.config['honcho']={'enabled':True,'base_url':'http://127.0.0.1:9999','allowed_scopes':['projects/demo']}
    call = test_workflow.WorkflowTests.call
    source = test_workflow.WorkflowTests.source
    proposal = test_workflow.WorkflowTests.proposal

    def add(self,text='Original fact',key='m1'):
        return self.call('source',dict(scope='projects/demo',text=text,consent=True,idempotency_key=key,allowed_providers=['honcho','openai']))

    def test_orca_envelope_is_history_only_and_legacy_generation_is_preserved(self):
        def add_message(text, key):
            return self.call('source',dict(scope='projects/demo', consent=True, idempotency_key=key,
                allowed_providers=['honcho','openai'], conversation={'role':'user'}, text='[user] '+text))
        notice = 'You have 1 orchestration message. Run `orca-ide orchestration check --run run_123`.'
        quoted = add_message(notice + ' I prefer this command because it waits.', 'quoted')
        alert = add_message(notice, 'notice')
        self.assertEqual(alert.pop('origin'), 'orca_notification')
        self.store.save('sources', alert)  # Simulate a source and workspace from before this change.
        with patch.object(memory.Honcho, 'call', return_value={'representation':'sample','items':[]}) as network:
            memory.process_jobs(self.store)
            old = next(memory.states(self.store))
            with self.store.lock():
                memory.separate_orca_notices(self.store)
                memory.separate_orca_notices(self.store)
            self.assertEqual(json.loads(old.read_text())['status'], 'superseded')
            self.assertEqual(self.store.load('sources', alert['id'])['text'], alert['text'])
            memory.process_jobs(self.store)
            result = self.call('memory', {'scope':'projects/demo','query':memory.DEFAULT_QUERY})
            self.assertEqual(result['source_ids'], [quoted['id']])
            self.assertFalse(any(c.args[0]=='DELETE' for c in network.call_args_list))
            self.call('delete-source', {'id':quoted['id']})
            self.assertEqual(json.loads(old.read_text())['status'], 'delete_pending')

    def test_deleting_source_excluded_from_honcho_keeps_active_generation(self):
        self.add()
        with patch.object(memory.Honcho, 'call', return_value={'representation':'fact','items':[]}):
            memory.process_jobs(self.store)
        path = next(memory.states(self.store))
        before = path.read_bytes()
        excluded = self.call('source', dict(scope='projects/demo', text='wiki only',
            consent=True, idempotency_key='wiki-only', allowed_providers=['openai']))
        self.call('delete-source', {'id':excluded['id']})
        self.assertEqual(path.read_bytes(), before)

    def test_wiki_edit_preserves_memory_and_source_history(self):
        source=self.add()
        query={'scope':'projects/demo','query':memory.DEFAULT_QUERY}
        with patch.object(memory.Honcho,'call',return_value={'representation':'Original fact','items':[]}) as network:
            memory.process_jobs(self.store)
            before=[json.loads(p.read_text()) for p in memory.states(self.store) if json.loads(p.read_text())['status']=='ready'][0]
            doc=self.call('approve',{'id':self.proposal(source)['id']})
            extra=self.add('Additional context','m2')
            self.call('approve',{'id':self.proposal(extra,body='A rewritten summary',version=doc['version'])['id']})
            memory.process_jobs(self.store)
            after=self.store.load('memory',before['id'])
            self.assertEqual(after['status'],'ready')
            self.assertEqual(set(after['source_ids']),{source['id'],extra['id']})
            self.assertFalse(any(c.args[0]=='DELETE' for c in network.call_args_list))
            self.assertEqual(self.call('memory',query)['status'],'ready')

    def test_explicit_correction_queues_rebuild_without_read(self):
        source=self.add()
        doc=self.call('approve',{'id':self.proposal(source)['id']})
        with patch.object(memory.Honcho,'call',return_value={'representation':'old','items':[]}):
            memory.process_jobs(self.store)
        correction=self.add('Corrected fact','m2')
        self.call('retire-source',{'id':source['id'],'replacement_id':correction['id'],'reason':'User correction'})
        self.assertEqual([s['id'] for s in memory.eligible(self.store,self.owner,'projects/demo')],[correction['id']])
        self.assertTrue(list((self.store.private/'memory-jobs').glob('*.json')))
        self.assertEqual(self.call('context',{'scopes':['projects/demo']})['documents'],[])
        with patch.object(memory.Honcho,'call',return_value={'representation':'new','items':[]}) as network:
            memory.process_jobs(self.store)
            payloads=[c.args[2] for c in network.call_args_list if len(c.args)>2 and '/messages' in c.args[1]]
            self.assertEqual([x['messages'][0]['content'] for x in payloads],['Corrected fact'])

    def test_missing_job_recovered_and_source_order_is_chronological(self):
        a=self.add('First','a');b=self.add('Second','b')
        for p in (self.store.private/'memory-jobs').glob('*.json'):p.unlink()
        with patch.object(memory.Honcho,'call',return_value={'representation':'observations','items':[]}) as network:
            memory.process_jobs(self.store)
            payloads=[c.args[2]['messages'][0]['content'] for c in network.call_args_list if len(c.args)>2 and '/messages' in c.args[1]]
            self.assertEqual(payloads,['First','Second'])
        self.assertTrue(list((self.store.private/'memory-jobs').glob('*.json')))

    def test_existing_observations_are_not_reported_fully_updated_while_deriving(self):
        self.add()
        def reply(method,path,*args,**kwargs):
            if path.endswith('/queue/status'):return {'pending_work_units':1}
            return {'representation':'older observations','items':[]}
        with patch.object(memory.Honcho,'call',side_effect=reply):
            memory.process_jobs(self.store)
        result=self.call('memory',{'scope':'projects/demo','query':memory.DEFAULT_QUERY})
        self.assertEqual(result['status'],'pending_derivation')

    def test_failed_wiki_conflict_does_not_invalidate(self):
        a=self.add()
        with patch.object(memory.Honcho,'call',return_value={'representation':'fact','items':[]}):
            memory.process_jobs(self.store)
        self.call('approve',{'id':self.proposal(a)['id']})
        with self.assertRaises(memory.Error):
            self.call('approve',{'id':self.proposal(a,body='stale')['id']})
        self.assertTrue(all(json.loads(p.read_text())['status']=='ready' for p in memory.states(self.store)))

    def test_legacy_exclusions_migrate_once(self):
        a=self.add('Old','a')
        doc=self.call('approve',{'id':self.proposal(a)['id']})
        b=self.add('New','b')
        self.call('approve',{'id':self.proposal(b,version=doc['version'])['id']})
        memory.migrate_legacy_history(self.store)
        self.assertTrue(self.store.load('sources',a['id']).get('memory_retired'))
        self.assertEqual([x['id'] for x in memory.eligible(self.store,self.owner,'projects/demo')],[b['id']])
        memory.migrate_legacy_history(self.store)

    def test_slow_model_does_not_hold_writer_and_deleted_result_is_discarded(self):
        source=self.add()
        entered=threading.Event();release=threading.Event()
        def slow(*args,**kwargs):
            if '/context?' in args[1]:
                entered.set();release.wait(3)
            return {'content':'private inference','items':[]}
        with patch.object(memory.Honcho,'call',side_effect=slow):
            worker=threading.Thread(target=memory.process_jobs,args=(self.store,));worker.start()
            self.assertTrue(entered.wait(2))
            start=time.monotonic()
            self.call('delete-source',{'id':source['id']})
            self.assertLess(time.monotonic()-start,.5)
            release.set();worker.join(3)
        self.assertEqual(list((self.store.private/'memory-jobs').glob('*.json')),[])

    def test_memory_failure_is_retryable_and_not_cached_success(self):
        self.add()
        with patch.object(memory.Honcho,'call',side_effect=memory.Error(503,'offline')): memory.process_jobs(self.store)
        jobs=list((self.store.private/'memory-jobs').glob('*.json'))
        self.assertEqual(json.loads(jobs[0].read_text())['status'],'retry_pending')

    def test_remote_memory_requires_explicit_configuration(self):
        with self.assertRaises(memory.Error): memory.Honcho({'base_url':'http://example.com'})
        with self.assertRaises(memory.Error): memory.Honcho({'base_url':'https://example.com'})


class SourceIndexTests(unittest.TestCase):
    """Background memory work holds the writer lock; reads must not queue behind it."""
    setUp = MemoryTests.setUp
    call = MemoryTests.call
    add = MemoryTests.add

    def test_index_follows_new_changed_and_removed_sources(self):
        first = self.add('One', 'a')
        self.assertEqual([s['id'] for s in self.store.all_sources()], [first['id']])
        second = self.add('Two', 'b')
        self.assertEqual({s['id'] for s in self.store.all_sources()}, {first['id'], second['id']})
        changed = dict(self.store.load('sources', first['id']), memory_retired={'reason': 'test'})
        self.store.save('sources', changed)
        self.assertIn('memory_retired', next(s for s in self.store.all_sources() if s['id'] == first['id']))
        (self.store.private / 'sources' / (second['id'] + '.json')).unlink()
        self.assertEqual([s['id'] for s in self.store.all_sources()], [first['id']])
        self.assertEqual([s['id'] for s in memory.eligible(self.store, self.owner, 'projects/demo')], [])

    def test_reads_do_not_wait_for_the_writer_lock(self):
        self.add('Fact', 'a')
        held, release = threading.Event(), threading.Event()
        def background():
            with self.store.lock():
                held.set(); release.wait(5)
        worker = threading.Thread(target=background); worker.start(); held.wait(5)
        try:
            started = time.monotonic()
            self.store.dispatch(self.owner, 'context', {'scopes': ['projects/demo']})
            self.store.dispatch(self.owner, 'source-feed', {'scope': 'projects/demo'})
            self.store.dispatch(self.owner, 'status', {})
            self.assertLess(time.monotonic() - started, 1)
            done = threading.Event()
            writer = threading.Thread(target=lambda: (self.add('Later', 'b'), done.set())); writer.start()
            self.assertFalse(done.wait(0.3))  # Writes still take the lock.
        finally:
            release.set(); worker.join()
        writer.join(5)
        self.assertTrue(done.is_set())
