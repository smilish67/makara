import json
from pathlib import Path
import tempfile
import unittest

from makara import decisions as dec
from makara import retro
from makara.core import Error, digest
from makara.workflow import KnowledgeStore

DECISIONS = """# 결정 로그

<!-- 예시 (지우고 시작)
## Dec-1 예시 — 2026-12-03, member-a
- 선택: (B)
-->

## Dec-1 아이디어 A로 시작 — 2026-11-20, owner [SUPERSEDED by Dec-3]
- 문제: 무엇으로 갈까
- 선택지: (A) 플래너 (B) 재고 공유
- 선택: (A)
- 근거: 익숙함
- 출처: user-suggested

## Dec-2 결선(2027-01-18) 대비 일정 — 2026-11-21, member-a
- 선택지: (A) 유지 (B) 당김
- 선택: (B)
- 근거: 현장 조사에서 수확 시기가 12월로 확인됨
- 버린 이유: 유지하면 첫 숫자 없이 결선

## Dec-3 참가 취소, 아이디어는 다른 공모전으로 이전 — 2026-11-25, owner
- 선택지: (A) 혼자 제출 (B) 취소
- 선택: (B)
- 근거: 1인 제한
"""

CONTEST = """# 공모전

## 기본 정보

- 마감: 2026-11-28 18:00 KST
- 2026-11-28 발표자료 v8 완성 (날짜가 먼저 오는 작업 기록은 일정이 아님)

## 일정

| 일정 | 날짜 |
|---|---|
| 접수 | 2026-11-02 ~ 2026-11-28 |
| 결과 발표 | 2026-12-11 |

## 결과

- 결과: (대상 / 우수 / 탈락)
"""

TEMPLATE_RETRO = """# 회고 — {{TITLE}}

## 시간

`python tools/cx.py report {{ID}}` 결과를 붙인다.

| 단계 | 예산 | 실작업 |
|---|---|---|

- 가장 크게 넘친 단계와 이유:

## 교훈

- (승인 후 knowledge/playbook.md에 추가)
"""


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'team-contests'
        unit = self.repo / 'contests' / 'c1'
        unit.mkdir(parents=True)
        (unit / 'decisions.md').write_text(DECISIONS)
        (unit / 'contest.md').write_text(CONTEST)
        (unit / 'retro.md').write_text(TEMPLATE_RETRO.replace('{{TITLE}}', 'C1').replace('{{ID}}', 'c1'))
        (unit / 'ideas').mkdir()
        (self.repo / 'templates').mkdir()
        (self.repo / 'templates' / 'retro.md').write_text(TEMPLATE_RETRO)
        (self.repo / 'contests' / 'c2').mkdir()
        self.home = self.root / 'makara'
        self.home.mkdir()
        (self.home / 'agent-a.token').write_text('agent')
        (self.home / 'capture.json').write_text('{}')
        (self.home / 'harvest.json').write_text(json.dumps({'enabled': True}))
        self.entry = {'id': 'team-contests', 'label': '팀 공모전 기록', 'root': str(self.repo), 'units': 'contests/*',
                      'files': ['decisions.md', 'contest.md', 'retro.md', 'handoff.md'], 'templates': 'templates',
                      'scopes': {'c2': 'projects/demo'}}
        (self.home / 'decision-sources.json').write_text(json.dumps({'sources': [self.entry]}, ensure_ascii=False))

    def snapshot(self):
        return {str(p): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else b'') for p in self.repo.rglob('*')}


