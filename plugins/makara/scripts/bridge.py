#!/usr/bin/env python3
"""Bundled stdlib-only entry point; credentials remain in the local service home."""
import json
import os
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'lib'))
from makara.client import Client
from makara.core import Error


def main():
    home=Path(os.environ.get('MAKARA_HOME',str(Path.home()/'.local/share/makara')))
    argv=sys.argv[1:]
    token_override=os.environ.get('MAKARA_TOKEN_FILE')
    if len(argv)>=2 and argv[0]=='--token-file':
        token_override=argv[1]
        argv=argv[2:]
    token=Path(token_override).expanduser() if token_override else home/'agent-a.token'
    action=argv[0] if argv else 'status'
    if action=='mcp':
        from makara.mcp import run
        run(Client(home,token));return
    if action=='hook':
        from makara.hooks import handle
        event=json.load(sys.stdin)
        # Preserve the already trusted legacy hook during migration; do not double-inject context.
        legacy=Path(os.environ.get('CODEX_HOME',str(Path.home()/'.codex')))/'hooks.json'
        if legacy.exists():
            groups=json.loads(legacy.read_text()).get('hooks',{}).get(event.get('hook_event_name'),[])
            if any('makara/runtime/scripts/run_hook.py' in h.get('command','') for g in groups for h in g.get('hooks',[])):
                print('{}');return
        print(json.dumps(handle(home,event),ensure_ascii=False));return
    if action=='claude-hook':
        # Claude Code plugin hook. No legacy Codex hook check: that file belongs to Codex.
        from makara.hooks import handle
        event=json.load(sys.stdin)
        settings=home/'claude-code.json'
        reader=json.loads(settings.read_text()).get('token_file') if settings.is_file() else None
        reader=Path(reader) if reader else home/'agent-b.token'
        print(json.dumps(handle(home,event,host='claude-code',reader_token=reader),ensure_ascii=False));return
    client=Client(home,token)
    if action=='capture-status':
        from makara.capture import resolve_target,plugin_enabled
        policy=json.loads((home/'capture.json').read_text())
        print(json.dumps({'plugin_enabled':plugin_enabled(policy,os.getcwd()),'mode':policy.get('mode','allowlist'),
                          'target':resolve_target(policy,os.getcwd()),'excluded_paths':policy.get('excluded_paths',[]),
                          'wiki_updates':'user_requested'},ensure_ascii=False));return
    if action=='status': result=client.request('status',{})
    elif action=='request': result=client.submit(argv[1],json.load(sys.stdin))
    else: raise SystemExit('Use status, capture-status, request ACTION, mcp, hook, or claude-hook')
    print(json.dumps(result,ensure_ascii=False))


if __name__=='__main__':
    try: main()
    except Exception as exc:
        if len(sys.argv)>1 and sys.argv[1] in ('hook','claude-hook'):
            print(json.dumps({'systemMessage':'Makara 연결/수집 실패. 저장을 확인하지 못했습니다.'},ensure_ascii=False))
        elif isinstance(exc,(Error,OSError,ValueError)):
            print(json.dumps({'saved':False,'error':str(exc)},ensure_ascii=False));sys.exit(1)
        else:
            raise
