"""Read-only harvest of local conversations, including owner input from Codex.

The Codex hook stays the live path for Codex. This module reads the hosts'
local session stores after the fact, routes each session to a project scope with
the same capture policy, and writes source requests to the local outbox. It never
writes to a host store, never reads tool output or reasoning, and stores sources
for the local owner only unless the owner widens ``allowed_providers``.
"""
import argparse
from contextlib import closing
from dataclasses import dataclass, field
import datetime as dt
import fcntl
import glob
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import uuid

from .capture import host_path, resolve_target, sanitize, strip_machine
from .client import Client
from .core import atomic, digest, now

DEFAULT_HOSTS = ('claude', 'antigravity', 'opencode')
HOSTS = (*DEFAULT_HOSTS, 'codex')
HOST_LABEL = {'claude': 'Claude Code', 'antigravity': 'Antigravity', 'opencode': 'OpenCode', 'codex': 'Codex'}
CHUNK = 20000
# Client wrappers and harness notices; not something the owner typed.
SKIP_PREFIXES = ('<command-name>', '<command-message>', '<command-args>', '<local-command-', '<bash-input>',
                 '<bash-stdout>', '<bash-stderr>', '<task-notification>', '<user-memory-input>',
                 'Caveat: The messages below were generated', '[Request interrupted')
WRAPPER_BLOCKS = re.compile(r'<(system-reminder|ide_opened_file|ide_selection)>.*?</\1>', re.S)
PRIVATE_MARK = '[비공개]'
# Scratch folders would otherwise become throwaway project scopes.
DEFAULT_EXCLUDED = ['/tmp']
# Bump when message selection or cleaning changes, so settled sessions are read again.
RULES_VERSION = 3


@dataclass
class Session:
    host: str
    session_id: str
    cwd: str
    path: Path
    db_session: str = ''

    @property
    def ident(self):
        return digest(json.dumps([self.host, str(self.path), self.db_session or self.session_id]))


@dataclass
class Message:
    role: str
    message_id: str
    at: str
    text: str
    turn_id: str = ''
    extra: dict = field(default_factory=dict)


def iso(value):
    """Normalise host timestamps (ISO strings or epoch milliseconds) to UTC ISO."""
    if isinstance(value, (int, float)) and value:
        return dt.datetime.fromtimestamp(value / 1000, dt.timezone.utc).isoformat()
    if isinstance(value, str) and value:
        try:
            parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            return ''
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc).isoformat()
    return ''


def since_iso(value):
    if not value:
        return ''
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        # Owner dates are KST calendar days.
        return iso(value + 'T00:00:00+09:00')
    return iso(value)


def clean_user_text(text):
    """The owner's words in a user turn: '' for client wrappers, MACHINE for machine-made turns."""
    if not isinstance(text, str):
        return ''
    text = WRAPPER_BLOCKS.sub('', text).strip()
    if not text or text.startswith(SKIP_PREFIXES):
        return ''
    text, machine = strip_machine(text)
    return MACHINE if machine else text


MACHINE = object()


def user_message(ident, at, raw, **extra):
    """A user Message, a machine-turn boundary, or None for wrappers that are not turns."""
    text = clean_user_text(raw)
    if text is MACHINE:
        return Message('user', ident, at, '', extra=dict(extra, machine=True))
    return Message('user', ident, at, text, extra=extra) if text else None


def _blocks_text(content, kinds=('text',)):
    if isinstance(content, str):
        return content
    return '\n\n'.join(str(b.get('text', '')) for b in content or []
                       if isinstance(b, dict) and b.get('type') in kinds and b.get('text'))


# ---------------------------------------------------------------- host readers

