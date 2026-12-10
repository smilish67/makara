"""Project identity and explicit local capture policy; no transcript discovery."""
import json
import os
from pathlib import Path
import re
import subprocess
import tomllib
from .core import digest


def plugin_enabled(policy, cwd=None):
    selector=policy.get('require_plugin')
    if not selector: return True
    config=Path(os.environ.get('CODEX_HOME',str(Path.home()/'.codex')))/'config.toml'
    try: enabled=tomllib.loads(config.read_text()).get('plugins',{}).get(selector,{}).get('enabled') is True
    except (OSError,ValueError): return False
    if cwd is not None:
        directory=Path(cwd).resolve()
        for parent in [*reversed(directory.parents),directory]:
            local=parent/'.codex/config.toml'
            if not local.exists(): continue
            try:
                value=tomllib.loads(local.read_text()).get('plugins',{}).get(selector,{}).get('enabled')
                if value is not None: enabled=value is True
            except (OSError,ValueError): return False
    return enabled


def host_path(path):
    """WSL view of a path recorded by a Windows or Linux client."""
    value=str(path or '')
    match=re.match(r'^([a-zA-Z]):[\\/](.*)$',value)
    if match:
        value='/mnt/'+match[1].lower()+'/'+match[2].replace('\\','/')
    return value.rstrip('/') or '/'


def resolve_target(policy, cwd, check_plugin=True):
    """check_plugin=False is for non-Codex harvests; they have their own on/off switch."""
    cwd=Path(cwd).resolve()
    if check_plugin and not plugin_enabled(policy,cwd): return None
    for root in policy.get('excluded_paths',[]):
        excluded=Path(root).expanduser().resolve()
        if cwd==excluded or excluded in cwd.parents: return None
    projects=policy.get('projects',{})
    target=projects.get(str(cwd))
    if target is None:
        parents=[(root,item) for root,item in projects.items()
                 if item.get('include_children') and Path(root).resolve() in cwd.parents]
        if parents: target=max(parents,key=lambda pair:len(Path(pair[0]).parts))[1]
    if target is not None: return dict(target) if target.get('enabled') else None
    if policy.get('mode')!='all_projects': return None
    try:
        root=subprocess.check_output(['git','-C',str(cwd),'rev-parse','--show-toplevel'],stderr=subprocess.DEVNULL,text=True,timeout=2).strip()
    except (OSError,subprocess.SubprocessError): root=str(cwd)
    # A child of an explicitly configured root must use its existing project identity.
    if root in projects:
        target=projects[root]
        return dict(target) if target.get('enabled') else None
    return {'enabled':True,'project_root':root,'allowed_providers':policy.get('allowed_providers',['openai','honcho'])}


def project_scope(root):
    label=re.sub('[^a-zA-Z0-9_-]+','-',Path(root).name).strip('-').lower()[:40] or 'project'
    return 'projects/'+label+'-'+digest(root)[:10]


def sanitize(text):
    text=re.sub(r'<image\b[^>]*>.*?</image>','[이미지 첨부 생략]',text,flags=re.S)
    text=re.sub(r'(?is)-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----','[비공개 키 제외]',text)
    text=re.sub(r'(?im)^.*(?:api[_ -]?key|service[_ -]?key|cert[_ -]?key|password|token|비밀번호)\s*[=:]\s*[^\s]+.*$','[인증정보가 포함될 수 있는 줄 제외]',text)
    text=re.sub(r'(?i)\bBearer\s+[a-z0-9._-]+|\bsk-[a-z0-9_-]{16,}|\beyJ[a-zA-Z0-9_-]{15,}\.[a-zA-Z0-9_.-]+','[인증정보 제외]',text)
    return text

# Match the entire Orca-generated envelope. Quoted commands and user commentary
# stay available as evidence even when they mention the same run or terminal.
_ORCA_NOTICE = re.compile(
    r"You have (?:[0-9]+ orchestration messages?|orchestration messages)\.\s+"
    r"Run `(?:orca-ide|orca-dev|orca) orchestration check"
    r"(?: --run run_[A-Za-z0-9_-]+)?(?: --terminal term_[A-Za-z0-9_-]+)?`\."
)


# Claude Code wrappers and harness notices; not something the owner typed.
CLIENT_PREFIXES = ('<command-name>', '<command-message>', '<command-args>', '<local-command-', '<bash-input>',
                   '<bash-stdout>', '<bash-stderr>', '<task-notification>', '<user-memory-input>',
                   'Caveat: The messages below were generated', '[Request interrupted',
                   'This session is being continued from a previous conversation')
CLIENT_BLOCKS = re.compile(r'<(system-reminder|ide_opened_file|ide_selection)>.*?</\1>', re.S)


