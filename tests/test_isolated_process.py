"""Claude sign-in and renewal through real child processes in private folders.

A small Python script stands in for the sandboxed native command, so pipes,
permissions, time limits and clean-up are the real ones. No network or login.
"""
import json
import os
from pathlib import Path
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
        'before': json.load(open(source)) if os.path.exists(source) else None}
if '-p' in sys.argv:
    seen['stdin'] = sys.stdin.read()
json.dump(seen, open(plan['log'], 'w'))
if plan['save'] is not None:
    json.dump(plan['save'], open(source, 'w'))
if '-p' in sys.argv:
    print(json.dumps(plan['reply']))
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

    def perform(self, auth=None, *, save=None, code=0, answer=None, reply=ANSWER):
        plan = {'log': str(self.root / 'log'), 'save': save, 'exit': code, 'reply': reply}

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

    def test_sign_in_that_fails_or_is_for_another_plan_is_refused(self):
        grant = claude_pair('signed-in')[0]
        for name, options in {'closed early': {'code': 1, 'save': grant}, 'nothing saved': {},
                              'team login for a max row': {'save': grant, 'answer': profile('claude_team')}}.items():
            with self.subTest(name), self.assertRaises((live.LiveError, OSError)):
                self.perform(**options)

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
                            'bad scopes': {'claudeAiOauth': {**oauth, 'scopes': 'all'}},
                            'ends in five minutes': {'claudeAiOauth': {**oauth, 'expiresAt': (time.time() + 300) * 1000}}}.items():
            with self.subTest(name), self.assertRaises(live.LiveError):
                self.perform(old, save=saved)

    def test_start_that_was_not_confirmed_is_a_failure(self):
        for reply in ({}, {**ANSWER, 'type': 'result'}, {**ANSWER, 'response': {**ANSWER['response'], 'request_id': 'another'}},
                      {**ANSWER, 'response': {**ANSWER['response'], 'subtype': 'error'}}):
            with self.subTest(reply=reply), self.assertRaises(live.LiveError) as caught:
                self.perform(claude_pair()[0], reply=reply)
            self.assertEqual(caught.exception.code, 'auth_protocol')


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