def read_claude(path):
    """User prompts and assistant text blocks from a Claude Code session JSONL."""
    groups = {}
    with open(path, encoding='utf-8', errors='replace') as stream:
        for number, line in enumerate(stream):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get('isSidechain'):
                continue
            message = row.get('message') if isinstance(row.get('message'), dict) else {}
            if row.get('type') == 'user':
                if row.get('isMeta') or row.get('isCompactSummary') or row.get('toolUseResult') is not None:
                    continue
                item = user_message(str(row.get('uuid') or number), iso(row.get('timestamp')), _blocks_text(message.get('content')))
                if item:
                    yield item
            elif row.get('type') == 'assistant' and message.get('model') != '<synthetic>':
                text = _blocks_text(message.get('content'))
                if not text.strip():
                    continue
                ident = str(message.get('id') or row.get('uuid') or number)
                # One API response is split across several lines, one content block each.
                if ident in groups:
                    groups[ident].text += '\n\n' + text
                    continue
                groups[ident] = Message('assistant', ident, iso(row.get('timestamp')), text)
                yield groups[ident]


def read_antigravity(path):
    """Explicit user inputs and planner responses from an Antigravity transcript.jsonl."""
    with open(path, encoding='utf-8', errors='replace') as stream:
        for number, line in enumerate(stream):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            step = row.get('step_index')
            ident = 'step:%s' % (step if step is not None else 'line-%d' % number)
            content = row.get('content') if isinstance(row.get('content'), str) else ''
            truncated = 'content' in (row.get('truncated_fields') or [])
            if row.get('type') == 'USER_INPUT' and row.get('source') == 'USER_EXPLICIT':
                match = re.match(r'\s*<USER_REQUEST>(.*?)</USER_REQUEST>', content, re.S)
                item = user_message(ident, iso(row.get('created_at')), match[1] if match else content, truncated=truncated)
                if item:
                    yield item
            elif row.get('type') == 'PLANNER_RESPONSE' and content.strip():
                yield Message('assistant', ident, iso(row.get('created_at')), content, extra={'truncated': truncated})


def read_opencode(db_path, session_id):
    """User texts and assistant text parts of one OpenCode 2 session (read-only)."""
    with closing(sqlite3.connect(Path(db_path).as_uri() + '?mode=ro', uri=True, timeout=4)) as reader:
        rows = reader.execute('SELECT id,type,time_created,data FROM session_message WHERE session_id=? ORDER BY seq',
                              (session_id,)).fetchall()
    for ident, kind, created, data in rows:
        try:
            body = json.loads(data)
        except ValueError:
            continue
        if kind == 'user':
            item = user_message(ident, iso(created), body.get('text'))
            if item:
                yield item
        elif kind == 'assistant':
            text = _blocks_text(body.get('content'))
            if text.strip():
                yield Message('assistant', ident, iso(created), text)


_CODEX_CONTEXT = re.compile(r'<environment_context>|<INSTRUCTIONS>|# AGENTS\.md instructions|<user_instructions>', re.I)


def codex_lines(path):
    with path.open(encoding='utf-8', errors='replace') as stream:
        for number, line in enumerate(stream):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and isinstance(row.get('payload'), dict):
                yield number, row.get('type'), row['payload'], iso(row.get('timestamp'))


def codex_session(path):
    for _, kind, meta, _ in codex_lines(path):
        if kind != 'session_meta':
            continue
        source = meta.get('source')
        if source in ('cli', 'vscode') and meta.get('thread_source') in (None, 'user', 'tui_side_chat') and meta.get('id'):
            return Session('codex', meta['id'], meta.get('cwd', ''), path)
        return None
    return None


def read_codex(path):
    """Read explicit UserMessage events, with a fallback for older rollout formats."""
    events = []
    serialized = []
    for number, kind, payload, at in codex_lines(path):
        item = payload.get('item') or {}
        if kind == 'event_msg' and payload.get('type') == 'item_completed' and item.get('type') == 'UserMessage':
            events.append((number, str(item.get('id') or number), at,
                           _blocks_text(item.get('content'), ('text', 'input_text'))))
        elif kind == 'event_msg' and payload.get('type') == 'user_message':
            events.append((number, str(number), at, payload.get('message', '')))
        elif kind == 'response_item' and payload.get('type') == 'message' and payload.get('role') == 'user':
            serialized.append((number, str(payload.get('id') or number), at,
                               _blocks_text(payload.get('content'), ('input_text',))))
    # Modern rollouts have a provider serialization as well. Ignore it when the
    # same owner text is represented by an input event, including resumed logs.
    explicit = {raw.strip() for _, _, _, raw in events if isinstance(raw, str)}
    for _, ident, at, raw in sorted(events + [row for row in serialized if row[3].strip() not in explicit]):
        if not isinstance(raw, str) or _CODEX_CONTEXT.match(raw.lstrip()):
            continue
        item = user_message(ident, at, raw)
        if item:
            yield item


