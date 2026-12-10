#!/usr/bin/env python3
"""Build a credential-free local multi-agent plugin bundle and marketplace."""
import argparse
import json
from pathlib import Path
import shutil
import zipfile

VERSION = '0.4.3'
DESCRIPTION = '프로젝트의 결정과 근거를 찾아 다음 시안에 활용합니다. 허용한 대화를 수집하고 요청한 내용을 위키에 정리합니다.'


def build(destination, archive=True):
    repo=Path(__file__).resolve().parents[1]
    root=destination/'plugins/makara'
    shutil.copytree(repo/'plugins/makara',root,dirs_exist_ok=True,ignore=shutil.ignore_patterns('__pycache__'))
    shutil.copytree(repo/'makara',root/'lib/makara',dirs_exist_ok=True,ignore=shutil.ignore_patterns('__pycache__'))
    shutil.copy2(repo/'LICENSE',root/'LICENSE')
    def write(path,value):
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n')
    write(root/'plugin.json',{'$schema':'https://agent-plugins.org/schemas/1.0.0/plugin.schema.json','name':'makara','version':VERSION,
        'description':DESCRIPTION,
        'logo':'./assets/makara-mark.png',
        'license':'Apache-2.0',
        'repository':'https://github.com/smilish67/makara',
        'extensions':{'com.openai':{'requires_local_executor':True,'hooks':'./hooks/hooks.json',
            'interface':{'displayName':'Makara','shortDescription':'프로젝트 경험과 판단 기억을 이어서 활용','category':'Productivity',
                         'logo':'./assets/makara-mark.png','composerIcon':'./assets/makara-mark.png',
                         'defaultPrompt':['마카라에서 이 프로젝트의 이전 판단을 불러와줘','오늘 작업 마무리하고 마카라 위키를 업데이트해줘']}}}})
    write(root/'.claude-plugin/plugin.json',{'name':'makara','version':VERSION,'description':DESCRIPTION,
        'repository':'https://github.com/smilish67/makara','license':'Apache-2.0'})
    mcp_server={'type':'stdio','command':'python3','args':['${PLUGIN_ROOT}/scripts/bridge.py','mcp']}
    write(root/'mcp.json',{'$schema':'https://agent-plugins.org/schemas/1.0.0/mcp.schema.json','mcpServers':{'makara':mcp_server}})
    write(root/'mcp_config.json',{'mcpServers':{'makara':{'command':'python3','args':['./scripts/bridge.py','mcp']}}})
    write(root/'.mcp.json',{'mcpServers':{'makara':{'command':'python3','args':['${CLAUDE_PLUGIN_ROOT}/scripts/bridge.py','mcp']}}})
    write(root/'hooks/hooks.json',{'hooks':{event:[{'hooks':[{'type':'command','command':'python3 "${PLUGIN_ROOT}/scripts/bridge.py" hook','timeout':5}]}] for event in ['SessionStart','UserPromptSubmit','Stop']}})
    write(root/'hooks.json',{'makara':{event:[{'type':'command','command':'python3 ./scripts/bridge.py hook','timeout':5}] for event in ['SessionStart','PreInvocation','Stop']}})
    build_claude_code(destination,repo,write)
    write(destination/'.agents/plugins/marketplace.json',{'name':'makara-local','interface':{'displayName':'Makara Local'},'plugins':[{'name':'makara','source':{'source':'local','path':'./plugins/makara'},'policy':{'installation':'AVAILABLE','authentication':'ON_INSTALL'},'category':'Productivity'}]})
    if not archive:
        return root
    archive=destination/'makara-plugin.zip'
    with zipfile.ZipFile(archive,'w',zipfile.ZIP_DEFLATED) as z:
        for path in sorted(root.rglob('*')):
            if path.is_file() and '__pycache__' not in path.parts:z.write(path,path.relative_to(root))
    return root

CLAUDE_HOOK = 'python3 "${CLAUDE_PLUGIN_ROOT}/scripts/bridge.py" claude-hook || true'


def build_claude_code(destination,repo,write):
    """Hooks-only Claude Code plugin; the MCP server and skill keep their own provider identity.

    A separate folder, because Claude Code would also load the Codex hooks/hooks.json,
    whose ${PLUGIN_ROOT} it does not expand. `|| true` keeps a broken install from
    ever returning exit code 2, which Claude Code treats as "block this prompt".
    """
    root=destination/'claude-code/makara'
    if root.exists():shutil.rmtree(root)
    (root/'scripts').mkdir(parents=True)
    shutil.copy2(repo/'plugins/makara/scripts/bridge.py',root/'scripts/bridge.py')
    shutil.copytree(repo/'makara',root/'lib/makara',ignore=shutil.ignore_patterns('__pycache__'))
    shutil.copy2(repo/'LICENSE',root/'LICENSE')
    write(root/'.claude-plugin/plugin.json',{'name':'makara','version':VERSION,
        'description':'Makara 실시간 훅: 허용한 프로젝트에서 오너 입력과 최종 응답을 로컬 수집 큐에 넣고, 세션 시작 때 위키와 허용된 기억을 불러옵니다.',
        'repository':'https://github.com/smilish67/makara','license':'Apache-2.0'})
    hook=lambda timeout:{'type':'command','command':CLAUDE_HOOK,'timeout':timeout}
    write(root/'hooks/hooks.json',{'description':'Makara capture and context. Local files only, except SessionStart reads from the local Makara service.',
        'hooks':{'SessionStart':[{'matcher':'startup|clear|compact','hooks':[hook(10)]}],
                 'UserPromptSubmit':[{'hooks':[hook(5)]}],
                 'Stop':[{'hooks':[hook(5)]}]}})
    write(destination/'.claude-plugin/marketplace.json',{'name':'makara-local','owner':{'name':'Makara'},
        'description':'Local Makara build for Claude Code.',
        'plugins':[{'name':'makara','source':'./claude-code/makara','version':VERSION,
                    'description':'Makara capture and context hooks for Claude Code.'}]})
    return root


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--output',type=Path,required=True)
    print(build(parser.parse_args().output.resolve()))
