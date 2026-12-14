"""Multiple native logins must not share credentials or misroute a resume."""
import copy
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from herald import codex_accounts as ca, config, think
import surface_harness as harness


def reading(row, pct=10):
    return dict(row, plan='plus', error=None, sampled_at=time.time(), windows=[
        {'key': 'codex:primary', 'label': 'codex 5h', 'used_percent': pct,
         'window_minutes': 300, 'resets_at': time.time() + 1000},
        {'key': 'codex:secondary', 'label': 'codex 168h', 'used_percent': pct,
         'window_minutes': 10080, 'resets_at': time.time() + 10000}])


class CodexAccounts(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.profiles = [{'name': 'primary', 'home': str(self.root / 'primary'),
                          'email': 'one@example.com'},
                         {'name': 'second', 'home': str(self.root / 'second'),
                          'email': 'two@example.com'}]
        self.values = {'engines.codex.accounts.enabled': True,
                       'engines.codex.accounts.switching_enabled': True,
                       'engines.codex.accounts.profiles': self.profiles}
        original = config.get
        patches = [mock.patch.object(config, 'RAW', self.root / 'raw'),
                   mock.patch.object(config, 'HOME', self.root),
                   mock.patch.object(config, 'get', side_effect=lambda k, d=None: self.values.get(k, original(k, d)))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.rows = [reading(r, pct) for r, pct in zip(ca.configured(), (50, 10))]

    def test_new_work_uses_spare_account_while_resume_prefers_previous(self):
        ca.bind('session', self.rows[0])
        with mock.patch.object(ca, 'accounts', return_value=self.rows), \
             mock.patch.object(ca, 'sample', side_effect=lambda r, **kw: self.rows[r['number']-1]):
            self.assertEqual(ca.select()['name'], 'second')
            self.assertEqual(ca.select('session')['name'], 'primary')
            self.assertEqual(ca.select('legacy')['name'], 'primary')
            self.assertEqual(ca.binding('legacy'), ca.identity(self.rows[0]))

    def test_quota_move_keeps_session_but_updates_account_once(self):
        self.rows[0] = reading(self.rows[0], 100)
        ca.bind('session', self.rows[0])
        with mock.patch.object(ca, 'accounts', return_value=self.rows), \
             mock.patch.object(ca, 'sample', return_value=self.rows[0]):
            self.assertEqual(ca.select('session')['name'], 'second')
        self.assertEqual(ca.binding('session'), ca.identity(self.rows[1]))
        with self.assertRaises(ca.AccountError):
            ca.switch('session', ca.identity(self.rows[0]), self.rows[0])

    def test_hard_quota_moves_to_other_login_even_when_reading_lags(self):
        ca.bind('session', self.rows[1])
        self.rows[0] = reading(self.rows[0], 35)
        with mock.patch.object(ca, 'accounts', return_value=self.rows):
            self.assertEqual(ca.move_at_quota('session')['name'], 'primary')
        self.assertEqual(ca.binding('session'), ca.identity(self.rows[0]))
        # No other login with room: stay put and let the card decide.
        self.rows[1] = reading(self.rows[1], 100)
        with mock.patch.object(ca, 'accounts', return_value=self.rows):
            self.assertIsNone(ca.move_at_quota('session'))
        self.values['engines.codex.accounts.switching_enabled'] = False
        self.rows[1] = reading(self.rows[1], 0)
        with mock.patch.object(ca, 'accounts', return_value=self.rows):
            self.assertIsNone(ca.move_at_quota('session'))
        self.assertEqual(ca.binding('session'), ca.identity(self.rows[0]))

    def test_missing_changed_or_disabled_owner_cannot_fall_back(self):
        ca.bind('session', self.rows[1])
        self.values['engines.codex.accounts.profiles'] = self.profiles[:1]
        with self.assertRaises(ca.AccountError):
            ca.select('session')
        self.values['engines.codex.accounts.enabled'] = False
        with self.assertRaises(ca.AccountError):
            ca.select('session')
        self.assertIsNone(ca.select())

    def test_stale_reset_failed_and_free_readings_are_not_capacity(self):
        for change in ({'sampled_at': time.time()-301}, {'plan': 'free'}, {'error': 'failed'}):
            self.assertIsNone(ca.pressure(dict(self.rows[0], **change)))
        row = copy.deepcopy(self.rows[0]);row['windows'][0]['resets_at'] = time.time()-1
        self.assertIsNone(ca.pressure(row))

    def test_login_identity_is_checked_and_raw_credentials_never_read(self):
        payload = {'account': {'type': 'chatgpt', 'email': 'wrong@example.com', 'planType': 'plus'}, 'limits': {}}
        with mock.patch.object(think, 'codex_account_metadata', return_value=payload):
            row = ca.sample(self.rows[0])
        self.assertIn('does not match', row['error'])
        self.assertIsNone(ca.pressure(row))

    def test_explicit_preference_survives_until_a_native_thread_is_bound(self):
        with mock.patch.object(ca, 'sample', return_value=self.rows[1]):
            self.assertEqual(ca.select(preferred=ca.identity(self.rows[1]))['name'], 'second')
        self.assertIsNone(ca.binding('unstarted'))

    def test_prepare_shares_transcripts_and_hooks_but_never_auth(self):
        self.values['engines.codex.accounts.profiles'] = self.profiles[:1]
        primary = Path(self.profiles[0]['home']);primary.mkdir()
        (primary/'config.toml').write_text('model="example"\n')
        (primary/'hooks.json').write_text('{}')
        (primary/'auth.json').write_text('credential fixture, do not copy')
        with mock.patch.object(config, 'set_users') as save:
            row = ca.prepare('extra')
        home = Path(row['home'])
        self.assertTrue((home/'sessions').is_symlink())
        self.assertTrue((home/'hooks.json').is_symlink())
        self.assertFalse((home/'auth.json').exists())
        self.assertTrue(save.call_args.args[0]['engines.codex.accounts.enabled'])

    def test_login_rejects_duplicate_or_replaced_identity(self):
        payload = {'account': {'type': 'chatgpt', 'email': 'one@example.com'}}
        self.values['engines.codex.accounts.profiles'][1]['email'] = None
        with mock.patch.object(think, 'codex_account_metadata', return_value=payload), \
             mock.patch.object(config, 'set_user') as save:
            with self.assertRaises(ca.AccountError):
                ca.finish_login('second')
            save.assert_not_called()

    def test_metadata_requests_never_start_a_model_or_return_auth_tokens(self):
        from contextlib import contextmanager
        requests = []
        @contextmanager
        def process(cmd, **kwargs):
            self.assertEqual(kwargs['env']['CODEX_HOME'], self.profiles[1]['home'])
            self.assertIn('cli_auth_credentials_store="file"', cmd)
            def ask(messages, matches):
                requests.extend(m['method'] for m in messages)
                last = messages[-1]
                result = {'account': {'type': 'chatgpt', 'email': 'two@example.com', 'planType': 'plus', 'secret': 'must not escape'}} if last['method']=='account/read' else {}
                return {'id': last['id'], 'result': result}
            yield ask
        with mock.patch.object(think, '_catalog_process', process):
            result = think.codex_account_metadata(self.profiles[1]['home'])
        self.assertNotIn('secret', result['account'])
        self.assertEqual(requests, ['initialize', 'initialized', 'account/read', 'account/rateLimits/read'])

    def test_spawn_isolates_auth_but_uses_shared_native_thread_database(self):
        think._private.codex_home = self.profiles[1]['home']
        self.addCleanup(lambda: setattr(think._private, 'codex_home', None))
        with mock.patch.object(think.subprocess, 'Popen') as popen, \
             mock.patch.dict('os.environ', {'CODEX_ACCESS_TOKEN': 'must-strip'}, clear=False):
            os.environ.pop('CODEX_SQLITE_HOME', None)
            think._spawn('codex', ['codex', 'exec'], cwd=str(self.root))
        env = popen.call_args.kwargs['env']
        self.assertEqual(env['CODEX_HOME'], self.profiles[1]['home'])
        self.assertEqual(env['CODEX_SQLITE_HOME'], self.profiles[0]['home'])
        self.assertNotIn('CODEX_ACCESS_TOKEN', env)

    def test_credentials_stay_blocked_with_custom_secret_paths(self):
        from herald import safety
        (self.root/'config.json').write_text(json.dumps({'safety': {'secret_paths': ['/custom-secret']}}))
        settings=safety.load('/nonexistent',str(self.root))
        path=str(self.root/'codex-accounts'/'second'/'auth.json')
        findings=safety.check_file_read('Read',{'file_path':path},str(self.root),settings)
        self.assertTrue(any(f.rule=='secrets' for f in findings))


class TelegramCodexAccounts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import test_reply_resume as reply
        reply.ReplyResume.setUpClass.__func__(cls)

    def setUp(self):
        import test_reply_resume as reply
        reply.ReplyResume.setUp(self)
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.rows = [reading(dict(name=n, home='/profiles/'+n, email=n+'@example.com', number=i))
                     for i,n in enumerate(('primary','second'),1)]
        for p in (mock.patch.object(ca, 'enabled', return_value=True),
                  mock.patch.object(ca, 'accounts', return_value=self.rows),
                  mock.patch.object(config, 'RAW', Path(self.root.name)),
                  mock.patch.object(self.tg, '_checkpoint')):
            p.start();self.addCleanup(p.stop)
        self.ts = self.tg.thread_state(self.state, reply.KEY)
        self.ts.update(engine='codex', model='gpt-6.2-sol', effort='medium', session_id='native', turns=3)

    def say(self, text):
        import test_reply_resume as reply
        return reply.ReplyResume.say(self,text)

    def test_general_defaults_respect_topic_choices(self):
        with mock.patch.object(config, "get", side_effect=lambda k: "quick" if k.endswith("model") else "low"):
            for engine, model, effort, expected in (
                    ("codex", None, None, ("quick", "low")),
                    ("codex", None, "high", ("quick", "high")),
                    ("codex", "chosen", None, ("chosen", None)),
                    ("claude", None, None, (None, None))):
                ts = dict(engine=engine, model=model, effort=effort)
                self.tg._general_defaults(ts)
                self.assertEqual((ts["model"], ts["effort"]), expected)

    def test_explicit_move_preserves_model_effort_transcript_and_other_conversations(self):
        ca.bind('native',self.rows[0]);ca.bind('unrelated',self.rows[0])
        self.say('/account second')
        self.assertEqual(ca.binding('native'),ca.identity(self.rows[1]))
        self.assertEqual(ca.binding('unrelated'),ca.identity(self.rows[0]))
        self.assertEqual((self.ts['session_id'], self.ts['model'], self.ts['effort']),
                         ('native','gpt-6.2-sol','medium'))
        self.assertEqual(self.calls,[])

    def test_fresh_choice_is_forwarded_to_launcher(self):
        self.ts['session_id']=None
        self.say('/account second')
        wanted=ca.identity(self.rows[1])
        self.assertEqual(self.ts['codex_account_preference'],wanted)
        self.say('first request')
        self.assertEqual(self.calls[-1]['codex_account_preference'],wanted)

    def test_private_selection_and_listing_do_not_touch_bindings(self):
        import test_reply_resume as reply
        with mock.patch.object(ca,'binding') as binding:
            self.tg._handle_account(self.state,reply.KEY,self.ts,harness.Address('telegram',reply.CHAT,reply.TOPIC),'second',private=True)
            binding.assert_not_called()
        self.assertIn('/private off',self.sent[-1])
