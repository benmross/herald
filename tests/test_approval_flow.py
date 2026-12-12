"""A tap outlives its command and wakes only its original conversation once."""
import contextlib
import copy
import importlib.util
import io
import json
import os
import time
import unittest
from unittest import mock

import test_reply_resume as reply
import surface_harness as harness
from herald import approvalflow as flow, approvals, db, notify, red, tgturns


class ApprovalFlow(unittest.TestCase):
    setUpClass = classmethod(reply.ReplyResume.setUpClass.__func__)

    def setUp(self):
        reply.ReplyResume.setUp(self)
        self.ts = self.tg.thread_state(self.state, reply.KEY)
        self.ts.update(engine='claude', model='opus', effort='high', session_id='original', turns=2)
        self.con.execute("INSERT INTO telegram_turns(id,topic,payload,status,session_id,created_at,updated_at) "
                         "VALUES('source',?,'{}','running','original',?,?)", (reply.KEY, time.time(), time.time()))
        self.con.commit()
        secrets = {'telegram.user_id': 42, 'telegram.chat_id': reply.CHAT}
        conversation = self.surface.api

        def api(method, **kw):
            # The approval card lands as message 777; everything else as before.
            if method == 'sendMessage' and 'approve:' in json.dumps(kw.get('reply_markup')):
                return {'ok': True, 'result': {'message_id': 777}}
            return conversation(method, **kw)
        for patcher in (
            mock.patch.dict(os.environ, {'HERALD_TELEGRAM_TOPIC': reply.KEY, 'HERALD_TOPIC': reply.KEY}),
            mock.patch.object(self.tg.config, 'secret', side_effect=lambda k, *a: secrets.get(k, 1)),
            mock.patch.object(self.surface, 'api', api),
            mock.patch.object(self.tg, '_checkpoint'),
            mock.patch.object(self.tg, '_maybe_restart'),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.message = {'chat': {'id': reply.CHAT}, 'message_thread_id': reply.TOPIC, 'message_id': 777}

    def request(self, **kwargs):
        with contextlib.redirect_stderr(io.StringIO()):
            result = red.run('drill', {}, actor='test', wait=False, **kwargs)
        self.con.execute("UPDATE telegram_turns SET status='done' WHERE id='source'")
        self.con.commit()
        return result['approval_id']

    def tap(self, identifier, *, action='approve', message=None, sender=42):
        update = {'update_id': 99, 'callback_query': {'id': 'tap', 'from': {'id': sender},
                  'data': f'{action}:{identifier}', 'message': message or self.message}}
        with mock.patch.object(self.tg.threading, 'Thread') as thread, mock.patch('builtins.print'):
            self.tg._handle_callback(harness.inbound(update), self.state)
        return thread.call_args.kwargs['args'][0] if thread.called else None

    def test_no_wait_returns_pending_without_executing_and_tap_queues_durable_answer(self):
        with mock.patch.object(red, 'execute') as execute:
            identifier = self.request(timeout=3600)
            self.assertEqual(approvals.get(identifier)['state'], 'pending')
            update = self.tap(identifier)
            execute.assert_not_called()
        self.assertIsNotNone(update)
        self.assertEqual(update.meta['approval_session'], 'original')
        stored = dict(self.con.execute('SELECT * FROM telegram_turns WHERE id=?',
                                      (f'approval:{identifier}',)).fetchone())
        self.assertEqual(stored['status'], 'queued')
        self.assertEqual(json.loads(stored['payload']), update.to_dict())
        self.ts.update(context_tokens=999, context_window=1000)
        with mock.patch('builtins.print'):
            self.tg.handle(update, self.state)
        self.assertEqual(self.calls[-1]['resume'], 'original')
        self.assertEqual(self.calls[-1]['model'], 'opus')
        self.assertIn(f'herald act resume {identifier}', self.prompts[-1])

    def test_duplicate_taps_and_bridge_restart_cannot_queue_twice(self):
        identifier = self.request()
        self.assertIsNotNone(self.tap(identifier))
        self.assertIsNone(self.tap(identifier))
        self.state = json.loads(json.dumps(self.state))
        with mock.patch.object(self.tg.threading, 'Thread') as thread:
            self.tg._deliver_approval_answers(self.state)
        thread.assert_not_called()
        self.assertEqual(self.con.execute("SELECT count(*) FROM telegram_turns WHERE id LIKE 'approval:%'").fetchone()[0], 1)

    def test_waiter_is_registered_before_card_can_be_tapped_and_death_recovers(self):
        identifier = red.request('drill', {}, actor='test', timeout=600, wait=True)
        row = dict(self.con.execute('SELECT * FROM approval_waits').fetchone())
        self.assertIsNotNone(row['waiter'])
        self.assertIsNone(self.tap(identifier))
        with mock.patch('herald.questions.waiter_alive', return_value=False), \
                mock.patch.object(self.tg.threading, 'Thread') as thread:
            self.tg._deliver_approval_answers(self.state)
        self.assertEqual(thread.call_args.kwargs['args'][0].meta['approval_session'], 'original')

    def test_timeout_expires_buttons_even_without_a_waiting_process(self):
        identifier = self.request(timeout=5)
        expires = self.con.execute('SELECT expires_at FROM approval_waits').fetchone()[0]
        with mock.patch.object(flow.time, 'time', return_value=expires + 1):
            self.assertIsNone(self.tap(identifier))
            self.assertEqual(approvals.get(identifier)['state'], 'expired')
        self.assertEqual(flow.ready(), [])

    def test_private_read_shows_expiry_without_writing(self):
        import sqlite3
        from herald import private
        identifier = self.request(timeout=5)
        self.con.execute('UPDATE approval_waits SET expires_at=0')
        self.con.commit()
        def read_only(action, *args):
            return sqlite3.SQLITE_DENY if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE) else sqlite3.SQLITE_OK
        self.con.set_authorizer(read_only)
        try:
            with mock.patch.object(private, 'active', return_value=True):
                self.assertEqual(approvals.get(identifier)['state'], 'expired')
                self.assertEqual(approvals.pending(), [])
        finally:
            self.con.set_authorizer(None)
        self.assertEqual(self.con.execute('SELECT state FROM approvals WHERE id=?', (identifier,)).fetchone()[0], 'pending')

    def test_owner_and_exact_delivery_coordinates_are_required(self):
        identifier = self.request()
        for changed in ({'message_id': 778}, {'message_thread_id': 6}, {'chat': {'id': -9}}):
            self.assertIsNone(self.tap(identifier, message=self.message | changed))
        self.assertIsNone(self.tap(identifier, sender=43))
        self.assertEqual(approvals.get(identifier)['state'], 'pending')

    def test_decline_wakes_original_session_without_an_execution_instruction(self):
        identifier = self.request()
        update = self.tap(identifier, action='deny')
        self.assertIn('Do not carry out', update.text)
        self.assertNotIn('herald act resume', update.text)
        with self.assertRaises(PermissionError):
            red.execute(identifier)

    def test_changed_or_private_topic_never_receives_the_old_answer(self):
        for private in (False, True):
            self.con.execute("UPDATE telegram_turns SET status='running' WHERE id='source'")
            identifier = self.request()
            if private:
                self.tg._ingress_private.add(reply.KEY)
                self.addCleanup(self.tg._ingress_private.discard, reply.KEY)
            else:
                self.ts['session_id'] = 'replacement'
            self.assertIsNone(self.tap(identifier))
            self.ts['session_id'] = 'original'
        self.assertEqual(self.calls, [])

    def test_new_session_selected_while_answer_is_queued_is_not_hijacked(self):
        identifier = self.request()
        update = self.tap(identifier)
        self.ts['session_id'] = 'replacement'
        before = copy.deepcopy(self.ts)
        self.tg.handle(update, self.state)
        self.assertEqual(self.ts, before)
        self.assertEqual(self.calls, [])
        with mock.patch.object(self.tg.think, 'steer') as steer:
            self.assertFalse(self.tg._try_steer(update, reply.KEY, self.state))
        steer.assert_not_called()

    def test_terminal_and_cross_topic_requests_do_not_wake_a_conversation(self):
        for env, thread in (('', None), (reply.KEY, 99)):
            with mock.patch.dict(os.environ, {'HERALD_TELEGRAM_TOPIC': env, 'HERALD_TOPIC': env}):
                identifier = self.request(thread_id=thread)
            approvals.decide(identifier, 'approved', 'test')
        self.assertEqual(flow.ready(), [])

    def test_approval_already_consumed_during_delivery_read_is_not_queued(self):
        identifier = self.request()
        approvals.decide(identifier, 'approved', 'test')
        row = flow.ready()[0]
        red.execute(identifier)
        self.assertFalse(flow.queue(row, harness.message('late', chat=reply.CHAT, thread=reply.TOPIC)))

    def test_recovery_keeps_approval_separate_from_a_long_user_paste(self):
        identifier = self.request()
        msg = {'chat': {'id': reply.CHAT}, 'message_thread_id': reply.TOPIC,
               'from': {'id': 42}, 'message_id': 778, 'text': 'x' * 4000}
        root = tgturns.receive({'update_id': 500, 'message': msg}, reply.KEY)
        update = self.tap(identifier)
        tgturns.coalesce_queued()
        self.assertEqual(tgturns.get(root)['status'], 'queued')
        self.assertEqual(tgturns.get(f'approval:{identifier}')['status'], 'queued')
        recovered = self.tg.recovery_inbound(tgturns.get(f'approval:{identifier}'))
        self.assertEqual(recovered.meta['approval_session'], 'original')
        with mock.patch('builtins.print'):
            self.tg.handle(recovered, self.state)
        self.assertEqual(self.calls[-1]['resume'], 'original')
        self.assertIn(f'herald act resume {identifier}', self.prompts[-1])

    def test_real_waiter_process_exit_makes_the_saved_answer_ready(self):
        import subprocess
        from herald import questions
        identifier = self.request()
        process = subprocess.Popen(['sleep', '30'])
        try:
            token = questions._process_token(process.pid)
            self.con.execute('UPDATE approval_waits SET waiter=?', (token,))
            self.con.commit()
            approvals.decide(identifier, 'approved', 'test')
            self.assertEqual(flow.ready(), [])
        finally:
            process.terminate()
            process.wait(timeout=3)
        self.assertEqual(flow.ready()[0]['approval_id'], identifier)

    def test_migration_is_idempotent_and_preserves_legacy_approvals(self):
        identifier = approvals.request(actor='test', kind='drill', summary='legacy')
        path = reply.ROOT / 'migrations/0014_durable_approval_answers.py'
        spec = importlib.util.spec_from_file_location('approval_migration', path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        migration.apply(self.con)
        migration.apply(self.con)
        self.assertEqual(approvals.get(identifier)['state'], 'pending')
        self.assertTrue(approvals.decide(identifier, 'approved', 'test'))
        self.assertEqual(red.execute(identifier)['kind'], 'drill')

    def test_cli_no_wait_and_expiry_alias_reach_the_real_request_path(self):
        import importlib.machinery
        import sys
        loader = importlib.machinery.SourceFileLoader('approval_cli', str(reply.ROOT / 'bin/herald'))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        cli = importlib.util.module_from_spec(spec)
        loader.exec_module(cli)
        with mock.patch.object(sys, 'argv', ['herald', 'act', 'drill', '--no-wait', '--expires-in', '3600']), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(red, 'execute') as execute:
            self.assertEqual(cli.main(), 0)
        result = json.loads(out.getvalue())
        self.assertEqual(result['state'], 'pending')
        expiry = self.con.execute('SELECT expires_at FROM approval_waits').fetchone()[0]
        self.assertGreater(expiry, time.time() + 3590)
        execute.assert_not_called()
        with mock.patch.object(sys, 'argv', ['herald', 'act', 'resume', str(result['approval_id']), '--no-wait']), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(), 0)
        self.assertEqual(json.loads(out.getvalue())['state'], 'pending')
