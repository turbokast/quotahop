"""An automatic switch end to end: real vault, login files and usage checks.

Only the network answers, the Herdr command and the desktop notice are fake.
"""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import auto_switch
import claude_usage as app
import live_usage as live
import test_cli_ownership
from test_cli_ownership import KEY, oauth

SESSION = '11111111-2222-4333-8444-555555555555'


def usage(five):
    reset = (app.dt.datetime.now(app.UTC) + app.dt.timedelta(hours=3)).isoformat()
    week = (app.dt.datetime.now(app.UTC) + app.dt.timedelta(days=3)).isoformat()
    return {'five_hour': {'utilization': five, 'resets_at': reset}, 'seven_day': {'utilization': 20, 'resets_at': week}}


class RealSwitchTests(unittest.TestCase):
    write_cli = test_cli_ownership.OwnershipTests.write_cli
    cli = test_cli_ownership.OwnershipTests.cli
    install = test_cli_ownership.OwnershipTests.install
    records = test_cli_ownership.OwnershipTests.records

    def setUp(self):
        test_cli_ownership.setUpModule()
        self.addCleanup(test_cli_ownership.tearDownModule)
        test_cli_ownership.OwnershipTests.setUp(self)
        self.a, self.b = oauth('a', 1), oauth('b', 1)
        self.install('cli_owned', self.a, b_oauth=self.b)
        self.write_cli(self.a)
        self.used = {self.a['accessToken']: 100, self.b['accessToken']: 10}
        self.asked, self.notes, self.herdr = [], [], []

        def request(method, url, token, account_id=None):
            self.asked.append(token)
            value = self.used[token]
            if isinstance(value, Exception):
                raise value
            return usage(value)

        def herdr(*args, timeout=15):
            self.herdr.append(args)
            return json.dumps({'result': {'agents': [{'agent': 'claude', 'pane_id': 'w1:p1', 'agent_session': {'value': SESSION}}]}})
        # jobs run in child processes, which inherit these patches by fork.
        for patcher in (patch.object(live.UsageClient, 'request', side_effect=request), patch.object(auto_switch, 'herdr', herdr),
                        patch.object(live, 'passphrase', side_effect=AssertionError('prompted')),
                        patch('login_keyring.get', return_value=None)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def stop_and_run(self, **options):
        raw = json.dumps({'hook_event_name': 'StopFailure', 'error': 'rate_limit', 'session_id': SESSION}).encode()
        auto_switch.hook(self.store, self.store.path, raw, spawn=lambda _: None)
        return auto_switch.run(self.store, self.accounts, **{'notify': self.notes.append, **options})

    def assert_still_on_a(self):
        self.assertEqual(self.cli(), self.a)
        self.assertEqual(self.records()['max-a']['state'], 'cli_owned')
        self.assertEqual(self.records()['max-b']['state'], 'ready')
        self.assertEqual([call for call in self.herdr if call[1] == 'prompt'], [])

    def test_limit_moves_claude_code_to_the_free_login_and_keeps_the_old_one(self):
        result = self.stop_and_run()
        self.assertEqual(result['outcome'], 'switched')
        self.assertEqual(self.cli(), self.b)
        records = self.records()
        self.assertEqual((records['max-a']['state'], records['max-b']['state']), ('ready', 'cli_owned'))
        self.assertEqual(records['max-a']['auth']['claudeAiOauth'], self.a)
        self.assertEqual(self.herdr[-1][:3], ('agent', 'prompt', 'w1:p1'))
        self.assertIn('b@example.test', self.herdr[-1][3])
        self.assertEqual(auto_switch.load(self.store)['pending'], [])

    def test_limit_after_claude_code_renewed_its_login_still_switches_and_saves_it(self):
        newer = oauth('a', 2)
        self.write_cli(newer)
        self.used[newer['accessToken']] = 100
        self.assertEqual(self.stop_and_run()['outcome'], 'switched')
        self.assertEqual(self.records()['max-a']['auth']['claudeAiOauth'], newer)

    def test_a_reading_taken_just_before_the_limit_is_not_reused(self):
        import quota_cache
        entries = live.unlock_vault(self.store.read('vault.json'), None, key=KEY)[0]
        self.used[self.a['accessToken']] = 60
        quota_cache.fetch(self.store, 'max-a', entries['max-a'], set())
        self.used[self.a['accessToken']] = 100
        self.assertEqual(self.stop_and_run()['outcome'], 'switched')

    def test_nearly_empty_login_counts_as_at_its_limit(self):
        self.used[self.a['accessToken']] = 96
        self.assertEqual(self.stop_and_run()['outcome'], 'switched')

    def test_login_with_room_left_is_not_switched(self):
        self.used[self.a['accessToken']] = 60
        self.assertEqual(self.stop_and_run()['outcome'], 'not_at_limit')
        self.assert_still_on_a()

    def test_usage_that_cannot_be_checked_never_switches(self):
        for code in ('rate_limited', 'timeout', 'authentication_error'):
            with self.subTest(code=code):
                self.used[self.a['accessToken']] = live.LiveError(code, 'fake')
                self.assertEqual(self.stop_and_run()['outcome'], 'check_failed')
                self.assert_still_on_a()
                self.assertIn('--auto-switch run', self.notes[-1])

    def test_every_login_at_its_limit_changes_nothing(self):
        self.used[self.b['accessToken']] = 100
        result = self.stop_and_run()
        self.assertEqual(result['outcome'], 'no_candidate')
        self.assert_still_on_a()
        self.assertIn('Every other Claude subscription is at its limit. First to reset: ', result['message'])
        # The login that hit its limit is read once, then reused for the message.
        self.assertEqual(sorted(self.asked), sorted([self.a['accessToken'], self.b['accessToken']]))

    def test_the_login_in_use_is_named_when_it_resets_first(self):
        self.used[self.b['accessToken']] = 100
        soon = (app.dt.datetime.now(app.UTC) + app.dt.timedelta(minutes=49, seconds=30)).isoformat()

        def request(method, url, token, account_id=None):
            value = usage(100)
            if token == self.a['accessToken']:
                value['five_hour']['resets_at'] = soon
            return value
        with patch.object(live.UsageClient, 'request', side_effect=request):
            message = self.stop_and_run()['message']
        self.assertRegex(message, r'First to reset: a@example\.test · .+ in 49m')

    def test_first_to_reset_counts_a_nearly_empty_login_and_admits_an_unknown_time(self):
        soon = (app.dt.datetime.now(app.UTC) + app.dt.timedelta(minutes=10, seconds=30)).isoformat()
        for left, week, reset, expected in ((96, 20, soon, r'First to reset: a@example\.test · .+ in 10m'),
                                            (100, 97, soon, r'First to reset: a@example\.test · .+ in 10m'),
                                            (100, 20, None, r'at its limit\. No Claude')):
            def request(method, url, token, account_id=None):
                value = usage(100)
                if token == self.a['accessToken']:
                    value['five_hour'] = {'utilization': left, 'resets_at': reset}
                    value['seven_day']['utilization'] = week
                return value
            with self.subTest(left=left, week=week), patch.object(live.UsageClient, 'request', side_effect=request):
                self.assertRegex(self.stop_and_run()['message'], expected)

    def test_login_quotahop_does_not_know_is_left_alone(self):
        stranger = oauth('c', 1)
        self.write_cli(stranger)
        self.assertEqual(self.stop_and_run()['outcome'], 'check_failed')
        self.assertEqual(self.cli(), stranger)
        self.assertEqual(self.asked, [])

    def test_locked_vault_or_wrong_stored_key_queues_the_session(self):
        for key in (None, b'x' * 32):
            with self.subTest(key=key), patch.object(live.vault_cache, 'get', return_value=key):
                self.assertEqual(self.stop_and_run()['outcome'], 'locked')
                self.assertEqual(len(auto_switch.load(self.store)['pending']), 1)
        self.assert_still_on_a()
        self.assertEqual(self.asked, [])

    def test_user_is_told_by_desktop_notice_when_nothing_else_is_given(self):
        with patch('desktop_notify.send') as send:
            self.stop_and_run(notify=None)
        self.assertIn('b@example.test', send.call_args.args[1])

    def test_login_keyring_unlocks_when_the_five_minute_unlock_has_ended(self):
        with patch.object(live.vault_cache, 'get', return_value=None), patch('login_keyring.get', return_value=KEY):
            self.assertEqual(auto_switch.vault_key(self.store, False), KEY)


class HerdrCommandTests(unittest.TestCase):
    def test_runs_herdr_without_a_shell_and_reports_failure(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / 'herdr'
            fake.write_text(f'#!{sys.executable}\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\nsys.exit(sys.argv[1] == "fail")\n')
            fake.chmod(0o700)
            with patch.dict(os.environ, {'HERDR_BIN_PATH': str(fake)}):
                text = 'it\'s "quoted" $(touch nothing)'
                self.assertEqual(json.loads(auto_switch.herdr('agent', 'prompt', 'p1', text)), ['agent', 'prompt', 'p1', text])
                with self.assertRaises(OSError):
                    auto_switch.herdr('fail')


if __name__ == '__main__':
    unittest.main()
