"""What renewal refuses, so that no saved login is lost or overwritten.

Damaged renewal records, changes made by someone else during a sign-in, hand-over
to Claude Code, locks, the public status and the worker's first seconds.
Real encrypted files and fake logins; no network.
"""
import copy
import json
import os
import subprocess
import time
import unittest
from unittest.mock import patch

import auth_renewal as renewal
import claude_usage as app
import live_usage as live
import owned_claude as claude
import owned_codex as codex
import owned_muse as muse
import test_auth_renewal
import test_owned_providers as providers
from test_auth_renewal import EMAIL, KEY, SALT, fake_pair
from test_owned_providers import ORG, OTHER_ORG, claude_pair, muse_pair


class Base(unittest.TestCase):
    def setUp(self):
        test_auth_renewal.RenewalTests.setUp(self)

    def put(self, entries=None, saved=None):
        if entries is not None:
            self.store.write('vault.json', live.encrypt_vault(entries, KEY, SALT), replace=True)
        if saved is not None:
            self.store.write(renewal.REGISTRY, renewal.seal(saved, KEY), replace=True)

    def files(self):
        return {name: (self.path / name).read_bytes() for name in ('vault.json', renewal.REGISTRY) if (self.path / name).exists()}

    def grants(self):
        return renewal.records(self.store, KEY)

    def row(self, ident, status=None):
        return next(r for r in (status or renewal.status(self.store, self.accounts))['accounts'] if r['id'] == ident)

    def refused(self, code, call, *args, **kwargs):
        with self.assertRaises(live.LiveError) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        self.assertNotIn('FAKE-', str(caught.exception))
        return str(caught.exception)


class RecordTests(Base):
    """A renewal record that is not exactly as written is never used or overwritten."""

    def good(self):
        auth, entry = claude_pair()
        muse_auth, muse_entry = muse_pair()
        return {'codex-1': test_auth_renewal.record(*copy.deepcopy((self.auth, self.entry))), 'max-1': providers.record('claude', auth, entry),
                'muse-1': providers.record('muse_code', muse_auth, muse_entry)}

    def damaged(self, ident, change):
        saved = self.good()
        change(saved[ident])
        self.put(saved=saved)
        self.assertIn('Cannot read encrypted renewal grants', self.refused('renewal_locked', self.grants))

    def test_good_records_open(self):
        saved = self.good()
        saved['codex-1'].update(state='ready', retry={'count': 1, 'since': 5.0, 'code': 'error'}, blocked='network_unavailable')
        saved['max-1'].update(signin_warned=5, state='suspended', reason='refresh_refused')
        self.put(saved=saved)
        self.assertEqual(self.grants(), saved)

    def test_one_odd_field_in_any_record_stops_everything(self):
        retry = {'count': 1, 'since': 5, 'code': 'error'}
        changes = [('codex-1', {field: value}) for field, value in (
            ('origin', 'elsewhere'), ('origin', None), ('state', 'renewing'), ('state', None), ('surprise', 1),
            ('next_at', '5'), ('next_at', True), ('updated_at', None), ('published', None), ('published', 'abc'), ('published', ['a'] * 64),
            ('blocked', 'elsewhere'), ('reason', 'elsewhere'), ('ownership', 'both'), ('signin_warned', 'yes'), ('signin_warned', True),
            ('retry', 'text'), ('retry', {}), ('retry', {**retry, 'more': 1}), ('retry', {**retry, 'count': 0}),
            ('retry', {**retry, 'count': 1.5}), ('retry', {**retry, 'count': True}), ('retry', {**retry, 'since': '5'}),
            ('retry', {**retry, 'code': 'FAKE-SECRET'}))]
        for ident, change in changes:
            with self.subTest(change):
                self.damaged(ident, lambda item: item.update(change))
        for field in ('origin', 'auth', 'entry', 'state', 'next_at', 'published', 'updated_at'):
            with self.subTest(missing=field):
                self.damaged('codex-1', lambda item: item.pop(field))
        saved = {**self.good(), 'codex-1': 'text'}
        self.put(saved=saved)
        self.refused('renewal_locked', self.grants)

    def test_a_login_paired_with_another_ones_access_is_refused(self):
        def codex_part(**changes):
            return lambda item: item['entry'].update(changes)
        other = fake_pair('other')[1]
        for ident, change in (('codex-1', codex_part(access_token=other['access_token'])),
                              ('codex-1', codex_part(account_id='another-workspace')),
                              ('max-1', codex_part(access_token='FAKE-CLAUDE-ACCESS-other')),
                              ('muse-1', codex_part(api_key='FAKE-OTHER-MUSE-KEY')),
                              ('codex-1', lambda item: item['auth']['tokens'].update(refresh_token='short')),
                              ('codex-1', lambda item: item['entry'].update(refresh_token='FAKE-REFRESH-old')),
                              ('max-1', lambda item: item['auth']['claudeAiOauth'].pop('refreshToken'))):
            with self.subTest(ident):
                self.damaged(ident, change)

    def test_a_claude_grant_claude_code_owns_is_never_ready_here(self):
        saved = self.good()
        saved['max-1']['ownership'] = 'cli'  # A crash between the two fields, or an older version.
        self.put(saved=saved)
        self.assertEqual(self.grants()['max-1']['state'], 'cli_owned')

    def test_a_file_this_version_did_not_write_is_left_alone(self):
        sealed = renewal.seal(self.good(), KEY)
        for envelope in ({**sealed, 'version': 2}, {**sealed, 'more': 1}, {k: v for k, v in sealed.items() if k != 'version'},
                         {**sealed, 'nonce': 'AAAA'}, {**sealed, 'ciphertext': sealed['ciphertext'][:-8]}):
            self.store.write(renewal.REGISTRY, envelope, replace=True)
            before = self.files()
            self.refused('renewal_locked', self.grants)
            self.refused('renewal_locked', renewal.cycle, self.store, KEY)
            self.refused('renewal_locked', renewal.enroll, self.store, self.accounts, EMAIL)
            self.assertEqual(self.files(), before)
        self.store.write(renewal.REGISTRY, sealed, replace=True)
        self.refused('renewal_locked', renewal.records, self.store, b'x' * 32)


