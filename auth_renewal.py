"""Background renewal of subscription grants QuotaHop holds.

Grants come from independent enrollment, or are taken back from Claude Code
(see cli_ownership.py) so each Claude grant has exactly one renewal owner.
Reports never renew; an unlock restarts a stopped worker unless the user
explicitly stopped it. Switch undo records are never inputs to renewal.
"""
import base64
from contextlib import contextmanager
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import resource
import select
import signal
import socket
import stat
import subprocess
import sys
import time

import account_identity
import isolated_auth
import live_usage as live
import owned_codex
import owned_claude
import owned_muse

AAD = b'cc-usage-owned-auth-v1'
REGISTRY = 'renewal.json'
STATUS = 'renewal-status.json'
STATUS_REFRESH = 60  # seconds an unchanged status may age before its check time is rewritten
STOP = 'renewal-stop.json'
LOCK = 'renewal-lock.json'
BLOCKED_RETRY = 600
BLOCKED = {'unsupported_cli': 'The installed CLI is not one QuotaHop can renew with (an unverified build, or a wrapper script); renewal paused, grant intact.',
           'dependency_missing': 'Renewal tool missing (CLI or bubblewrap); renewal paused, grant intact.',
           'network_unavailable': 'Network was unreachable at renewal time, so nothing was sent; retrying every two minutes, grant intact.'}
NETWORK_RETRY = 120
SHORT_ACCESS = 600  # a renewal must give access for at least this many seconds
# A renewal that fails after it may have reached the provider is retried with
# the same grant on this schedule (about 4.6 hours in all), then given up.
# Replaying is safe: if the provider did rotate the grant and the reply was
# lost, the newer grant is lost anyway, so the old one either still works
# (healed) or is refused (no worse). Each attempt is recorded by fixed code.
RETRY_DELAYS = (120, 300, 900, 1800, 3600, 3600, 3600, 3600)
RETRY_CODES = {'auth_timeout', 'auth_rejected', 'auth_protocol', 'auth_expiry', 'interrupted',
               'previously_stopped', 'invalid_credentials', 'invalid_data', 'error'}
# Definitive stops: retrying the same grant cannot help.
STOP_REASONS = {'refresh_expired': "This login's sign-in period ended (renewal never extends it), so it cannot renew. Sign in again with --reauth EMAIL.",
                'refresh_refused': 'The provider refused the saved refresh token (revoked or used elsewhere), so this login cannot renew. Sign in again with --reauth EMAIL.',
                'account_mismatch': 'Renewal returned a different account or workspace, so nothing was published. Sign in again with --reauth EMAIL.',
                'vault_changed': "This account's saved login was replaced outside renewal, so renewal stopped to avoid overwriting it. Sign in again with --reauth EMAIL.",
                'retries_exhausted': 'Renewal failed on every automatic retry. Sign in again with --reauth EMAIL.'}
# Hosts the native CLI contacts during a renewal (token endpoint, then profile).
RENEWAL_HOSTS = {'claude': (('platform.claude.com', 443), ('api.anthropic.com', 443)),
                 'codex': (('auth.openai.com', 443),)}
NETWORK_TIMEOUT = 5
RESERVED = {'renewal', 'renewal-status', 'renewal-stop', 'renewal-lock'}
BACKENDS = {'codex': owned_codex, 'claude': owned_claude, 'muse_code': owned_muse}
ORIGINS = {'codex': 'isolated-codex-device-v1', 'claude': owned_claude.ORIGIN, 'muse_code': owned_muse.ORIGIN}
LIMITATIONS = {provider: 'Requires a fresh independent sign-in with --auth-enroll EMAIL; captured CLI grants are never renewed.' for provider in BACKENDS}
LIMITATIONS['muse_code'] = 'Independent sign-in and expiry tracking supported; Muse device-token renewal is unavailable. Re-enroll when expired.'


def check_network(provider):
    """Refuse a renewal before the native CLI starts if its hosts are unreachable.

    Only DNS resolution and a TCP connection are attempted; nothing is sent.
    A renewal whose request never left the machine is safe to retry, whereas
    a failure after sending must suspend (a lost reply can hide a rotation).
    This narrows that window to outages that begin mid-renewal.
    """
    for host, port in RENEWAL_HOSTS.get(provider, ()):
        try:
            socket.create_connection((host, port), timeout=NETWORK_TIMEOUT).close()
        except OSError:
            raise isolated_auth.PreflightError('network_unavailable', 'Renewal endpoint unreachable; nothing was sent.') from None


# Claude grants carry a fixed sign-in end (refreshTokenExpiresAt) that renewal
# never moves; warn this long before it so the user can sign in again in time.
SIGNIN_WARN = 3 * 86400


