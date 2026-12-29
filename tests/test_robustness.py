"""Regression coverage for malformed input and file handling."""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from mcp_tax import attribution, cli, client, config, runner, unified


class RobustnessTest(unittest.TestCase):
    def test_bom_configs_and_bare_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'config.json')
            with open(path, 'w', encoding='utf-8-sig') as f:
                json.dump({'mcpServers': {'a': {'command': 'x'}}}, f)
            self.assertIn('a', config.load_servers(path, os.path.join(tmp, 'missing')))
            old = os.getcwd()
            try:
                os.chdir(tmp)
                config.save_disabled({'a'}, 'disabled.json')
                runner.write_filtered_config({}, 'filtered.json')
                self.assertEqual(config.load_disabled('disabled.json'), {'a'})
                with open('disabled.json', 'w', encoding='utf-8-sig') as f:
                    json.dump({'disabled': ['b']}, f)
                self.assertEqual(config.load_disabled('disabled.json'), {'b'})
            finally:
                os.chdir(old)

    def test_invalid_spec_and_http(self):
        for spec in ({'command': 1}, {'command': 'x', 'args': 'abc'},
                     {'command': 'x', 'args': [3]}, {'command': 'x', 'cwd': 1}):
            with self.assertRaises(client.AuditError):
                client.audit_server('x', spec)
        with self.assertRaisesRegex(client.AuditError, 'stdio only'):
            client.audit_server('x', {'type': 'http', 'url': 'https://example.test'})
        self.assertIn('https://example.test', cli._spec_cmdline({'url': 'https://example.test'}))
        self.assertEqual(cli._spec_args({'args': 'abc'}), ['abc'])
        for timeout in (-1, float('nan'), float('inf'), 0):
            with self.assertRaises(client.AuditError):
                client.audit_server('x', {}, timeout)

    def test_transcript_records_and_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = os.path.join(tmp, 'project')
            os.mkdir(folder)
            use = {'type': 'assistant', 'cwd': 42, 'message': {'content': [
                {'type': 'tool_use', 'name': 'Task', 'input': 'bad'},
                {'type': 'tool_use', 'name': 'mcp__srv__tool', 'id': 'same'}]}}
            result = {'type': 'user', 'message': {'content': [
                {'type': 'tool_result', 'tool_use_id': 'same', 'content': 'hello'}]}}
            for name in ('a', 'b'):
                with open(os.path.join(folder, name + '.jsonl'), 'wb') as f:
                    f.write(b'\xef\xbb\xbf' + json.dumps(result).encode() + b'\n')
                    f.write(b'{"message":"bad"}\n\xff\n')
                    f.write(json.dumps(use).encode() + b'\n')
            calls = attribution.who_called(projects=tmp, days=None)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0]['project'], '/project')
            count, chars, _ = attribution.call_stats(projects=tmp, days=None)
            self.assertEqual((count, chars), (2, 14))
            with self.assertRaises(ValueError):
                attribution.who_called(days=-1)
            with self.assertRaises(ValueError):
                attribution.who_called(limit=-1)
            with self.assertRaises(ValueError):
                attribution.call_stats(days=-1)

    def test_unified_dedup_and_encoding(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = os.path.join(tmp, '.claude')
            os.makedirs(os.path.join(base, 'skills', 'one'))
            with open(os.path.join(base, 'CLAUDE.md'), 'wb') as f:
                f.write(b'\xef\xbb\xbf# heading\nline\xff\n')
            with open(os.path.join(base, 'skills', 'one', 'SKILL.md'), 'wb') as f:
                f.write(b'\xef\xbb\xbftest\xff')
            os.symlink(os.path.join(base, 'skills', 'one'), os.path.join(base, 'skills', 'two'))
            self.assertEqual(unified.audit_rules(tmp, base)['count'], 1)
            self.assertEqual(unified.audit_skills(tmp)['count'], 1)
            with self.assertRaises(ValueError):
                unified.check_gate(-1)

    def test_protocol_pagination_and_eof(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = os.path.join(tmp, 'server.py')
            with open(script, 'w', encoding='utf-8') as f:
                f.write("import json,sys\n"
                        "for line in sys.stdin:\n"
                        " r=json.loads(line)\n"
                        " if 'id' not in r: continue\n"
                        " result={} if r['id']==1 else {'tools': [], 'nextCursor':'same'}\n"
                        " print(json.dumps({'id':r['id'],'result':result}),flush=True)\n")
            with self.assertRaisesRegex(client.AuditError, 'repeated cursor'):
                client.audit_server('x', {'command': sys.executable, 'args': [script]}, 3)
            with open(script, 'w', encoding='utf-8') as f:
                f.write("import json,sys\n"
                        "for line in sys.stdin:\n"
                        " r=json.loads(line)\n"
                        " if 'id' not in r: continue\n"
                        " if r['id']==1: print(json.dumps({'id':1,'result':{}}),flush=True)\n"
                        " else: sys.stdout.write(json.dumps({'id':r['id'],'result':{'tools':[]}})); sys.stdout.flush(); break\n")
            self.assertEqual(client.audit_server('x', {'command': sys.executable, 'args': [script]}, 3)['tool_count'], 0)

    def test_timestamp_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.mkdir(os.path.join(tmp, 'p'))
            path = os.path.join(tmp, 'p', 's.jsonl')
            with open(path, 'w', encoding='utf-8') as f:
                for ts in ('2026-01-01T12:00:00+02:00', '2026-01-01T11:00:00+00:00', 'bad'):
                    record = {'type': 'assistant', 'timestamp': ts, 'message': {'content': [
                        {'type': 'tool_use', 'name': 'mcp__x__y'}]}}
                    f.write(json.dumps(record) + '\n')
            calls = attribution.who_called(projects=tmp, days=None)
            self.assertEqual([c['timestamp'] for c in calls],
                             ['2026-01-01T11:00:00+00:00', '2026-01-01T12:00:00+02:00', 'bad'])

    def test_cli_validation_and_io(self):
        for args in (['gate', '--max-tokens', '-1'], ['who-called', '--server', ' '],
                     ['audit', '--all', '--timeout', 'nan'], ['audit', '--all', '--turns', '0'],
                     ['audit', '--days', '-1']):
            with redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(args), 2)
        with mock.patch.object(runner, 'prepare', side_effect=OSError('broken')):
            with redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(['run']), 1)
        with mock.patch.object(config, 'load_servers', return_value={'x': {}}), \
             mock.patch.object(config, 'save_disabled', side_effect=OSError('broken')):
            with redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(['off', 'x']), 1)


if __name__ == '__main__':
    unittest.main()
