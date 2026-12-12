"""An explicit Telegram account choice preserves the conversation and default login."""
import copy
import json
import pathlib
import tempfile
import unittest
from unittest import mock

import test_reply_resume as reply
import surface_harness as harness
from test_claude_accounts import account
from herald import claude_accounts as ca, config, think


class ManualAccounts(unittest.TestCase):
    setUpClass = classmethod(reply.ReplyResume.setUpClass.__func__)
    say = reply.ReplyResume.say

    def setUp(self):
        reply.ReplyResume.setUp(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.rows = [account(1, 40, active=True), account(2, 20)]
        self.rows[1]['alias'] = 'Second account'
        patches = [mock.patch.object(config, 'RAW', pathlib.Path(tmp.name)),
                   mock.patch.object(ca, 'enabled', return_value=True),
                   mock.patch.object(ca, 'switching_enabled', return_value=False),
                   mock.patch.object(ca, 'accounts', side_effect=lambda **kw: copy.deepcopy(self.rows)),
                   mock.patch.object(self.tg, '_checkpoint')]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.ts = self.tg.thread_state(self.state, reply.KEY)
        self.ts.update(engine='claude', model='opus', effort='high', session_id='native',
                       turns=3, context_tokens=200000, orientation='saved card')
        ca.bind('native', self.rows[0])

    def test_listing_is_read_only_and_marks_the_bound_account(self):
        before = copy.deepcopy(self.ts)
        self.say('/account@mybot')
        self.assertIn('1. account1@example.com (current)', self.sent[-1])
        self.assertIn('2. Second account', self.sent[-1])
        self.assertEqual(self.ts, before)
        self.assertEqual(self.calls, [])
        self.assertEqual(ca.binding('native'), ca.identity(self.rows[0]))

    def test_explicit_move_preserves_session_and_settings_with_automatic_moves_off(self):
        ca.bind('unrelated', self.rows[0])
        before = copy.deepcopy(self.ts)
        self.say('/account 2')
        self.assertEqual(ca.binding('native'), ca.identity(self.rows[1]))
        self.assertEqual(ca.binding('unrelated'), ca.identity(self.rows[0]))
        for key in ('session_id', 'model', 'effort', 'orientation', 'context_tokens', 'turns'):
            self.assertEqual(self.ts[key], before[key])
        self.assertTrue(self.rows[0]['active'])
        self.assertEqual(len(ca.evidence(0)[1]), 1)
        self.assertEqual(self.calls, [])
        self.say('continue')
        self.assertEqual(self.calls[-1]['resume'], 'native')

    def test_alias_and_email_are_case_insensitive_and_duplicate_choice_is_noop(self):
        self.say('/accounts SECOND ACCOUNT')
        self.say('/account ACCOUNT2@EXAMPLE.COM')
        self.assertIn('Already using', self.sent[-1])
        self.assertEqual(len(ca.evidence(0)[1]), 1)

    def test_missing_ambiguous_stale_full_and_disabled_accounts_do_not_move(self):
        for modification, wanted in (({}, 'missing'), ({'alias': '1'}, '1'),
                                      ({'usageAgeSeconds': 1000}, '2'),
                                      ({'disabled': True}, '2')):
            original = copy.deepcopy(self.rows)
            self.rows[1].update(modification)
            self.say('/account ' + wanted)
            self.assertIn('Could not choose', self.sent[-1])
            self.assertEqual(ca.binding('native'), ca.identity(self.rows[0]))
            self.rows = original
        self.rows[1]['usage']['sevenDay']['pct'] = 100
        self.say('/account 2')
        self.assertIn('no verified capacity', self.sent[-1])

    def test_owner_race_and_changed_organization_cannot_overwrite_binding(self):
        target = copy.deepcopy(self.rows[1])
        self.rows[1]['organizationUuid'] = 'replacement'
        with self.assertRaises(ca.AccountError):
            ca.manual_switch('native', ca.identity(self.rows[0]), target, 'opus')
        with self.assertRaises(ca.AccountError):
            ca.manual_switch('native', ca.identity(target), self.rows[1], 'opus')
        self.assertEqual(ca.binding('native'), ca.identity(self.rows[0]))

    def test_new_topic_choice_survives_restart_and_is_used_on_first_message(self):
        self.ts['session_id'] = None
        self.say('/account 2')
        self.state = json.loads(json.dumps(self.state))
        preference = self.state['threads'][reply.KEY]['claude_account_preference']
        self.assertEqual(ca.select(None, 'opus', preferred=preference)['number'], 2)
        self.say('first request')
        self.assertEqual(self.calls[-1]['claude_account_preference'], preference)
        self.assertNotIn('claude_account_preference', self.state['threads'][reply.KEY])

    def test_preference_cannot_override_existing_conversation_or_replace_missing_identity(self):
        preference = ca.identity(self.rows[1])
        self.assertEqual(ca.select('native', 'opus', preferred=preference)['number'], 1)
        self.rows[1]['organizationUuid'] = 'changed'
        with self.assertRaises(ca.AccountError):
            ca.select(None, 'opus', preferred=preference)

    def test_private_other_provider_disabled_routing_and_strangers_cannot_move(self):
        self.tg._handle_account(self.state, reply.KEY, self.ts, harness.Address('telegram', reply.CHAT, reply.TOPIC), '2', private=True)
        self.assertIn('/private off', self.sent[-1])
        self.ts['engine'] = 'codex'
        self.say('/account 2')
        self.assertIn('/claude first', self.sent[-1])
        self.ts['engine'] = 'claude'
        with mock.patch.object(ca, 'enabled', return_value=False):
            self.say('/account 2')
        self.assertIn('not enabled', self.sent[-1])
        self.tg.handle(harness.inbound({'message': {'chat': {'id': reply.CHAT}, 'from': {'id': 99},
                                   'message_thread_id': reply.TOPIC, 'text': '/account 2'}}), self.state)
        self.assertEqual(ca.binding('native'), ca.identity(self.rows[0]))

    def test_launcher_uses_preference_and_binds_native_session(self):
        preference = ca.identity(self.rows[1])
        def process(engine, cmd, prompt, **kwargs):
            self.assertEqual(cmd[:3], ['cswap', 'run', self.rows[1]['email']])
            kwargs['on_progress'](think.Progress('session', 'fresh-native'))
            return (0, {}, 0, '', '', False)
        with mock.patch.object(think, '_run_process', side_effect=process):
            think._run_claude('request', model='opus', effort='high', cwd=reply.ROOT,
                timeout=1, idle_timeout=1, allowed_tools=None, append_system_prompt=None,
                json_schema=None, resume=None, permission_mode='plan', add_dirs=None,
                claude_account_preference=preference)
        self.assertEqual(ca.binding('fresh-native'), preference)

    def test_routing_disabled_after_selection_does_not_launch_on_default_login(self):
        with mock.patch.object(ca, 'enabled', return_value=False), \
                mock.patch.object(think, '_run_process') as process:
            result = think._run_claude('request', model='opus', effort='high', cwd=reply.ROOT,
                timeout=1, idle_timeout=1, allowed_tools=None, append_system_prompt=None,
                json_schema=None, resume=None, permission_mode='plan', add_dirs=None,
                claude_account_preference=ca.identity(self.rows[1]))
        self.assertNotEqual(result[0], 0)
        process.assert_not_called()