def session_messages(session):
    if session.host == 'claude':
        return read_claude(session.path)
    if session.host == 'antigravity':
        return read_antigravity(session.path)
    if session.host == 'codex':
        return read_codex(session.path)
    return read_opencode(session.path, session.db_session)


def turns(messages, settled, stats=None):
    """Each user message plus the final answer of its turn.

    The last turn's answer is taken only once the session has settled, so an
    in-progress answer never becomes a source that later changes. A machine-made
    user turn is dropped together with its answer: the answer reacts to caller
    data and may echo it, and it must not replace the owner's previous answer.
    """
    result, answer, turn, machine = [], None, '', False
    for message in messages:
        if message.role == 'user':
            if answer:
                result.append(answer)
            answer, turn = None, message.message_id
            machine = bool(message.extra.get('machine'))
            if machine:
                if stats is not None:
                    stats['machine'] = stats.get('machine', 0) + 1
                continue
            message.turn_id = turn
            result.append(message)
        elif turn and not machine:
            message.turn_id = turn
            answer = message
    if answer and settled:
        result.append(answer)
    return result


# ---------------------------------------------------------------- discovery

def _json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def antigravity_workspaces(path):
    """Single-folder workspaces of Antigravity conversations (read-only)."""
    from urllib.parse import unquote, urlsplit
    records = {}
    if not Path(path).is_file():
        return records
    try:
        with closing(sqlite3.connect(Path(path).as_uri() + '?mode=ro', uri=True, timeout=4)) as db:
            rows = db.execute('SELECT conversation_id,workspace_uris,parent_conversation_id FROM conversation_summaries').fetchall()
    except sqlite3.Error:
        return records
    for ident, raw, parent in rows:
        try:
            uris = json.loads(raw or '[]')
        except ValueError:
            continue
        if isinstance(uris, list) and len(uris) == 1 and isinstance(uris[0], str):
            uri = urlsplit(uris[0])
            if uri.scheme == 'file' and not uri.netloc:
                records[ident] = {'cwd': unquote(uri.path), 'parent': parent or ''}
    return records


def direct_sessions(roots, hosts):
    """Find sessions straight from each host's local store under the given home folders."""
    for root in roots:
        root = Path(root)
        if 'codex' in hosts:
            for path in (root / '.codex/sessions').rglob('rollout-*.jsonl'):
                session = codex_session(path)
                if session:
                    yield session
        if 'claude' in hosts:
            for name in glob.glob(str(root / '.claude/projects/*/*.jsonl')):
                cwd = ''
                with open(name, encoding='utf-8', errors='replace') as stream:
                    for line in stream:
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(row, dict) and row.get('cwd'):
                            cwd = row['cwd']
                            break
                yield Session('claude', Path(name).stem, cwd, Path(name))
        if 'antigravity' in hosts:
            workspaces = antigravity_workspaces(root / '.gemini/antigravity-cli/conversation_summaries.db')
            for name in glob.glob(str(root / '.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript.jsonl')):
                conversation = Path(name).parents[2].name
                record = workspaces.get(conversation, {})
                if not record.get('parent'):
                    yield Session('antigravity', conversation, record.get('cwd', ''), Path(name))
        db = root / '.local/share/opencode/opencode.db'
        if 'opencode' in hosts and db.is_file():
            with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True, timeout=4)) as reader:
                for ident, directory in reader.execute(
                        'SELECT id,directory FROM session_v2 WHERE parent_id IS NULL OR parent_id=""'):
                    yield Session('opencode', ident, directory, db, ident)


