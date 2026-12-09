"""Read-only adapter for decision files kept in other repositories.

The owner registers repositories in ``<home>/decision-sources.json``. Makara reads
the registered files (``decisions.md`` with ``## Dec-N`` blocks, ``handoff.md``,
``retro.md`` …) and queues each decision or filled section as a source in the
unit's project scope, so it can back a wiki update later. Makara never writes to
a registered repository. A missing repository or file is reported in the status
file and skipped; sources already saved stay in Makara.

Example registry::

    {"sources": [{
      "id": "team-contests",
      "label": "팀 공모전 기록",
      "root": "/path/to/team-contests",
      "units": "contests/*",
      "files": ["decisions.md", "handoff.md", "retro.md", "contest.md"],
      "templates": "templates",
      "scopes": {"2026-spring-idea-contest": "projects/spring-contest"}
    }]}

Without ``units`` the repository root is a single unit. Without a ``scopes``
entry a unit gets its own automatically registered project scope.
"""
import datetime as dt
import glob
import json
from pathlib import Path
import re
import uuid

from .capture import project_scope, sanitize
from .core import atomic, digest, now

DEFAULT_FILES = ['decisions.md', 'handoff.md', 'retro.md']
DEC_HEADING = re.compile(r'^##\s+(Dec-\d+)\b\s*(.*)$', re.M)
DATE = re.compile(r'(20\d{2})-(\d{2})-(\d{2})')
FIELD = re.compile(r'^\s*[-*]\s*([^:：\n]{1,30})[:：]\s*(.*)$')
COMMENT = re.compile(r'<!--.*?-->', re.S)
# "- 결과: (대상 / 최우수 / 탈락)" or "- (승인 후 추가)": a placeholder, not an answer.
PLACEHOLDER = re.compile(r'[-*]\s*(?:[^:：]{1,80}[:：]\s*\([^)]*/[^)]*\)|\([^)]*\))\s*')


def load_registry(home):
    try:
        registry = json.loads((Path(home) / 'decision-sources.json').read_text())
    except (OSError, ValueError):
        return []
    return [entry for entry in registry.get('sources', []) if isinstance(entry, dict) and entry.get('id') and entry.get('root')]


def kst_date(text):
    match = DATE.search(text or '')
    if not match:
        return None
    try:
        dt.date(*map(int, match.groups()))
    except ValueError:
        return None
    return match[0]


def parse_decisions(text):
    """``## Dec-N 제목 — 날짜, 사람`` blocks with ``- 키: 값`` fields. HTML comments (templates) are ignored."""
    text = COMMENT.sub('', text)
    heads = list(DEC_HEADING.finditer(text))
    records = []
    for index, head in enumerate(heads):
        end = heads[index + 1].start() if index + 1 < len(heads) else len(text)
        block = text[head.start():end]
        block = re.split(r'^#{1,2}\s(?!Dec-)', block, maxsplit=1, flags=re.M)[0].rstrip()
        superseded = re.search(r'\[SUPERSEDED by (Dec-\d+)\]', head[2])
        title = re.sub(r'\s*\[SUPERSEDED by Dec-\d+\]', '', head[2]).strip()
        author = ''
        meta = re.search(r'\s+[—–-]\s+(20\d{2}-\d{2}-\d{2})(?:,\s*(.+))?$', title)
        if meta:
            author = (meta[2] or '').strip()
            title = title[:meta.start()].strip()
        fields = {}
        for line in block.splitlines()[1:]:
            match = FIELD.match(line)
            if match:
                fields[match[1].strip()] = match[2].strip()
        records.append(dict(kind='decision', anchor=head[1], title=title,
                            date=meta[1] if meta else kst_date(head[2]), author=author, fields=fields,
                            superseded_by=superseded[1] if superseded else None, text=block))
    return records