def signin_expiry(item):
    """Epoch seconds when the grant's sign-in ends, or None when unknown."""
    oauth = (item or {}).get('auth', {}).get('claudeAiOauth') if isinstance((item or {}).get('auth'), dict) else None
    value = oauth.get('refreshTokenExpiresAt') if isinstance(oauth, dict) else None
    if type(value) not in (int, float) or value <= 0:
        return None
    return value / 1000 if value > 1e11 else value


def notify_signin_ending(rows):
    if not rows:
        return
    import desktop_notify
    from claude_usage import duration
    parts = [f"{name} in {duration(max(0, ends - time.time()))}" + (' (Claude Code: use /login)' if cli else '')
             for name, ends, cli in sorted(rows)]
    desktop_notify.send('QuotaHop sign-in ending soon',
                        f"Sign-in ends for {', '.join(parts)}. Renewal cannot extend it; sign in again with: quotahop --reauth EMAIL")


def notify_suspended(names):
    if not names:
        return
    import desktop_notify
    desktop_notify.send('QuotaHop renewal stopped',
                        f"Renewal stopped for {', '.join(sorted(names))} and cannot recover on its own. "
                        "Sign in again with: quotahop --reauth EMAIL")


def retry_later(item, code, now):
    """Keep the grant and try it again later; give up after RETRY_DELAYS."""
    previous = item.get('retry') or {'count': 0, 'since': now}
    count = previous['count'] + 1
    item['retry'] = {'count': count, 'since': previous['since'], 'code': code if code in RETRY_CODES else 'error'}
    item.pop('blocked', None)
    if count > len(RETRY_DELAYS):
        item.update(state='suspended', reason='retries_exhausted')
    else:
        item.update(state='ready', next_at=now + RETRY_DELAYS[count - 1])
        item.pop('reason', None)


def stop_renewal(item, reason):
    item.update(state='suspended', reason=reason)
    item.pop('retry', None)


def last_minutes(state, expires_at, now):
    """A stopped login on its last minutes: fine for a report, never a login to suggest or pick."""
    return state == 'suspended' and expires_at is not None and expires_at < now + SHORT_ACCESS


def healthy(item):
    for field in ('retry', 'reason', 'blocked'):
        item.pop(field, None)


def provider_for(account):
    return 'codex' if account['plan'] == 'codex' else 'muse_code' if account['plan'] == 'muse_code' else 'claude'


def perform(account, auth=None):
    backend = BACKENDS[provider_for(account)]
    kwargs = {'account': account} if backend is owned_claude else {}
    return backend.perform(**kwargs) if auth is None else backend.perform(auth, **kwargs)



def seal(records, key):
    aes, _ = live.crypto()
    nonce = os.urandom(12)
    ciphertext = aes(key).encrypt(nonce, json.dumps(records, allow_nan=False).encode(), AAD)
    return {'version': 1, 'nonce': base64.b64encode(nonce).decode(), 'ciphertext': base64.b64encode(ciphertext).decode()}


def records(store, key):
    try:
        envelope = store.read(REGISTRY)
    except FileNotFoundError:
        return {}
    try:
        if set(envelope) != {'version', 'nonce', 'ciphertext'} or envelope['version'] != 1:
            raise ValueError()
        aes, _ = live.crypto()
        value = live.json_object(aes(key).decrypt(base64.b64decode(envelope['nonce'], validate=True),
                                                 base64.b64decode(envelope['ciphertext'], validate=True), AAD))
        for ident, item in value.items():
            if (not isinstance(item, dict) or item.get('origin') not in ORIGINS.values()
                    or item.get('state') not in ('ready', 'in_flight', 'suspended', 'reauth_required', 'cli_owned', 'legacy_hold')
                    or set(item) - {'origin', 'auth', 'entry', 'state', 'next_at', 'published', 'updated_at', 'ownership', 'blocked',
                                    'retry', 'reason', 'signin_warned'}
                    or not {'origin', 'auth', 'entry', 'state', 'next_at', 'published', 'updated_at'} <= set(item)):
                raise ValueError()
            provider = next(p for p, origin in ORIGINS.items() if origin == item['origin'])
            BACKENDS[provider].validate_auth(item['auth'])
            # Reuse the existing strict access-only schema validator.
            live.unlock_vault(live.encrypt_vault({ident: item['entry']}, key, b'0' * 16), None, key=key)
            if (type(item['next_at']) not in (int, float) or type(item['updated_at']) not in (int, float)
                    or not isinstance(item['published'], str) or len(item['published']) != 64):
                raise ValueError()
            if provider == 'codex':
                if (item['entry'].get('provider') != 'codex'
                        or item['entry']['access_token'] != item['auth']['tokens']['access_token']
                        or item['entry']['account_id'] != item['auth']['tokens']['account_id']):
                    raise ValueError()
            elif not BACKENDS[provider].matches(item['auth'], item['entry']):
                raise ValueError()
            if 'ownership' in item and item['ownership'] not in ('private', 'cli'):
                raise ValueError()
            if 'signin_warned' in item and type(item['signin_warned']) not in (int, float):
                raise ValueError()
            if 'blocked' in item and item['blocked'] not in BLOCKED:
                raise ValueError()
            if 'reason' in item and item['reason'] not in STOP_REASONS:
                raise ValueError()
            if 'retry' in item:
                retry = item['retry']
                if (not isinstance(retry, dict) or set(retry) != {'count', 'since', 'code'}
                        or type(retry['count']) is not int or retry['count'] < 1
                        or type(retry['since']) not in (int, float) or retry['code'] not in RETRY_CODES):
                    raise ValueError()
            if provider == 'claude':
                if item.get('ownership') == 'cli':
                    item['state'] = 'cli_owned'
                elif 'ownership' not in item and item['state'] == 'ready':
                    # Old versions exported access tokens without tracking use by
                    # live sessions. An absent current-file match proves nothing.
                    item['state'] = 'legacy_hold'
        return value
    except Exception:
        raise live.LiveError('renewal_locked', 'Cannot read encrypted renewal grants; no authentication attempted.') from None


