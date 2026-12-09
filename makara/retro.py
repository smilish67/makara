"""Retro drafts for any project milestone, kept outside the canonical wiki.

The wiki and me/now change only when the owner asks. So a passed milestone
(deadline, result announcement, release, a decision that ends or redirects the
project, or one the owner registers) produces a *draft* in
``<home>/drafts/retro/``. ``apply`` publishes a draft as ``knowledge/retro-*``
only when the owner requests it.

Drafts are assembled deterministically from registered decision files and the
scope's saved sources: choices and reasons, rejected options, judgments that
changed, reusable assets and evidence links. No model call; anything the
records do not show is listed under "확인 필요" instead of being guessed.
"""
import datetime as dt
import fcntl
import json
from pathlib import Path
import re

from .core import atomic, digest, now
from . import decisions as dec

KST = dt.timezone(dt.timedelta(hours=9))
MILESTONE_WORDS = re.compile(r'마감|결과\s*발표|발표일|시상|출시|릴리스|최종\s*PT|본선|결선|launch|release|deadline', re.I)
OUTCOME_WORDS = re.compile(r'취소|중단|포기|철회|결과|수상|출시|릴리스|제출\s*완료|탈락|선정|종료|launch|release', re.I)
RESEARCH_WORDS = re.compile(r'조사|리서치|데이터|자료|검색|인터뷰|분석|확인|실험|테스트')
ASSET_TITLES = re.compile(r'재사용|자산|교훈|playbook|다음에|lesson', re.I)
REASON_FIELDS = ('버린 이유', '기각 이유', '기각', '버린 이유·근거', '탈락 이유')


def today_kst():
    return dt.datetime.now(KST).date().isoformat()


def drafts_dir(home):
    return Path(home) / 'drafts' / 'retro'


def _index(home):
    try:
        return json.loads((drafts_dir(home) / 'index.json').read_text())
    except (OSError, ValueError):
        return {}


def _manual(home):
    try:
        return json.loads((Path(home) / 'milestones.json').read_text()).get('milestones', [])
    except (OSError, ValueError):
        return []


def add_milestone(home, scope, label, date, kind='milestone', unit=None):
    """Register a milestone for any project (release, result, deadline). Data only; no draft yet."""
    require_date = dec.kst_date(date)
    if not require_date or not re.fullmatch(r'me|projects/[a-zA-Z0-9_-]+', scope or ''):
        raise ValueError('scope must be me|projects/<name> and date YYYY-MM-DD')
    items = _manual(home)
    item = {'scope': scope, 'label': label.strip()[:200], 'date': require_date, 'kind': kind, 'unit': unit}
    if item not in items:
        items.append(item)
    atomic(Path(home) / 'milestones.json', json.dumps({'milestones': items}, ensure_ascii=False, indent=2))
    return item


def _line_date(line):
    dates = [d for d in re.findall(r'20\d{2}-\d{2}-\d{2}', line) if dec.kst_date(d)]
    if not dates:
        return None
    # "접수 2026-11-02 ~ 2026-11-30": the end of a range is the milestone.
    return dates[-1] if '~' in line else dates[0]


def _field(text, name):
    for line in text.splitlines():
        match = dec.FIELD.match(line)
        if match and match[1].strip() == name:
            return match[2].strip()
    return ''


def detect(records, manual):
    """Milestones grouped per (scope, unit, date, kind). Each keeps the lines that justify it."""
    found = {}

    def add(scope, unit, date, kind, label, where):
        key = (scope, unit, date, kind)
        item = found.setdefault(key, {'scope': scope, 'unit': unit, 'date': date, 'kind': kind,
                                      'labels': [], 'evidence': []})
        if label not in item['labels']:
            item['labels'].append(label)
        if where not in item['evidence']:
            item['evidence'].append(where)

    for record in records:
        unit = record['registry'] + ':' + record['unit']
        where = record['relpath'] + '#' + record['anchor']
        if record['kind'] == 'decision':
            if record.get('date') and OUTCOME_WORDS.search(record['title']):
                add(record['scope'], unit, record['date'], 'decision', record['anchor'] + ' ' + record['title'], where)
            continue
        result = _field(record['text'], '결과')
        if result and not dec.PLACEHOLDER.fullmatch('- 결과: ' + result):
            add(record['scope'], unit, None, 'result', '결과: ' + result[:120], where)
        for line in record['text'].splitlines():
            date = _line_date(line)
            # Schedule rows only ("- 마감: 2026-11-30", "| 결과 발표 | 2026-12-11 |"): the word names the date.
            if not date or not re.match(r'\s*([-*]|\|)', line):
                continue
            if MILESTONE_WORDS.search(line[:line.find(date)]):
                label = re.sub(r'[|*`]+', ' ', line).strip(' -')
                add(record['scope'], unit, date, 'deadline', ' '.join(label.split())[:160], where)
    for item in manual:
        add(item['scope'], item.get('unit'), item['date'], item.get('kind') or 'milestone', item['label'], 'milestones.json')
    return list(found.values())


