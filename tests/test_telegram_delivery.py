"""Offline recovery of completed replies during Telegram outages."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import pathlib
import sqlite3
import sys
import unittest
import urllib.error
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
from herald import db, outbox, tgapi, tgsessions
from herald.conversation import core
from herald.conversation.working import Working
from herald.surfaces import Address

sys.path.insert(0, str(ROOT / 'tests'))
import surface_harness as harness  # noqa: E402


def http_error(code, payload=None):
    return urllib.error.HTTPError('https://example.invalid', code, 'error', {},
                                  io.BytesIO(json.dumps(payload or {}).encode()))


class Transport(unittest.TestCase):
    def setUp(self):
        self.client = tgapi.Client()
        self.clock = 100.0
        def sleep(seconds):
            self.clock += seconds
        for patch in (
            mock.patch.object(tgapi.config, 'secret', return_value='fake-test-token'),
            mock.patch.object(tgapi.time, 'monotonic', lambda: self.clock),
            mock.patch.object(tgapi.time, 'sleep', side_effect=sleep),
            mock.patch.object(tgapi.urllib.request, 'urlopen'),
            mock.patch('sys.stderr', io.StringIO()),
        ):
            value = patch.start()
            self.addCleanup(patch.stop)
            if patch.attribute == 'urlopen':
                self.request = value

    def response(self, value):
        result = mock.MagicMock()
        result.__enter__.return_value = io.BytesIO(json.dumps(value).encode())
        return result

    def test_gateway_failures_back_off_then_deliver_once_confirmed(self):
        self.request.side_effect = [http_error(502), http_error(503), self.response({'ok': True, 'result': {'message_id': 7}})]
        result = self.client.call('sendMessage', chat_id=1, text='Ready')
        self.assertTrue(result['ok'])
        self.assertEqual(self.clock, 106)
        self.assertEqual(self.request.call_count, 3)

    def test_retry_after_is_shared_and_typing_does_not_send_during_cooldown(self):
        self.request.side_effect = http_error(429, {'parameters': {'retry_after': 60}})
        result = self.client.call('sendMessage', chat_id=1, text='Ready')
        self.assertEqual(result['error_code'], 429)
        self.assertEqual(self.request.call_count, 1)
        self.client.call('sendChatAction', chat_id=1, action='typing')
        self.client.call('getUpdates', offset=10)
        self.assertEqual(self.request.call_count, 1)
        self.clock += 60
        self.request.side_effect = None
        self.request.return_value = self.response({'ok': True, 'result': []})
        self.assertTrue(self.client.call('getUpdates', offset=10)['ok'])

    def test_long_poll_timeout_reaches_telegram_separately_from_http_timeout(self):
        # getUpdates takes its own `timeout` parameter. It once collided with the
        # client's HTTP timeout keyword and crashed the bridge on every start.
        self.request.return_value = self.response({'ok': True, 'result': []})
        self.assertTrue(self.client.call('getUpdates', http_timeout=65, offset=10, timeout=50)['ok'])
        request = self.request.call_args.args[0]
        self.assertEqual(json.loads(request.data)['timeout'], 50)
        self.assertEqual(self.request.call_args.kwargs['timeout'], 65)

    def test_short_flood_control_delay_is_respected_before_retry(self):
        self.request.side_effect = [http_error(429, {'parameters': {'retry_after': 3}}), self.response({'ok': True})]
        self.assertTrue(self.client.call('sendMessage', chat_id=1, text='Ready')['ok'])
        self.assertEqual(self.clock, 103)

    def test_permanent_rejections_are_not_retried(self):
        self.request.side_effect = http_error(403, {'description': 'Forbidden'})
        self.assertEqual(self.client.call('sendMessage', chat_id=1, text='Ready')['error_code'], 403)
        self.assertEqual(self.request.call_count, 1)

    def test_already_applied_terminal_edit_is_success(self):
        self.request.side_effect = http_error(400, {'description': 'Bad Request: message is not modified'})
        self.assertTrue(self.client.call('editMessageText', chat_id=1, message_id=4, text='done')['ok'])
        self.assertEqual(self.request.call_count, 1)

    def test_network_errors_never_log_the_token_or_request_url(self):
        self.request.side_effect = urllib.error.URLError('https://api.telegram.org/botfake-test-token/sendMessage')
        self.client.call('sendMessage', chat_id=1, text='Ready')
        self.assertNotIn('fake-test-token', sys.stderr.getvalue())
        self.assertNotIn('https://', sys.stderr.getvalue())


class Delivery(unittest.TestCase):
    """Completed replies on the Telegram surface, through the surface outbox."""

    def setUp(self):
        self.con = sqlite3.connect(':memory:')
        self.con.row_factory = sqlite3.Row
        self.con.executescript(db.SCHEMA)
        self.addCleanup(self.con.close)
        @contextlib.contextmanager
        def session():
            with self.con:
                yield self.con
        patch = mock.patch.object(db, 'session', session)
        patch.start()
        self.addCleanup(patch.stop)
        self.surface = harness.telegram(self)
        self.addCleanup(core._private.clear)
        self.accept = mock.Mock(return_value={'ok': True, 'result': {'message_id': 50}})

    def api(self, **kw):
        """Replace the Telegram surface's Bot API for the duration of a block."""
        return mock.patch.object(self.surface, 'api', mock.Mock(**kw))

    def accepting(self):
        self.surface.api = self.accept

    def rows(self):
        return self.con.execute('SELECT * FROM outbox ORDER BY id').fetchall()

    def ready(self):
        self.con.execute('UPDATE outbox SET next_attempt=0')
        self.con.commit()

    def queued_text(self, row):
        return json.loads(row['payload'])['out']['markdown']

    def test_outage_survives_bridge_reload_without_repeating_successful_chunks(self):
        responses = [{'ok': True, 'result': {'message_id': 10}}, {'ok': False, 'error_code': 502}]
        with self.api(side_effect=responses) as api:
            ids = core.send(Address('telegram', -100, 5), 'first ' * 1000, durable=True,
                            session_id='original-session')
        self.assertEqual(ids, [10])
        self.assertEqual(api.call_count, 2)  # No immediate plain-text resend on 502.
        remaining = self.rows()
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0]['surface'], 'telegram')
        queued_text = self.queued_text(remaining[0])
        self.ready()
        # A new process: a fresh Telegram surface delivers what the old one queued.
        reloaded = harness.RecordingTelegram()
        reloaded.api = self.accept
        harness.surfaces.register(reloaded)
        outbox.retry(names=['telegram'])
        self.assertEqual(self.rows(), [])
        self.accept.assert_called_once()
        self.assertEqual(self.accept.call_args.kwargs['text'], harness.tgtext_html(queued_text))
        self.assertEqual(self.accept.call_args.kwargs['message_thread_id'], 5)
        self.assertEqual(self.con.execute('SELECT session_id FROM telegram_messages WHERE message_id=50').fetchone()[0], 'original-session')

    def test_failed_first_chunk_holds_later_chunks_until_it_lands(self):
        with self.api(return_value={'ok': False, 'error_code': 502}) as api:
            core.send(Address('telegram', -100, 5), 'chunk ' * 1000, durable=True)
        self.assertEqual(api.call_count, 1)
        expected = [harness.tgtext_html(self.queued_text(row)) for row in self.rows()]
        self.assertEqual(len(expected), 2)
        self.ready()
        self.accepting()
        outbox.retry(names=['telegram'])
        self.assertEqual([c.kwargs['text'] for c in self.accept.call_args_list], expected)
        self.assertEqual(self.rows(), [])

    def test_formatting_error_alone_triggers_plain_text_fallback(self):
        self.accept.side_effect = [{'ok': False, 'error_code': 400, 'description': "Can't parse entities"}, {'ok': True, 'result': {'message_id': 50}}]
        self.accepting()
        core.send(Address('telegram', 1), '**hello**', durable=True)
        self.assertIn('parse_mode', self.accept.call_args_list[0].kwargs)
        self.assertNotIn('parse_mode', self.accept.call_args_list[1].kwargs)
        self.assertEqual(self.accept.call_args_list[1].kwargs['text'], '**hello**')
        self.assertEqual(self.rows(), [])

    def test_permanent_rejection_is_retained_but_not_retried(self):
        with self.api(return_value={'ok': False, 'error_code': 403}), contextlib.redirect_stderr(io.StringIO()):
            core.send(Address('telegram', 1), 'reply', durable=True)
        self.assertEqual(self.rows()[0]['state'], 'failed')
        self.accepting()
        outbox.retry(names=['telegram'])
        self.accept.assert_not_called()

    def test_finished_progress_recovers_and_cannot_revert_to_working(self):
        work = Working(Address('telegram', 1))
        work._msg_id = 20
        work._lines = ['Read: file']
        with self.api(return_value={'ok': False, 'error_code': 502}):
            work.settle('Finished')
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0]['op'], 'progress')
        self.assertTrue(json.loads(self.rows()[0]['payload'])['state']['done'])
        self.accepting()
        work._publish()  # A late background publish after settlement.
        self.assertIn('done', self.accept.call_args.kwargs['text'])
        self.assertNotIn('working', self.accept.call_args.kwargs['text'])
        self.ready()
        outbox.retry(names=['telegram'])
        self.assertEqual(self.rows(), [])
        self.assertIn('done', self.accept.call_args.kwargs['text'])
        self.assertEqual(self.accept.call_args.kwargs['message_id'], 20)

    def test_private_failed_status_and_reply_never_persist(self):
        core._private['1:main'] = {'scratch': 'private'}
        work = Working(Address('telegram', 1))
        work._msg_id = 20
        work._lines = ['private tool']
        with self.api(return_value={'ok': False, 'error_code': 502}):
            work.settle('Private reply')
            core.send(Address('telegram', 1), 'Private reply', durable=True)
        self.assertEqual(self.rows(), [])

    def test_duplicate_terminal_edit_is_one_pending_job(self):
        payload = {'ref': {'address': {'surface': 'telegram', 'chat': 1, 'thread': None}, 'id': 2},
                   'out': {'markdown': 'done'}}
        first = outbox.enqueue('telegram', 'edit', payload, key='progress:1:2')
        second = outbox.enqueue('telegram', 'edit', payload, key='progress:1:2')
        self.assertEqual(first, second)
        self.assertEqual(len(self.rows()), 1)

    def test_delivery_exception_keeps_reply_without_failing_completed_turn(self):
        with self.api(side_effect=OSError), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(core.send(Address('telegram', 1), 'Finished', durable=True), [])
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0]['state'], 'pending')

    def send_job(self):
        return outbox.enqueue('telegram', 'send', {
            'address': {'surface': 'telegram', 'chat': 1, 'thread': None},
            'out': {'markdown': 'Ready', 'kind': 'reply'}})

    def test_delivery_lease_recovers_after_worker_crash(self):
        identifier = self.send_job()
        self.surface.api = mock.Mock(side_effect=OSError)
        with self.assertRaises(OSError):
            outbox.deliver(identifier, self.surface)
        self.accepting()
        outbox.retry(names=['telegram'])
        self.accept.assert_not_called()  # The active lease prevents duplicates.
        self.ready()  # Simulate the lease expiring after restart.
        outbox.retry(names=['telegram'])
        self.assertEqual(self.rows(), [])

    def test_flood_control_keeps_job_pending_until_retry_after(self):
        identifier = self.send_job()
        with mock.patch.object(outbox.time, 'time', return_value=100):
            self.surface.api = mock.Mock(return_value={
                'ok': False, 'error_code': 429, 'parameters': {'retry_after': 60}})
            outbox.deliver(identifier, self.surface)
            self.assertEqual(self.rows()[0]['next_attempt'], 160)
            self.accepting()
            outbox.retry(names=['telegram'])
        self.accept.assert_not_called()

    def test_a_job_for_a_surface_this_process_does_not_run_waits(self):
        outbox.enqueue('app', 'send', {'address': {'surface': 'app', 'chat': 'app', 'thread': None},
                                       'out': {'markdown': 'Ready'}})
        self.accepting()
        outbox.retry(names=['telegram'])
        self.accept.assert_not_called()
        self.assertEqual(self.rows()[0]['state'], 'pending')

    def _migration(self, name):
        path = ROOT / 'migrations' / name
        spec = importlib.util.spec_from_file_location(name.replace('.py', '') + '_test', path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        return migration

    def _old_outbox_row(self, params, fallback=None):
        self.con.execute(
            "INSERT INTO telegram_outbox (created_at, method, params, fallback, session_id)"
            " VALUES (?,?,?,?,?)", (db.now(), 'sendMessage', json.dumps(params), fallback, 'old-session'))
        self.con.commit()

    def test_additive_migration_preserves_existing_topic_state_and_pending_replies(self):
        migration = self._migration('0011_telegram_outbox.py')
        self.con.execute("INSERT INTO collector_state (collector, cursor) VALUES ('telegram', ?)",
                         ('{"offset":42,"threads":{"old":"kept"}}',))
        self._old_outbox_row({'chat_id': 1, 'text': 'Pending reply'})
        migration.apply(self.con)
        migration.apply(self.con)
        self.assertEqual(self.con.execute('SELECT count(*) FROM telegram_outbox').fetchone()[0], 1)
        self.assertEqual(self.con.execute("SELECT cursor FROM collector_state WHERE collector='telegram'").fetchone()[0],
                         '{"offset":42,"threads":{"old":"kept"}}')

    def test_queued_telegram_replies_move_to_the_surface_outbox_and_still_deliver(self):
        migration = self._migration('0015_surface_outbox_and_log.py')
        self._old_outbox_row({'chat_id': -100, 'message_thread_id': 5, 'text': '<b>Held</b>',
                              'parse_mode': 'HTML'}, fallback='Held')
        migration.apply(self.con)
        migration.apply(self.con)  # idempotent
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['surface'], rows[0]['op'], rows[0]['topic']), ('telegram', 'bot', '-100:5'))
        self.assertEqual(self.con.execute('SELECT state FROM telegram_outbox').fetchone()[0], 'migrated')
        self.accept.side_effect = [{'ok': False, 'error_code': 400, 'description': "Can't parse entities"},
                                   {'ok': True, 'result': {'message_id': 50}}]
        self.accepting()
        outbox.retry(names=['telegram'])
        self.assertEqual(self.rows(), [])
        first, second = (c.kwargs for c in self.accept.call_args_list)
        self.assertEqual(first['text'], '<b>Held</b>')
        self.assertEqual(second['text'], 'Held')
        self.assertNotIn('parse_mode', second)
        self.assertEqual(self.con.execute('SELECT session_id FROM telegram_messages WHERE message_id=50').fetchone()[0], 'old-session')

    def test_typing_failure_does_not_disable_general_or_double_send(self):
        work = Working(Address('telegram', -100))
        with self.api(return_value={'ok': False, 'error_code': 429}) as api:
            work._send_typing()
        self.assertEqual(api.call_count, 1)
        self.assertNotIn(-100, self.surface._no_general_typing)


if __name__ == '__main__':
    unittest.main()