class DecisionTests(Fixture):
    def test_parses_dec_blocks_without_templates(self):
        records = dec.parse_decisions(DECISIONS)
        self.assertEqual([r['anchor'] for r in records], ['Dec-1', 'Dec-2', 'Dec-3'])
        first, second = records[0], records[1]
        self.assertEqual((first['title'], first['date'], first['author'], first['superseded_by']),
                         ('아이디어 A로 시작', '2026-11-20', 'owner', 'Dec-3'))
        self.assertEqual(first['fields']['선택'], '(A)')
        # The heading's own "— date, person" tail wins over a date inside the title.
        self.assertEqual(second['date'], '2026-11-21')

    def test_sections_skip_templates_placeholders_and_empty_tables(self):
        report, records = dec.read_entry(self.entry)
        self.assertTrue(report['available'])
        kinds = {(Path(r['relpath']).name, r['anchor']) for r in records}
        self.assertIn(('contest.md', '일정'), kinds)
        self.assertNotIn(('contest.md', '결과'), kinds)
        self.assertFalse(any(name == 'retro.md' for name, _ in kinds))
        self.assertIn('c1/handoff.md', report['missing'])
        scopes = {r['scope'] for r in records}
        self.assertEqual(len(scopes), 1)
        self.assertTrue(next(iter(scopes)).startswith('projects/c1-'))

    def test_harvest_is_read_only_idempotent_and_local_only(self):
        before = self.snapshot()
        result = dec.harvest_decisions(self.home)
        self.assertEqual(self.snapshot(), before)
        queued = [json.loads(p.read_text()) for p in (self.home / 'outbox').glob('*/*.json')]
        self.assertEqual(result['sources'][0]['queued'], len(queued))
        self.assertTrue(queued)
        self.assertTrue(all(q['data']['allowed_providers'] == [] for q in queued))
        self.assertTrue(all(q['action'] == 'capture-source' and q['data']['project_root'].endswith('/contests/c1') for q in queued))
        texts = [q['data']['text'] for q in queued]
        self.assertTrue(any(t.startswith('[결정 기록] 팀 공모전 기록 · contests/c1/decisions.md#Dec-2') for t in texts))
        dec2 = next(q for q in queued if '#Dec-2' in q['data']['text'])
        self.assertEqual(dec2['data']['occurred_at'], '2026-11-21T00:00:00+09:00')
        for path in (self.home / 'outbox').glob('*/*.json'):
            path.unlink()
        self.assertEqual(dec.harvest_decisions(self.home)['sources'][0]['queued'], 0)
        # An edited decision is a new source; the old one stays as history.
        path = self.repo / 'contests/c1/decisions.md'
        path.write_text(DECISIONS.replace('1인 제한', '1인 제한 (공고 3쪽)'))
        self.assertEqual(dec.harvest_decisions(self.home)['sources'][0]['queued'], 1)

    def test_sharing_policy_is_part_of_the_decision_key(self):
        record = dec.read_entry(self.entry)[1][0]
        legacy = 'decision-file-' + digest(json.dumps([record['registry'], record['relpath'], record['anchor'],
                                                       digest(dec.source_text(record))]))
        self.assertEqual(dec.source_key(record, []), legacy)
        self.assertNotEqual(dec.source_key(record, ['openai', 'honcho']), legacy)
        dec.harvest_decisions(self.home)
        first = len(list((self.home / 'outbox').glob('*/*.json')))
        (self.home / 'harvest.json').write_text(json.dumps({'enabled': True, 'allowed_providers': ['openai', 'honcho']}))
        self.assertEqual(dec.harvest_decisions(self.home)['sources'][0]['queued'], first)
        shared = [json.loads(p.read_text())['data'] for p in (self.home / 'outbox').glob('*/*.json')]
        self.assertEqual(sum(d['allowed_providers'] == ['honcho', 'openai'] for d in shared), first)

    def test_missing_repository_does_not_stop_makara(self):
        entry = dict(self.entry, id='gone', root=str(self.root / 'deleted'))
        (self.home / 'decision-sources.json').write_text(json.dumps({'sources': [entry, self.entry]}))
        result = dec.harvest_decisions(self.home)
        self.assertEqual([s['available'] for s in result['sources']], [False, True])
        self.assertGreater(result['sources'][1]['queued'], 0)
        self.assertTrue((self.home / 'harvest' / 'decisions-status.json').exists())

    def test_queued_decision_is_accepted_by_the_server(self):
        principals = {digest('agent'): {'id': 'agent-a', 'subject': 'self', 'provider': 'openai', 'read': [], 'write': []},
                      digest('owner'): {'id': 'owner', 'subject': 'self', 'read': [], 'write': [], 'approve': [], 'delete': []}}
        store = KnowledgeStore(self.root / 'vault', self.home, principals,
                               {'providers': ['openai', 'honcho'], 'capture': {'enabled': True, 'agents': ['agent-a'], 'allowed_providers': ['openai', 'honcho']}})
        dec.harvest_decisions(self.home)
        item = json.loads(next((self.home / 'outbox').glob('*/*.json')).read_text())
        saved = store.dispatch(principals[digest('agent')], item['action'], dict(item['data']))
        record = next(r for r in dec.read_entry(self.entry)[1] if dec.source_key(r) == item['data']['idempotency_key'])
        (self.home / 'agent-a.token').write_text('agent')
        (self.home / 'config.json').write_text(json.dumps({'principals': principals}))
        self.assertEqual(dec.source_id(self.home, self.home / 'agent-a.token', record['scope'], item['data']['idempotency_key']), saved['id'])