def due(milestones, index, today, lookback_days=45):
    """Milestones that have passed and are not yet covered by a draft of the same project."""
    floor = (dt.date.fromisoformat(today) - dt.timedelta(days=lookback_days)).isoformat()
    result = []
    for item in milestones:
        date = item['date'] or today
        # A deadline passes at the end of its day; outcomes and owner milestones count on the day.
        passed = date < today if item['kind'] == 'deadline' else date <= today
        if not passed or date < floor:
            continue
        covered = any(d['scope'] == item['scope'] and d.get('unit') == item['unit']
                      and d['created_at'][:10] >= date and (item['kind'] != 'result' or d['milestone']['kind'] == 'result')
                      for d in index.values())
        if not covered:
            result.append(dict(item, date=date))
    # One draft per project per scan: merge milestones of the same project.
    merged = {}
    for item in sorted(result, key=lambda x: x['date']):
        key = (item['scope'], item['unit'])
        if key in merged:
            merged[key]['labels'] += [l for l in item['labels'] if l not in merged[key]['labels']]
            merged[key]['evidence'] += [e for e in item['evidence'] if e not in merged[key]['evidence']]
            merged[key]['date'] = item['date']
            if item['kind'] == 'result':
                merged[key]['kind'] = 'result'
        else:
            merged[key] = dict(item, labels=list(item['labels']), evidence=list(item['evidence']))
    return list(merged.values())


# ---------------------------------------------------------------- evidence

def scope_sources(home, scope, limit=400):
    """Saved, non-retired sources of a scope (metadata and first line only)."""
    home = Path(home)
    items = []
    for path in (home / 'sources').glob('*.json'):
        try:
            item = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if item.get('scope') != scope or item.get('memory_retired') or (home / 'tombstones' / path.name).exists():
            continue
        first = next((l.strip() for l in item.get('text', '').splitlines() if l.strip()), '')
        items.append({'id': item['id'], 'at': item.get('uttered_at') or item.get('occurred_at') or item.get('recorded_at') or '',
                      'role': (item.get('conversation') or {}).get('role', ''),
                      'host': (item.get('conversation') or {}).get('host', ''), 'first': first[:200],
                      'decision': first.startswith('[결정 기록]')})
    items.sort(key=lambda x: x['at'])
    return items[-limit:]


def record_link(home, token, record):
    """Evidence link for a decision record: file anchor plus its Makara source ID and save state."""
    ident = dec.source_id(home, token, record['scope'], dec.source_key(record))
    state = 'saved' if ident and (Path(home) / 'sources' / (ident + '.json')).exists() else 'not_saved'
    return {'path': record['path'], 'anchor': record['anchor'], 'source_id': ident, 'state': state}


def _link_text(link):
    tail = ' · source `%s`' % link['source_id'] if link['state'] == 'saved' else ' · Makara 미저장(대기 또는 미수집)'
    return '[%s#%s](%s)%s' % (Path(link['path']).name, link['anchor'], Path(link['path']).as_uri(), tail)


def _options(text):
    parts = re.split(r'\(([A-Z])\)\s*', text or '')
    return {parts[i]: parts[i + 1].strip(' ,;') for i in range(1, len(parts) - 1, 2)}


