"""telegram.api_base: Bot API calls can go to a native gateway instead of Telegram."""
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'lib'))
from herald import config, db, nativetools, tgapi


class ApiBase(unittest.TestCase):
    def test_default_is_telegram_and_strips_extensions(self):
        with mock.patch.object(config, 'get', return_value=None):
            self.assertFalse(tgapi.native())
            self.assertEqual(tgapi.method_url('T', 'getMe'), 'https://api.telegram.org/botT/getMe')
            self.assertEqual(tgapi.outgoing({'text': 'a', 'herald_kind': 'reply'}), {'text': 'a'})

    def test_gateway_keeps_extensions(self):
        with mock.patch.object(config, 'get', return_value='http://127.0.0.1:8472/'):
            self.assertTrue(tgapi.native())
            self.assertEqual(tgapi.file_url('T', 'documents/a.pdf'),
                             'http://127.0.0.1:8472/file/botT/documents/a.pdf')
            self.assertEqual(tgapi.outgoing({'herald_kind': 'reply'}), {'herald_kind': 'reply'})

    def test_request_body_never_carries_extensions_to_telegram(self):
        seen = {}

        class Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"ok": true, "result": {"message_id": 1}}'

        def fake(request, timeout=None):
            seen['url'] = request.full_url
            seen['body'] = json.loads(request.data)
            return Resp()

        with mock.patch.object(config, 'get', return_value=None), \
                mock.patch.object(config, 'secret', return_value='T'), \
                mock.patch('urllib.request.urlopen', fake):
            tgapi.Client().call('sendMessage', chat_id=1, text='x', herald_markdown='x')
        self.assertNotIn('herald_markdown', seen['body'])
        self.assertTrue(seen['url'].startswith('https://api.telegram.org/'))


class ToolRows(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self.tmp.name)
        self.patch = mock.patch.object(config, 'DB_PATH', root / 'facts.db')
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_running_then_finished_call_is_one_row(self):
        nativetools.record(-5, 7, 'turn1', json.dumps({'id': 'a', 'name': 'Bash', 'input': {'command': 'ls'},
                                                       'state': 'running'}))
        nativetools.record(-5, 7, 'turn1', json.dumps({'id': 'a', 'output': 'file\n', 'state': 'ok', 'ms': 12}))
        rows = db.query('SELECT name, input, output, state, ms FROM native_tools')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['name'], 'Bash')
        self.assertEqual(json.loads(rows[0]['input']), {'command': 'ls'})
        self.assertEqual((rows[0]['output'], rows[0]['state'], rows[0]['ms']), ('file\n', 'ok', 12))

    def test_bad_detail_never_raises(self):
        nativetools.record(-5, None, 't', 'not json')


if __name__ == '__main__':
    unittest.main()
