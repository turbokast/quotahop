"""Claude sign-in and renewal through real child processes in private folders.

A small Python script stands in for the sandboxed native command, so pipes,
permissions, time limits and clean-up are the real ones. No network or login.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import isolated_auth as isolated
import live_usage as live
import owned_claude as claude
from test_owned_providers import ACCOUNT, EMAIL, ORG, claude_pair

CHILD = r'''
import json, os, sys
root, plan = sys.argv[1], json.loads(sys.argv[2])
source = root + '/claude/.credentials.json'
seen = {'args': sys.argv[3:], 'env': sorted(os.environ), 'stdin': None, 'mode': os.stat(root).st_mode & 0o777,
        'started': os.path.exists(root + '/claude/.claude.json'),
        'before': json.load(open(source)) if os.path.exists(source) else None}
if '-p' in sys.argv:
    seen['stdin'] = sys.stdin.read()
json.dump(seen, open(plan['log'], 'w'))
if plan['save'] is not None:
    json.dump(plan['save'], open(source, 'w'))
if '-p' in sys.argv:
    print(json.dumps(plan['reply']) + ' ' * plan['pad'])
sys.exit(plan['exit'])
'''


ANSWER = {'type': 'control_response', 'response': {'request_id': 'cc-usage-auth', 'subtype': 'success'}}


def profile(kind='claude_max'):
    return {'account': {'uuid': ACCOUNT, 'email': EMAIL, 'display_name': 'Fake Person'},
            'organization': {'uuid': ORG, 'organization_type': kind}}


class ClaudeProcessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'child.py').write_text(CHILD)
        self.contexts = []

    def perform(self, auth=None, *, save=None, code=0, answer=None, reply=ANSWER, pad=0):
        plan = {'log': str(self.root / 'log'), 'save': save, 'exit': code, 'reply': reply, 'pad': pad}

        def command(provider, context, args):
            self.contexts.append(context)
            return [sys.executable, str(self.root / 'child.py'), str(context), json.dumps(plan), *args]
        with patch.object(isolated, 'command', side_effect=command), \
             patch('owned_claude.open', create=True, side_effect=lambda *a, **k: open(os.devnull, 'r+b', buffering=0)), \
             patch('claude_switch.ProfileClient.request', return_value=answer or profile()) as self.profile:
            try:
                return claude.perform(auth, account={'id': 'max-1', 'name': EMAIL, 'plan': 'max_20x'})
            finally:
                self.seen = json.loads((self.root / 'log').read_text())
                self.assertFalse(self.contexts[-1].exists())

    def test_sign_in_saves_the_new_login_with_the_identity_the_server_confirms(self):
        grant = claude_pair('signed-in')[0]
        auth, entry = self.perform(save=grant)
        self.assertEqual(auth, grant)
        self.assertEqual(entry['access_token'], grant['claudeAiOauth']['accessToken'])
        self.assertEqual(entry['identity'], {'email': EMAIL, 'name': 'Fake Person'})
        self.assertEqual(entry['claude_identity'], {'account_uuid': ACCOUNT, 'organization_uuid': ORG})
        self.assertNotIn('REFRESH', json.dumps(entry))
        self.assertEqual(self.seen['args'], ['auth', 'login', '--claudeai'])
        self.assertIsNone(self.seen['before'])
        self.assertTrue(self.seen['started'])  # Else Claude asks its first-run questions instead.

    def test_sign_in_that_fails_or_is_for_another_plan_is_refused(self):
        grant = claude_pair('signed-in')[0]
        for name, options in {'closed early': {'code': 1, 'save': grant}, 'nothing saved': {},
                              'team login for a max row': {'save': grant, 'answer': profile('claude_team')}}.items():
            with self.subTest(name), self.assertRaises((live.LiveError, OSError)):
                self.perform(**options)

    def test_sign_in_needs_a_terminal_and_ends_after_ten_minutes(self):
        account, limits = {'id': 'max-1', 'name': EMAIL, 'plan': 'max_20x'}, []

        class Waiting:
            def wait(self, timeout):
                limits.append(timeout)
                raise subprocess.TimeoutExpired('FAKE-SECRET', timeout)

        @contextmanager
        def waiting(command, tty):
            yield Waiting()
        with patch.object(isolated, 'command', return_value=[]), patch.object(isolated, 'process', side_effect=waiting) as process:
            with patch('owned_claude.open', create=True, side_effect=OSError()), self.assertRaises(live.LiveError) as caught:
                claude.perform(account=account)
            self.assertEqual(caught.exception.code, 'tty_required')
            process.assert_not_called()
            with patch('owned_claude.open', create=True, side_effect=lambda *a, **k: open(os.devnull, 'r+b', buffering=0)), \
                 self.assertRaises(live.LiveError) as caught:
                claude.perform(account=account)
        self.assertEqual((caught.exception.code, limits), ('auth_timeout', [600]))
        self.assertNotIn('FAKE-', str(caught.exception))

    def test_an_oversized_answer_is_a_failure(self):
        with self.assertRaises(live.LiveError) as caught:
            self.perform(claude_pair()[0], pad=live.MAX_BYTES)
        self.assertEqual(caught.exception.code, 'auth_rejected')

    def test_renewal_hands_over_only_the_grant_and_the_start_message(self):
        old, fresh = claude_pair()[0], claude_pair('renewed')[0]
        with patch.dict(os.environ, {'ANTHROPIC_API_KEY': 'FAKE-KEY', 'CLAUDE_CODE_OAUTH_TOKEN': 'FAKE-OVERRIDE'}):
            auth, _ = self.perform(old, save=fresh)
        self.assertEqual(auth, fresh)
        self.assertEqual(self.seen['before'], old)
        self.assertEqual(json.loads(self.seen['stdin']), claude.INIT)
        self.assertEqual(self.seen['mode'], 0o700)
        self.assertFalse([name for name in self.seen['env'] if 'ANTHROPIC' in name or 'CLAUDE' in name])
        self.profile.assert_not_called()

    def test_renewed_grant_survives_a_crash_after_it_was_saved(self):
        fresh = claude_pair('renewed')[0]
        self.assertEqual(self.perform(claude_pair()[0], save=fresh, code=1)[0], fresh)
        with self.assertRaises(live.LiveError) as caught:
            self.perform(claude_pair()[0], code=1)
        self.assertEqual(caught.exception.code, 'auth_rejected')

    def test_only_both_tokens_cleared_means_the_login_was_refused(self):
        # "Refused" ends renewal for good; anything less certain is retried.
        old = claude_pair()[0]
        for cleared, code in ((('accessToken', 'refreshToken'), 'refresh_refused'),
                              (('accessToken',), 'invalid_credentials'), (('refreshToken',), 'invalid_credentials')):
            for exit_code in (0, 1):
                with self.subTest(cleared=cleared, exit_code=exit_code), self.assertRaises(live.LiveError) as caught:
                    self.perform(old, save={'claudeAiOauth': {**old['claudeAiOauth'], **dict.fromkeys(cleared, '')}}, code=exit_code)
                self.assertEqual(caught.exception.code, code if code == 'refresh_refused' or not exit_code else 'auth_rejected')

    def test_unusable_result_is_never_taken_as_a_renewal(self):
        old, fresh = claude_pair()[0], claude_pair('renewed')[0]
        oauth = fresh['claudeAiOauth']
        for name, saved in {'extra data': {**fresh, 'mcpOAuth': {}}, 'not a login': {'claudeAiOauth': []}, 'empty': {},
                            'no expiry': {'claudeAiOauth': {**oauth, 'expiresAt': None}},
                            'zero expiry': {'claudeAiOauth': {**oauth, 'expiresAt': 0}},
                            'text expiry': {'claudeAiOauth': {**oauth, 'expiresAt': 'soon'}},
                            'bad scopes': {'claudeAiOauth': {**oauth, 'scopes': 'all'}}}.items():
            with self.subTest(name), self.assertRaises(live.LiveError):
                self.perform(old, save=saved)

    def test_a_renewed_login_whose_access_ends_soon_is_kept(self):
        # The old refresh token is spent, so refusing the new one would sign the account out.
        old, oauth = claude_pair()[0], claude_pair('renewed')[0]['claudeAiOauth']
        for left in (300, -3600):  # The second is what a clock that runs ahead makes of it.
            fresh = {'claudeAiOauth': {**oauth, 'expiresAt': (time.time() + left) * 1000}}
            with self.subTest(left):
                self.assertEqual(self.perform(old, save=fresh)[0], fresh)
                with self.assertRaises(live.LiveError) as caught:
                    self.perform(save=fresh)  # A first sign-in: nothing is lost by asking again.
                self.assertEqual(caught.exception.code, 'auth_expiry')
        old['claudeAiOauth']['expiresAt'] = (time.time() + 300) * 1000
        with self.assertRaises(live.LiveError) as caught:
            self.perform(old, save=old)  # Claude renewed nothing: a failure, to be retried and counted.
        self.assertEqual(caught.exception.code, 'auth_expiry')

    def test_start_that_was_not_confirmed_is_a_failure(self):
        for reply in ({}, {**ANSWER, 'type': 'result'}, {**ANSWER, 'response': {**ANSWER['response'], 'request_id': 'another'}},
                      {**ANSWER, 'response': {**ANSWER['response'], 'subtype': 'error'}}):
            with self.subTest(reply=reply), self.assertRaises(live.LiveError) as caught:
                self.perform(claude_pair()[0], reply=reply)
            self.assertEqual(caught.exception.code, 'auth_protocol')


class GrantTests(unittest.TestCase):
    def test_only_a_complete_claude_login_is_accepted(self):
        good = claude_pair()[0]
        oauth = good['claudeAiOauth']
        self.assertIs(claude.validate_auth(good), good)
        for changes in ({'expiresAt': None}, {'expiresAt': True}, {'expiresAt': 0}, {'expiresAt': -1}, {'expiresAt': float('inf')},
                        {'expiresAt': '9999999999999'}, {'refreshTokenExpiresAt': 0}, {'refreshTokenExpiresAt': 'soon'},
                        {'scopes': None}, {'scopes': 'all'}, {'scopes': ['Bad Scope']}, {'accessToken': 'short'}, {'refreshToken': None},
                        {'clientId': '9D1C250A-E61B-44D9-88ED-5944D1962F5E'}, {'surprise': 1}):
            with self.subTest(changes), self.assertRaises(live.LiveError) as caught:
                claude.validate_auth({'claudeAiOauth': {**oauth, **changes}})
            self.assertNotIn('FAKE-', str(caught.exception))
        for auth in (None, [], {}, {'claudeAiOauth': None}, {**good, 'mcpOAuth': {}}):
            with self.subTest(auth=str(auth)[:40]), self.assertRaises(live.LiveError):
                claude.validate_auth(auth)

    def test_a_login_matches_only_its_own_access(self):
        auth, entry = claude_pair()
        self.assertTrue(claude.matches(auth, entry))
        self.assertFalse(claude.matches(auth, claude_pair('other')[1]))
        self.assertFalse(claude.matches(auth, {**entry, 'provider': 'codex'}))


class CleanupTests(unittest.TestCase):
    def test_a_child_that_ignores_the_stop_signal_is_killed(self):
        script = 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print("up", flush=True); time.sleep(60)'
        with self.assertRaises(RuntimeError):
            with isolated.process([sys.executable, '-c', script]) as child:
                self.assertEqual(child.stdout.readline(), b'up\n')
                raise RuntimeError('caller failed')
        self.assertEqual(child.returncode, -9)

    def test_verified_build_is_kept_across_disks_but_a_bad_copy_is_not(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary, kept = root / 'claude', root / 'kept/claude'
            binary.write_bytes(b'verified')
            builds = {**isolated.BUILDS, 'claude': isolated.hashlib.sha256(b'verified').hexdigest()}
            with patch.dict(isolated.BUILDS, builds), patch.object(isolated.os, 'link', side_effect=OSError('other disk')):
                with patch.object(isolated.shutil, 'copy2', side_effect=lambda source, target: target.write_bytes(b'cut sho')):
                    isolated.retain(binary, kept)
                self.assertEqual(list(kept.parent.iterdir()), [])
                isolated.retain(binary, kept)
            self.assertEqual(kept.read_bytes(), b'verified')


if __name__ == '__main__':
    unittest.main()