def discover(home, settings, hosts):
    roots = settings.get('roots') or [str(Path.home())]
    return list(direct_sessions(roots, hosts)), 'direct'


def session_activity(session):
    """(signature, last activity as epoch seconds) without reading the session body."""
    if session.host == 'opencode':
        with closing(sqlite3.connect(Path(session.path).as_uri() + '?mode=ro', uri=True, timeout=4)) as reader:
            count, updated = reader.execute('SELECT count(*),max(time_updated) FROM session_message WHERE session_id=?',
                                            (session.db_session,)).fetchone()
        return [count, updated], (updated or 0) / 1000
    stat = Path(session.path).stat()
    return [stat.st_size, stat.st_mtime_ns], stat.st_mtime


# ---------------------------------------------------------------- dedupe and queue

def _normal(text):
    return ' '.join(text.split())[:2000]


def fingerprint(session_id, role, text):
    return digest('\n'.join([session_id, role, _normal(text)]))


def captured_fingerprints(home, providers=()):
    """Messages already captured or queued, keyed without a hook's random turn IDs.

    When sources are now shared (``providers`` non-empty), an earlier owner-only
    copy does not count: the message is collected again under the shared policy.
    """
    seen = set()
    paths = list((Path(home) / 'sources').glob('*.json')) + list((Path(home) / 'outbox').glob('*/*.json'))
    for path in paths:
        item = _json(path, {})
        item = item.get('data', item)
        conversation = item.get('conversation') or {}
        session, role, text = conversation.get('session_id'), conversation.get('role'), item.get('text')
        if providers and not item.get('allowed_providers'):
            continue
        if session and role and isinstance(text, str):
            seen.add(fingerprint(session, role, text.removeprefix('[' + role + '] ')))
    return seen


def load_settings(home):
    home = Path(home)
    return _json(home / 'capture.json', {}), _json(home / 'harvest.json', {})


def router(capture, settings):
    policy = dict(capture)
    policy['excluded_paths'] = (list(capture.get('excluded_paths', [])) + list(settings.get('excluded_paths', []))
                                + list(settings.get('default_excluded_paths', DEFAULT_EXCLUDED)))
    if settings.get('mode'):
        policy['mode'] = settings['mode']
    cache = {}

    def route(cwd):
        cwd = host_path(cwd)
        if not cwd.startswith('/') or cwd == '/':
            return None
        if cwd not in cache:
            cache[cwd] = resolve_target(policy, cwd, check_plugin=False)
        return cache[cwd]
    return route


