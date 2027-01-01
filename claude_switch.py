"""Explicit Claude Code subscription switch; no login/logout/refresh machinery.

Only claudeAiOauth and oauthAccount may change. Design/MCP authentication and
all other JSON text are preserved. Only explicit switch actions call switch().
"""
import base64
from contextlib import contextmanager, ExitStack
import fcntl
import json
import os
from pathlib import Path
import stat
import time
import uuid

import account_identity
import live_usage as live

PROFILE_URL = "https://api.anthropic.com/api/oauth/profile"
BACKUP = "switch-backup.json"
NOTICE = "Explicit shared-auth switch using Claude Code's local file format and read-only profile endpoint; neither is a documented public switching API."


class ProfileClient(live.UsageClient):
    # Deliberately separate from the normal usage client's endpoint allowlist.
    endpoints = frozenset({("GET", PROFILE_URL)})
    routes = {PROFILE_URL: ("api.anthropic.com", "/api/oauth/profile")}


def fail(message):
    raise live.LiveError("switch_refused", message)


def paths():
    """Read existing path overrides; never change environment or create links."""
    home = Path.home()
    config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude").expanduser()
    secure_dir = Path(os.environ.get("CLAUDE_SECURESTORAGE_CONFIG_DIR", str(config_dir)) or home / ".claude").expanduser()
    if (config_dir / ".config.json").exists():
        fail("Legacy Claude configuration layout is unsupported for switching; no authentication changed.")
    metadata = config_dir / ".claude.json" if os.environ.get("CLAUDE_CONFIG_DIR") else home / ".claude.json"
    return Path(os.path.abspath(secure_dir / ".credentials.json")), Path(os.path.abspath(metadata))


def check_environment():
    overrides = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
                 "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR", "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR",
                 "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
                 "ANTHROPIC_PROFILE", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_ACCOUNT_UUID",
                 "CLAUDE_CODE_ORGANIZATION_UUID", "CLAUDE_CODE_USER_EMAIL")
    if any(os.environ.get(key) for key in overrides):
        fail("An authentication/provider override is set in this command's environment. Switching the shared file would not reliably select the subscription. No environment variables changed.")


def select(accounts, entries, selector, plan):
    from claude_usage import clean_text, reject_secrets
    selector = clean_text(selector)
    reject_secrets(selector)
    if plan not in (None, "max_20x", "team_premium"):
        fail("--switch supports Claude subscriptions only; Codex and Muse authentication is never changed.")
    import account_picker
    from claude_usage import UsageError
    try:
        account = account_picker.match(accounts, entries, selector, plan)
    except account_picker.Ambiguous:
        raise
    except UsageError as exc:
        fail(str(exc))
    entry = entries.get(account["id"])
    if account["plan"] not in ("max_20x", "team_premium"):
        fail("Only Claude Code subscriptions can be switched.")
    if not entry or entry.get("provider", "claude") != "claude":
        fail("Capture this Claude subscription first; no saved Claude access token is available.")
    expiry = entry.get("expires_at")
    if expiry is None or expiry <= time.time() + 60:
        fail("Saved token has expired, is near expiry, or has no known expiry. Recapture after your normal sign-in; no refresh attempted.")
    if "scopes" in entry and "user:inference" not in entry["scopes"]:
        fail("Saved token's scope metadata does not include Claude inference access; no authentication changed.")
    return account, entry


def read_profile(entry):
    from claude_usage import reject_secrets
    token = live.validate_token(entry["access_token"])
    profile = ProfileClient().request("GET", PROFILE_URL, token)
    if token in json.dumps(profile):
        fail("Credential-like content in profile response; content suppressed.")
    reject_secrets(profile)
    return profile


