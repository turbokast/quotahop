"""Muse sign-in against a fake `muse serve` process: real pipes, files and cleanup.

The fake replaces only the sandboxed native command. No network, no real login.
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
import owned_muse as muse
from test_owned_providers import EMAIL, muse_pair

SERVER = r'''
import json, sys
root, plan = sys.argv[1], json.loads(sys.argv[2])
log = open(plan['log'], 'a')
print(json.dumps(sys.argv[3:]), file=log, flush=True)
for line in sys.stdin:
    packet = json.loads(line)
    print(line.strip(), file=log, flush=True)
    if packet['method'] == 'initialize':
        print(json.dumps({'id': packet['id'], **plan['hello']}), flush=True)
    elif packet['method'] == 'account/loginStart':
        if plan['save'] is not None:
            json.dump(plan['save'], open(root + '/config/muse/auth.json', 'w'))
        for value in plan['before']:
            print(json.dumps(value), flush=True)
        print(json.dumps({'id': packet['id'], 'result': plan['device']}), flush=True)
        for value in plan['after']:
            print(json.dumps(value), flush=True)
        if plan['exit']:
            sys.exit(1)
'''
URL = 'https://auth.meta.com/oauth/device/'
DEVICE = {'verificationUrl': URL + '?code=FAKE-1234', 'userCode': 'FAKE-1234'}


def outcome(value):
    return {'method': 'account/loginCompleted', 'params': {'outcome': value}}


GRANTED = outcome('granted')


class MuseSignInTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'server.py').write_text(SERVER)
        self.screen = self.root / 'terminal'
        self.contexts = []

    def sign_in(self, *, save='good', device=DEVICE, hello=None, before=(), after=(GRANTED,), exit=False):
        """One sign-in; a file stands in for the user's terminal."""
        log = self.root / 'log'
        log.write_text('')
        self.screen.write_text('')
        plan = {'log': str(log), 'save': muse_pair()[0] if save == 'good' else save, 'device': device,
                'hello': hello or {'result': {}}, 'before': before, 'after': after, 'exit': exit}

        def command(provider, context, args):
            self.assertEqual(provider, 'muse')
            self.contexts.append(context)
            return [sys.executable, str(self.root / 'server.py'), str(context), json.dumps(plan), *args]
        real = os.open
        with patch.object(isolated, 'command', side_effect=command), \
             patch.object(muse.os, 'open', side_effect=lambda path, *a, **k: real(self.screen if path == '/dev/tty' else path, *a, **k)), \
             patch('owned_muse.open', create=True, side_effect=lambda path, *a: open(self.screen if path == '/dev/tty' else path, *a)):
            try:
                return muse.perform()
            finally:
                self.sent = [json.loads(line) for line in log.read_text().splitlines()]
                self.assertFalse(self.contexts[-1].exists())

    def refused(self, code, **options):
        with self.assertRaises(live.LiveError) as caught:
            self.sign_in(**options)
        self.assertEqual(caught.exception.code, code)
        self.assertNotIn('FAKE-', str(caught.exception))

    def test_sign_in_returns_what_muse_saved_and_sends_only_the_three_sign_in_messages(self):
        saved = muse_pair()[0]
        auth, entry = self.sign_in(save=saved)
        self.assertEqual((auth, entry), (saved, muse.project(saved)))
        self.assertEqual(entry['identity'], {'email': EMAIL, 'name': 'Fake Person'})
        args, *packets = self.sent
        self.assertEqual(args, ['serve', '--no-session-log', '--disable-shell', '--disable-write'])
        self.assertEqual([(p['method'], 'id' in p) for p in packets],
                         [('initialize', True), ('initialized', False), ('account/loginStart', True)])
        self.assertEqual(packets[-1]['params'], {'type': 'deviceCode'})
        self.assertIn('Device code: FAKE-1234', self.screen.read_text())
        self.assertIn(URL + '\n', self.screen.read_text())

    def test_an_answer_that_arrives_early_or_after_other_news_still_counts(self):
        news = {'method': 'session/updated', 'params': {}}
        self.assertEqual(self.sign_in(before=[news, GRANTED], after=[])[1]['identity']['email'], EMAIL)
        self.assertEqual(self.sign_in(after=[news, news, GRANTED])[1]['identity']['email'], EMAIL)

    def test_a_sign_in_that_was_not_granted_keeps_nothing(self):
        # Muse's file is there each time, so only its answer can refuse.
        for after in ([outcome('denied')], [outcome('expired'), GRANTED], [{'method': 'account/loginCompleted'}]):
            with self.subTest(after=after):
                self.refused('auth_rejected', after=after)
        self.refused('auth_process', after=[], exit=True)
        self.refused('auth_rejected', hello={'error': {'message': 'FAKE-SECRET'}})
        self.refused('auth_rejected', hello={'result': 'text'})

    def test_the_user_is_only_ever_sent_to_metas_own_page(self):
        code = 'FAKE-1234'
        for url in ('http://auth.meta.com/oauth/device/', 'https://auth.meta.com.example.test/oauth/device/',
                    'https://auth.meta.com/oauth/other/', URL + '#x', URL + '?code=OTHER-1', URL + '?next=x',
                    'https://x@auth.meta.com/oauth/device/', None, 5):
            with self.subTest(url=url):
                self.refused('auth_protocol', device={'verificationUrl': url, 'userCode': code})
                self.assertEqual(self.screen.read_text(), '')
        for bad in ('abc', 'FAKE-1234\n\x1b[2J', 'fake-1234', None, 5):
            with self.subTest(code=bad):
                self.refused('auth_protocol', device={'verificationUrl': URL, 'userCode': bad})
                self.assertEqual(self.screen.read_text(), '')
        self.sign_in(device={'verificationUrl': URL, 'userCode': code})

    def test_an_ended_login_is_never_renewed_by_making_a_new_key(self):
        with patch.object(isolated, 'process') as process, self.assertRaises(live.LiveError) as caught:
            muse.perform(muse_pair()[0])
        self.assertEqual(caught.exception.code, 'reauth_required')
        process.assert_not_called()

    def test_a_login_about_to_end_or_without_an_email_is_refused(self):
        for changes, code in (({'expires_at': time.time() + 300}, 'auth_expiry'), ({'user_email': None}, 'auth_identity'),
                              ({'subs_active': False}, 'invalid_auth')):
            saved = muse_pair()[0]
            saved['providers']['meta'].update(changes)
            with self.subTest(changes):
                self.refused(code, save=saved)

    def test_a_process_that_stopped_reading_is_a_plain_refusal(self):
        class Gone:
            def write(self, _):
                raise BrokenPipeError('FAKE-SECRET')
        rpc = object.__new__(muse.Rpc)
        rpc.serial, rpc.process = 0, type('P', (), {'stdin': Gone()})()
        with self.assertRaises(live.LiveError) as caught:
            rpc.send('initialize', {})
        self.assertEqual(caught.exception.code, 'auth_process')
        self.assertNotIn('FAKE-', str(caught.exception))

    def test_only_a_device_sign_in_can_be_asked_for(self):
        rpc = object.__new__(muse.Rpc)
        rpc.serial, rpc.process = 0, None  # Reaching the process would fail differently.
        for method, params in (('account/loginStart', {'type': 'apiKey'}), ('account/loginStart', {}),
                               ('account/read', {'refresh': True}), ('model/list', {})):
            with self.subTest(method=method, params=params), self.assertRaises(live.LiveError) as caught:
                rpc.send(method, params)
            self.assertEqual(caught.exception.code, 'prohibited_rpc')