def template_lines(path):
    """Patterns for a template file's lines; ``{{ID}}``-style placeholders match anything."""
    try:
        lines = Path(path).read_text(encoding='utf-8', errors='replace').splitlines()
    except OSError:
        return []
    patterns = []
    for line in {line.strip() for line in lines if line.strip()}:
        pieces = re.split(r'\{\{[^}]+\}\}', line)
        patterns.append(re.compile('.+'.join(map(re.escape, pieces))))
    return patterns


def _substance(lines, template=()):
    """Lines that carry content: not headings, empty bullets, template text or bare table scaffolding."""
    kept, table = [], []
    for line in lines + ['']:
        stripped = line.strip()
        if stripped.startswith('|'):
            table.append(stripped)
            continue
        if table:
            separator = next((i for i, row in enumerate(table) if re.fullmatch(r'\|[\s|:-]*\|', row)), None)
            body = table[separator + 1:] if separator is not None else table
            kept += [row for row in body if re.sub(r'[\s|]', '', row)
                     and not any(p.fullmatch(row) for p in template)]
            table = []
        if not stripped or stripped.startswith('#') or re.fullmatch(r'[-*]\s*[^:：]{1,80}[:：]\s*', stripped):
            continue
        if PLACEHOLDER.fullmatch(stripped) or any(p.fullmatch(stripped) for p in template):
            continue
        kept.append(stripped)
    return kept


def parse_sections(text, template=()):
    """``## `` sections that hold real content; empty template sections are skipped."""
    text = COMMENT.sub('', text)
    parts = re.split(r'^(##\s+.*)$', text, flags=re.M)
    records = []
    for index in range(1, len(parts), 2):
        heading, body = parts[index], parts[index + 1]
        content = _substance(body.splitlines(), template)
        if sum(len(line) for line in content) < 20:
            continue
        title = heading.lstrip('#').strip()
        records.append(dict(kind='section', anchor=re.sub(r'\s+', '-', title)[:80], title=title,
                            date=kst_date(title), author='', fields={}, superseded_by=None,
                            text=(heading + body).rstrip()))
    return records


def parse_file(text, template=()):
    return parse_decisions(text) if DEC_HEADING.search(COMMENT.sub('', text)) else parse_sections(text, template)


def units(entry):
    root = Path(entry['root'])
    if not entry.get('units'):
        return [(root.name, root)]
    return [(Path(p).name, Path(p)) for p in sorted(glob.glob(str(root / entry['units']))) if Path(p).is_dir()]


def unit_target(entry, name, path):
    scope = (entry.get('scopes') or {}).get(name) or entry.get('scope')
    return {'scope': scope} if scope else {'project_root': str(Path(path))}


def target_scope(target):
    return target.get('scope') or project_scope(target['project_root'])


def read_entry(entry):
    """Parse every registered file of one repository. Read-only; missing paths are reported, not raised."""
    root = Path(entry['root'])
    report = {'id': entry['id'], 'root': str(root), 'available': root.is_dir(), 'units': 0, 'files': 0,
              'records': 0, 'missing': [], 'errors': []}
    records = []
    if not report['available']:
        return report, records
    for name, path in units(entry):
        report['units'] += 1
        target = unit_target(entry, name, path)
        for pattern in entry.get('files') or DEFAULT_FILES:
            matches = sorted(glob.glob(str(path / pattern)))
            if not matches:
                report['missing'].append(str(Path(name) / pattern) if entry.get('units') else pattern)
                continue
            for file in matches:
                file = Path(file)
                try:
                    text = file.read_text(encoding='utf-8', errors='replace')
                except OSError as exc:
                    report['errors'].append('%s: %s' % (file.relative_to(root), type(exc).__name__))
                    continue
                report['files'] += 1
                template = template_lines(root / entry['templates'] / file.name) if entry.get('templates') else ()
                for record in parse_file(text, template):
                    record.update(registry=entry['id'], label=entry.get('label') or entry['id'], unit=name,
                                  files=list(entry.get('files') or DEFAULT_FILES),
                                  unit_path=str(path), path=str(file), relpath=str(file.relative_to(root)),
                                  target=target, scope=target_scope(target))
                    records.append(record)
    report['records'] = len(records)
    return report, records