def target_auth(account, entry, *, profile=None):
    token = live.validate_token(entry["access_token"])
    profile = read_profile(entry) if profile is None else profile
    user, org = profile.get("account"), profile.get("organization")
    if not isinstance(user, dict) or not isinstance(org, dict):
        fail("Profile response has no account/organization identity; no authentication changed.")
    identity = account_identity.extract(user.get("email"), user.get("display_name"))
    if not identity.get("email"):
        fail("Profile response has no valid email; no authentication changed.")
    old_email = account_identity.saved(entry).get("email")
    if old_email and old_email.casefold() != identity["email"].casefold():
        fail("Saved label and token profile belong to different accounts; recapture the intended account.")
    expected = {"max_20x": "claude_max", "team_premium": "claude_team"}[account["plan"]]
    if org.get("organization_type") != expected:
        fail("Token's subscription type does not match the selected Max/Team row. Recapture it by email and choose the right subscription.")
    for value in (user.get("uuid"), org.get("uuid")):
        try:
            uuid.UUID(value)
        except (ValueError, TypeError, AttributeError):
            fail("Profile response has an invalid account/organization ID; no authentication changed.")
    if entry.get("claude_identity") is not None and entry["claude_identity"] != {
            "account_uuid": user["uuid"], "organization_uuid": org["uuid"]}:
        fail("Token profile differs from the saved account/organization binding; no authentication changed.")
    metadata = {"accountUuid": user["uuid"], "organizationUuid": org["uuid"],
                "emailAddress": identity["email"], "profileFetchedAt": int(time.time() * 1000)}
    mappings = ((user, {"display_name": "displayName", "full_name": "fullName", "created_at": "accountCreatedAt"}),
                (org, {"name": "organizationName", "organization_type": "organizationType",
                       "rate_limit_tier": "organizationRateLimitTier", "seat_tier": "seatTier",
                       "has_extra_usage_enabled": "hasExtraUsageEnabled", "billing_type": "billingType",
                       "subscription_created_at": "subscriptionCreatedAt", "cc_onboarding_flags": "ccOnboardingFlags",
                       "claude_code_trial_ends_at": "claudeCodeTrialEndsAt",
                       "claude_code_trial_duration_days": "claudeCodeTrialDurationDays"}))
    for source, mapping in mappings:
        for source_key, target_key in mapping.items():
            if source_key in source:
                metadata[target_key] = source[source_key]
    # This is an access-only installation. Never retain the outgoing account's
    # refresh token. null also prevents the CLI's old-token CAS refresh save
    # from treating the new credential as an empty refresh-token placeholder.
    oauth = {"accessToken": token, "refreshToken": None, "expiresAt": int(entry["expires_at"] * 1000),
             "scopes": entry.get("scopes", ["user:inference", "user:profile"]),
             "subscriptionType": "max" if account["plan"] == "max_20x" else "team",
             "rateLimitTier": org.get("rate_limit_tier")}
    return oauth, metadata


def replace_value(raw, key, value):
    """Replace just one existing top-level JSON value, preserving all other bytes."""
    live.json_object(raw)  # Reject duplicate keys and malformed/oversized JSON.
    text = raw.decode("utf-8")
    decoder = json.JSONDecoder()
    pos = text.index("{") + 1
    while True:
        while text[pos].isspace() or text[pos] == ",":
            pos += 1
        if text[pos] == "}":
            fail("Required Claude authentication field is missing; no configuration is synthesized.")
        name, pos = decoder.raw_decode(text, pos)
        while text[pos].isspace():
            pos += 1
        pos += 1  # Colon; full JSON already validated.
        while text[pos].isspace():
            pos += 1
        start = pos
        _, pos = decoder.raw_decode(text, pos)
        if name == key:
            return (text[:start] + json.dumps(value, ensure_ascii=False, allow_nan=False) + text[pos:]).encode()