class SignInTests(Base):
    """A sign-in takes minutes with nothing locked. What changed meanwhile wins."""

    def sign_in(self, meanwhile=lambda: None, **kwargs):
        fresh, entry = fake_pair('new')

        def perform():
            self.during = copy.deepcopy(self.store.read(renewal.STATUS))
            meanwhile()
            return fresh, entry
        with patch.object(codex, 'perform', side_effect=perform):
            return renewal.enroll(self.store, self.accounts, EMAIL, **kwargs)

    def test_a_change_made_during_the_sign_in_is_not_overwritten(self):
        other_auth, other_entry = fake_pair('meanwhile')
        renamed = [{**a, 'name': 'New name'} if a['id'] == 'codex-1' else a for a in self.accounts]
        for what, change in (
                ('renamed', lambda: self.store.write('accounts.json', {'accounts': renamed}, replace=True)),
                ('removed', lambda: self.store.write('accounts.json', {'accounts': self.accounts[:3]}, replace=True)),
                ('captured', lambda: self.put(entries={'codex-1': other_entry})),
                ('renewal grant added', lambda: self.put(saved={'codex-1': test_auth_renewal.record(other_auth, other_entry)}))):
            self.store.write('accounts.json', {'accounts': self.accounts}, replace=True)
            self.put({'codex-1': self.entry}, {})
            state = {}

            def meanwhile():
                change()
                state.update(self.files())
            with self.subTest(what):
                self.refused('account_changed', self.sign_in, meanwhile)
                self.assertEqual(self.files(), state)

    def test_another_terminal_sees_a_sign_in_and_it_never_stays_behind(self):
        self.sign_in()
        self.assertEqual(self.during['operation'], 'enrollment')
        self.assertNotIn('operation', self.store.read(renewal.STATUS))

        def cancelled():
            raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.sign_in(cancelled, replace=True)
        self.assertEqual(self.during['operation'], 'enrollment')
        self.assertNotIn('operation', self.store.read(renewal.STATUS))

    def test_the_first_sign_in_makes_a_vault_the_typed_password_opens(self):
        (self.path / 'vault.json').unlink()
        with patch.object(live, 'passphrase', return_value=b'a-fake-passphrase') as asked, \
             patch.object(live, 'remember_unlock') as remember:
            self.sign_in()
        asked.assert_called_once_with(confirm=True)
        remember.assert_called_once()
        entries, key, _ = live.unlock_vault(self.store.read('vault.json'), b'a-fake-passphrase')
        self.assertEqual(set(entries), {'codex-1'})
        self.assertEqual(renewal.records(self.store, key)['codex-1']['state'], 'ready')

    def test_a_row_named_by_email_refuses_somebody_elses_login(self):
        self.put({}, {})  # Nothing saved yet: only the name says who it should be.
        fresh, entry = fake_pair('new')
        for identity in ({'email': 'other@example.test'}, None):
            wrong = {k: v for k, v in entry.items() if k != 'identity'}
            wrong.update({'identity': identity} if identity else {})
            if not identity:
                wrong['access_token'] = fresh['tokens']['access_token'] = 'FAKE-NO-EMAIL-IN-THIS-TOKEN'
            with patch.object(codex, 'perform', return_value=(fresh, wrong)):
                self.refused('account_mismatch', renewal.enroll, self.store, self.accounts, EMAIL)
            self.assertEqual((live.load_vault(self.store), self.grants()), ({}, {}))

    def test_two_people_in_one_organisation_and_other_providers_are_no_duplicate(self):
        auth, entry = claude_pair('one')
        other = claude_pair('two', OTHER_ORG)[1]
        self.put({'codex-1': self.entry, 'max-2': other}, {})
        with patch.object(claude, 'perform', return_value=(auth, entry)):
            renewal.enroll(self.store, self.accounts, 'max-1')
            # Signing in again to the same row is no duplicate of itself.
            renewal.enroll(self.store, self.accounts, 'max-1', replace=True)
        self.assertEqual(live.load_vault(self.store)['max-1'], entry)
        self.assertEqual(self.grants()['max-1']['ownership'], 'private')
        self.assertAlmostEqual(self.grants()['max-1']['next_at'], entry['expires_at'] - 300)

    def test_a_refused_sign_in_leaves_the_running_worker_alone(self):
        self.put(saved={'codex-1': test_auth_renewal.record(self.auth, self.entry)})
        with patch.object(renewal, 'running', return_value=True), patch.object(renewal, 'stop') as stop, \
             patch.object(renewal, 'start') as start, patch.object(codex, 'perform') as perform:
            self.refused('already_enrolled', renewal.enroll_and_start, self.store, self.path, self.accounts, EMAIL)
        for call in (stop, start, perform):
            call.assert_not_called()

    def test_a_worker_that_cannot_come_back_after_a_failed_sign_in_is_reported(self):
        with patch.object(renewal, 'running', return_value=True), patch.object(renewal, 'stop'), \
             patch.object(renewal, 'enroll', side_effect=KeyboardInterrupt()), \
             patch.object(renewal, 'start', side_effect=OSError('FAKE-SECRET')):
            message = self.refused('restart_failed', renewal.enroll_and_start, self.store, self.path, self.accounts, EMAIL)
        self.assertIn('--background start', message)


