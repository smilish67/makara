"""Claude Code plugin bundle and its bridge entry point, run the way Claude Code runs them."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'scripts'))
from build_plugin import build


class ClaudePluginTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name) / 'market'
        build(self.out, archive=False)
        self.root = self.out / 'claude-code/makara'

    def run_hook(self, event, home, raw=None):
        hooks = json.loads((self.root / 'hooks/hooks.json').read_text())['hooks']
        command = hooks[event.get('hook_event_name', 'Stop')][0]['hooks'][0]['command']
        env = dict(os.environ, CLAUDE_PLUGIN_ROOT=str(self.root), MAKARA_HOME=str(home))
        return subprocess.run(['sh', '-c', command], input=raw if raw is not None else json.dumps(event),
                              text=True, capture_output=True, env=env, timeout=20, cwd=self.tmp.name)

    def test_bundle_is_hooks_only_and_separate_from_codex(self):
        manifest = json.loads((self.root / '.claude-plugin/plugin.json').read_text())
        market = json.loads((self.out / '.claude-plugin/marketplace.json').read_text())
        self.assertEqual((manifest['name'], market['plugins'][0]['source']), ('makara', './claude-code/makara'))
        hooks = json.loads((self.root / 'hooks/hooks.json').read_text())['hooks']
        self.assertEqual(set(hooks), {'SessionStart', 'UserPromptSubmit', 'Stop'})
        for groups in hooks.values():
            for hook in groups[0]['hooks']:
                self.assertIn('${CLAUDE_PLUGIN_ROOT}', hook['command'])
                self.assertNotIn('${PLUGIN_ROOT}', hook['command'])
                self.assertLessEqual(hook['timeout'], 10)
        # The MCP server and skill stay with the provider-scoped `claude mcp` registration.
        self.assertFalse((self.root / '.mcp.json').exists() or (self.root / 'skills').exists())
        # The Codex bundle is unchanged.
        codex = json.loads((self.out / 'plugins/makara/hooks/hooks.json').read_text())['hooks']
        self.assertIn('${PLUGIN_ROOT}', codex['Stop'][0]['hooks'][0]['command'])

    def test_hook_queues_a_turn_and_never_blocks(self):
        home = Path(self.tmp.name) / 'home'; home.mkdir()
        (home / 'capture.json').write_text(json.dumps({'require_plugin': 'makara@makara-local', 'projects': {
            self.tmp.name: {'enabled': True, 'scope': 'projects/demo', 'allowed_providers': ['openai']}}}))
        event = dict(session_id='s', prompt_id='p', cwd=self.tmp.name, hook_event_name='UserPromptSubmit', prompt='Pick B')
        result = self.run_hook(event, home)
        self.assertEqual((result.returncode, json.loads(result.stdout)), (0, {}))
        self.assertEqual(len(list((home / 'outbox').rglob('*.json'))), 1)
        # Broken input or a missing Makara home: exit 0 with a notice, never exit code 2.
        for raw, target in (('not json', home), (json.dumps(event), Path(self.tmp.name) / 'missing')):
            result = self.run_hook(event, target, raw=raw)
            self.assertEqual(result.returncode, 0)
            self.assertIn('systemMessage', json.loads(result.stdout))


class ClaudeInstallTests(unittest.TestCase):
    def test_claude_client_registers_project_and_plugin(self):
        import argparse
        import install_plugin
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp); home = tmp / 'home'; home.mkdir(); project = tmp / 'project'; project.mkdir()
            args = argparse.Namespace(project_dir=project, honcho_url=None, honcho_token_file=None, allow_remote=False,
                                      vault=tmp / 'vault', client='claude', provider=None)
            changed, config, token_file, scope = install_plugin.prepare(home, args)
            policy = json.loads((home / 'capture.json').read_text())
            self.assertEqual(policy['projects'][str(project.resolve())]['scope'], scope)
            reader = install_plugin.mcp_identity(home, config, 'anthropic', scope)
            self.assertEqual(reader.name, 'agent-b.token')
            log = tmp / 'calls'
            fake = tmp / 'claude'
            fake.write_text('#!/bin/sh\necho "$@" >> ' + str(log) + '\n'); fake.chmod(0o755)
            install_plugin._install_claude_hooks(home, tmp / 'market', str(fake), reader)
            self.assertEqual(json.loads((home / 'claude-code.json').read_text())['token_file'], str(reader))
            self.assertEqual(log.read_text().splitlines(),
                             ['plugin marketplace add ' + str(tmp / 'market'),
                              'plugin install makara@makara-local --scope user'])
