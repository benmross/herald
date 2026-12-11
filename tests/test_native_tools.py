"""Structured tool detail ("tool_detail" progress) for apple: labels only."""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'lib'))
from herald import think

SERVER = r'''
import json, sys
mode = sys.argv[1]
def emit(value):
    print(json.dumps(value), flush=True)
def notify(method, **params):
    emit({'method': method, 'params': params})
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get('method')
    if method == 'initialize':
        emit({'id': msg['id'], 'result': {}})
    elif method in ('thread/start', 'thread/resume'):
        notify('thread/started', thread={'id': 'stored'})
        emit({'id': msg['id'], 'result': {'thread': {'id': 'stored'}}})
    elif method == 'turn/start':
        notify('turn/started', threadId='stored', turn={'id': '1', 'status': 'inProgress'})
        emit({'id': msg['id'], 'result': {'turn': {'id': '1'}}})
        notify('item/completed', threadId='stored', turnId='1',
               item={'id': 'r', 'type': 'reasoning', 'summary': ['hidden plan']})
        notify('item/started', threadId='stored', turnId='1',
               item={'id': 'cmd', 'type': 'commandExecution', 'command': "/bin/bash -lc 'xcodebuild -scheme App'",
                     'status': 'inProgress'})
        out = 'Build failed\nerror: token=abcdefghijklmnop\n' + ('x' * 280000) + '\nLAST LINE'
        notify('item/completed', threadId='stored', turnId='1',
               item={'id': 'cmd', 'type': 'commandExecution', 'command': "/bin/bash -lc 'xcodebuild -scheme App'",
                     'status': 'failed', 'exitCode': 65, 'durationMs': 1234, 'aggregatedOutput': out})
        notify('item/completed', threadId='stored', turnId='1',
               item={'id': 'reply', 'type': 'agentMessage', 'text': 'Done.', 'phase': 'final_answer'})
        notify('turn/completed', threadId='stored', turn={'id': '1', 'status': 'completed', 'error': None})
'''


def details(events):
    return [json.loads(e.text) for e in events if e.kind == 'tool_detail']


class Base(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, think._private, 'tool_detail', None)

    def enable(self):
        think._private.tool_detail = think._detail_scrubber()


class ClaudeStreamTests(Base):
    def feed(self, events, *lines):
        state = {'t0': time.monotonic(), 'mark': None, 'phases': []}
        for line in lines:
            think._handle_stream_line(json.dumps(line), state, events.append)
        return state

    def lines(self, result='hello', is_error=False, command='ls -la', tool='Bash'):
        return [
            {'type': 'assistant', 'message': {'content': [
                {'type': 'thinking', 'thinking': 'secret reasoning'},
                {'type': 'tool_use', 'id': 't1', 'name': tool,
                 'input': {'command': command, 'description': 'List files'}}]}},
            {'type': 'user', 'message': {'content': [
                {'type': 'tool_result', 'tool_use_id': 't1', 'is_error': is_error,
                 'content': [{'type': 'text', 'text': result}]}]}},
        ]

    def test_disabled_emits_nothing_extra(self):
        events = []
        self.feed(events, *self.lines())
        self.assertEqual(details(events), [])
        self.assertEqual([e.kind for e in events], ['thinking', 'tool', 'tool_done'])

    def test_running_then_finished_with_actual_command_and_output(self):
        self.enable()
        events = []
        self.feed(events, *self.lines(result='a.txt\nb.txt'))
        got = details(events)
        self.assertEqual(len(got), 2)
        start, end = got
        self.assertEqual(start, {'id': 't1', 'name': 'Bash', 'input': 'ls -la', 'output': '', 'state': 'running'})
        self.assertEqual(end['id'], 't1')
        self.assertEqual(end['state'], 'ok')
        self.assertEqual(end['output'], 'a.txt\nb.txt')
        self.assertIsInstance(end['ms'], int)
        self.assertTrue(all(e.tool == 't1' for e in events if e.kind == 'tool_detail'))
        self.assertNotIn('secret reasoning', json.dumps(got))

    def test_error_state_and_non_bash_arguments(self):
        self.enable()
        events = []
        self.feed(events, *self.lines(result='No such file', is_error=True, tool='Read', command=None))
        start, end = details(events)
        self.assertEqual(json.loads(start['input'])['description'], 'List files')
        self.assertEqual(end['state'], 'error')
        self.assertEqual(end['output'], 'No such file')

    def test_credentials_redacted_and_credential_file_output_withheld(self):
        self.enable()
        events = []
        key = 'sk-' + 'A' * 30
        self.feed(events, *self.lines(command=f'curl -H "Authorization: Bearer {key}" x',
                                      result=f'password = hunter2hunter2 ghp_{"b" * 30}'))
        start, end = details(events)
        self.assertNotIn(key, start['input'])
        self.assertIn('[redacted]', start['input'])
        self.assertNotIn('hunter2hunter2', end['output'])
        self.assertNotIn('ghp_' + 'b' * 30, end['output'])
        events = []
        self.feed(events, *self.lines(command='cat ~/.config/app/secrets.json', result='{"k": "v"}'))
        self.assertIn('withheld', details(events)[1]['output'])

    def test_truncation_is_explicit_and_keeps_tail(self):
        self.enable()
        events = []
        self.feed(events, *self.lines(result='HEAD' + 'y' * 300000 + 'TAIL'))
        out = details(events)[1]['output']
        self.assertLessEqual(len(out), think._DETAIL_OUTPUT_LIMIT + 60)
        self.assertIn('[truncated ', out)
        self.assertTrue(out.startswith('HEAD') and out.endswith('TAIL'))

    def test_progress_handler_failure_does_not_break_parsing(self):
        self.enable()
        calls = []

        def flaky(event):
            calls.append(event.kind)
            if event.kind == 'tool_detail':
                raise RuntimeError('display broke')
        state = {'t0': time.monotonic(), 'mark': None, 'phases': []}
        for line in self.lines():
            think._handle_stream_line(json.dumps(line), state, flaky)
        self.assertIn('tool_done', calls)