class HandoverTests(Base):
    def setUp(self):
        super().setUp()
        self.claude, self.access = claude_pair()

    def save(self, **changes):
        self.put({'max-1': self.access}, {'max-1': {**providers.record('claude', self.claude, self.access), **changes},
                                          'codex-1': test_auth_renewal.record(self.auth, self.entry)})

    def test_only_a_login_quotahop_holds_is_handed_over(self):
        for changes, handed in (({}, True), ({'state': 'legacy_hold'}, True), ({'state': 'in_flight'}, False),
                                ({'state': 'suspended'}, False), ({'state': 'cli_owned', 'ownership': 'cli'}, False)):
            self.save(**changes)
            with self.subTest(changes):
                result = renewal.claude_handoff(self.store, KEY, 'max-1', self.access)
                self.assertEqual(result, self.claude['claudeAiOauth'] if handed else None)
        self.assertIsNone(renewal.claude_handoff(self.store, KEY, 'codex-1', self.entry))
        self.assertIsNone(renewal.claude_handoff(self.store, KEY, 'team-1', self.access))

    def test_an_older_access_token_is_never_handed_over(self):
        self.save()
        before = self.files()
        older = {**self.access, 'access_token': 'FAKE-CLAUDE-ACCESS-older'}
        for call in (renewal.claude_handoff, renewal.commit_claude_handoff):
            self.refused('grant_changed', call, self.store, KEY, 'max-1', older)
        self.assertEqual(self.files(), before)

    def test_the_status_says_at_once_that_claude_code_renews_it(self):
        self.save(retry={'count': 2, 'since': 5, 'code': 'error'}, blocked='network_unavailable')
        renewal.commit_claude_handoff(self.store, KEY, 'max-1', self.access)
        item = self.grants()['max-1']
        self.assertEqual((item['state'], item['ownership'], 'retry' in item, 'blocked' in item), ('cli_owned', 'cli', False, False))
        self.assertEqual(self.row('max-1', self.store.read(renewal.STATUS))['state'], 'cli_owned')
        before = self.files()
        for ident in ('codex-1', 'team-1'):  # Not Claude, or nothing saved: nothing to hand over.
            renewal.commit_claude_handoff(self.store, KEY, ident, self.entry)
        self.assertEqual(self.files(), before)


