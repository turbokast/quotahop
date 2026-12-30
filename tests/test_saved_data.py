"""Data saved by QuotaHop's first release (50813f2) must open in every later one.

data/first-release.json was written by that release's own code, with fake logins
and the fake password below. Never regenerate it with current code: a change to
the cipher, key derivation or record format that locks people out of their
saved logins must fail here.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import auth_renewal as renewal
import claude_switch as switch
import claude_usage as app
import live_usage as live
import vault_password

PASSWORD = b'an-old-fake-passphrase'
FILES = json.loads((Path(__file__).parent / 'data/first-release.json').read_text())
EMAIL = 'person@example.test'


@contextmanager
def disk_order():
    """What is flushed to the disk and what is put in place, in order."""
    order, flush, replace = [], os.fsync, os.replace

    def fsync(fd):
        order.append(('flush', os.readlink(f'/proc/self/fd/{fd}'), os.fstat(fd).st_size))
        flush(fd)

    def put(source, target, *, src_dir_fd, dst_dir_fd):
        order.append(('replace', os.path.join(os.readlink(f'/proc/self/fd/{dst_dir_fd}'), target)))
        replace(source, target, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
    with patch.object(os, 'fsync', fsync), patch.object(os, 'replace', put):
        yield order


class FirstReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / 'data'
        self.store = app.Store(self.path, create=True, maintenance=True)
        self.addCleanup(self.store.__exit__)
        for name, value in FILES.items():
            self.store.write(name, value)
        absent = self.root / 'no-claude-login'
        for target, kwargs in (('vault_cache.get', {'return_value': None}), ('vault_cache.put', {'return_value': True}),
                               ('vault_cache.clear', {'return_value': True}), ('login_keyring.enabled', {'return_value': False}),
                               ('desktop_notify.send', {}), ('auth_renewal.check_network', {}),
                               ('auth_renewal.perform', {'side_effect': AssertionError('provider contacted')}),
                               ('claude_switch.paths', {'return_value': (absent / '.credentials.json', absent / '.claude.json')})):
            patcher = patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def check(self, password):
        """Every login, grant and undo field is there. Returns the key."""
        entries, key, _ = live.unlock_vault(self.store.read('vault.json'), password)
        self.assertEqual({k: v.get('identity') for k, v in entries.items()},
                         {'max-1': {'email': EMAIL}, 'team-1': None, 'codex-1': {'email': EMAIL}})
        self.assertEqual(entries['max-1']['access_token'], 'FAKE-V1-CLAUDE-ACCESS')
        self.assertEqual(entries['team-1'], {'access_token': 'FAKE-V1-TEAM-ACCESS', 'expires_at': 4102444800})
        self.assertEqual(entries['codex-1']['account_id'], 'fake-workspace')
        grants = renewal.records(self.store, key)
        self.assertEqual(grants['max-1']['auth']['claudeAiOauth']['refreshToken'], 'FAKE-V1-CLAUDE-REFRESH')
        self.assertEqual(grants['codex-1']['auth']['tokens']['refresh_token'], 'FAKE-V1-CODEX-REFRESH')
        undo = vault_password.backup_value(self.store.read(switch.BACKUP), key)
        self.assertEqual(undo['claudeAiOauth']['refreshToken'], 'FAKE-V1-UNDO-REFRESH')
        return key

    def test_vault_renewal_grants_and_undo_record_open(self):
        self.assertEqual(len(app.validate_accounts(self.store.read('accounts.json'))), 3)
        self.check(PASSWORD)
        with self.assertRaises(live.LiveError):
            live.unlock_vault(self.store.read('vault.json'), PASSWORD + b'!')

    def test_renewal_worker_takes_the_grants_over_without_losing_one(self):
        key = self.check(PASSWORD)
        result = renewal.cycle(self.store, key)
        states = {row['id']: row['state'] for row in result['accounts']}
        # Claude Code may still hold a Claude grant this old: held, never renewed blind.
        self.assertEqual(states, {'max-1': 'legacy_hold', 'team-1': 'needs_enrollment', 'codex-1': 'ready'})
        self.check(PASSWORD)

    def test_password_change_carries_everything_over(self):
        new = b'a-new-fake-passphrase'
        with patch.object(live, 'passphrase', side_effect=[PASSWORD, new]):
            vault_password.change(self.store, self.path)
        self.check(new)

    def test_removing_a_subscription_deletes_its_login_and_its_renewal_grant(self):
        key = self.check(PASSWORD)
        self.store.write('codex-1.json', {'any': 'snapshot'})
        with patch.object(live, 'passphrase', return_value=PASSWORD):
            live.remove_account(self.store, 'codex-1')
        self.assertEqual(set(live.unlock_vault(self.store.read('vault.json'), None, key=key)[0]), {'max-1', 'team-1'})
        self.assertEqual(set(renewal.records(self.store, key)), {'max-1'})
        self.assertEqual([a['id'] for a in self.store.read('accounts.json')['accounts']], ['max-1', 'team-1'])
        self.assertFalse((self.path / 'codex-1.json').exists())

    def test_lock_that_cannot_clear_the_saved_unlock_says_so(self):
        with patch('vault_cache.clear', return_value=False), self.assertRaises(live.LiveError) as caught:
            live.lock_vault(self.store)
        self.assertEqual(caught.exception.code, 'cache_unavailable')

    def test_capture_waits_its_turn_while_another_command_changes_the_vault(self):
        import fcntl
        before = (self.path / 'vault.json').read_bytes()
        with app.Store(self.path) as other, patch.object(live, 'read_access_token', side_effect=AssertionError('read')):
            fcntl.flock(other.fd, fcntl.LOCK_EX)
            with self.assertRaises(live.LiveError) as caught:
                live.capture(self.store, 'team-1', '/unused')
        self.assertEqual(caught.exception.code, 'vault_busy')
        self.assertEqual((self.path / 'vault.json').read_bytes(), before)


class StoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'data'
        with app.Store(self.path, create=True) as store:
            store.write('accounts.json', {'accounts': []})

    def test_folder_others_can_open_is_refused(self):
        for mode in (0o750, 0o701, 0o770):
            self.path.chmod(mode)
            with self.subTest(oct(mode)), self.assertRaises(app.UsageError):
                app.Store(self.path)
        self.path.chmod(0o700)
        with patch.object(app.os, 'getuid', return_value=app.os.getuid() + 1), self.assertRaises(app.UsageError):
            app.Store(self.path)

    def test_only_plain_file_names_inside_the_folder_are_reached(self):
        outside = self.path.parent / 'outside.json'
        outside.write_text('{}')
        with app.Store(self.path) as store:
            for name in ('../outside.json', str(outside), 'Vault.json', 'vault.json.bak', '.json'):
                for operation in (store.read, store.delete, lambda n: store.write(n, {}, replace=True)):
                    with self.subTest(name), self.assertRaises(app.UsageError):
                        operation(name)
        self.assertEqual(outside.read_text(), '{}')

    def test_a_saved_file_is_whole_on_the_disk_before_it_replaces_the_old_one(self):
        # Otherwise a power cut can leave an empty file where the only login was.
        with app.Store(self.path) as store:
            with disk_order() as order:
                store.write('accounts.json', {'accounts': ['x' * 5000]}, replace=True)
            (_, temp, size), placed, folder = order
            self.assertIn('/.tmp-', temp)
            self.assertEqual(size, (self.path / 'accounts.json').stat().st_size)
            self.assertEqual((placed, folder[:2]), (('replace', str(self.path / 'accounts.json')), ('flush', str(self.path))))
            with disk_order() as order:
                store.delete('accounts.json')
            self.assertEqual([step[:2] for step in order], [('flush', str(self.path))])

    def test_a_write_that_fails_keeps_the_old_file_and_leaves_no_copy(self):
        with app.Store(self.path) as store:
            with patch.object(app.os, 'fsync', side_effect=OSError('fake disk full')), self.assertRaises(OSError):
                store.write('accounts.json', {'accounts': ['new']}, replace=True)
            with self.assertRaises(FileExistsError):
                store.write('accounts.json', {'accounts': ['new']})
            self.assertEqual(store.read('accounts.json'), {'accounts': []})
        self.assertEqual([p.name for p in self.path.iterdir()], ['accounts.json'])

    def test_file_others_can_read_is_refused(self):
        with app.Store(self.path) as store:
            (self.path / 'accounts.json').chmod(0o640)
            with self.assertRaises(app.UsageError):
                store.read('accounts.json')

    def test_account_list_refuses_anything_but_labels(self):
        row = {'id': 'max-1', 'name': 'Max', 'plan': 'max_20x'}
        muse = {'id': 'muse-1', 'name': 'Muse', 'plan': 'muse_code', 'source': 'cli_current'}
        app.validate_accounts({'accounts': [row, muse]})
        for bad in ({'accounts': [row], 'vault': 1}, [row], {'accounts': {}}, {'accounts': ['max-1']},
                    {'accounts': [{**row, 'note': 'x'}]}, {'accounts': [{'id': 'max-1', 'name': 'Max'}]},
                    {'accounts': [{**row, 'id': 5}]}, {'accounts': [{**row, 'plan': ['max_20x']}]},
                    {'accounts': [{**row, 'source': 'cli_current'}]}, {'accounts': [{**muse, 'source': 'elsewhere'}]},
                    {'accounts': [muse, {**muse, 'id': 'muse-2'}]},
                    {'accounts': [{**row, 'id': f'max-{i}'} for i in range(101)]}):
            with self.subTest(str(bad)[:60]), self.assertRaises(app.UsageError):
                app.validate_accounts(bad)
        self.assertEqual(len(app.validate_accounts({'accounts': [{**row, 'id': f'max-{i}'} for i in range(100)]})), 100)


if __name__ == '__main__':
    unittest.main()