def build_draft(home, token, milestone, records, sources, today):
    unit_records = [r for r in records if r['registry'] + ':' + r['unit'] == milestone.get('unit')] if milestone.get('unit') else []
    decisions = [r for r in unit_records if r['kind'] == 'decision']
    sections = [r for r in unit_records if r['kind'] == 'section']
    links, evidence_ids = {}, []
    for record in unit_records:
        link = record_link(home, token, record)
        links[(record['relpath'], record['anchor'])] = link
        if link['state'] == 'saved':
            evidence_ids.append(link['source_id'])
    conversation = [s for s in sources if not s['decision']]
    evidence_ids += [s['id'] for s in conversation[-20:]]
    label = (unit_records[0]['label'] + ' · ' + unit_records[0]['unit']) if unit_records else milestone['scope']
    unknown = []
    lines = ['# 회고 초안 — %s' % label, '',
             '> **초안입니다. 정본 위키가 아닙니다.** 위키와 now는 오너가 요청할 때만 갱신합니다. '
             '반영하려면 오너 요청 후 `python3 -m makara.harvest retro apply <초안 ID> --owner-requested`.', '',
             '- 계기: %s (%s)' % (' / '.join(milestone['labels']), milestone['date']),
             '- 계기 근거: ' + ', '.join(milestone['evidence']),
             '- 범위: `%s`%s' % (milestone['scope'], (' · ' + unit_records[0]['unit_path']) if unit_records else ''),
             '- 만든 날: %s (자동 조립, 모델 호출 없음)' % today, '']

    lines += ['## 선택과 이유', '']
    active = [r for r in decisions if not r['superseded_by']]
    for r in active:
        f = r['fields']
        lines.append('- **%s %s** (%s, %s) — 선택: %s / 근거: %s%s · %s' % (
            r['anchor'], r['title'], r['date'] or '날짜 없음', r['author'] or '기록자 없음', f.get('선택') or '기록 없음',
            f.get('근거') or '기록 없음', (' / 제안 출처: ' + f['출처']) if f.get('출처') else '',
            _link_text(links[(r['relpath'], r['anchor'])])))
    if not active:
        lines.append('- 등록된 결정 기록이 없습니다.')
        unknown.append('이 프로젝트의 선택과 이유를 담은 결정 파일이 등록되지 않았거나 비어 있습니다.')

    lines += ['', '## 기각한 선택지와 이유', '']
    rejected = 0
    for r in decisions:
        f = r['fields']
        options = _options(f.get('선택지'))
        chosen = set(re.findall(r'\(([A-Z])\)', (f.get('선택') or '')[:40]))
        reason = next((f[k] for k in REASON_FIELDS if f.get(k)), '')
        for letter, text in options.items():
            if chosen and letter not in chosen:
                rejected += 1
                lines.append('- %s (%s) %s — 버린 이유: %s · %s' % (
                    r['anchor'], letter, text[:200], reason or '기록 없음 (선택 근거만 있음: %s)' % (f.get('근거') or '없음'),
                    _link_text(links[(r['relpath'], r['anchor'])])))
    if not rejected:
        lines.append('- 기각된 선택지가 기록되지 않았습니다.')
    if rejected and not any(r['fields'].get(k) for r in decisions for k in REASON_FIELDS):
        unknown.append('버린 이유가 따로 적혀 있지 않습니다. 선택 근거로 추정하지 말고 오너가 확인하세요.')

    lines += ['', '## 바뀐 판단', '']
    changed = 0
    for r in decisions:
        if r['superseded_by']:
            changed += 1
            lines.append('- %s %s → %s로 대체 · %s' % (r['anchor'], r['title'], r['superseded_by'],
                                                     _link_text(links[(r['relpath'], r['anchor'])])))
    for r in active:
        if RESEARCH_WORDS.search(r['fields'].get('근거', '')):
            changed += 1
            lines.append('- %s 조사·확인이 근거에 등장: %s · %s' % (r['anchor'], r['fields']['근거'][:200],
                                                        _link_text(links[(r['relpath'], r['anchor'])])))
    if not changed:
        lines.append('- 자료에서 조사로 바뀐 판단이 확인되지 않았습니다.')
        unknown.append('조사로 판단이 바뀐 지점이 기록에 없습니다. 있었다면 오너가 추가하세요.')

    lines += ['', '## 재사용할 자산', '']
    assets = 0
    for r in sections:
        if ASSET_TITLES.search(r['title']):
            assets += 1
            lines.append('- %s · %s' % (r['title'], _link_text(links[(r['relpath'], r['anchor'])])))
    if unit_records:
        root = Path(unit_records[0]['unit_path'])
        registered = {Path(r['path']).name for r in unit_records} | set(unit_records[0].get('files', []))
        try:
            entries = sorted(p for p in root.iterdir() if p.name not in registered and not p.name.startswith('.'))
        except OSError:
            entries = []
        for entry in entries[:20]:
            assets += 1
            lines.append('- `%s%s` (후보: 이 프로젝트에서 만든 파일)' % (entry.name, '/' if entry.is_dir() else ''))
    if not assets:
        lines.append('- 자산 후보가 확인되지 않았습니다.')

    lines += ['', '## 대화 근거', '']
    if conversation:
        hosts = {}
        for s in conversation:
            hosts[s['host'] or 'Codex 훅'] = hosts.get(s['host'] or 'Codex 훅', 0) + 1
        lines.append('- 이 범위의 저장된 원문 %d개 (%s), %s ~ %s' % (
            len(conversation), ', '.join('%s %d' % kv for kv in sorted(hosts.items())),
            conversation[0]['at'][:10], conversation[-1]['at'][:10]))
        for s in [s for s in conversation if s['role'] == 'user'][-10:]:
            lines.append('  - %s `%s` %s' % (s['at'][:10], s['id'], s['first'][:90]))
    else:
        lines.append('- 이 범위에 저장된 대화 원문이 없습니다. 대화가 다른 범위에 있다면 decision-sources.json의 scopes로 연결하세요.')

    if not any(r['anchor'] == '결과' and _field(r['text'], '결과') for r in sections) and milestone['kind'] != 'result':
        unknown.append('결과(심사·출시 반응 등)가 아직 기록되지 않았습니다.')
    lines += ['', '## 확인 필요', ''] + ['- ' + u for u in unknown or ['자동 조립 범위에서 비어 있는 항목이 없습니다. 내용의 해석은 오너가 확인하세요.']]
    return '\n'.join(lines) + '\n', sorted(set(evidence_ids))