class JsonFile:
    def __init__(self, path, private=False):
        self.path = Path(os.path.abspath(path))
        self.private = private
        self.fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
        try:
            for component in self.path.parent.parts[1:]:
                child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.fd)
                os.close(self.fd)
                self.fd = child
            if os.fstat(self.fd).st_uid != os.getuid():
                fail("Claude authentication directory is not owned by you.")
            self.read()
        except BaseException:
            self.close()
            raise

    def close(self):
        os.close(self.fd)

    def read(self):
        fd = os.open(self.path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NOATIME | os.O_NONBLOCK, dir_fd=self.fd)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                    or (self.private and stat.S_IMODE(info.st_mode) != 0o600)):
                fail("Claude auth files must be owned regular files without links; credentials must be 0600.")
            raw = stream.read(live.MAX_BYTES + 1)
        live.json_object(raw)
        return raw, info

    def write(self, expected, payload, guard=lambda: None):
        guard()
        current, info = self.read()
        if current != expected:
            fail("Claude auth/config changed concurrently; switch refused to protect those changes.")
        temp = ".cc-usage-" + uuid.uuid4().hex
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.fd)
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchown(stream.fileno(), -1, info.st_gid)
                os.fchmod(stream.fileno(), stat.S_IMODE(info.st_mode))
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            if self.read()[0] != expected:
                fail("Claude auth/config changed concurrently; no stale write performed.")
            guard()
            os.replace(temp, self.path.name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
            os.fsync(self.fd)
        finally:
            try:
                os.unlink(temp, dir_fd=self.fd)
            except FileNotFoundError:
                pass


@contextmanager
def locks(credentials, metadata, before_write=lambda: None):
    # Same mkdir-based locks used by Claude Code (2.1.296-2.1.300): refresh
    # locks first, then the storage write lock, matching Claude's own order.
    # Never remove somebody else's lock or attempt stale-lock recovery.
    import cli_ownership
    with cli_ownership.refresh_locks(credentials.path.parent):
        before_write()
        with _write_locks(credentials, metadata) as guard:
            yield guard


@contextmanager
def _write_locks(credentials, metadata):
    acquired = []
    started = time.monotonic()

    def guard():
        if time.monotonic() - started >= 5:
            fail("Claude authentication write locks have been held too long; refusing a potentially stale write.")
        for file, name, inode in acquired:
            if os.stat(name, dir_fd=file.fd, follow_symlinks=False).st_ino != inode:
                fail("Claude authentication write lock changed; no stale write performed.")
    try:
        for file, name in ((credentials, ".storage-write.lock"), (metadata, metadata.path.name + ".lock")):
            try:
                os.mkdir(name, 0o700, dir_fd=file.fd)
            except FileExistsError:
                fail("Claude is writing its credentials/configuration; retry the switch when it finishes.")
            acquired.append((file, name, os.stat(name, dir_fd=file.fd, follow_symlinks=False).st_ino))
        yield guard
    finally:
        for file, name, inode in reversed(acquired):
            try:
                if os.stat(name, dir_fd=file.fd, follow_symlinks=False).st_ino == inode:
                    os.rmdir(name, dir_fd=file.fd)
            except FileNotFoundError:
                pass


def apply(credentials, metadata, oauth, account, before_creds, before_meta, guard=lambda: None):
    updated_creds = replace_value(before_creds, "claudeAiOauth", oauth)
    updated_meta = replace_value(before_meta, "oauthAccount", account)
    try:
        credentials.write(before_creds, updated_creds, guard)
        metadata.write(before_meta, updated_meta, guard)
    except BaseException:
        # Roll back only our two fields, and only while they still equal the
        # values we installed. Preserve any unrelated concurrent changes.
        try:
            for file, key, installed, before, after in ((metadata, "oauthAccount", account, before_meta, updated_meta),
                                                      (credentials, "claudeAiOauth", oauth, before_creds, updated_creds)):
                current = file.read()[0]
                obj = live.json_object(current)
                if obj.get(key) == installed:
                    restored = before if current == after else replace_value(current, key, live.json_object(before)[key])
                    file.write(current, restored, guard)
        except BaseException:
            fail("Switch failed and automatic rollback could not finish. The encrypted switch-backup.json retains the previous Claude auth. Use --undo-switch; unrelated authentication fields were not replaced.")
        raise


def read_backup(store, key, paths_now):
    """The decrypted undo record for these Claude files, or a refusal."""
    try:
        envelope = store.read(BACKUP)
        AESGCM, _ = live.crypto()
        backup = live.json_object(AESGCM(key).decrypt(base64.b64decode(envelope["nonce"]),
            base64.b64decode(envelope["ciphertext"]), live.AAD))
        if backup["paths"] != [str(path.absolute()) for path in paths_now]:
            fail("Undo record belongs to different Claude configuration paths.")
        if not isinstance(backup["claudeAiOauth"], dict) or not isinstance(backup["oauthAccount"], dict):
            raise ValueError()
        return backup
    except live.LiveError:
        raise
    except Exception:
        fail("No readable encrypted switch undo record is available.")


def returned_to(accounts, entries, saved, backup):
    """The saved Claude row that now holds this undo record's login, if any.

    The record's copy goes stale as soon as QuotaHop renews that login, so the
    refresh token alone cannot tell: the row noted at the switch, or the same
    account and organisation, counts too. Refuses when the login went back to
    QuotaHop and no usable copy is left, rather than reinstall a dead one.
    """
    old, refresh = backup["oauthAccount"], backup["claudeAiOauth"].get("refreshToken")
    identity = {"account_uuid": old.get("accountUuid"), "organization_uuid": old.get("organizationUuid")}
    label = account_identity.extract(email=old.get("emailAddress")).get("email", "EMAIL")
    noted = backup.get("account_id")
    rows = {a["id"]: saved[a["id"]] for a in accounts
            if a["plan"] in ("max_20x", "team_premium") and a["id"] in saved}
    holder = None
    for test in (lambda ident, item: bool(refresh) and item["auth"].get("claudeAiOauth", {}).get("refreshToken") == refresh,
                 lambda ident, item: ident == noted,
                 lambda ident, item: item["entry"].get("claude_identity") == identity):
        found = [ident for ident, item in rows.items() if test(ident, item)]
        if len(found) == 1:
            holder = found[0]
            break
    if holder is None:
        # Forgotten or removed since. The record's copy is outdated if QuotaHop
        # renewed the login: a forgotten row then has a new access token. A removed
        # row leaves no trace, so its login must not have been due yet (renewal
        # starts five minutes before expiry).
        login, now = backup["claudeAiOauth"], time.time()
        expiry = login.get("expiresAt")
        expiry = expiry if type(expiry) in (int, float) else None  # Milliseconds.
        if noted is not None and (entries[noted].get("access_token") != login.get("accessToken") if noted in entries
                                  else expiry is None or expiry <= (now + 300) * 1000):
            fail(f"QuotaHop no longer holds the previous login ({label}) and the undo copy may be outdated. No authentication changed. Sign in to it again in Claude Code.")
        import auth_renewal
        signin = auth_renewal.signin_expiry({"auth": {"claudeAiOauth": login}})
        if expiry is not None and expiry <= (now + 60) * 1000 and (not refresh or signin is not None and signin <= now + 60):
            fail(f"The previous login ({label}) has ended and cannot renew itself, so going back would sign Claude Code out. No authentication changed. Sign in to it again in Claude Code.")
        return None
    state = rows[holder]["state"]
    if state == "in_flight":
        fail(f"The previous login ({label}) is being renewed right now. No authentication changed. Try again in a minute; if it still says this, run --background start.")
    if state not in ("ready", "cli_owned", "legacy_hold"):
        fail(f"The previous login ({label}) can no longer renew, so going back would sign Claude Code out. No authentication changed. Sign in to it again with --reauth {label}, then use --switch {label}.")
    expiry = rows[holder]["entry"].get("expires_at")
    if state == "ready" and expiry is not None and expiry <= time.time() + 60:
        fail(f"The previous login ({label}) is waiting to be renewed. No authentication changed. Run --background start, wait a minute, then use --undo-switch again.")
    return holder


def just_checked(store, accounts, entries, exclude):
    """Rows for left-out logins read in the last minute, without a new request.

    The login that just hit its limit may well be the first one to reset."""
    import account_identity
    import quota_cache
    from claude_usage import MIN_HEADROOM, UsageError
    rows = []
    for account in accounts:
        entry = entries.get(account["id"])
        if account["id"] not in exclude or not entry:
            continue
        try:
            found = quota_cache.peek(store, account["id"], entry)
        except (live.LiveError, UsageError, OSError, ValueError, KeyError):
            continue  # Only a detail of a message; the refusal matters more.
        if found:
            # With no window at 100%, one under the headroom limit is what stopped it.
            used = dict(found[0])
            windows = {key: used[key] for key in ("five_hour", "seven_day") if used[key].get("utilization") is not None}
            if all(window["utilization"] < 100 for window in windows.values()):
                used.update({key: {**window, "utilization": 100} for key, window in windows.items()
                             if 100 - window["utilization"] < MIN_HEADROOM})
            identity = account_identity.saved(entry)
            rows.append({**account, "name": account_identity.label(identity) if identity else account["name"],
                         "provider": "claude", "status": "recent", "live": True, "usage": used, "captured_at": found[1]})
    return rows


def recommended_account(store, accounts, entries, plan=None, jobs=4, exclude=frozenset(), states=None):
    """One live usage cycle; same ranking as the table, usable Claude rows only."""
    import datetime as dt
    from auth_renewal import last_minutes
    from claude_usage import PLANS, UTC, concurrent_report, duration, first_reset, recommendation, sort_report
    states = states or {}
    if plan not in (None, "max_20x", "team_premium"):
        fail("Automatic switching supports Claude subscriptions only.")

    def usable(rows, ident):
        try:
            entry = select(rows, entries, ident, plan)[1]
        except live.LiveError:
            return False
        return not last_minutes(states.get(ident), entry.get("expires_at"), time.time())
    candidates = []
    for account in accounts:
        if account["plan"] not in ("max_20x", "team_premium") or (plan and account["plan"] != plan) or account["id"] in exclude:
            continue
        if usable([account], account["id"]):
            candidates.append(account)
    now = dt.datetime.now(UTC)
    data = concurrent_report(candidates, store, now, entries, jobs)
    now = dt.datetime.now(UTC)
    for row in sort_report(data, now=now)["accounts"]:
        if recommendation(row, now)[0] >= 2:
            continue
        # Expiry can pass during the network checks.
        if usable(candidates, row["id"]):
            return row["id"]
    from collections import Counter
    from claude_usage import error_label
    counts = Counter()
    counts['auth not ready'] = sum(a['plan'] in ('max_20x', 'team_premium') and (not plan or a['plan'] == plan)
                                   and a['id'] not in exclude for a in accounts) - len(candidates)
    for row in data['accounts']:
        counts[error_label(row).lower() if row['status'] == 'error' else
               'at quota limit' if recommendation(row, now)[0] == 2 else 'usage or auth unverified'] += 1
    detail = ', '.join(f'{n} {label}' for label, n in counts.items() if n) or 'no configured Claude subscriptions'
    first = first_reset(data["accounts"] + just_checked(store, accounts, entries, exclude), now)
    when = ""
    if first:
        row, wait = first
        when = (f" First to reset: {row['name']} · {PLANS[row['plan']]} in {duration(wait)} "
                f"({(now + dt.timedelta(seconds=wait)).astimezone():%d %b %H:%M}).")
    counts = +counts
    if exclude and not counts:
        text = "no other Claude subscription is saved here." + when
    elif set(counts) == {"at quota limit"}:
        kind = PLANS[plan] if plan else "Claude"
        text = f"every {'other ' if exclude else ''}{kind} subscription is at its limit.{when}"
    else:
        text = (f"cannot verify a switchable Claude subscription: {detail}. "
                f"Failed checks do not mean quota is exhausted.{when} Check --verbose for details.")
    raise live.LiveError("no_candidate", text[0].upper() + text[1:] + " No Claude authentication changed.")


def switch(store, accounts, selector=None, plan=None, *, dry_run=False, undo=False, automatic=False, jobs=4,
           vault_key=None, expected_current=None, expected_target=None, require_available=False,
           authorize=None, exclude=frozenset()):
    check_environment()
    if automatic and plan not in (None, "max_20x", "team_premium"):
        fail("Automatic switching supports Claude subscriptions only.")
    try:
        fcntl.flock(store.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fail("Another capture/switch is active; retry when it finishes.")
    try:
        envelope = store.read("vault.json")
        entries, key, salt = (live.unlock_vault(envelope, None, key=vault_key) if vault_key is not None
                              else live.unlock_cached(store, envelope))
        import auth_renewal
        import cli_ownership
        credential_path, metadata_path = paths()
        backup = record = None
        restored = unsaved = False
        if undo:
            backup = read_backup(store, key, (credential_path, metadata_path))
            holder = returned_to(accounts, entries, auth_renewal.records(store, key), backup)
            if holder is not None:
                # QuotaHop renews that login again, so the record's copy may be
                # dead. Undo by switching to the row, with its latest login.
                with ExitStack() as stack:
                    file = JsonFile(credential_path, private=True)
                    stack.callback(file.close)
                    current = live.json_object(file.read()[0]).get("claudeAiOauth")
                if not isinstance(current, dict) or current.get("accessToken") != backup["installed_token"]:
                    fail("Claude authentication changed since the switch; undo refused to avoid overwriting it. To go back anyway, use --switch EMAIL.")
                from credential_state import fingerprint
                expected_current = fingerprint({"access_token": backup["installed_token"]}, "claude")
                undo, restored, selector, plan = False, True, holder, None
        if not dry_run and not undo:
            # Record which account the CLI holds and its latest grant, so it can
            # be taken back after the switch. Network-free when already known.
            cli_ownership.sync(store, key, force=True)
            entries, key, salt = live.unlock_vault(store.read("vault.json"), None, key=key)
        if automatic:
            if not dry_run:
                import saved_refresh
                entries, _ = saved_refresh.synchronize(store, accounts, entries, key, salt)
            states = {ident: item["state"] for ident, item in auth_renewal.records(store, key).items()}
            selector = recommended_account(store, accounts, entries, plan, jobs, exclude, states)
        handoff = None
        if undo:
            oauth, account = backup["claudeAiOauth"], backup["oauthAccount"]
            label = account_identity.extract(email=account.get("emailAddress")).get("email", "previous Claude account")
        else:
            selected, entry = select(accounts, entries, selector, plan)
            if expected_target is not None:
                from credential_state import fingerprint
                if fingerprint(entry, "claude") != expected_target:
                    fail("The target credential changed. Refresh and confirm the switch again.")
            if require_available:
                import datetime as dt
                from claude_usage import UTC, report, recommendation
                usage = report([selected], store, dt.datetime.now(UTC), entries)["accounts"][0]
                if recommendation(usage, dt.datetime.now(UTC))[0] >= 2:
                    fail("The confirmed subscription no longer has verified available usage. Refresh and choose again.")
                # The preview's check may be a minute old. An explicit --switch still may.
                state = (auth_renewal.records(store, key).get(selected["id"]) or {}).get("state")
                if auth_renewal.last_minutes(state, entry.get("expires_at"), time.time()):
                    fail("Not switched: that login ends soon. Refresh and choose again.")
            oauth, account = target_auth(selected, entry)
            handoff = auth_renewal.claude_handoff(store, key, selected['id'], entry)
            if handoff is not None:
                # The first-party CLI becomes the sole renewal owner. Retiring
                # our grant is committed under the same vault lock before writes.
                oauth = handoff
            label = account["emailAddress"]
        selection = {} if undo else {"account_id": selected["id"], "plan": selected["plan"],
                                    "selection": "recommended" if automatic else "explicit"}
        with ExitStack() as stack:
            credentials = JsonFile(credential_path, private=True)
            stack.callback(credentials.close)
            metadata = JsonFile(metadata_path)
            stack.callback(metadata.close)

            mirrored = None

            def before_write():
                # Claude Code may have rotated its grant since the sync above. It
                # cannot any more, so save the grant this switch is replacing.
                nonlocal mirrored
                if not undo:
                    mirrored = cli_ownership.mirror_outgoing(store, key)
            guard = stack.enter_context(locks(credentials, metadata, before_write)) if not dry_run else lambda: None
            before_creds, before_meta = credentials.read()[0], metadata.read()[0]
            current = live.json_object(before_creds)
            config = live.json_object(before_meta)
            if not isinstance(current.get("claudeAiOauth"), dict) or not isinstance(config.get("oauthAccount"), dict):
                fail("Existing Claude authentication fields are missing; switch refused.")
            if current.get("enterpriseGateway") or config.get("primaryApiKey"):
                fail("Gateway or Console API authentication is also configured; switching would not reliably select a Claude subscription.")
            if expected_current is not None:
                from credential_state import fingerprint
                current_token = current["claudeAiOauth"].get("accessToken")
                if not isinstance(current_token, str) or fingerprint({"access_token": current_token}, "claude") != expected_current:
                    fail("The current Claude login changed while confirming. Refresh and choose again; no auth changed.")
            if undo and current["claudeAiOauth"].get("accessToken") != backup["installed_token"]:
                fail("Claude authentication changed since the switch; undo refused to avoid overwriting it.")
            if undo and oauth.get("refreshToken") and any(
                    item["auth"].get("claudeAiOauth", {}).get("refreshToken") == oauth["refreshToken"]
                    for item in auth_renewal.records(store, key).values()):
                fail("The previous login is maintained by QuotaHop again; reinstalling this older copy could sign it out. Use --switch EMAIL instead.")
            # Also when it rotated since the target was read: that copy is now outdated.
            if (not undo and handoff is None and (current["claudeAiOauth"].get("accessToken") == oauth["accessToken"]
                                                  or mirrored == selected["id"])):
                return {"message": "This Claude access token is already selected; no files changed.", "account_name": label, "changed": False, **selection}
            # Preflight replacement before storing backup or touching live files.
            replace_value(before_creds, "claudeAiOauth", oauth)
            replace_value(before_meta, "oauthAccount", account)
            if dry_run:
                return {"message": "Dry run: would replace only claudeAiOauth and oauthAccount; no Claude files changed.",
                        "account_name": label, "changed": False, **selection}
            if authorize is not None and not authorize():
                fail("Panel was locked before the switch. No authentication changed.")
            try:
                record = store.read(BACKUP)
            except FileNotFoundError:
                record = None
            except OSError:
                raise  # It may be a good record: stop before replacing it.
            except Exception:
                record = None  # Damaged: nothing to put back.
            if not undo:
                backup = {"paths": [str(credentials.path), str(metadata.path)], "installed_token": oauth["accessToken"],
                          "claudeAiOauth": current["claudeAiOauth"], "oauthAccount": config["oauthAccount"]}
                if mirrored is not None:
                    backup["account_id"] = mirrored
            try:
                if not undo:
                    store.write(BACKUP, live.encrypt_vault(backup, key, salt), replace=True)
                if handoff is not None:
                    auth_renewal.commit_claude_handoff(store, key, selected['id'], entry)
                apply(credentials, metadata, oauth, account, before_creds, before_meta, guard)
            except BaseException:
                # Rolled back: the earlier undo record is the right one again, even
                # if other fields changed. Never hide the original error.
                try:
                    installed = live.json_object(credentials.read()[0]).get("claudeAiOauth")
                    if (not undo and record is not None and isinstance(installed, dict)
                            and installed.get("accessToken") == current["claudeAiOauth"].get("accessToken")):
                        store.write(BACKUP, record, replace=True)
                except Exception:
                    pass
                raise
            # Keep the new record if it holds the only copy of the login just replaced.
            replaced = current["claudeAiOauth"]
            if undo:
                try:
                    saved_here = cli_ownership.return_replaced(store, key, replaced)
                    if replaced.get("refreshToken") and not saved_here:
                        store.write(BACKUP, live.encrypt_vault({**backup, "installed_token": oauth["accessToken"], "account_id": None,
                            "claudeAiOauth": replaced, "oauthAccount": config["oauthAccount"]}, key, salt), replace=True)
                    else:
                        store.delete(BACKUP)
                    auth_renewal.write_status(store, key, accounts)
                except (live.LiveError, OSError):
                    unsaved = True  # The undo itself is done, so say so rather than fail.
            elif restored and (mirrored is not None or not replaced.get("refreshToken")):
                store.delete(BACKUP)
        from claude_usage import duration
        reclaimed = False
        if not undo:
            try:
                # The CLI now holds the target. Return the outgoing grant to
                # QuotaHop's renewal so the previous account stays signed in.
                cli_ownership.sync(store, key, force=True)
                reclaimed = True
                auth_renewal.write_status(store, key, accounts)
            except live.LiveError:
                pass
        return {"message": ("Restored the previous Claude Code authentication. The login it replaced could not be saved for renewal: sign in to that one again when you next need it." if unsaved else
                "Restored the previous Claude Code authentication." if undo or restored else
                "Switched Claude Code. Claude Code renews this login while active; the previous login returned to QuotaHop's background renewal." if handoff is not None and reclaimed else
                "Switched Claude Code. Claude Code renews this login while active; QuotaHop will take back the previous login when its background worker next runs." if handoff is not None else
                f"Switched Claude Code. This saved login cannot renew itself: it lasts {duration(oauth['expiresAt'] / 1000 - time.time())}, then Claude Code asks you to sign in. "
                "For a login that renews, run --auth-enroll EMAIL. Existing sessions may need to reload credentials."),
                "account_name": label, "changed": True, **selection}
    except OSError:
        fail("Cannot read/write the Claude authentication files safely. Check access and permissions; no login or refresh was attempted.")
    finally:
        fcntl.flock(store.fd, fcntl.LOCK_UN)