def source_requests(session, target, message, providers):
    """Deterministic source requests (one per 20k-character chunk) for a harvested message."""
    text = sanitize(message.text)
    if message.extra.get('truncated'):
        text += '\n\n[호스트 기록에서 일부 생략된 원문]'
    identity = [session.host, session.session_id, message.message_id, message.role, digest(text)]
    # The sharing policy is part of a source's identity: same key + other providers would be a 409.
    # Owner-only keys keep the original formula, so earlier sources stay identifiable.
    base = digest(json.dumps(identity + ([sorted(providers)] if providers else [])))
    requests = []
    for index in range(0, max(len(text), 1), CHUNK):
        key = 'harvest-%s-%s-%d' % (session.host, base, index // CHUNK)
        data = {'text': '[%s] %s' % (message.role, text[index:index + CHUNK]), 'consent': True,
                'idempotency_key': key, 'request_id': str(uuid.uuid5(uuid.NAMESPACE_URL, key)),
                'uttered_at': message.at or None, 'occurred_at': None, 'allowed_providers': sorted(providers),
                'conversation': {'session_id': session.session_id, 'turn_id': message.turn_id,
                                 'role': message.role, 'host': HOST_LABEL[session.host]}}
        if target.get('project_root'):
            action, data['project_root'] = 'capture-source', target['project_root']
        else:
            action, data['scope'] = 'source', target['scope']
        requests.append((key, {'action': action, 'data': data, 'attempts': 0, 'next_attempt': 0, 'status': 'pending'}))
    return requests


def enqueue(home, token_file, requests):
    """Write source requests to the token's outbox; the server worker sends them. Queued is not saved."""
    queue = Client(home, token_file).queue
    queue.mkdir(parents=True, exist_ok=True)
    written = 0
    with (queue / '.lock').open('a') as lease:
        fcntl.flock(lease, fcntl.LOCK_EX)
        for key, item in requests:
            path = queue / (digest('harvest:' + key) + '.json')
            if not path.exists():
                atomic(path, json.dumps(item, ensure_ascii=False))
                written += 1
    return written


def harvest(home, hosts=HOSTS, since=None, dry_run=False, clock=None):
    """One pass over the configured hosts. Returns counts only, never message text."""
    home = Path(home)
    capture, settings = load_settings(home)
    hosts = [h for h in hosts if h in settings.get('hosts', DEFAULT_HOSTS)]
    if not dry_run and settings.get('enabled') is not True:
        return {'enabled': False, 'message': 'harvest.json에 "enabled": true가 없어 수집하지 않았습니다.'}
    providers = settings.get('allowed_providers', [])
    since = since_iso(since or settings.get('since', ''))
    settle = settings.get('settle_minutes', 30) * 60
    clock = clock or dt.datetime.now(dt.timezone.utc).timestamp()
    token = Path(settings.get('token_file') or home / 'agent-a.token')
    sessions, discovery = discover(home, settings, hosts)
    route = router(capture, settings)
    seen = captured_fingerprints(home, providers)
    state_dir = home / 'harvest' / 'sessions'
    report = {'discovery': discovery, 'dry_run': dry_run, 'allowed_providers': providers, 'since': since,
              'hosts': {h: dict(sessions=0, unrouted=0, unchanged=0, missing=0, private=0, machine=0, messages=0,
                                already_captured=0, queued=0) for h in hosts}, 'targets': {}}
    for session in sessions:
        counts = report['hosts'][session.host]
        counts['sessions'] += 1
        target = route(session.cwd)
        if not target or not target.get('enabled', True):
            counts['unrouted'] += 1
            continue
        try:
            signature, active = session_activity(session)
        except (OSError, sqlite3.Error):
            counts['missing'] += 1
            continue
        settled = clock - active >= settle
        state_path = state_dir / (session.ident + '.json')
        state = _json(state_path, {})
        if (state.get('signature') == signature and state.get('settled') and state.get('since') == since
                and state.get('providers', []) == sorted(providers) and state.get('rules') == RULES_VERSION):
            counts['unchanged'] += 1
            continue
        marker = home / 'private-capture-sessions' / digest(session.session_id)
        try:
            messages = turns(session_messages(session), settled, counts)
        except (OSError, sqlite3.Error):
            counts['missing'] += 1
            continue
        selected = []
        for message in messages:
            # Same rule as the live hooks: '[비공개]' stops capture from that input on.
            if message.role == 'user' and message.text.lstrip().startswith(PRIVATE_MARK):
                counts['private'] += 1
                break
            if since and (not message.at or message.at < since):
                continue
            if fingerprint(session.session_id, message.role, sanitize(message.text)) in seen:
                counts['already_captured'] += 1
                continue
            selected.append(message)
        else:
            if marker.exists():
                # A hook marked this session private but the transcript no longer shows where.
                counts['private'] += 1
                selected = []
        requests = [r for m in selected for r in source_requests(session, target, m, providers)]
        counts['messages'] += len(selected)
        label = target.get('scope') or target.get('project_root')
        report['targets'][label] = report['targets'].get(label, 0) + len(selected)
        if dry_run:
            continue
        counts['queued'] += enqueue(home, token, requests)
        atomic(state_path, json.dumps({'signature': signature, 'settled': settled, 'since': since,
                                       'providers': sorted(providers), 'rules': RULES_VERSION,
                                       'keys': sorted({k for k, _ in requests} | set(state.get('keys', [])))}))
    if not dry_run:
        atomic(home / 'harvest' / 'status.json', json.dumps(dict(report, finished_at=now()), ensure_ascii=False, indent=2))
    return report


# ---------------------------------------------------------------- cleanup

def _body(source):
    role = (source.get('conversation') or {}).get('role') or ('user' if source['text'].startswith('[user] ') else '')
    return role, source['text'].removeprefix('[' + role + '] ') if role else source['text']


def cleanup_plan(home):
    """Which saved sources to delete, by reason. Reads private files only; deletes nothing.

    - machine: user turns that strip_machine marks as machine-made (any policy).
    - superseded: owner-only harvest copies whose shared replacement is already saved.
    - machine_answer: owner-only harvest copies of answers in machine-made turns.
    - stale: an older harvest copy of the same message under the same sharing
      policy, left behind when cleaning rules changed; the newest copy stays.
    Assistant answers already shared by a live hook are kept.
    """
    from . import decisions
    home = Path(home)
    _, settings = load_settings(home)
    providers = sorted(settings.get('allowed_providers', []))
    token = Path(settings.get('token_file') or home / 'agent-a.token')
    harvester = (decisions.actor(home, token) or (None, None))[1]
    sources = []
    for path in (home / 'sources').glob('*.json'):
        item = _json(path, None)
        if item and not (home / 'tombstones' / path.name).exists():
            sources.append(item)
    plan = {'machine': [], 'superseded': [], 'machine_answer': [], 'stale': [], 'kept_local': []}
    machine_turns, shared = set(), set()
    for item in sources:
        role, body = _body(item)
        conversation = item.get('conversation') or {}
        if role == 'user' and strip_machine(body)[1]:
            plan['machine'].append(item)
            if conversation.get('turn_id'):
                machine_turns.add((item['scope'], conversation.get('session_id'), conversation['turn_id']))
        elif providers and sorted(item.get('allowed_providers', [])) == providers:
            shared.add((item['scope'], conversation.get('session_id', ''), role, _normal(body)))
    machine_ids = {i['id'] for i in plan['machine']}
    copies = {}
    for item in sources:
        conversation = item.get('conversation') or {}
        if item['id'] in machine_ids or not conversation.get('host') or not conversation.get('turn_id'):
            continue
        group = (item['scope'], conversation.get('session_id'), conversation['turn_id'], conversation.get('role'),
                 tuple(sorted(item.get('allowed_providers', []))))
        copies.setdefault(group, []).append(item)
    for group in copies.values():
        group.sort(key=lambda i: (i.get('recorded_at', ''), i['id']))
        plan['stale'] += group[:-1]
    machine_ids |= {i['id'] for i in plan['stale']}
    for item in sources:
        if item['id'] in machine_ids or item.get('allowed_providers') or item.get('actor') != harvester:
            continue
        role, body = _body(item)
        conversation = item.get('conversation') or {}
        if not conversation and not body.startswith('[결정 기록]'):
            continue  # Not a harvest copy.
        if role == 'user':
            body = strip_machine(body)[0]
        key = (item['scope'], conversation.get('session_id', ''), role, _normal(body))
        if role == 'assistant' and (item['scope'], conversation.get('session_id'), conversation.get('turn_id')) in machine_turns:
            plan['machine_answer'].append(item)
        elif providers and key in shared:
            plan['superseded'].append(item)
        else:
            plan['kept_local'].append(item)
    return plan


def cleanup(home, apply=False, client=None):
    """Delete planned sources with delete-source (owner token). Returns counts, never text."""
    home = Path(home)
    plan = cleanup_plan(home)
    report = {reason: {'count': len(items), 'shared': sum(1 for i in items if i.get('allowed_providers')),
                       'scopes': len({i['scope'] for i in items})} for reason, items in plan.items()}
    report['applied'] = apply
    if not apply:
        return report
    client = client or Client(home, home / 'owner.token')
    deleted, failed = 0, []
    for reason in ('machine', 'machine_answer', 'stale', 'superseded'):
        for item in plan[reason]:
            try:
                result = client.submit('delete-source', {'id': item['id']})
            except Exception as exc:  # A blocked deletion stays in the outbox for review.
                failed.append({'id': item['id'], 'reason': reason, 'error': getattr(exc, 'message', type(exc).__name__)})
                continue
            if result.get('queued'):
                failed.append({'id': item['id'], 'reason': reason, 'error': 'queued, not confirmed'})
            else:
                deleted += 1
    report.update(deleted=deleted, failed=failed)
    atomic(home / 'harvest' / 'cleanup-status.json', json.dumps(dict(report, finished_at=now()), ensure_ascii=False, indent=2))
    return report


# ---------------------------------------------------------------- CLI

def main(argv=None):
    parser = argparse.ArgumentParser(prog='python3 -m makara.harvest',
                                     description='Read-only Makara harvests: conversations, decision files, retro drafts.')
    parser.add_argument('--home', type=Path, default=Path(os.environ.get('MAKARA_HOME', Path.home() / '.local/share/makara')))
    sub = parser.add_subparsers(dest='command', required=True)
    conv = sub.add_parser('conversations', help='Queue messages from the configured hosts as sources')
    conv.add_argument('--host', action='append', choices=HOSTS)
    conv.add_argument('--since', help='YYYY-MM-DD (KST) or ISO time')
    conv.add_argument('--dry-run', action='store_true')
    dec = sub.add_parser('decisions', help='Read registered decision files and queue them as sources')
    dec.add_argument('--dry-run', action='store_true')
    retro = sub.add_parser('retro', help='Retro drafts kept outside the canonical wiki')
    retro_sub = retro.add_subparsers(dest='retro_command', required=True)
    scan = retro_sub.add_parser('scan', help='Draft retros for milestones that have passed')
    scan.add_argument('--dry-run', action='store_true')
    scan.add_argument('--today', help='YYYY-MM-DD, defaults to today in KST')
    add = retro_sub.add_parser('add-milestone', help='Register a milestone (release, result, deadline)')
    add.add_argument('--scope', required=True)
    add.add_argument('--label', required=True)
    add.add_argument('--date', required=True)
    add.add_argument('--kind', default='milestone')
    add.add_argument('--unit', help='Decision-source unit (registry id:unit) to draw evidence from')
    retro_sub.add_parser('list')
    apply = retro_sub.add_parser('apply', help='Owner-requested: publish a draft as a knowledge/retro-* wiki document')
    apply.add_argument('draft')
    apply.add_argument('--owner-requested', action='store_true', required=True)
    apply.add_argument('--token-file', type=Path)
    run = sub.add_parser('run', help='conversations + decisions + retro scan in one pass')
    run.add_argument('--dry-run', action='store_true')
    clean = sub.add_parser('cleanup', help='Delete machine-made turns and owner-only copies replaced by shared ones')
    clean.add_argument('--apply', action='store_true', help='Without it, only counts are printed')
    sub.add_parser('status')
    args = parser.parse_args(argv)
    home = args.home.expanduser().resolve()
    from . import decisions, retro as retros
    if args.command == 'conversations':
        result = harvest(home, args.host or HOSTS, args.since, args.dry_run)
    elif args.command == 'decisions':
        result = decisions.harvest_decisions(home, dry_run=args.dry_run)
    elif args.command == 'retro':
        if args.retro_command == 'scan':
            result = retros.scan(home, today=args.today, dry_run=args.dry_run)
        elif args.retro_command == 'add-milestone':
            result = retros.add_milestone(home, args.scope, args.label, args.date, args.kind, args.unit)
        elif args.retro_command == 'list':
            result = retros.list_drafts(home)
        else:
            result = retros.apply(home, args.draft, token_file=args.token_file)
    elif args.command == 'cleanup':
        result = cleanup(home, apply=args.apply)
    elif args.command == 'run':
        result = {'conversations': harvest(home, dry_run=args.dry_run),
                  'decisions': decisions.harvest_decisions(home, dry_run=args.dry_run),
                  'retro': retros.scan(home, dry_run=args.dry_run)}
    else:
        result = {'conversations': _json(home / 'harvest' / 'status.json', None),
                  'decisions': _json(home / 'harvest' / 'decisions-status.json', None),
                  'retro_drafts': retros.list_drafts(home)}
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    sys.exit(main())
