"""How a switch protects Claude Code's own login files. Fake files only, no network."""
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import auth_renewal as renewal
import claude_switch as switch
import claude_usage as app
import live_usage as live
import saved_refresh
import test_saved_data
import test_switch
import vault_password
from test_switch import EMAIL, KEY, SALT, TOKEN, profile


class Base(unittest.TestCase):
    save_vault = test_switch.SwitchTests.save_vault
    enrolled_claude = test_switch.SwitchTests.enrolled_claude

    def setUp(self):
        test_switch.setUpModule()
        self.addCleanup(test_switch.tearDownModule)
        test_switch.SwitchTests.setUp(self)

    def switch(self, **kwargs):
        return switch.switch(self.store, self.accounts, **{'selector': EMAIL, 'plan': 'max_20x', **kwargs})

    def files(self):
        return self.creds.read_bytes(), self.meta.read_bytes()

    def refused(self, **kwargs):
        with self.assertRaises(live.LiveError) as caught:
            self.switch(**kwargs)
        self.assertNotIn('FAKE-', str(caught.exception))
        return str(caught.exception)

    def token(self):
        return json.loads(self.creds.read_text())['claudeAiOauth']['accessToken']


class PathTests(unittest.TestCase):
    def test_follows_claude_codes_own_folder_settings(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for env, expected in (
                    ({}, (root / '.claude/.credentials.json', root / '.claude.json')),
                    ({'CLAUDE_CONFIG_DIR': str(root / 'other')}, (root / 'other/.credentials.json', root / 'other/.claude.json')),
                    ({'CLAUDE_SECURESTORAGE_CONFIG_DIR': str(root / 'safe')}, (root / 'safe/.credentials.json', root / '.claude.json')),
                    ({'CLAUDE_CONFIG_DIR': str(root / 'other'), 'CLAUDE_SECURESTORAGE_CONFIG_DIR': str(root / 'safe')},
                     (root / 'safe/.credentials.json', root / 'other/.claude.json'))):
                with self.subTest(env=sorted(env)), patch.dict(os.environ, {'HOME': str(root), **env}, clear=True):
                    self.assertEqual(switch.paths(), expected)
            (root / '.claude').mkdir()
            (root / '.claude/.config.json').write_text('{}')
            with patch.dict(os.environ, {'HOME': str(root)}, clear=True), self.assertRaises(live.LiveError):
                switch.paths()


class FileProtectionTests(Base):
    def test_unsafe_login_files_are_refused_untouched(self):
        def other_owner(real=os.fstat):
            def fstat(fd):
                info = real(fd)
                if os.path.realpath(f'/proc/self/fd/{fd}') != str(self.creds.resolve()):
                    return info
                return os.stat_result([*info[:4], info.st_uid + 1, *info[5:]])
            return patch.object(switch.os, 'fstat', fstat)
        link = self.root / 'second-name'
        before = self.files()
        os.link(self.creds, link)
        self.assertIn('without links', self.refused())
        link.unlink()
        self.creds.chmod(0o640)
        self.assertIn('0600', self.refused())
        self.creds.chmod(0o600)
        with other_owner():
            self.assertIn('owned', self.refused())
        self.assertEqual(self.files(), before)
        self.assertTrue(self.switch()['changed'])

    def test_a_change_by_claude_code_at_any_moment_is_never_overwritten(self):
        # Claude Code writes just before our temporary file, or just before it is put in place.
        for name, moment in (('before writing', 1), ('before replacing', 2)):
            for target in ('creds', 'meta'):
                with self.subTest(name, target=target):
                    self.creds.write_bytes(self.original_creds)
                    self.meta.write_bytes(self.original_meta)
                    path = getattr(self, target)
                    original, written = switch.JsonFile.read, path.read_bytes().replace(b'\n}\n', b',\n "new":1}\n')
                    writing, calls = [], []

                    def read(file):
                        if file.path == path and writing:
                            calls.append(1)
                            if len(calls) == moment:
                                path.write_bytes(written)
                        return original(file)
                    real_write = switch.JsonFile.write

                    def write(file, *args):
                        if file.path == path:
                            writing.append(1)
                        return real_write(file, *args)
                    with patch.object(switch.JsonFile, 'read', read), patch.object(switch.JsonFile, 'write', write):
                        self.assertIn('changed concurrently', self.refused())
                    self.assertEqual(path.read_bytes(), written)
                    self.assertEqual(self.token(), 'FAKE-OLD-ACCESS')
                    self.assertEqual([p.name for p in self.directory.iterdir() if 'cc-usage' in p.name], [])

    def test_locks_that_were_lost_or_held_too_long_stop_the_write(self):
        before = self.files()
        real = switch.apply

        def replaced(*args):
            os.rename(self.directory / '.storage-write.lock', self.directory / 'taken')
            os.mkdir(self.directory / '.storage-write.lock')
            return real(*args)
        with patch.object(switch, 'apply', replaced):
            self.assertIn('lock', self.refused())
        self.assertEqual(self.files(), before)
        # The lock now in place belongs to somebody else and stays.
        self.assertTrue((self.directory / '.storage-write.lock').is_dir())
        (self.directory / '.storage-write.lock').rmdir()

        def slow(*args):
            now = switch.time.monotonic()
            with patch.object(switch.time, 'monotonic', return_value=now + 5):
                return real(*args)
        with patch.object(switch, 'apply', slow):
            self.assertIn('held too long', self.refused())
        self.assertEqual(self.files(), before)

    def test_a_lock_lost_at_the_last_moment_still_stops_the_write(self):
        before, real, lock = self.files(), os.fsync, self.directory / '.storage-write.lock'

        def fsync(fd):
            real(fd)
            if '.cc-usage-' in os.readlink(f'/proc/self/fd/{fd}') and not (self.directory / 'taken').exists():
                lock.rename(self.directory / 'taken')  # Our new file is ready, not yet in place.
                lock.mkdir()
        with patch.object(switch.os, 'fsync', fsync):
            self.assertIn('lock changed', self.refused())
        self.assertEqual(self.files(), before)

    def test_new_login_files_are_on_the_disk_before_they_replace_the_old_ones(self):
        with test_saved_data.disk_order() as order:
            self.switch()
        for path in (self.creds, self.meta):
            place = order.index(('replace', str(path)))
            temp, size = order[place - 1][1:]
            self.assertIn('.cc-usage-', temp)
            self.assertEqual((order[place - 1][0], size), ('flush', path.stat().st_size))
            self.assertEqual(order[place + 1][:2], ('flush', str(path.parent)))

    def test_a_folder_owned_by_somebody_else_is_refused(self):
        before, real = self.files(), os.fstat

        def fstat(fd):
            info = real(fd)
            if os.path.realpath(f'/proc/self/fd/{fd}') != str(self.directory.resolve()):
                return info
            return os.stat_result([*info[:4], info.st_uid + 1, *info[5:]])
        with patch.object(switch.os, 'fstat', fstat):
            self.assertIn('not owned by you', self.refused())
        self.assertEqual(self.files(), before)

    def test_message_says_who_keeps_each_login_signed_in(self):
        self.assertIn('cannot renew itself: it lasts 59m', self.switch()['message'])
        self.creds.write_bytes(self.original_creds)
        self.enrolled_claude()
        calls = []

        def busy(store, key, *, force=False):
            calls.append(1)
            if len(calls) == 2:  # After the switch.
                raise live.LiveError('vault_busy', 'x')
        with patch('cli_ownership.sync', side_effect=busy):
            self.assertIn('will take back the previous login', self.switch()['message'])
        self.assertEqual(self.token(), TOKEN)

    def test_a_best_choice_that_ran_out_during_the_checks_is_not_installed(self):
        now, clock = switch.time.time(), [0]
        self.accounts = self.accounts[:1]
        before = self.files()

        def report(accounts, *_):
            clock[0] = 3590  # Seconds the checks took; its access lasts an hour.
            import datetime as dt
            week = {'utilization': 5, 'resets_at': dt.datetime.fromtimestamp(now + 90000, dt.timezone.utc).isoformat()}
            return {'accounts': [{**accounts[0], 'provider': 'claude', 'status': 'live', 'live': True,
                                  'usage': {'five_hour': None, 'seven_day': week}}]}
        with patch.object(app, 'concurrent_report', side_effect=report), \
             patch.object(switch.time, 'time', side_effect=lambda: now + clock[0]):
            self.assertIn('Cannot verify a switchable', self.refused(selector=None, automatic=True))
        self.assertEqual(self.files(), before)

    def test_switch_refuses_while_another_command_holds_the_vault_and_releases_it_after(self):
        import fcntl
        with app.Store(self.store.path) as other:
            fcntl.flock(other.fd, fcntl.LOCK_EX)
            before = self.files()
            self.assertIn('Another capture/switch', self.refused())
            self.assertEqual(self.files(), before)
            fcntl.flock(other.fd, fcntl.LOCK_UN)
            self.assertTrue(self.switch()['changed'])
            fcntl.flock(other.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_panel_that_is_still_unlocked_may_switch(self):
        self.assertTrue(self.switch(authorize=lambda: True)['changed'])
        self.assertEqual(self.token(), TOKEN)

    def test_login_that_a_switch_could_not_change_is_refused(self):
        def edit(path, **fields):
            path.write_text(json.dumps({**json.loads(path.read_text()), **fields}))
        for name, path, fields in (('gateway', self.creds, {'enterpriseGateway': {'url': 'https://example.test'}}),
                                   ('console key', self.meta, {'primaryApiKey': 'FAKE-CONSOLE-KEY'}),
                                   ('no login', self.creds, {'claudeAiOauth': None}),
                                   ('no account', self.meta, {'oauthAccount': None})):
            with self.subTest(name):
                self.creds.write_bytes(self.original_creds)
                self.meta.write_bytes(self.original_meta)
                edit(path, **fields)
                before = self.files()
                self.refused()
                self.assertEqual(self.files(), before)
                self.assertFalse((self.store.path / switch.BACKUP).exists())

    def test_rollback_that_cannot_finish_says_where_the_old_login_is(self):
        real = switch.JsonFile.write

        def write(file, *args):
            if file.path == self.meta or json.loads(self.creds.read_text())['claudeAiOauth']['accessToken'] == TOKEN:
                raise OSError('fake disk full')
            return real(file, *args)
        with patch.object(switch.JsonFile, 'write', write):
            self.assertIn('--undo-switch', self.refused())
        # And that advice works.
        self.assertTrue(switch.switch(self.store, self.accounts, undo=True)['changed'])
        self.assertEqual(self.files()[0], self.original_creds.replace(
            json.dumps(self.original_oauth, indent=2).encode(), json.dumps(self.original_oauth).encode()))


class UndoTests(Base):
    def undo(self, **kwargs):
        return switch.switch(self.store, self.accounts, undo=True, **kwargs)

    def backup(self, **fields):
        value = {'paths': [str(self.creds), str(self.meta)], 'installed_token': 'FAKE-OLD-ACCESS',
                 'claudeAiOauth': self.original_oauth, 'oauthAccount': self.old_account, **fields}
        self.store.write(switch.BACKUP, live.encrypt_vault(value, KEY, SALT), replace=True)

    def test_undo_record_that_is_missing_damaged_or_for_other_files_changes_nothing(self):
        before = self.files()

        def check():
            with self.assertRaises(live.LiveError) as caught:
                self.undo()
            self.assertEqual(self.files(), before)
            return str(caught.exception)
        self.assertIn('No readable', check())
        self.backup(paths=['/another/.credentials.json', str(self.meta)])
        self.assertIn('different Claude configuration', check())
        for fields in ({'claudeAiOauth': None}, {'oauthAccount': []}):
            self.backup(**fields)
            self.assertIn('No readable', check())
        self.store.write(switch.BACKUP, live.encrypt_vault({}, b'x' * 32, SALT), replace=True)
        self.assertIn('No readable', check())

    def held(self, **fields):
        """max-1's login is renewed by QuotaHop, and is the one the undo record names."""
        oauth = self.enrolled_claude()
        self.backup(claudeAiOauth=oauth, **fields)
        return oauth

    def test_undo_returns_to_a_login_quotahop_renews_again(self):
        oauth = self.held()
        result = self.undo()
        self.assertTrue(result['changed'])
        self.assertEqual(result['account_id'], 'max-1')
        self.assertIn('Restored', result['message'])
        self.assertEqual(json.loads(self.creds.read_text())['claudeAiOauth'], oauth)
        self.assertEqual(renewal.records(self.store, KEY)['max-1']['state'], 'cli_owned')
        # The login it replaced is saved nowhere else, so its record stays.
        record = vault_password.backup_value(self.store.read(switch.BACKUP), KEY)
        self.assertEqual(record['claudeAiOauth'], self.original_oauth)

    def test_undo_after_a_renewal_uses_the_new_copy_not_the_dead_one(self):
        live_copy = self.enrolled_claude()
        old = {**live_copy, 'accessToken': 'FAKE-DEAD-ACCESS', 'refreshToken': 'FAKE-DEAD-REFRESH'}
        ids = profile()
        for name, fields in {'row noted at the switch': {'account_id': 'max-1'},
                             'same account and organisation': {'oauthAccount': {
                                 'accountUuid': ids['account']['uuid'], 'organizationUuid': ids['organization']['uuid']}}}.items():
            with self.subTest(name):
                self.creds.write_bytes(self.original_creds)
                self.meta.write_bytes(self.original_meta)
                saved = renewal.records(self.store, KEY)
                saved['max-1'].update(state='ready', ownership='private')
                saved['max-1']['entry']['claude_identity'] = saved_refresh.binding(
                    {'accountUuid': ids['account']['uuid'], 'organizationUuid': ids['organization']['uuid']})
                self.store.write(renewal.REGISTRY, renewal.seal(saved, KEY), replace=True)
                self.backup(claudeAiOauth=old, **fields)
                self.assertTrue(self.undo()['changed'])
                self.assertEqual(self.token(), live_copy['accessToken'])

    def test_undo_to_a_held_login_refuses_after_another_sign_in_and_previews(self):
        self.held(installed_token='FAKE-SOMETHING-ELSE')
        before = self.files()
        with self.assertRaises(live.LiveError) as caught:
            self.undo()
        self.assertIn('changed since the switch', str(caught.exception))
        self.held()
        self.assertFalse(self.undo(dry_run=True)['changed'])
        self.assertEqual(self.files(), before)
        self.assertTrue((self.store.path / switch.BACKUP).exists())
        self.assertEqual(renewal.records(self.store, KEY)['max-1']['state'], 'ready')

    def state(self, **fields):
        saved = renewal.records(self.store, KEY)
        saved['max-1'].update(fields)
        self.store.write(renewal.REGISTRY, renewal.seal(saved, KEY), replace=True)

    def refused_undo(self):
        before, record = self.files(), self.store.read(switch.BACKUP)
        with self.assertRaises(live.LiveError) as caught:
            self.undo()
        self.assertEqual(self.files(), before)
        self.assertEqual(self.store.read(switch.BACKUP), record)
        self.assertNotIn('FAKE-', str(caught.exception))
        return str(caught.exception)

    def test_undo_never_installs_a_login_that_stopped_renewing(self):
        self.held(account_id='max-1')
        self.state(state='in_flight')
        self.assertIn('in a minute', self.refused_undo())
        self.state(state='suspended', reason='refresh_refused')
        self.assertIn('--reauth', self.refused_undo())

    def test_undo_waits_for_a_login_whose_access_has_run_out(self):
        self.held()
        with patch.object(switch.time, 'time', return_value=switch.time.time() + 30 * 86400):
            self.assertIn('--background start', self.refused_undo())

    def test_undo_after_forgetting_or_removing_the_row(self):
        oauth = self.held(account_id='max-1')
        renewal.forget_locked(self.store, KEY, 'max-1')
        # Never renewed since the switch: the copy in the record is still the live one.
        self.assertTrue(self.undo(dry_run=True)['account_name'])
        self.backup(claudeAiOauth={**oauth, 'accessToken': 'FAKE-DEAD-ACCESS'}, account_id='max-1')
        self.assertIn('no longer holds', self.refused_undo())

    def test_undo_never_copies_a_login_the_renewal_records_still_hold(self):
        # The row is gone from the list, but its grant is not yet: two owners would sign it out.
        self.held(account_id='max-1')
        self.accounts = self.accounts[1:]
        self.assertIn('maintained by QuotaHop again', self.refused_undo())

    def test_undo_after_removing_the_row_works_until_its_login_was_due_for_renewal(self):
        oauth = self.held(account_id='row-that-is-gone')
        renewal.forget_locked(self.store, KEY, 'max-1')
        now = switch.time.time()
        # QuotaHop renews five minutes before the end, so after that the copy may be dead.
        for left in (299, -60):
            self.backup(claudeAiOauth={**oauth, 'expiresAt': int((now + left) * 1000)}, account_id='row-that-is-gone')
            self.assertIn('no longer holds', self.refused_undo())
        self.backup(claudeAiOauth={**oauth, 'expiresAt': None}, account_id='row-that-is-gone')
        self.assertIn('no longer holds', self.refused_undo())
        oauth['expiresAt'] = int((now + 330) * 1000)  # Just before it is due.
        self.backup(claudeAiOauth=oauth, account_id='row-that-is-gone')
        self.assertTrue(self.undo()['changed'])
        self.assertEqual(json.loads(self.creds.read_text())['claudeAiOauth'], oauth)

    def test_undo_never_installs_an_ended_login_that_cannot_renew(self):
        ended, later = 1000, int((switch.time.time() + 3600) * 1000)
        login = {k: v for k, v in self.original_oauth.items() if k not in ('refreshToken', 'refreshTokenExpiresAt')}
        for fields in ({'expiresAt': ended}, {'expiresAt': ended, 'refreshToken': 'FAKE-R', 'refreshTokenExpiresAt': ended}):
            with self.subTest(refused=sorted(fields)):
                self.backup(claudeAiOauth={**login, **fields})
                self.assertIn('has ended', self.refused_undo())
        # Still valid, renewable by Claude Code, or with no known end: undo as before.
        for fields in ({'expiresAt': later}, {'expiresAt': ended, 'refreshToken': 'FAKE-R'}, {},
                       {'expiresAt': ended, 'refreshToken': 'FAKE-R', 'refreshTokenExpiresAt': later}):
            with self.subTest(allowed=sorted(fields)):
                self.creds.write_bytes(self.original_creds)
                self.meta.write_bytes(self.original_meta)
                self.backup(claudeAiOauth={**{k: v for k, v in login.items() if k != 'expiresAt'}, **fields})
                self.assertTrue(self.undo()['changed'])

    def test_undo_accepts_a_login_whose_renewal_is_paused_or_retrying(self):
        for fields in ({'blocked': 'network_unavailable'}, {'retry': {'count': 1, 'since': 1, 'code': 'error'}}):
            with self.subTest(sorted(fields)):
                self.creds.write_bytes(self.original_creds)
                self.meta.write_bytes(self.original_meta)
                self.held(account_id='max-1')
                self.state(**fields)
                self.assertTrue(self.undo()['changed'])

    def test_undo_dry_run_keeps_the_record(self):
        self.switch()
        before = self.files()
        self.assertFalse(self.undo(dry_run=True)['changed'])
        self.assertEqual(self.files(), before)
        self.assertTrue(self.undo()['changed'])
        self.assertEqual(self.token(), 'FAKE-OLD-ACCESS')
        self.assertFalse((self.store.path / switch.BACKUP).exists())


class RefreshTests(Base):
    bound_entry = test_switch.SwitchTests.bound_entry
    fresh_entry = test_switch.SwitchTests.fresh_entry

    def test_refresh_leaves_a_login_about_to_end_and_a_busy_vault_alone(self):
        import fcntl
        self.bound_entry()
        self.entry['expires_at'] = 1  # Any copy would be newer.
        self.save_vault()
        before = self.store.read('vault.json')
        ending = {**self.fresh_entry(), 'expires_at': switch.time.time() + 30}
        with patch.object(live, 'read_access_token', return_value=ending):
            notes = saved_refresh.refresh(self.store, self.accounts[:1])[1]
        self.assertEqual([n.get('code') for n in notes], ['not_fresh'])
        self.assertEqual(self.store.read('vault.json'), before)
        with app.Store(self.store.path) as other:
            fcntl.flock(other.fd, fcntl.LOCK_EX)
            with self.assertRaises(live.LiveError) as caught:
                saved_refresh.refresh(self.store, self.accounts[:1])
        self.assertEqual(caught.exception.code, 'vault_busy')
        with patch.object(live, 'read_access_token', return_value=self.fresh_entry()):
            saved_refresh.refresh(self.store, self.accounts[:1])
        self.assertNotEqual(self.store.read('vault.json'), before)


class TargetTests(Base):
    def test_profile_without_a_full_identity_is_refused(self):
        before = self.files()
        good = profile()
        for name, answer in {'no account': {**good, 'account': None}, 'no organisation': {**good, 'organization': None},
                             'bad account id': {**good, 'account': {**good['account'], 'uuid': 'x'}},
                             'bad organisation id': {**good, 'organization': {**good['organization'], 'uuid': None}},
                             'login token echoed': {**good, 'note': TOKEN},
                             'secret in the answer': {**good, 'api_key': 'x'}}.items():
            with self.subTest(name):
                self.network.return_value = answer
                with self.assertRaises((live.LiveError, app.UsageError)) as caught:
                    self.switch()
                self.assertNotIn(TOKEN, str(caught.exception))
                self.assertEqual(self.files(), before)

    def test_only_claude_rows_with_a_usable_login_are_selected(self):
        import time
        ok = {'access_token': TOKEN, 'expires_at': time.time() + 3600}
        select = lambda entry, plan='max_20x': switch.select([{'id': 'x', 'name': EMAIL, 'plan': plan}], {'x': entry} if entry else {}, 'x', None)
        self.assertEqual(select(ok)[1], ok)
        for entry, plan in ((ok, 'codex'), (ok, 'muse_code'), (None, 'max_20x'), ({**ok, 'provider': 'codex'}, 'max_20x')):
            with self.subTest(plan=plan, entry=entry), self.assertRaises(live.LiveError):
                select(entry, plan)
        with patch.object(switch.time, 'time', return_value=1000):
            with self.assertRaises(live.LiveError):
                select({**ok, 'expires_at': 1060})
            select({**ok, 'expires_at': 1061})


if __name__ == '__main__':
    unittest.main()