class MuseGrantTests(unittest.TestCase):
    def test_only_a_complete_device_login_is_accepted(self):
        def changed(**changes):
            auth = muse_pair()[0]
            auth['providers']['meta'].update(changes)
            return auth
        good = muse_pair()[0]
        for accepted in (good, changed(refresh_token=None), changed(api_base_url='https://api.meta.ai/')):
            self.assertIs(muse.validate_auth(accepted), accepted)
        bad = [None, [], {**good, 'schema_version': 2}, {**good, 'other': 1}, {'schema_version': 1},
               {**good, 'providers': []}, {**good, 'providers': {'meta': 'text'}}, {**good, 'providers': {}},
               {**good, 'providers': {**good['providers'], 'other': {}}}]
        bad += [changed(**c) for c in (
            {'surprise': 1}, {'mechanism': 'api_key'}, {'obtained_via': 'browser'}, {'subs_active': None}, {'subs_active': 1},
            {'api_key': 'short'}, {'api_key': None}, {'refresh_token': 'has spaces in it'},
            {'access_token': 'FAKE-NO-PREFIX-TOKEN'}, {'access_token': 'dca:short'}, {'access_token': None},
            {'expires_at': None}, {'expires_at': True}, {'expires_at': 0}, {'expires_at': float('inf')}, {'expires_at': '9999999999'})]
        for auth in bad:
            with self.subTest(str(auth)[:90]), self.assertRaises(live.LiveError) as caught:
                muse.validate_auth(auth)
            self.assertNotIn('FAKE-', str(caught.exception))

    def test_a_saved_entry_with_anything_odd_is_never_sent(self):
        good = muse_pair()[1]
        with patch('muse_cli_usage.MuseCliClient.request', return_value={'usage': 1}) as request:
            for changes in ({'provider': 'codex'}, {'kind': 'portal'}, {'surprise': 1}, {'api_key': 'short'},
                            {'access_token': 'FAKE-NO-PREFIX-TOKEN'}, {'access_token': None}, {'expires_at': True},
                            {'expires_at': float('inf')}, {'expires_at': 0}, {'identity': {'email': 'not an email'}}):
                with self.subTest(changes), self.assertRaises((ValueError, live.LiveError)):
                    muse.fetch({**good, **changes}, set())
            for entry in (None, {k: v for k, v in good.items() if k != 'identity'}):
                with self.assertRaises(ValueError):
                    muse.fetch(entry, set())
            request.assert_not_called()
            seen = set()
            self.assertEqual(muse.fetch(good, seen), {'usage': 1})
            with self.assertRaises(live.LiveError) as caught:
                muse.fetch(good, seen)  # The same login under a second name.
            self.assertEqual(caught.exception.code, 'duplicate_account')
            request.assert_called_once()

    def test_the_usage_answer_may_name_the_same_person_in_other_letters(self):
        good = muse_pair()[1]
        with patch('muse_cli_usage.MuseCliClient.request', return_value={'identity': {'email': EMAIL.upper()}}):
            self.assertEqual(muse.fetch(good, set())['identity']['email'], EMAIL.upper())


if __name__ == '__main__':
    unittest.main()