class CycleTests(Base):
    def test_every_cycle_first_looks_at_what_claude_code_holds(self):
        # Without it a login Claude Code let go of is never renewed again.
        auth, entry = claude_pair()
        away = self.path.parent / 'claude'
        away.mkdir(mode=0o700)
        (away / '.credentials.json').write_text(json.dumps({'claudeAiOauth': None}))
        (away / '.credentials.json').chmod(0o600)
        self.paths.return_value = (away / '.credentials.json', away / '.claude.json')
        import cli_ownership
        cli_ownership._seen.clear()
        self.addCleanup(cli_ownership._seen.clear)
        self.put({'max-1': entry}, {'max-1': {**providers.record('claude', auth, entry), 'state': 'cli_owned', 'ownership': 'cli'}})
        self.assertEqual(self.row('max-1', renewal.cycle(self.store, KEY))['state'], 'ready')

    def test_a_renewed_login_that_ends_soon_is_kept_and_the_failure_is_counted(self):
        # The old refresh token is spent, so only the newest login may ever be sent.
        clock = [time.time()]
        for left in (300, -3600, None):
            with self.subTest(left), patch.object(renewal.time, 'time', side_effect=lambda: clock[0]):
                self.put(saved={'codex-1': test_auth_renewal.record(self.auth, self.entry, True)})
                self.put(entries={'codex-1': self.entry})
                self.send.reset_mock()
                sent, given = [], [self.auth]

                def perform(auth):
                    sent.append(auth)
                    fresh, entry = fake_pair(f'new-{len(sent)}', expiry=clock[0] + (left or 9000))
                    given.append(fresh)
                    return fresh, entry if left else {**entry, 'expires_at': None}
                with patch.object(codex, 'perform', side_effect=perform):
                    for delay in renewal.RETRY_DELAYS:
                        renewal.cycle(self.store, KEY)
                        item = self.grants()['codex-1']
                        self.assertEqual((item['state'], item['auth'], item['retry']['code']), ('ready', given[-1], 'auth_expiry'))
                        self.assertEqual(live.load_vault(self.store)['codex-1'], item['entry'])
                        clock[0] += delay - 1
                        renewal.cycle(self.store, KEY)  # Not due yet.
                        self.assertEqual(self.row('codex-1')['attempt'], len(sent))
                        clock[0] += 1
                    renewal.cycle(self.store, KEY)
                self.assertEqual(sent, given[:-1])  # Each login sent once, always the newest.
                item = self.grants()['codex-1']
                self.assertEqual((item['state'], item['reason'], item['auth']), ('suspended', 'retries_exhausted', given[-1]))
                # Reports read the vault: the access it just gained must reach them, then the record is settled.
                self.assertEqual(live.load_vault(self.store)['codex-1'], item['entry'])
                self.assertEqual(item['published'], renewal.digest(item['entry']))
                renewal.cycle(self.store, KEY)
                self.assertEqual(self.grants()['codex-1'], item)
                self.send.assert_called_once()

    def test_a_full_renewal_after_a_short_one_ends_the_retries(self):
        self.put(saved={'codex-1': {**test_auth_renewal.record(self.auth, self.entry, True), 'retry': {'count': 3, 'since': 5, 'code': 'auth_expiry'}}})
        fresh, entry = fake_pair('new')
        with patch.object(codex, 'perform', return_value=(fresh, entry)):
            renewal.cycle(self.store, KEY)
        item = self.grants()['codex-1']
        self.assertEqual((item['auth'], item['next_at'], 'retry' in item), (fresh, entry['expires_at'] - 300, False))

    def test_a_row_that_is_gone_or_now_means_another_provider_loses_the_old_grant(self):
        other = {'id': 'codex-1', 'name': 'Other', 'plan': 'max_20x'}
        for accounts in (self.accounts[:-2], [*self.accounts[:-2], other]):
            self.put(saved={'codex-1': test_auth_renewal.record(self.auth, self.entry, True)})
            self.store.write('accounts.json', {'accounts': accounts}, replace=True)
            with patch.object(renewal, 'perform') as perform:
                renewal.cycle(self.store, KEY)
            perform.assert_not_called()
            self.assertEqual(self.grants(), {})

    def test_an_ended_sign_in_claude_code_holds_is_left_to_claude_code(self):
        auth, entry = claude_pair()
        auth['claudeAiOauth']['refreshTokenExpiresAt'] = (time.time() - 60) * 1000
        self.put({'max-1': entry}, {'max-1': {**providers.record('claude', auth, entry), 'state': 'cli_owned', 'ownership': 'cli'}})
        self.assertEqual(self.row('max-1', renewal.cycle(self.store, KEY))['state'], 'cli_owned')
        self.assertIn('Claude Code: use /login', self.send.call_args[0][1])

    def test_an_older_record_that_stopped_for_good_stays_stopped(self):
        auth, entry = claude_pair()
        item = {**providers.record('claude', auth, entry, True), 'state': 'suspended', 'reason': 'refresh_refused'}
        del item['ownership']
        self.put({'max-1': entry}, {'max-1': item})
        with patch.object(claude, 'perform') as perform:
            renewal.cycle(self.store, KEY)
        perform.assert_not_called()
        self.assertEqual(self.grants()['max-1']['state'], 'suspended')

    def test_the_status_shows_a_renewal_while_it_runs(self):
        self.put(saved={'codex-1': test_auth_renewal.record(self.auth, self.entry, True)})

        seen = []

        def perform(auth):
            seen.append(self.store.read(renewal.STATUS))
            return fake_pair('new')
        with patch.object(codex, 'perform', side_effect=perform):
            renewal.cycle(self.store, KEY)
        self.assertEqual([(self.row('codex-1', status)['state'], status['running']) for status in seen], [('in_flight', True)])

    def test_a_sign_in_that_ends_later_does_not_warn_yet_or_twice(self):
        auth, entry = claude_pair()
        now = time.time()
        for left, warned in ((renewal.SIGNIN_WARN + 60, 0), (renewal.SIGNIN_WARN - 60, 1)):
            auth['claudeAiOauth']['refreshTokenExpiresAt'] = (now + left) * 1000
            self.put({'max-1': entry}, {'max-1': providers.record('claude', auth, entry)})
            self.send.reset_mock()
            renewal.cycle(self.store, KEY, now=now)
            renewal.cycle(self.store, KEY, now=now + 5)
            self.assertEqual(self.send.call_count, warned)

    def test_a_login_that_already_stopped_gives_no_second_warning(self):
        auth, entry = claude_pair()
        auth['claudeAiOauth']['refreshTokenExpiresAt'] = (time.time() + 3600) * 1000
        self.put({'max-1': entry}, {'max-1': {**providers.record('claude', auth, entry), 'state': 'suspended', 'reason': 'refresh_refused'}})
        renewal.cycle(self.store, KEY)
        self.send.assert_not_called()

    def test_sign_in_end_is_read_in_seconds_or_milliseconds_and_ignores_nonsense(self):
        def end(value):
            return renewal.signin_expiry({'auth': {'claudeAiOauth': {'refreshTokenExpiresAt': value}}})
        self.assertEqual(end(4102444800000), 4102444800)
        self.assertEqual(end(4102444800), 4102444800)
        for value in (None, 0, -5, True, 'soon'):
            self.assertIsNone(end(value))
        for item in (None, {}, {'auth': None}, {'auth': {}}, {'auth': {'claudeAiOauth': 'text'}}, {'auth': self.auth}):
            self.assertIsNone(renewal.signin_expiry(item))