def is_orca_notice(source):
    role = source.get("conversation", {}).get("role")
    text = source["text"]
    return (role == "user" and text.startswith("[user] ")
            and _ORCA_NOTICE.fullmatch(text[7:].strip()) is not None)


# Machine-made user turns: harness notices, Orca mail/events/payloads, dispatch
# preambles, app-generated requests and pipeline prompts. They carry text from
# other agents or callers, so they never become the owner's words in memory.
# When unsure, a turn is treated as machine-made.
MACHINE_TURN = re.compile(
    r'(?:You have (?:\d+ )?orchestration messages?\b'
    r'|You are working inside Orca, a multi-agent IDE'
    r'|This is an app-generated request'
    r'|Connection check only\.'
    r'|백그라운드 작업입니다'
    r'|새 작업 대화 훅입니다'
    r'|아래 파일을 처음부터 끝까지 읽고 그 지시를 그대로 따르세요'
    r'|저장소의 어떤 파일도 만들거나 고치거나 지우지 마세요'
    r'|(?:Worker )?Dispatch(?: ID|ed task)\b|=== (?:TASK|SUB-DISPATCH) ==='
    r'|Message Type:\s*(?:MESSAGE|FINAL_ANSWER)\b)', re.I)
_HANGUL = re.compile(r'[가-힣]')
# English guidance Orca adds around quoted data ("If your owner's message answers one…").
_ORCA_GUIDANCE = re.compile(r"your owner|\borca\b|untrusted|NO_REPLY|not instructions|from someone else|from the caller", re.I)
_RED_FLAGS = re.compile(r'NO_REPLY|untrusted\.json|webhook-calls/|\[Payload:|──── From:')


def strip_machine(text):
    """(owner_text, machine) for a user turn.

    Orca wraps bot turns in context blocks (``[Orca: …]`` headers, ``<<< >>>``
    quoted data, ``──── From:`` mail, ``[Payload: …]``, webhook events) and the
    owner's own words, if any, follow them. Those blocks are removed; a turn
    with nothing human left, or with leftover machine markers, is machine-made.
    """
    body = (text or '').strip()
    if MACHINE_TURN.match(body) or _ORCA_NOTICE.fullmatch(body):
        return '', True
    if re.search(r'(?m)^\s*(?:=== TASK ===|Your (?:task|dispatch) ID is:|<subagent_notification>)', body):
        return '', True
    lines, kept, index, removed = body.splitlines(), [], 0, False
    first_run = event = soul = False
    soul_bullets = False
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if stripped.startswith('──── From:'):
            index += 1
            while index < len(lines) and not re.fullmatch(r'─{8,}', lines[index].strip()):
                index += 1
            index, removed, event = index + 1, True, False
            continue
        if stripped == '<<<':
            index += 1
            while index < len(lines) and lines[index].strip() != '>>>':
                index += 1
            index, removed, event = index + 1, True, False
            continue
        if stripped.startswith(('[Orca', '[Payload:', '[Your SOUL.md')):
            first_run = stripped.startswith('[Orca: you are in your first run')
            event = stripped.startswith('[Orca event:')
            soul, soul_bullets = stripped.startswith('[Your SOUL.md'), False
            index, removed = index + 1, True
            continue
        if soul:
            # The bot's own SOUL.md body: headings, an intro paragraph and bullet lists.
            # The owner's words start at the first plain paragraph after the bullets.
            if not stripped or stripped.startswith(('#', '- ', '* ')) or not soul_bullets:
                soul_bullets = soul_bullets or stripped.startswith(('- ', '* '))
                index += 1
                continue
            soul = False
        if first_run and (not stripped or stripped.startswith(('#', '- ', '* '))):
            index += 1
            continue
        first_run = False
        if stripped and not _HANGUL.search(stripped) and (event or _ORCA_GUIDANCE.search(stripped)) and removed:
            index += 1
            continue
        kept.append(line)
        index += 1
    remainder = '\n'.join(kept).strip()
    # A machine turn can also sit behind Orca context blocks ("[Orca: …]" then "백그라운드 작업입니다…").
    if not remainder or MACHINE_TURN.match(remainder) or _ORCA_NOTICE.fullmatch(remainder):
        return '', True
    if _RED_FLAGS.search(remainder):
        return '', True
    if remainder[:1] in '{[':
        try:
            json.loads(remainder)
            return '', True  # A bare JSON payload (webhook body, tool echo) is not a person talking.
        except ValueError:
            pass
    return (remainder if removed else body), False


def owner_turn(text):
    """(owner_text, machine) for a live user prompt from any hook host.

    Client wrappers (slash-command echoes, task notifications, system reminders)
    and machine-made turns are not the owner's words; the answer to them is not
    captured either.
    """
    text = CLIENT_BLOCKS.sub('', text or '').strip()
    if not text or text.startswith(CLIENT_PREFIXES):
        return '', True
    return strip_machine(text)