class CodexExecTests(Base):
    def test_exec_items_snake_case(self):
        self.enable()
        events = []
        state = {'t0': time.monotonic(), 'mark': None, 'phases': []}
        item = {'id': 'c1', 'type': 'command_execution', 'command': 'swift build'}
        think._handle_codex_line(json.dumps({'type': 'item.started', 'item': item}), state, events.append)
        done = dict(item, status='completed', exit_code=0, aggregated_output='Compiling\nBuild complete!')
        think._handle_codex_line(json.dumps({'type': 'item.completed', 'item': done}), state, events.append)
        start, end = details(events)
        self.assertEqual((start['name'], start['input'], start['state']), ('Bash', 'swift build', 'running'))
        self.assertEqual((end['state'], end['output']), ('ok', 'Compiling\nBuild complete!'))

    def test_mcp_and_file_change(self):
        self.enable()
        events = []
        state = {'t0': time.monotonic(), 'mark': None, 'phases': []}
        mcp = {'id': 'm1', 'type': 'mcp_tool_call', 'server': 's', 'tool': 't', 'arguments': {'q': 1, 'api_key': 'zzz'}}
        think._handle_codex_line(json.dumps({'type': 'item.started', 'item': mcp}), state, events.append)
        think._handle_codex_line(json.dumps({'type': 'item.completed', 'item': dict(
            mcp, status='failed', error={'message': 'server down'})}), state, events.append)
        fc = {'id': 'f1', 'type': 'file_change', 'changes': [{'path': 'a.swift', 'kind': {'type': 'update'}, 'diff': '+x'}]}
        think._handle_codex_line(json.dumps({'type': 'item.started', 'item': fc}), state, events.append)
        got = details(events)
        self.assertEqual(json.loads(got[0]['input']), {'q': 1, 'api_key': '[redacted]'})
        self.assertEqual((got[1]['state'], got[1]['output']), ('error', 'server down'))
        self.assertEqual(got[2]['input'], 'update a.swift\n+x')


class ThinkGateTests(Base):
    def setUp(self):
        super().setUp()
        capture = patch('herald.debugtrace.Trace')
        capture.start()
        self.addCleanup(capture.stop)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('HERALD_WORKER_PARENT', None)
        tmp = tempfile.TemporaryDirectory(prefix='native-tools-test-')
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.script = self.root / 'server.py'
        self.script.write_text(SERVER)

    def run_think(self, label):
        popen = subprocess.Popen
        events = []

        def launch(cmd, **opts):
            return popen([sys.executable, '-u', str(self.script), 'basic'], **opts)
        with patch.object(think.subprocess, 'Popen', side_effect=launch), \
             patch.object(think.config, 'get', side_effect=lambda key, default=None: default), \
             patch.object(think, '_record'), \
             patch('herald.codex_accounts.select', return_value=None):
            result = think.think('probe', label=label, engine='codex', model='gpt-probe',
                                 permission_mode='auto', codex_transport='app-server',
                                 cwd=self.root, timeout=10, idle_timeout=5, on_progress=events.append)
        return result, events

    def test_app_server_apple_label_gets_detail(self):
        result, events = self.run_think('apple:session')
        self.assertTrue(result.ok, result.error)
        got = details(events)
        self.assertEqual([d['state'] for d in got], ['running', 'error'])
        self.assertEqual(got[0]['input'], 'xcodebuild -scheme App')
        self.assertEqual(got[1]['ms'], 1234)
        self.assertIn('[exit code 65]', got[1]['output'])
        self.assertIn('[truncated ', got[1]['output'])
        self.assertIn('Build failed', got[1]['output'])
        self.assertNotIn('abcdefghijklmnop', got[1]['output'])
        self.assertNotIn('hidden plan', json.dumps(got))
        self.assertIsNone(getattr(think._private, 'tool_detail', None))

    def test_other_labels_unchanged(self):
        result, events = self.run_think('telegram:1')
        self.assertTrue(result.ok, result.error)
        self.assertEqual(details(events), [])
        self.assertIn('tool_done', [e.kind for e in events])

    def test_nested_non_apple_call_does_not_inherit(self):
        seen = []

        @think._with_tool_detail
        def fake(prompt, *, label, on_progress=None):
            seen.append(getattr(think._private, 'tool_detail', None) is not None)
            if label.startswith('apple:'):
                fake('inner', label='cycle:x', on_progress=on_progress)
                seen.append(getattr(think._private, 'tool_detail', None) is not None)
        fake('outer', label='apple:x', on_progress=lambda e: None)
        self.assertEqual(seen, [True, False, True])
        self.assertIsNone(getattr(think._private, 'tool_detail', None))


if __name__ == '__main__':
    unittest.main()