class StatusTests(Base):
    def test_status_of_an_older_version_never_promises_a_claude_renewal(self):
        auth, entry = claude_pair()
        old = renewal.public_status(self.accounts, {'max-1': providers.record('claude', auth, entry),
                                                    'codex-1': test_auth_renewal.record(self.auth, self.entry)})
        del old['ownership_version']
        self.store.write(renewal.STATUS, old)
        row = self.row('max-1')
        self.assertEqual((row['state'], row['mode'], row['next_at']), ('legacy_hold', 'renewal_hold', None))
        self.assertEqual(self.row('codex-1')['state'], 'ready')
        self.assertEqual(self.row('team-1')['state'], 'needs_enrollment')
        self.store.write(renewal.STATUS, {**old, 'ownership_version': 2}, replace=True)
        self.assertEqual(self.row('max-1')['state'], 'ready')

    def test_status_follows_the_account_list_not_the_old_file(self):
        self.put(saved={'codex-1': test_auth_renewal.record(self.auth, self.entry)})
        renewal.write_status(self.store, KEY, self.accounts)
        self.accounts[-2]['name'] = 'New name'
        self.assertEqual((self.row('codex-1')['name'], self.row('codex-1')['state']), ('New name', 'ready'))
        self.accounts[-2]['plan'] = 'max_20x'  # Now another provider: the old state says nothing about it.
        self.assertEqual(self.row('codex-1')['state'], 'needs_enrollment')
        del self.accounts[-2]
        self.assertNotIn('codex-1', [r['id'] for r in renewal.status(self.store, self.accounts)['accounts']])

    def test_each_state_says_what_happens_next(self):
        auth, entry = claude_pair()
        good = providers.record('claude', auth, entry)
        retry = {'count': 2, 'since': 5, 'code': 'auth_timeout'}
        for changes, state, dated, words in (
                ({}, 'ready', True, 'renews five minutes before expiry'),
                ({'blocked': 'dependency_missing'}, 'blocked', True, 'Renewal tool missing'),
                ({'retry': retry}, 'retrying', True, 'auth timeout); retrying automatically with the same grant, attempt 2 of 8'),
                ({'retry': retry, 'blocked': 'network_unavailable'}, 'blocked', True, 'Network was unreachable'),
                ({'state': 'cli_owned', 'ownership': 'cli'}, 'cli_owned', False, 'Active in Claude Code'),
                ({'state': 'legacy_hold'}, 'legacy_hold', False, 'awaiting a check'),
                ({'state': 'in_flight'}, 'in_flight', False, 'outcome uncertain'),
                ({'state': 'suspended'}, 'suspended', False, 'outcome uncertain'),
                ({'state': 'suspended', 'reason': 'vault_changed'}, 'suspended', False, 'replaced outside renewal')):
            row = self.row('max-1', renewal.public_status(self.accounts, {'max-1': {**good, **changes}}))
            with self.subTest(changes):
                self.assertEqual((row['state'], row['next_at'] is not None), (state, dated))
                self.assertIn(words, row['message'])
                self.assertEqual(row.get('reason'), changes.get('reason'))
        self.assertIn('Requires a fresh independent sign-in', self.row('max-1', renewal.public_status(self.accounts, {}))['message'])

    def test_forgetting_a_login_shows_at_once(self):
        self.put(saved={'codex-1': test_auth_renewal.record(self.auth, self.entry)})
        renewal.write_status(self.store, KEY, self.accounts)
        renewal.forget(self.store, self.accounts, EMAIL)
        self.assertEqual(self.row('codex-1', self.store.read(renewal.STATUS))['state'], 'needs_enrollment')

    def test_a_report_says_whether_the_worker_its_logins_need_is_running(self):
        for state, running in (('ready', False), ('cli_owned', False), ('needs_enrollment', None), ('suspended', None)):
            self.store.write(renewal.STATUS, {'accounts': [{'id': 'max-1', 'state': state}]}, replace=True)
            data = renewal.annotate(self.store, {'accounts': [{'id': 'max-1'}, {'id': 'team-1'}]})
            self.assertEqual(data['accounts'], [{'id': 'max-1', 'renewal_state': state}, {'id': 'team-1'}])
            self.assertEqual(data.get('renewal_running'), running)
        self.store.write(renewal.STATUS, {'accounts': [{'id': 'max-1', 'state': 'ready'}]}, replace=True)
        with app.Store(self.path) as other, renewal.worker_lock(other):
            self.assertTrue(renewal.annotate(self.store, {'accounts': [{'id': 'max-1'}]})['renewal_running'])

    def test_the_printed_status_names_the_plan_the_next_step_and_the_time(self):
        now = time.time()
        row = {'name': 'a@example.test', 'plan': 'max_20x', 'provider': 'claude', 'next_at': now + 7230}
        week = {'signin_expires_at': now + 7 * 86400 + 30}
        for extra, expected in (
                ({'state': 'ready', **week}, ': ready · renewal due 2h 0m · sign-in ends in 7d 0h'),
                ({'state': 'ready', 'signin_expires_at': now + 86400 + 30}, ': ready · renewal due 2h 0m · ! sign-in ends in 1d 0h'),
                ({'state': 'blocked'}, ': blocked · retry in 2h 0m'),
                ({'state': 'retrying', 'attempt': 2, 'attempts': 8, 'last_error': 'auth_timeout'},
                 ': retrying · retry in 2h 0m (attempt 2 of 8, last: auth timeout)'),
                ({'state': 'cli_owned', 'next_at': None, **week}, ': cli owned · sign-in ends in 7d 0h'),
                ({'state': 'suspended', 'next_at': None, 'reason': 'refresh_refused', **week}, ': suspended (refresh refused): quotahop --reauth EMAIL'),
                ({'state': 'ready', 'provider': 'muse_code'}, ': ready · sign-in expires 2h 0m')):
            with self.subTest(extra), patch.object(renewal.time, 'time', return_value=now):
                self.assertEqual(renewal.render_status({'message': 'M', 'accounts': [{**row, **extra}]}),
                                 'M\n  a@example.test · ' + app.PLANS['max_20x'] + expected)

    def test_a_damaged_status_file_never_breaks_a_report(self):
        for value in ({'accounts': 'text'}, {'accounts': None}, {'accounts': ['x', {'id': 5, 'state': 'ready'}, {'id': 'max-1', 'state': None}]}):
            self.store.write(renewal.STATUS, value, replace=True)
            self.assertEqual(renewal.saved_states(self.store), {})


