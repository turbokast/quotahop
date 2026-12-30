"""Codex renewal against a fake app-server process: real pipes, files and cleanup.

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

import isolated_auth
import live_usage as live
import owned_codex as native
from test_auth_renewal import EMAIL, fake_pair

SERVER = r'''
import json, os, sys
root, plan = sys.argv[1], json.loads(sys.argv[2])
log = open(plan['log'], 'a')
for line in sys.stdin:
    packet = json.loads(line)
    print(packet['method'], json.dumps(packet['params']), file=log, flush=True)
    if packet['method'] == 'initialize':
        if plan.get('early'):
            with open(root + '/codex/auth.json', 'w') as stream:
                json.dump(plan['save'], stream)
            sys.exit(1)
        source = root + '/codex/auth.json'
        print('given', open(source).read() if os.path.exists(source) else 'nothing', file=log, flush=True)
        print(json.dumps({'id': packet['id'], 'result': {}}), flush=True)
    elif packet['method'] == 'account/login/start':
        print(json.dumps({'id': packet['id'], 'result': {'type': 'chatgptDeviceCode', 'loginId': 'mine', 'userCode': 'FAKE-1234',
                                                         'verificationUrl': 'https://auth.openai.com/codex/device', **plan.get('device', {})}}), flush=True)
        for params in plan['signed_in']:
            print(json.dumps({'method': 'account/login/completed', 'params': params}), flush=True)
    elif packet['method'] == 'account/read':
        if plan.get('save') is not None:
            with open(root + '/codex/auth.json', 'w') as stream:
                json.dump(plan['save'], stream)
        if plan['reply'] == 'exit':
            sys.exit(1)
        for reply in plan['reply']:
            # A notification carries no request ID.
            ident = {} if reply.get('method') == 'account/updated' else {'id': packet['id']}
            print(json.dumps({**ident, **reply}), flush=True)
'''
SIGNED_IN = {'result': {'account': {'type': 'chatgpt', 'email': EMAIL}}}


class RenewalProcessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'server.py').write_text(SERVER)
        self.old = fake_pair('old')[0]
        self.contexts = []

    def renew(self, reply, save=None, **options):
        plan = {'log': str(self.root / 'log'), 'reply': reply, 'save': save, **options}

        def command(context):
            self.contexts.append(context)
            return [sys.executable, str(self.root / 'server.py'), str(context), json.dumps(plan)]
        with patch.object(native, 'command', side_effect=command):
            return native.perform(self.old)

    def sign_in(self, *signed_in, save=None, **options):
        """A fresh sign-in; a file stands in for the user's terminal."""
        self.old, real, screen = None, os.open, self.root / 'terminal'
        screen.touch()
        with patch.object(native.os, 'open', side_effect=lambda path, *a, **k: real(screen if path == '/dev/tty' else path, *a, **k)), \
             patch('owned_codex.open', create=True, side_effect=lambda path, *a: open(screen if path == '/dev/tty' else path, *a)):
            return self.renew([SIGNED_IN], save=save, signed_in=signed_in, **options)

    def test_renewal_returns_the_grant_codex_saved_and_leaves_no_copy(self):
        fresh, expected = fake_pair('new')
        auth, entry = self.renew([{'method': 'account/updated'}, SIGNED_IN], save=fresh)
        self.assertEqual((auth, entry), (fresh, expected))
        self.assertFalse(self.contexts[0].exists())
        log = dict(line.split(' ', 1) for line in (self.root / 'log').read_text().splitlines())
        self.assertEqual(list(log), ['initialize', 'given', 'initialized', 'account/read'])
        self.assertEqual(json.loads(log['given']), self.old)
        self.assertEqual(json.loads(log['account/read']), {'refreshToken': True})

    def test_sign_in_waits_for_its_own_confirmation_and_starts_from_nothing(self):
        fresh, expected = fake_pair('signed-in')
        self.assertEqual(self.sign_in({'loginId': 'another', 'success': False}, {'loginId': 'mine', 'success': True}, save=fresh),
                         (fresh, expected))
        self.assertIn('FAKE-1234', (self.root / 'terminal').read_text())
        self.assertIn('given nothing', (self.root / 'log').read_text())
        self.assertIn('account/read {"refreshToken": false}', (self.root / 'log').read_text())
        # Another sign-in succeeding is not this one succeeding.
        with self.assertRaises(live.LiveError) as caught:
            self.sign_in({'loginId': 'another', 'success': True}, {'loginId': 'mine', 'success': False}, save=fresh)
        self.assertEqual(caught.exception.code, 'auth_rejected')

    def test_the_user_is_only_ever_sent_to_openais_own_page(self):
        fresh, good = fake_pair('signed-in')[0], {'loginId': 'mine', 'success': True}
        for device in ({'verificationUrl': 'https://auth.openai.com.example.test/codex/device'}, {'verificationUrl': None},
                       {'userCode': 'FAKE-1234\n\x1b[2J'}, {'userCode': 'abc'}, {'userCode': 5}, {'loginId': None}):
            with self.subTest(device), self.assertRaises(live.LiveError) as caught:
                self.sign_in(good, {**good, 'loginId': None}, save=fresh, device=device)
            self.assertEqual(caught.exception.code, 'auth_protocol')
            self.assertEqual((self.root / 'terminal').read_text(), '')

    def test_an_endless_or_oversized_answer_ends_the_sign_in(self):
        for script, code, limit in (('while True: print(\'{"method": "news"}\')', 'auth_protocol', 30),
                                    (f'print("x" * {live.MAX_BYTES + 70000})', 'auth_protocol', 30),
                                    ('import time; print("half an answer", end="", flush=True); time.sleep(60)', 'auth_timeout', 0.5)):
            with self.subTest(script), isolated_auth.process([sys.executable, '-c', script]) as child:
                rpc = native.Rpc(child)
                self.addCleanup(rpc.selector.close)
                with self.assertRaises(live.LiveError) as caught:
                    rpc.call('account/read', {'refreshToken': True}, timeout=limit)
                self.assertEqual(caught.exception.code, code)

    def test_a_saved_file_others_could_change_is_not_trusted(self):
        path, link = self.root / 'auth.json', self.root / 'second-name'
        path.write_text('{}')
        path.chmod(0o600)
        self.assertEqual(native.private_read(path), {})
        path.chmod(0o640)
        self.unsafe(path)
        path.chmod(0o600)
        os.link(path, link)
        self.unsafe(path)
        link.unlink()
        with patch.object(native.os, 'getuid', return_value=os.getuid() + 1):
            self.unsafe(path)
        link.symlink_to(path)
        with self.assertRaises(OSError):
            native.private_read(link)
        path.unlink()
        os.mkfifo(path, 0o600)
        self.unsafe(path)

    def unsafe(self, path):
        with self.assertRaises(live.LiveError) as caught:
            native.private_read(path)
        self.assertEqual(caught.exception.code, 'unsafe_auth')

    def test_only_a_complete_codex_login_is_accepted(self):
        good = fake_pair()[0]
        self.assertIs(native.validate_auth(good), good)
        tokens = good['tokens']
        for auth in (None, [], {**good, 'auth_mode': 'apikey'}, {**good, 'OPENAI_API_KEY': 'FAKE-KEY'}, {**good, 'surprise': 1},
                     {**good, 'tokens': None}, {**good, 'tokens': {**tokens, 'surprise': 1}}, {**good, 'tokens': {**tokens, 'account_id': 'a b'}},
                     {**good, 'tokens': {**tokens, 'id_token': None}}, {**good, 'tokens': {k: v for k, v in tokens.items() if k != 'account_id'}}):
            with self.subTest(str(auth)[:60]), self.assertRaises(live.LiveError) as caught:
                native.validate_auth(auth)
            self.assertNotIn('FAKE-', str(caught.exception))

    def test_a_grant_codex_already_renewed_survives_a_late_failure(self):
        # The old refresh token is spent once Codex saves the new grant, so
        # dropping the new one with the sandbox would sign the account out.
        fresh, expected = fake_pair('new')
        for name, reply in {'process stopped': 'exit',
                            'no answer in time': [{'method': 'account/updated'}],
                            'error reply': [{'error': {'message': 'FAKE-SECRET'}}],
                            'unexpected request': [{'method': 'item/tool/call'}],
                            'no account named': [{'result': {'account': None}}]}.items():
            with self.subTest(name), patch.object(native.Rpc, 'receive', self.receive_until_quiet()):
                self.assertEqual(self.renew(reply, save=fresh), (fresh, expected))
        with self.subTest('stopped while starting'):
            self.assertEqual(self.renew([], save=fresh, early=True), (fresh, expected))

    @staticmethod
    def receive_until_quiet():
        """Time runs out right after the notification, which the fake sends once it has saved."""
        real, seen = native.Rpc.receive, []

        def receive(rpc, end):
            value = real(rpc, 0 if seen else end)
            if value.get('method') == 'account/updated':
                seen.append(value)
            return value
        return receive

    def test_a_field_added_by_a_newer_codex_does_not_cost_the_login(self):
        # Codex updates itself. Its new grant counts even when the file holds more than we know.
        fresh, expected = fake_pair('new')
        for name, saved in {'beside the tokens': {**fresh, 'new_field': {'any': 1}},
                            'among the tokens': {**fresh, 'tokens': {**fresh['tokens'], 'new_field': 'x'}}}.items():
            with self.subTest(name):
                self.assertEqual(self.renew([SIGNED_IN], save=saved), (fresh, expected))

    def test_failure_before_renewal_is_reported_without_provider_text(self):
        for reply, code in (('exit', 'auth_process'), ([{'error': {'message': 'FAKE-SECRET'}}], 'auth_rejected'),
                            ([{'method': 'item/tool/call'}], 'prohibited_rpc'), ([{'result': {'account': None}}], 'auth_rejected'),
                            ([{'result': {'account': {'type': 'apiKey'}}}], 'auth_rejected')):
            with self.subTest(code=code, reply=reply), self.assertRaises(live.LiveError) as caught:
                self.renew(reply)
            self.assertEqual(caught.exception.code, code)
            self.assertNotIn('FAKE-SECRET', str(caught.exception))
            self.assertFalse(self.contexts[-1].exists())

    def test_damaged_or_foreign_saved_file_is_never_taken_as_a_renewal(self):
        fresh = fake_pair('new')[0]
        other = {**fresh, 'tokens': {**fresh['tokens'], 'account_id': 'another-workspace'}}
        for damaged in ({}, other, {**fresh, 'OPENAI_API_KEY': 'FAKE-KEY'}, {**fresh, 'tokens': {**fresh['tokens'], 'refresh_token': ''}}):
            with self.subTest(damaged=sorted(damaged)), self.assertRaises(live.LiveError):
                self.renew('exit', save=damaged)

    def test_a_renewed_login_whose_access_ends_soon_is_kept(self):
        for left in (300, -3600):  # The second is what a clock that runs ahead makes of it.
            fresh, expected = fake_pair('short', expiry=time.time() + left)
            with self.subTest(left):
                self.assertEqual(self.renew([SIGNED_IN], save=fresh), (fresh, expected))
        # Nor may a token that does not say when it ends cost the login.
        opaque = {**fresh, 'tokens': {**fresh['tokens'], 'access_token': 'FAKE-TOKEN-WITHOUT-AN-END'}}
        auth, entry = self.renew([SIGNED_IN], save=opaque)
        self.assertEqual((auth, entry['expires_at']), (opaque, None))
        # Codex renewed nothing: a failure, to be retried and counted.
        self.old = fake_pair('old', expiry=time.time() + 300)[0]
        with self.assertRaises(live.LiveError) as caught:
            self.renew([SIGNED_IN])
        self.assertEqual(caught.exception.code, 'auth_expiry')
        with self.assertRaises(live.LiveError) as caught:
            self.sign_in({'loginId': 'mine', 'success': True}, save=fresh)
        self.assertEqual(caught.exception.code, 'auth_expiry')


class MissingToolTests(unittest.TestCase):
    def test_missing_codex_or_sandbox_pauses_renewal_and_uses_up_no_retry(self):
        # Nothing was started or sent, so the login is still good (as for Claude).
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'codex'
            script.write_text('#!/bin/sh')
            for name, found, code in (('no codex', {'bwrap': '/usr/bin/bwrap'}, 'dependency_missing'),
                                      ('no bubblewrap', {'codex': str(script)}, 'dependency_missing'),
                                      ('codex is a script', {'codex': str(script), 'bwrap': '/usr/bin/bwrap'}, 'unsupported_cli')):
                with self.subTest(name), patch.object(native.shutil, 'which', side_effect=found.get), \
                     self.assertRaises(isolated_auth.PreflightError) as caught:
                    native.perform(fake_pair()[0])
                self.assertEqual(caught.exception.code, code)


if __name__ == '__main__':
    unittest.main()