def scan(home, today=None, dry_run=False):
    """Draft retros for passed milestones. Writes only to ``<home>/drafts/retro``."""
    from .harvest import load_settings
    home = Path(home)
    _, settings = load_settings(home)
    today = dec.kst_date(today or '') or today_kst()
    token = Path(settings.get('token_file') or home / 'agent-a.token')
    records = dec.load_records(home)
    index = _index(home)
    pending = due(detect(records, _manual(home)), index, today, settings.get('retro_lookback_days', 45))
    created = []
    drafts = []
    for milestone in pending:
        ident = '%s-%s-%s' % (milestone['date'], milestone['kind'],
                              digest(json.dumps([milestone['scope'], milestone.get('unit'), milestone['date'], today]))[:8])
        body, evidence = build_draft(home, token, milestone, records, scope_sources(home, milestone['scope']), today)
        entry = {'id': ident, 'scope': milestone['scope'], 'unit': milestone.get('unit'), 'milestone': milestone,
                 'created_at': today, 'status': 'draft', 'evidence': evidence,
                 'path': str(drafts_dir(home) / (ident + '.md'))}
        created.append({k: entry[k] for k in ('id', 'scope', 'unit', 'path')} | {'labels': milestone['labels']})
        if dry_run:
            continue
        drafts.append((entry, body))
    if drafts:
        drafts_dir(home).mkdir(parents=True, exist_ok=True)
        with (drafts_dir(home) / '.index.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            index = _index(home)
            for entry, body in drafts:
                if entry['id'] not in index:
                    atomic(Path(entry['path']), body)
                    index[entry['id']] = entry
            atomic(drafts_dir(home) / 'index.json', json.dumps(index, ensure_ascii=False, indent=2))
    return {'today': today, 'dry_run': dry_run, 'created': created}


def list_drafts(home):
    return [{k: d.get(k) for k in ('id', 'scope', 'unit', 'created_at', 'status', 'path')} for d in _index(home).values()]


def apply(home, ident, token_file=None, client=None):
    """Owner-requested only: publish a draft as knowledge/retro-<id> through the normal propose path."""
    from .client import Client
    from .core import Error
    home = Path(home)
    index = _index(home)
    entry = index.get(ident)
    if not entry:
        raise ValueError('Unknown draft: ' + ident)
    client = client or Client(home, token_file or home / 'owner.token')
    sources = [s for s in entry['evidence'] if (home / 'sources' / (s + '.json')).exists()]
    if not sources:
        raise ValueError('No saved evidence source in this scope yet; queued sources are not saved.')
    body = Path(entry['path']).read_text()
    body = re.sub(r'^> \*\*초안입니다\..*\n\n', '', body, count=1, flags=re.M)
    body = body.replace('# 회고 초안 — ', '# 회고 — ', 1) + '\n오너 요청으로 %s 초안 `%s`에서 반영.\n' % (today_kst(), ident)
    key = 'knowledge/retro-' + re.sub(r'[^a-zA-Z0-9_-]+', '-', ident)[:60]
    try:
        base = client.request('read', {'scope': entry['scope'], 'key': key})['version']
    except Error as exc:
        if exc.status != 404:
            raise
        base = None
    result = client.submit('propose', {'scope': entry['scope'], 'key': key, 'body': body, 'kind': 'fact',
                                       'confirmation': 'observed', 'sources': sources, 'base_version': base,
                                       'reason': 'Owner requested publishing retro draft ' + ident})
    if not result.get('queued'):
        with (drafts_dir(home) / '.index.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            index = _index(home)
            index[ident].update(status='applied', applied_at=now(), key=key)
            atomic(drafts_dir(home) / 'index.json', json.dumps(index, ensure_ascii=False, indent=2))
    return result