class LockTests(Base):
    def test_a_lock_file_others_could_use_is_refused(self):
        lock = self.path / renewal.LOCK
        with renewal.worker_lock(self.store):
            pass
        lock.chmod(0o666)
        self.refused('unsafe_lock', renewal.running, self.store)
        lock.chmod(0o600)
        os.link(lock, self.path / 'second-name')
        self.refused('unsafe_lock', renewal.running, self.store)
        (self.path / 'second-name').unlink()
        with patch.object(renewal.os, 'getuid', return_value=os.getuid() + 1):
            self.refused('unsafe_lock', renewal.running, self.store)
        lock.unlink()
        os.mkfifo(lock, 0o600)
        self.refused('unsafe_lock', renewal.running, self.store)
        lock.unlink()
        self.assertFalse(renewal.running(self.store))

    def test_the_vault_lock_waits_then_refuses_and_is_always_let_go(self):
        with app.Store(self.path) as other:
            clock = [0.0]

            def sleep(seconds):
                clock[0] += seconds
                if clock[0] > 5:
                    held.__exit__(None, None, None)
            for patience, gets_it in ((2, False), (40, True)):
                clock[0] = 0.0
                held = renewal.vault_lock(other)
                held.__enter__()
                with patch.object(renewal.time, 'monotonic', side_effect=lambda: clock[0]), \
                     patch.object(renewal.time, 'sleep', side_effect=sleep):
                    if gets_it:
                        with renewal.vault_lock(self.store, timeout=patience):
                            self.refused('vault_busy', renewal.vault_lock(other).__enter__)
                    else:
                        self.refused('vault_busy', renewal.vault_lock(self.store, timeout=patience).__enter__)
                        self.assertAlmostEqual(clock[0], patience)
                        held.__exit__(None, None, None)
            with self.assertRaises(KeyError), renewal.vault_lock(self.store):
                raise KeyError()
            with renewal.vault_lock(other):
                pass

    def test_a_stop_that_is_not_finished_says_so_and_stays_asked_for(self):
        with app.Store(self.path) as other, renewal.worker_lock(other):
            self.refused('stop_pending', renewal.stop, self.store, timeout=0)
        self.assertTrue(renewal.explicitly_stopped(self.store))