@contextmanager
def vault_lock(store, *, timeout=0):
    end = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(store.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= end:
                raise live.LiveError('vault_busy', 'Another credential operation is active; try again shortly.') from None
            time.sleep(min(0.1, max(0, end - time.monotonic())))
    try:
        yield
    finally:
        fcntl.flock(store.fd, fcntl.LOCK_UN)


@contextmanager
def worker_lock(store):
    fd = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=store.fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600:
            raise live.LiveError('unsafe_lock', 'Renewal lock must be a private regular file.')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise live.LiveError('renewal_busy', 'Background renewal or enrollment is already running. Use --background stop first.') from None
        yield
    finally:
        os.close(fd)


def running(store):
    try:
        with worker_lock(store):
            return False
    except live.LiveError as exc:
        if exc.code == 'renewal_busy':
            return True
        raise


def maintainable(item):
    """Grants a worker can still act on, including ones cycle() recovers itself."""
    return (item['state'] in ('ready', 'in_flight', 'cli_owned', 'legacy_hold')
            # Older versions suspended without a reason; those get fresh retries.
            or item['state'] == 'suspended' and 'reason' not in item and 'retry' not in item)


def ensure_running(store, key):
    """Restart maintenance after a reboot whenever the vault is unlocked.

    The worker keeps the key only in memory, so a reboot stops it. Grants keep
    their 30-day refresh tokens, so expired access tokens recover once it runs.
    """
    try:
        if running(store) or explicitly_stopped(store) or not any(maintainable(i) for i in records(store, key).values()):
            return False
        start(store, store.path, key=key)
        return True
    except (live.LiveError, OSError, ValueError):
        return False


def unlock(store):
    try:
        envelope = store.read('vault.json')
    except FileNotFoundError:
        salt = os.urandom(16)
        key = live.vault_key(live.passphrase(confirm=True), salt)
        envelope = live.encrypt_vault({}, key, salt)
        store.write('vault.json', envelope)
        live.remember_unlock(store, envelope, key)
        return {}, key, salt
    return live.unlock_cached(store, envelope)


def choose(accounts, entries, selector, plan=None):
    import account_picker
    return account_picker.match(accounts, entries, selector, plan)


def digest(entry):
    return hashlib.sha256(entry.get('access_token', '').encode()).hexdigest()


def require_same(previous, fresh):
    old_email = account_identity.saved(previous).get('email')
    new_email = account_identity.saved(fresh).get('email')
    if (('access_token' in previous and previous.get('provider', 'claude') != fresh.get('provider', 'claude'))
            or (previous.get('claude_identity') and previous['claude_identity'] != fresh.get('claude_identity'))
            or (previous.get('account_id') and previous['account_id'] != fresh.get('account_id'))
            or (old_email and (not new_email or old_email.casefold() != new_email.casefold()))):
        raise live.LiveError('account_mismatch', 'Signed-in identity/workspace does not match this saved account; nothing replaced.')


def enrolled(store, key, ident):
    return ident in records(store, key)


def claude_handoff(store, key, ident, entry):
    """The full grant to install in Claude Code, or None. Caller holds the vault lock.

    Only grants QuotaHop currently owns can be handed over; a grant Claude
    Code holds is never exported twice. It returns via cli_ownership.
    """
    item = records(store, key).get(ident)
    if (not item or item['origin'] != owned_claude.ORIGIN
            or item['state'] not in ('ready', 'legacy_hold')
            or item.get('ownership') == 'cli'):
        return None
    if not owned_claude.matches(item['auth'], entry):
        raise live.LiveError('grant_changed', 'Saved access token differs from its independent grant; switch refused to avoid exporting an older token.')
    return dict(item['auth']['claudeAiOauth'])


def commit_claude_handoff(store, key, ident, entry):
    """Retire renewal durably BEFORE any CLI write. Failure never re-enables it."""
    saved = records(store, key)
    item = saved.get(ident)
    if item is None or item['origin'] != owned_claude.ORIGIN:
        return
    if not owned_claude.matches(item['auth'], entry):
        raise live.LiveError('grant_changed', 'Claude grant changed before handoff; no authentication changed.')
    item.update(state='cli_owned', ownership='cli')
    healthy(item)
    store.write(REGISTRY, seal(saved, key), replace=True)
    from claude_usage import validate_accounts
    write_status(store, key, validate_accounts(store.read('accounts.json')))


def write_status(store, key, accounts):
    """Publish the states as saved now, without waiting for the worker's next cycle."""
    store.write(STATUS, public_status(accounts, records(store, key), active=running(store)), replace=True)


def forget_locked(store, key, ident):
    saved = records(store, key)
    if ident in saved:
        del saved[ident]
        store.write(REGISTRY, seal(saved, key), replace=True)


def check_replaceable(store, key, account, replace):
    item = records(store, key).get(account['id'])
    if item is None:
        return
    if not replace:
        raise live.LiveError('already_enrolled', 'Already enrolled. To sign in again, use --reauth EMAIL.')
    if item['state'] == 'cli_owned':
        raise live.LiveError('cli_owned', 'Claude Code holds and renews this login right now. Switch Claude Code to another subscription first, then sign in again.')


def enroll(store, accounts, selector, plan=None, *, unlock_key=None, replace=False):
    from claude_usage import validate_accounts
    # One owner for every grant. Enrollment cannot race the background worker.
    with worker_lock(store):
        with vault_lock(store):
            entries, key, salt = (unlock(store) if unlock_key is None else
                                  live.unlock_vault(store.read('vault.json'), None, key=unlock_key))
            account = choose(accounts, entries, selector, plan)
            provider = provider_for(account)
            check_replaceable(store, key, account, replace)
            replaced = records(store, key).get(account['id'])
            previous = entries.get(account['id'], {})
            # Enrollment establishes a NEW independent grant, so an expired or
            # revoked capture must never be needed to authorize it. The native
            # backend verifies the fresh login's plan/profile. Preserve any
            # existing email and account/organisation binding below; for legacy
            # captures without an org binding, establish it from the fresh login.
        # No vault lock while the user completes device authorization.
        previous_status = public_status(accounts, records(store, key))
        store.write(STATUS, {**previous_status, 'operation': 'enrollment'}, replace=True)
        try:
            auth, entry = perform(account)
        finally:
            store.write(STATUS, previous_status, replace=True)
        require_same(previous, entry)
        if '@' in account['name']:
            require_same({'identity': {'email': account['name']}}, entry)
        with vault_lock(store):
            current_accounts = validate_accounts(store.read('accounts.json'))
            if account not in current_accounts:
                raise live.LiveError('account_changed', 'Account configuration changed during sign-in; enrollment discarded.')
            current, _, _ = live.unlock_vault(store.read('vault.json'), None, key=key)
            if current.get(account['id'], {}) != previous:
                raise live.LiveError('account_changed', 'Saved credentials changed during sign-in; enrollment discarded.')
            if provider == 'claude' and entry.get('claude_identity') and any(
                    other != account['id'] and value.get('provider', 'claude') == 'claude'
                    and value.get('claude_identity') == entry['claude_identity']
                    for other, value in current.items()):
                raise live.LiveError('duplicate_account', 'This Claude account and organisation are already saved under another entry; nothing replaced.')
            saved = records(store, key)
            if saved.get(account['id']) != replaced:
                raise live.LiveError('account_changed', 'Renewal state changed during sign-in; new login discarded.')
            now = time.time()
            # A re-enrollment replaces the old grant only now, after the new
            # sign-in succeeded: a failed or cancelled sign-in keeps it.
            saved[account['id']] = {'origin': ORIGINS[provider], 'auth': auth, 'entry': entry,
                'state': 'ready', 'next_at': entry['expires_at'] - (0 if provider == 'muse_code' else 300), 'published': digest(previous), 'updated_at': now}
            if provider == 'claude':
                saved[account['id']]['ownership'] = 'private'
            # Persist the rotated/independent grant before publishing its access token.
            store.write(REGISTRY, seal(saved, key), replace=True)
            current[account['id']] = entry
            store.write('vault.json', live.encrypt_vault(current, key, salt), replace=True)
            store.write(STATUS, public_status(current_accounts, saved), replace=True)
        message = ('Independent Muse login enrolled; background expiry tracking available. Device-token renewal is not supported by this Muse CLI.'
                   if provider == 'muse_code' else 'Independent login enrolled. Start automatic renewal with --background start.')
        return {'message': message, 'account_id': account['id']}


def enroll_and_start(store, data_dir, accounts, selector, plan=None, *, replace=False):
    """One unlock for enrollment and startup, including long interactive logins.

    Stop a prior worker before taking ownership of grants. Failed/cancelled
    enrollment restores that worker; first-time failure never starts one.
    """
    with vault_lock(store, timeout=40):
        entries, key, _ = unlock(store)
        account = choose(accounts, entries, selector, plan)
        check_replaceable(store, key, account, replace)
    was_running = running(store)
    if was_running:
        stop(store)
    try:
        result = enroll(store, accounts, account['id'], plan, unlock_key=key, replace=replace)
    except BaseException:
        if was_running:
            try:
                start(store, data_dir, key=key)
            except Exception:
                raise live.LiveError('restart_failed', 'Enrollment did not complete and the previous background worker could not restart. Run --background start.') from None
        raise
    try:
        start(store, data_dir, key=key)
    except Exception:
        # The grant is already safely committed: don't invite a duplicate login.
        return {**result, 'running': False, 'background_error': True,
                'message': 'Independent login saved, but background startup failed. Retry --background start; do not enroll again.'}
    provider = provider_for(account)
    return {**result, 'running': True,
            'message': ('Independent Muse login saved; background expiry tracking started. Muse device-token renewal remains unavailable.'
                        if provider == 'muse_code' else 'Independent login saved; background renewal started automatically.')}


def forget(store, accounts, selector, plan=None):
    with vault_lock(store):
        entries, key, _ = unlock(store)
        account = choose(accounts, entries, selector, plan)
        forget_locked(store, key, account['id'])
        store.write(STATUS, public_status(accounts, records(store, key), active=running(store)), replace=True)
    return {'message': 'Independent renewal grant removed locally; no provider logout or revocation. Saved access token remains.', 'account_id': account['id']}


def public_status(accounts, saved, *, active=False):
    rows = []
    for account in accounts:
        item = saved.get(account['id'])
        provider = provider_for(account)
        state = item['state'] if item else 'needs_enrollment'
        if state == 'ready' and item.get('blocked'):
            state = 'blocked'
        elif state == 'ready' and item.get('retry'):
            state = 'retrying'
        retry = item.get('retry') if item else None
        mode = 'expiry_tracking' if provider == 'muse_code' else 'automatic_renewal'
        if state in ('cli_owned', 'legacy_hold'):
            mode = 'cli_renewal' if state == 'cli_owned' else 'renewal_hold'
        rows.append({'id': account['id'], 'name': account['name'], 'plan': account['plan'], 'provider': provider, 'state': state, 'mode': mode,
                     'next_at': item['next_at'] if item and state in ('ready', 'blocked', 'retrying') else None,
                     'expires_at': item['entry']['expires_at'] if item else None,
                     **({'signin_expires_at': signin_expiry(item)} if signin_expiry(item) is not None else {}),
                     **({'attempt': retry['count'], 'attempts': len(RETRY_DELAYS), 'last_error': retry['code'],
                         'failing_since': retry['since']} if retry else {}),
                     **({'reason': item['reason']} if item and state == 'suspended' and item.get('reason') else {}),
                     'message': (BLOCKED[item['blocked']] if state == 'blocked' else
                                 f"Last renewal did not complete ({retry['code'].replace('_', ' ')}); retrying automatically with the same "
                                 f"grant, attempt {retry['count']} of {len(RETRY_DELAYS)}." if state == 'retrying' else
                                 STOP_REASONS[item['reason']] if state == 'suspended' and item.get('reason') else
                                 'Active in Claude Code, which renews it. QuotaHop takes it back automatically when Claude Code switches away.' if state == 'cli_owned'
                                 else 'Older grant awaiting a check of the current Claude login; renewal resumes once the background worker confirms Claude Code does not hold it.' if state == 'legacy_hold'
                                 else 'Renewal outcome uncertain: sign in again with --reauth EMAIL; automatic retries disabled.' if state in ('in_flight', 'suspended')
                                 else LIMITATIONS[provider] if provider == 'muse_code' else 'Independent grant; renews five minutes before expiry.' if item else LIMITATIONS[provider])})
    return {'running': active, 'checked_at': time.time(), 'ownership_version': 2, 'accounts': rows}


def status(store, accounts):
    active = running(store)
    try:
        result = store.read(STATUS)
    except FileNotFoundError:
        result = public_status(accounts, {})
    configured = {a['id']: a for a in accounts}
    # Removed accounts never remain in status output; freshly added rows appear.
    old = {a['id']: a for a in result.get('accounts', []) if a.get('id') in configured}
    defaults = public_status(accounts, {})['accounts']
    result['accounts'] = [{**old[a['id']], 'name': a['name'], 'plan': a['plan']}
                          if a['id'] in old and old[a['id']].get('provider') == a['provider'] and old[a['id']].get('state') != 'unsupported' else a
                          for a in defaults]
    result['running'] = active
    if result.get('ownership_version') != 2:
        for row in result['accounts']:
            if row['provider'] == 'claude' and row['state'] == 'ready':
                row.update(state='legacy_hold', mode='renewal_hold', next_at=None,
                           message='Legacy grant ownership is unknown; automatic renewal is blocked by this version.')
    result['message'] = ('Independent sign-in is running in another terminal.' if result.get('operation') == 'enrollment'
                         else 'Background renewal running; vault key held in memory.') if active else 'Background renewal stopped; no automatic renewal is running.'
    return result


def saved_states(store):
    """Public renewal states by account ID (no grants); missing/invalid status is ignored."""
    import claude_usage as app
    try:
        value = store.read(STATUS)
        return {r['id']: r['state'] for r in value.get('accounts', [])
                if isinstance(r, dict) and isinstance(r.get('id'), str) and isinstance(r.get('state'), str)}
    except (OSError, AttributeError, ValueError, TypeError, live.LiveError, app.UsageError):
        return {}


def annotate(store, data):
    """Add each row's renewal state, and whether the worker those logins need is running."""
    states = saved_states(store)
    for row in data['accounts']:
        if row['id'] in states:
            row['renewal_state'] = states[row['id']]
    if any(row.get('renewal_state') in ('ready', 'in_flight', 'blocked', 'retrying', 'cli_owned', 'legacy_hold') for row in data['accounts']):
        try:
            data['renewal_running'] = running(store)
        except live.LiveError:
            data['renewal_running'] = False
    return data


def explicitly_stopped(store):
    try:
        store.read(STOP)
        return True
    except FileNotFoundError:
        return False


def stop(store, timeout=45):
    if not running(store):
        # Record the intent: unlocks and autostart honour it until --background start.
        store.write(STOP, {'requested_at': time.time()}, replace=True)
        return {'message': 'Background renewal is stopped.', 'running': False}
    try:
        if store.read(STATUS).get('operation') == 'enrollment':
            raise live.LiveError('enrollment_active', 'Independent sign-in is active in another terminal; cancel it there with Ctrl-C.')
    except FileNotFoundError:
        pass
    # No PID-based signalling: never risk signalling a reused/unrelated PID.
    store.write(STOP, {'requested_at': time.time()}, replace=True)
    end = time.monotonic() + timeout
    while running(store) and time.monotonic() < end:
        time.sleep(0.1)
    if running(store):
        raise live.LiveError('stop_pending', 'Stop requested; operation is still finishing. Check --background status shortly.')
    return {'message': 'Background renewal stopped; in-memory unlock released.', 'running': False}


def status_outdated(store, result):
    """Skip rewriting an unchanged status: the disk sync would hold the vault lock on every cycle."""
    try:
        old = store.read(STATUS)
        age = result['checked_at'] - old['checked_at']
        return not 0 <= age < STATUS_REFRESH or {**old, 'checked_at': None} != {**result, 'checked_at': None}
    except Exception:
        return True  # Missing, damaged or unreadable: replace it; never end the worker over it.


def cycle(store, key, now=None):
    """At most one native auth operation per due account, serialized under lock."""
    from claude_usage import validate_accounts
    now = time.time() if now is None else now
    with vault_lock(store):
        import cli_ownership
        try:
            # Take back grants Claude Code no longer holds before renewing.
            cli_ownership.sync(store, key)
        except live.LiveError:
            pass
        accounts = validate_accounts(store.read('accounts.json'))
        saved = records(store, key)
        entries, _, salt = live.unlock_vault(store.read('vault.json'), None, key=key)
        original_saved = json.dumps(saved, sort_keys=True)
        valid = {a['id']: a for a in accounts}
        saved = {ident: item for ident, item in saved.items() if ident in valid
                 and item['origin'] == ORIGINS[provider_for(valid[ident])]}
        previous = {ident: item['state'] for ident, item in saved.items()}
        ending = []
        for ident, item in saved.items():
            try:
                store.read(STOP)
                break
            except FileNotFoundError:
                pass
            if ('ownership' not in item and item['origin'] == owned_claude.ORIGIN and item['state'] != 'legacy_hold'
                    and maintainable(item)):
                # Older record: wait until the CLI is confirmed not to hold it.
                item['state'] = 'legacy_hold'
            elif item['state'] == 'in_flight':
                # Interrupted after it may have sent: retry later (see RETRY_DELAYS).
                retry_later(item, 'interrupted', now)
            elif item['state'] == 'suspended' and 'reason' not in item and 'retry' not in item:
                # Older versions stopped on the first uncertain outcome. Give
                # those grants the same retries; definitive cases stop again below.
                retry_later(item, 'previously_stopped', now)
                item['next_at'] = now
            ends = signin_expiry(item)
            if ends is not None and item['state'] in ('ready', 'cli_owned'):
                if ends <= now and item['state'] == 'ready':
                    # Sending an expired refresh token cannot succeed; stop without sending it.
                    stop_renewal(item, 'refresh_expired')
                elif ends - now <= SIGNIN_WARN and item.get('signin_warned') != ends:
                    item['signin_warned'] = ends
                    ending.append((valid[ident]['name'] + ' (' + valid[ident]['plan'] + ')', ends, item['state'] == 'cli_owned'))
            if item['state'] != 'ready':
                continue
            renewed = False
            current_digest = digest(entries.get(ident, {}))
            if current_digest not in (item['published'], digest(item['entry'])):
                stop_renewal(item, 'vault_changed')
                continue
            if item['next_at'] <= now and item['origin'] == owned_muse.ORIGIN:
                item['state'] = 'reauth_required'
                continue  # No native key re-mint or device-token refresh attempt.
            if item['next_at'] <= now:
                try:
                    # Before in_flight: a crash here must not suspend the grant.
                    check_network(provider_for(valid[ident]))
                except isolated_auth.PreflightError:
                    item.update(blocked='network_unavailable', next_at=time.time() + NETWORK_RETRY)
                    continue
                item['state'] = 'in_flight'
                store.write(REGISTRY, seal(saved, key), replace=True)
                store.write(STATUS, public_status(accounts, saved, active=True), replace=True)
                try:
                    fresh, entry = perform(valid[ident], item['auth'])
                    for field in ('claude_identity', 'identity'):
                        # A refresh cannot change the account; keep its binding.
                        if item['entry'].get(field) and not entry.get(field):
                            entry[field] = item['entry'][field]
                    try:
                        require_same(item['entry'], entry)
                    except live.LiveError:
                        stop_renewal(item, 'account_mismatch')
                    else:
                        item.update(auth=fresh, entry=entry, state='ready', updated_at=time.time())
                        renewed = True
                        ends = entry.get('expires_at')
                        if ends and ends >= time.time() + SHORT_ACCESS:
                            item['next_at'] = ends - 300
                            healthy(item)
                        else:
                            # Access that is already ending (or a wrong clock): the new grant
                            # is the only valid copy, so keep it, but count this as a failure.
                            retry_later(item, 'auth_expiry', time.time())
                except isolated_auth.PreflightError as exc:
                    # Refused before any process or request: the refresh token
                    # was never sent, so retrying later cannot replay it.
                    item.update(state='ready', blocked=exc.code if exc.code in BLOCKED else 'unsupported_cli',
                                next_at=time.time() + BLOCKED_RETRY)
                except Exception as exc:
                    # Provider errors can reflect secrets; persist a fixed code only.
                    if getattr(exc, 'code', None) == 'refresh_refused':
                        # Definitive: retrying cannot help. Name the cause when it is a plain expiry.
                        ends = signin_expiry(item)
                        stop_renewal(item, 'refresh_expired' if ends is not None and ends <= time.time() + 60 else 'refresh_refused')
                    else:
                        retry_later(item, getattr(exc, 'code', 'error'), time.time())
                store.write(REGISTRY, seal(saved, key), replace=True)
            # Access gained by the last retry is still good for reports, though renewal has stopped.
            if item['state'] == 'ready' or renewed:
                if entries.get(ident) != item['entry']:
                    entries[ident] = item['entry']
                    store.write('vault.json', live.encrypt_vault(entries, key, salt), replace=True)
                item['published'] = digest(item['entry'])
        if json.dumps(saved, sort_keys=True) != original_saved:
            store.write(REGISTRY, seal(saved, key), replace=True)
        notify_signin_ending(ending)
        notify_suspended({valid[ident]['name'] + ' (' + valid[ident]['plan'] + ')' for ident, item in saved.items()
                          if item['state'] in ('suspended', 'reauth_required')
                          and previous.get(ident) not in ('suspended', 'reauth_required')})
        result = public_status(accounts, saved, active=True)
        if status_outdated(store, result):
            store.write(STATUS, result, replace=True)
        return result


def worker_environment():
    """The CLIs install into ~/.local/bin, which a systemd unit or desktop start may not have on PATH. Without it the worker
    runs but finds no CLI, and every saved login quietly expires. Appended last: an existing PATH keeps its order."""
    paths = [p for p in os.environ.get('PATH', os.defpath).split(os.pathsep) if p]
    local = str(Path.home() / '.local/bin')
    return {**os.environ, 'PATH': os.pathsep.join(paths if local in paths else [*paths, local])}


def start(store, data_dir, *, key=None):
    with worker_lock(store):
        with vault_lock(store):
            if key is None:
                _, key, _ = unlock(store)
            else:
                # Revalidate with the in-memory enrollment key; never send it
                # through argv, environment, status, or the JSON result.
                live.unlock_vault(store.read('vault.json'), None, key=key)
            saved = records(store, key)
            if not any(maintainable(i) for i in saved.values()):
                raise live.LiveError('enrollment_required', 'No grants to maintain. Enroll a subscription with --auth-enroll first.')
            store.delete(STOP)
    read_fd, write_fd = os.pipe()
    ready_read, ready_write = os.pipe()
    proc = None
    try:
        proc = subprocess.Popen([sys.executable, '-B', str(Path(__file__).absolute()), '--worker',
                                 str(Path(data_dir).absolute()), str(read_fd), str(ready_write)],
                                pass_fds=(read_fd, ready_write), stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                env=worker_environment(), start_new_session=True, umask=0o077)
        os.close(read_fd)
        read_fd = -1
        os.close(ready_write)
        ready_write = -1
        os.write(write_fd, key)
        os.close(write_fd)
        write_fd = -1
        if not select.select([ready_read], [], [], 10)[0] or os.read(ready_read, 1) != b'1':
            raise live.LiveError('worker_start', 'Renewal worker could not start; no authentication attempted.')
        proc.wait(timeout=5)  # reap the short-lived launcher; worker was explicitly detached
        return {'message': 'Background renewal started. Key stays in memory until --background stop or --lock; after a reboot the next unlock (or opt-in autostart) restarts it.', 'running': True}
    except BaseException:
        if proc is not None:
            proc.kill()
            proc.wait()
        raise
    finally:
        for fd in (read_fd, write_fd, ready_read, ready_write):
            if fd >= 0:
                os.close(fd)


def worker(data_dir, key_fd, ready_fd):
    from claude_usage import Store, validate_accounts
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    # Prevent other unprivileged processes from opening /proc/PID/mem or fds.
    if ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) != 0:
        return 1
    with os.fdopen(key_fd, 'rb') as stream:
        key = stream.read(33)
    if len(key) != 32:
        return 1
    cancelled = False

    def shutdown(*_):
        nonlocal cancelled
        cancelled = True

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, shutdown)
    with Store(data_dir) as store, worker_lock(store):
        saved = records(store, key)
        accounts = validate_accounts(store.read('accounts.json'))
        store.write(STATUS, public_status(accounts, saved, active=True), replace=True)
        os.write(ready_fd, b'1')
        os.close(ready_fd)
        try:
            while not cancelled:
                try:
                    store.read(STOP)
                    break
                except FileNotFoundError:
                    pass
                try:
                    result = cycle(store, key)
                    if not any(row['state'] in ('ready', 'blocked', 'retrying', 'cli_owned', 'legacy_hold') for row in result['accounts']):
                        break
                except live.LiveError as exc:
                    if exc.code != 'vault_busy':
                        raise
                # No quota polling. This is a local expiry/stop check only.
                for _ in range(10):
                    if cancelled:
                        break
                    time.sleep(0.5)
        finally:
            # Status age remains meaningful even after an abnormal exit.
            try:
                result = store.read(STATUS)
                result['running'] = False
                store.write(STATUS, result, replace=True)
            except Exception:
                pass
    return 0