def entry_providers(entry, settings):
    return sorted(entry.get('allowed_providers', settings.get('allowed_providers', [])))


def load_records(home):
    from .harvest import load_settings
    settings = load_settings(home)[1]
    records = []
    for entry in load_registry(home):
        for record in read_entry(entry)[1]:
            record['providers'] = entry_providers(entry, settings)
            records.append(record)
    return records


def source_text(record):
    return '[결정 기록] %s · %s#%s\n\n%s\n' % (record['label'], record['relpath'], record['anchor'], sanitize(record['text']))


def source_key(record, providers=None):
    """Stable per record text and sharing policy; owner-only keys keep the original formula."""
    providers = sorted(record.get('providers', []) if providers is None else providers)
    identity = [record['registry'], record['relpath'], record['anchor'], digest(source_text(record))]
    return 'decision-file-' + digest(json.dumps(identity + ([providers] if providers else [])))


def actor(home, token_file):
    """(subject, principal id) the server will record for this token, from the private config."""
    try:
        config = json.loads((Path(home) / 'config.json').read_text())
        principal = config['principals'][digest(Path(token_file).read_text().strip())]
        return principal['subject'], principal['id']
    except (OSError, ValueError, KeyError):
        return None


def source_id(home, token_file, scope, key):
    """Deterministic Makara source ID (same formula as the server) so drafts can link evidence."""
    who = actor(home, token_file)
    if not who:
        return None
    return str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([who[0], who[1], scope, key])))


def source_request(record, providers):
    key = source_key(record, providers)
    occurred = record['date'] + 'T00:00:00+09:00' if record.get('date') else None
    data = {'text': source_text(record), 'consent': True, 'idempotency_key': key,
            'request_id': str(uuid.uuid5(uuid.NAMESPACE_URL, key)), 'uttered_at': None, 'occurred_at': occurred,
            'allowed_providers': list(providers)}
    if record['target'].get('project_root'):
        action, data['project_root'] = 'capture-source', record['target']['project_root']
    else:
        action, data['scope'] = 'source', record['target']['scope']
    return key, {'action': action, 'data': data, 'attempts': 0, 'next_attempt': 0, 'status': 'pending'}


def harvest_decisions(home, dry_run=False):
    """Queue new or changed decision records. Returns counts; never writes to a registered repository."""
    from .harvest import enqueue, load_settings
    home = Path(home)
    capture, settings = load_settings(home)
    if not dry_run and settings.get('enabled') is not True:
        return {'enabled': False, 'message': 'harvest.json에 "enabled": true가 없어 수집하지 않았습니다.'}
    token = Path(settings.get('token_file') or home / 'agent-a.token')
    excluded = [Path(p) for p in capture.get('excluded_paths', []) + settings.get('excluded_paths', [])]
    state_path = home / 'harvest' / 'decisions-state.json'
    try:
        sent = set(json.loads(state_path.read_text()))
    except (OSError, ValueError):
        sent = set()
    reports = []
    for entry in load_registry(home):
        report, records = read_entry(entry)
        providers = entry_providers(entry, settings)
        requests = []
        for record in records:
            root = Path(record['unit_path'])
            if any(root == p or p in root.parents for p in excluded):
                continue
            key, item = source_request(record, providers)
            if key not in sent:
                requests.append((key, item))
        report['new'] = len(requests)
        report['queued'] = 0 if dry_run else enqueue(home, token, requests)
        sent |= {key for key, _ in requests} if not dry_run else set()
        reports.append(report)
    result = {'dry_run': dry_run, 'sources': reports, 'checked_at': now()}
    if not dry_run:
        atomic(state_path, json.dumps(sorted(sent)))
        atomic(home / 'harvest' / 'decisions-status.json', json.dumps(result, ensure_ascii=False, indent=2))
    return result