class StartTests(Base):
    """The worker gets the key through a pipe, or does not run at all."""

    def setUp(self):
        super().setUp()
        self.put(saved={'codex-1': test_auth_renewal.record(self.auth, self.entry)})
        self.real, self.processes = subprocess.Popen, []

    def start(self, script):
        """The real start(), with a small script in the worker's place."""
        def popen(command, **kwargs):
            self.command, self.environment = command, kwargs['env']
            key, ready = command[-2:]
            proc = self.real([command[0], '-c', 'import os, sys, time\nkey, ready = map(int, sys.argv[1:])\n' + script, key, ready], **kwargs)
            self.processes.append(proc)
            return proc
        before = len(os.listdir('/proc/self/fd'))
        try:
            with patch.object(renewal.subprocess, 'Popen', side_effect=popen):
                return renewal.start(self.store, self.path, key=KEY)
        finally:
            self.assertEqual(len(os.listdir('/proc/self/fd')), before)
            self.assertIsNotNone(self.processes[-1].poll())  # Never left behind.

    def test_the_key_travels_only_through_the_pipe(self):
        seen = self.path.parent / 'seen'
        self.start(f'data = os.read(key, 100)\nopen({str(seen)!r}, "wb").write(data + b"|" + os.read(key, 100))\nos.write(ready, b"1")')
        self.assertEqual(seen.read_bytes(), KEY + b'|')  # Then the pipe is closed.
        self.assertNotIn(KEY.decode(), ' '.join(self.command) + ' '.join(self.environment.values()))

    def test_a_worker_that_does_not_come_up_is_an_error_and_is_ended(self):
        for script in ('os._exit(1)', 'os.read(key, 100)\nos.write(ready, b"0")\ntime.sleep(60)'):
            with self.subTest(script):
                self.refused('worker_start', self.start, script)
        with patch.object(renewal.select, 'select', return_value=([], [], [])):
            self.refused('worker_start', self.start, 'time.sleep(60)')

    def test_the_wrong_key_starts_nothing(self):
        with patch.object(renewal.subprocess, 'Popen') as popen, self.assertRaises(live.LiveError):
            renewal.start(self.store, self.path, key=b'x' * 32)
        popen.assert_not_called()

    def test_the_worker_waits_out_a_busy_vault_and_ends_when_nothing_is_left(self):
        done = {'accounts': [{'state': 'suspended'}, {'state': 'needs_enrollment'}]}
        for outcomes, error in (([live.LiveError('vault_busy', 'x'), {'accounts': [{'state': 'ready'}]}, done], None),
                                ([live.LiveError('renewal_locked', 'x')], live.LiveError)):
            read, write = os.pipe()
            os.write(write, KEY)
            os.close(write)
            ready, ready_write = os.pipe()
            during = []

            def cycle(*_):
                during.append(self.store.read(renewal.STATUS)['running'])
                outcome = outcomes[len(during) - 1]
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome
            with patch.object(renewal, 'cycle', side_effect=cycle), patch.object(renewal.time, 'sleep') as sleep, \
                 patch.object(renewal.signal, 'signal'), patch.object(renewal.resource, 'setrlimit'), \
                 patch.object(renewal.ctypes, 'CDLL') as libc:
                libc.return_value.prctl.return_value = 0
                if error:
                    with self.assertRaises(error):
                        renewal.worker(self.path, read, ready_write)
                else:
                    self.assertEqual(renewal.worker(self.path, read, ready_write), 0)
                    self.assertEqual(sum(call.args[0] for call in sleep.call_args_list), 10)  # Two waits of five seconds.
            self.assertEqual(os.read(ready, 10), b'1')
            os.close(ready)
            self.assertEqual(during, [True] * len(outcomes))
            self.assertFalse(self.store.read(renewal.STATUS)['running'])  # Never left saying it runs.
            self.assertFalse(renewal.running(self.store))

    def test_a_worker_without_a_whole_key_or_memory_protection_does_nothing(self):
        for key, protected in ((b'short', 0), (KEY + b'!', 0), (KEY, -1)):
            read, write = os.pipe()
            os.write(write, key)
            os.close(write)
            with patch.object(renewal.ctypes, 'CDLL') as libc, patch.object(renewal.resource, 'setrlimit'), \
                 patch.object(renewal, 'cycle', side_effect=AssertionError('ran')):
                libc.return_value.prctl.return_value = protected
                self.assertEqual(renewal.worker(self.path, read, -1), 1)
            if protected:
                os.close(read)


if __name__ == '__main__':
    unittest.main()