def render_status(value):
    from claude_usage import PLANS, duration
    lines = [value['message']]
    for row in value.get('accounts', []):
        label = row['state'].replace('_', ' ')
        if row['state'] in ('ready', 'blocked', 'retrying') and row.get('next_at') is not None:
            label += (' · sign-in expires ' if row['provider'] == 'muse_code' else ' · retry in ' if row['state'] in ('blocked', 'retrying')
                      else ' · renewal due ') + duration(max(0, row['next_at'] - time.time()))
        if row['state'] == 'retrying':
            label += f" (attempt {row['attempt']} of {row['attempts']}, last: {row['last_error'].replace('_', ' ')})"
        if row.get('signin_expires_at') and row['state'] in ('ready', 'blocked', 'retrying', 'cli_owned'):
            left = row['signin_expires_at'] - time.time()
            label += (' · ! sign-in ends in ' if left <= SIGNIN_WARN else ' · sign-in ends in ') + duration(max(0, left))
        elif row['state'] == 'suspended' and row.get('reason'):
            label += f" ({row['reason'].replace('_', ' ')}): quotahop --reauth EMAIL"
        # One email can hold several subscriptions; the plan tells them apart.
        plan = f" · {PLANS[row['plan']]}" if row.get('plan') in PLANS else ''
        lines.append(f"  {row['name']}{plan}: {label}")
    return '\n'.join(lines)


if __name__ == '__main__':
    try:
        if len(sys.argv) != 5 or sys.argv[1] != '--worker':
            raise ValueError()
        if os.fork():
            os._exit(0)
        os.setsid()
        raise SystemExit(worker(sys.argv[2], int(sys.argv[3]), int(sys.argv[4])))
    except Exception:
        # Never leak SDK/provider errors, grants, or stack traces to logs.
        raise SystemExit(1)