class RetroTests(Fixture):
    def test_detects_schedule_rows_and_outcome_decisions_only(self):
        records = dec.read_entry(self.entry)[1]
        found = {(m['kind'], m['date']): m for m in retro.detect(records, [])}
        self.assertIn(('deadline', '2026-11-28'), found)
        self.assertIn(('deadline', '2026-12-11'), found)
        self.assertIn(('decision', '2026-11-25'), found)
        self.assertFalse(any('발표자료' in l for m in found.values() for l in m['labels']))

    def test_deadline_passes_after_its_day_and_drafts_are_not_repeated(self):
        records = dec.read_entry(self.entry)[1]
        milestones = retro.detect(records, [])
        self.assertEqual([m['kind'] for m in retro.due(milestones, {}, '2026-11-28')], ['decision'])
        due = retro.due(milestones, {}, '2026-11-29')
        self.assertEqual(len(due), 1)
        self.assertIn('마감: 2026-11-28 18:00 KST', ' '.join(due[0]['labels']))
        index = {'x': {'scope': due[0]['scope'], 'unit': due[0]['unit'], 'created_at': '2026-11-29', 'milestone': due[0]}}
        self.assertEqual(retro.due(milestones, index, '2026-12-01'), [])
        self.assertEqual(len(retro.due(milestones, index, '2026-12-12')), 1)

    def test_scan_writes_drafts_outside_the_wiki(self):
        vault = self.root / 'vault'
        vault.mkdir()
        before = self.snapshot()
        result = retro.scan(self.home, today='2026-11-29')
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(list(vault.iterdir()), [])
        self.assertEqual(len(result['created']), 1)
        draft = Path(result['created'][0]['path'])
        self.assertEqual(draft.parent, self.home / 'drafts' / 'retro')
        body = draft.read_text()
        for heading in ['## 선택과 이유', '## 기각한 선택지와 이유', '## 바뀐 판단', '## 재사용할 자산', '## 대화 근거', '## 확인 필요']:
            self.assertIn(heading, body)
        self.assertIn('정본 위키가 아닙니다', body)
        self.assertIn('Dec-2 (A) 유지 — 버린 이유: 유지하면 첫 숫자 없이 결선', body)
        self.assertIn('Dec-1 아이디어 A로 시작 → Dec-3로 대체', body)
        self.assertIn('Dec-2 조사·확인이 근거에 등장', body)
        self.assertIn('`ideas/`', body)
        self.assertNotIn('`retro.md`', body)
        self.assertIn('결과(심사·출시 반응 등)가 아직 기록되지 않았습니다.', body)
        self.assertEqual(retro.scan(self.home, today='2026-11-29')['created'], [])
        self.assertEqual(retro.list_drafts(self.home)[0]['status'], 'draft')

    def test_owner_milestones_cover_any_project(self):
        with self.assertRaises(ValueError):
            retro.add_milestone(self.home, 'bad scope', '출시', '2026-11-30')
        retro.add_milestone(self.home, 'projects/demo', '앱 1.0 출시', '2026-11-30', 'release')
        result = retro.scan(self.home, today='2026-11-30')
        demo = [c for c in result['created'] if c['scope'] == 'projects/demo']
        self.assertEqual(demo[0]['labels'], ['앱 1.0 출시'])
        body = Path(demo[0]['path']).read_text()
        self.assertIn('등록된 결정 기록이 없습니다.', body)

    def test_apply_needs_owner_request_and_saved_evidence(self):
        retro.add_milestone(self.home, 'projects/demo', '출시', '2026-11-30', 'release')
        ident = retro.scan(self.home, today='2026-11-30')['created'][-1]['id']
        with self.assertRaises(ValueError):
            retro.apply(self.home, ident, client=object())
        (self.home / 'sources').mkdir()
        source = {'id': '11111111-1111-1111-1111-111111111111', 'scope': 'projects/demo', 'text': '[user] 출시하자',
                  'uttered_at': '2026-11-29T00:00:00+00:00', 'conversation': {'role': 'user', 'host': 'OpenCode'}}
        (self.home / 'sources' / (source['id'] + '.json')).write_text(json.dumps(source, ensure_ascii=False))
        index = json.loads((self.home / 'drafts/retro/index.json').read_text())
        index[ident]['evidence'] = [source['id']]
        (self.home / 'drafts/retro/index.json').write_text(json.dumps(index))

        class Fake:
            calls = []

            def request(self, action, data):
                raise Error(404, 'Document not found')

            def submit(self, action, data):
                self.calls.append((action, data))
                return {'applied': True, 'id': 'p'}
        fake = Fake()
        retro.apply(self.home, ident, client=fake)
        action, data = fake.calls[0]
        self.assertEqual((action, data['scope'], data['base_version'], data['sources']), ('propose', 'projects/demo', None, [source['id']]))
        self.assertTrue(data['key'].startswith('knowledge/retro-'))
        self.assertNotIn('정본 위키가 아닙니다', data['body'])
        self.assertEqual(retro.list_drafts(self.home)[-1]['status'], 'applied')


if __name__ == '__main__':
    unittest.main()
