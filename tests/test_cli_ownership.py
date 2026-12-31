"""Single-owner hand-back between Claude Code and QuotaHop. Fake files only."""
import contextlib
import datetime as dt
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import auth_renewal as renewal
import claude_switch as switch
import claude_usage as app
import cli_ownership as ownership
import credential_state
import live_usage as live
import panel_switch
import usage_panel

KEY, SALT = b"k" * 32, b"s" * 16
IDS = {"a": ("00000000-0000-4000-8000-00000000000a", "a@example.test"),
       "b": ("00000000-0000-4000-8000-00000000000b", "b@example.test")}
ORG = "00000000-0000-4000-8000-0000000000ff"



_hermetic = []


def setUpModule():
    # Renewal cycles must never probe real hosts or pop desktop notifications.
    from unittest.mock import patch as _patch
    for target, kwargs in (('auth_renewal.check_network', {}), ('desktop_notify.send', {'return_value': True})):
        patcher = _patch(target, **kwargs)
        patcher.start()
        _hermetic.append(patcher)


def tearDownModule():
    while _hermetic:
        _hermetic.pop().stop()

def binding(name):
    return {"account_uuid": IDS[name][0], "organization_uuid": ORG}


def profile_for(token):
    name = "a" if "-A-" in token else "b" if "-B-" in token else None
    if name is None:
        raise live.LiveError("authentication_error", "unknown")
    return {"account": {"uuid": IDS[name][0], "email": IDS[name][1], "display_name": name},
            "organization": {"uuid": ORG, "organization_type": "claude_max", "rate_limit_tier": "tier"}}


def oauth(name, serial):
    return {"accessToken": f"FAKE-{name.upper()}-ACCESS-{serial}", "refreshToken": f"FAKE-{name.upper()}-REFRESH-{serial}",
            "expiresAt": int((time.time() + 8 * 3600) * 1000), "refreshTokenExpiresAt": int((time.time() + 30 * 86400) * 1000),
            "scopes": ["user:inference", "user:profile"], "subscriptionType": "max", "rateLimitTier": "tier"}


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.store = app.Store(root / "tool", create=True)
        self.addCleanup(self.store.__exit__, None, None, None)
        self.claude = root / "home" / ".claude"
        self.claude.mkdir(parents=True, mode=0o700)
        self.creds, self.meta = self.claude / ".credentials.json", root / "home" / ".claude.json"
        self.meta.write_text(json.dumps({"theme": "dark", "oauthAccount": {"emailAddress": IDS["a"][1]}}))
        self.accounts = [{"id": "max-a", "name": IDS["a"][1], "plan": "max_20x"},
                         {"id": "max-b", "name": IDS["b"][1], "plan": "max_20x"}]
        self.store.write("accounts.json", {"accounts": self.accounts})
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, {}, clear=True))
        stack.enter_context(patch.object(switch, "paths", return_value=(self.creds, self.meta)))
        stack.enter_context(patch.object(live.vault_cache, "get", return_value=KEY))
        self.profile = stack.enter_context(patch.object(switch.ProfileClient, "request",
                                                        side_effect=lambda method, url, token: profile_for(token)))
        self.renew = stack.enter_context(patch("owned_claude.perform", side_effect=AssertionError("unexpected renewal")))
        ownership._seen.clear()

    def write_cli(self, value):
        self.creds.write_text(json.dumps({"designOauth": {"accessToken": "FAKE-DESIGN"}, "claudeAiOauth": value}))
        self.creds.chmod(0o600)

    def cli(self):
        return json.loads(self.creds.read_text())["claudeAiOauth"]

    def install(self, a_state, a_oauth, b_state="ready", b_oauth=None):
        """Registry/vault with A and B grants in the given ownership states."""
        b_oauth = b_oauth or oauth("b", 1)
        saved, entries = {}, {}
        for ident, name, state, value in (("max-a", "a", a_state, a_oauth), ("max-b", "b", b_state, b_oauth)):
            entry = {**ownership.entry_for({"claudeAiOauth": value}), "claude_identity": binding(name)}
            saved[ident] = {"origin": renewal.ORIGINS["claude"], "auth": {"claudeAiOauth": value}, "entry": entry,
                            "state": "ready" if state == "legacy" else state, "next_at": entry["expires_at"] - 300,
                            "published": renewal.digest(entry), "updated_at": time.time()}
            if state != "legacy":
                saved[ident]["ownership"] = "cli" if state == "cli_owned" else "private"
            entries[ident] = entry
        self.store.write(renewal.REGISTRY, renewal.seal(saved, KEY), replace=True)
        self.store.write("vault.json", live.encrypt_vault(entries, KEY, SALT), replace=True)

    def records(self):
        return renewal.records(self.store, KEY)

    def sync(self):
        with renewal.vault_lock(self.store):
            return ownership.sync(self.store, KEY, force=True)

    def test_mirror_follows_claude_code_renewal_without_refreshing(self):
        self.install("cli_owned", oauth("a", 1))
        self.write_cli(oauth("a", 2))  # Claude Code rotated A's grant itself.
        self.assertEqual(self.sync(), "max-a")
        item = self.records()["max-a"]
        self.assertEqual(item["state"], "cli_owned")
        self.assertEqual(item["auth"]["claudeAiOauth"]["refreshToken"], "FAKE-A-REFRESH-2")
        self.assertEqual(live.load_vault(self.store)["max-a"]["access_token"], "FAKE-A-ACCESS-2")
        self.renew.assert_not_called()

    def rotate_during_target_check(self, value):
        """Claude Code renews its own login while the switch reads the target's profile."""
        def request(method, url, token):
            if "-B-" in token:
                self.write_cli(value)
            return profile_for(token)
        self.profile.side_effect = request

    def switch_to_b(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = app.main(["--data-dir", str(Path(self.tmp.name) / "tool"), "--json", "--switch", "max-b"])
        self.assertNotIn("FAKE-", out.getvalue() + err.getvalue())
        return code, out.getvalue() + err.getvalue()

    def test_switch_keeps_a_grant_claude_code_rotated_during_the_switch(self):
        self.install("cli_owned", oauth("a", 1))
        self.write_cli(oauth("a", 1))
        self.rotate_during_target_check(oauth("a", 2))
        code, text = self.switch_to_b()
        self.assertEqual(code, 0, text)
        self.assertEqual(self.cli()["refreshToken"], "FAKE-B-REFRESH-1")
        item = self.records()["max-a"]
        self.assertEqual((item["state"], item["auth"]["claudeAiOauth"]["refreshToken"]), ("ready", "FAKE-A-REFRESH-2"))
        self.assertEqual(live.load_vault(self.store)["max-a"]["access_token"], "FAKE-A-ACCESS-2")

    def test_switch_refuses_when_a_login_changed_mid_switch_cannot_be_matched(self):
        self.install("cli_owned", oauth("a", 1))
        self.write_cli(oauth("a", 1))
        self.rotate_during_target_check(oauth("c", 1))  # Unknown to the fake profile endpoint.
        code, text = self.switch_to_b()
        self.assertNotEqual(code, 0)
        self.assertIn("retry the switch", text)
        self.assertEqual(self.cli()["refreshToken"], "FAKE-C-REFRESH-1")
        self.assertEqual({k: (v["state"], v["auth"]["claudeAiOauth"]["refreshToken"]) for k, v in self.records().items()},
                         {"max-a": ("cli_owned", "FAKE-A-REFRESH-1"), "max-b": ("ready", "FAKE-B-REFRESH-1")})
        self.assertEqual([p.name for p in self.claude.iterdir()], [".credentials.json"])  # Locks released.

    def test_repeated_switch_still_refuses_while_the_login_cannot_be_matched(self):
        # Nothing changes between the two attempts, so only the saved copy tells.
        self.install("cli_owned", oauth("a", 1))
        self.write_cli(oauth("a", 2))
        self.profile.side_effect = lambda method, url, token: (_ for _ in ()).throw(
            live.LiveError("rate_limited", "fake")) if "-A-" in token else profile_for(token)
        for _ in range(2):
            code, text = self.switch_to_b()
            self.assertNotEqual(code, 0)
            self.assertIn("retry the switch", text)
            self.assertEqual(self.cli()["refreshToken"], "FAKE-A-REFRESH-2")
        self.profile.side_effect = lambda method, url, token: profile_for(token)
        code, text = self.switch_to_b()
        self.assertEqual(code, 0, text)
        self.assertEqual(self.records()["max-a"]["auth"]["claudeAiOauth"]["refreshToken"], "FAKE-A-REFRESH-2")

    def test_switch_refuses_to_drop_an_expired_unsaved_copy(self):
        self.install("cli_owned", oauth("a", 1))
        self.write_cli({**oauth("a", 2), "expiresAt": int((time.time() - 60) * 1000)})
        code, text = self.switch_to_b()
        self.assertNotEqual(code, 0)
        self.assertIn("Claude Code", text)
        self.assertEqual(self.cli()["refreshToken"], "FAKE-A-REFRESH-2")

    def test_switch_refuses_while_an_unbound_or_older_record_may_be_the_login(self):
        for state, expired in (("cli_owned", False), ("legacy", True)):
            with self.subTest(state):
                self.install(state, oauth("a", 1))
                if state == "cli_owned":
                    saved, entries = self.records(), live.load_vault(self.store)
                    del saved["max-a"]["entry"]["claude_identity"], entries["max-a"]["claude_identity"]
                    self.store.write(renewal.REGISTRY, renewal.seal(saved, KEY), replace=True)
                    self.store.write("vault.json", live.encrypt_vault(entries, KEY, SALT), replace=True)
                self.write_cli({**oauth("a", 2), **({"expiresAt": int((time.time() - 60) * 1000)} if expired else {})})
                code, text = self.switch_to_b()
                self.assertNotEqual(code, 0)
                self.assertIn("--auth-forget", text)
                self.assertEqual(self.cli()["refreshToken"], "FAKE-A-REFRESH-2")
                # The way out named in the message.
                renewal.forget(self.store, self.accounts, IDS["a"][1])
                code, text = self.switch_to_b()
                self.assertEqual(code, 0, text)

    def test_switch_refuses_when_only_the_second_profile_check_names_the_login(self):
        # The first check fails, so the renewed copy was never saved.
        self.install("cli_owned", oauth("a", 1))
        self.write_cli(oauth("a", 1))
        calls = []

        def request(method, url, token):
            if "-B-" in token:
                self.write_cli(oauth("a", 2))
            else:
                calls.append(token)
                if len(calls) == 1:
                    raise live.LiveError("network_error", "fake")
            return profile_for(token)
        self.profile.side_effect = request
        code, text = self.switch_to_b()
        self.assertGreaterEqual(len(calls), 2)
        self.assertNotEqual(code, 0, text)
        self.assertIn("retry the switch", text)
        self.assertEqual(self.cli()["refreshToken"], "FAKE-A-REFRESH-2")
        code, text = self.switch_to_b()
        self.assertEqual(code, 0, text)
        self.assertEqual(self.records()["max-a"]["auth"]["claudeAiOauth"]["refreshToken"], "FAKE-A-REFRESH-2")

    def assert_refused(self, name):
        """The switch fails, names the saved subscription to forget and changes no file."""
        def files():
            tool = Path(self.tmp.name) / "tool"
            return {p: p.read_bytes() for p in (self.creds, self.meta, *tool.glob("*.json"))}
        before = files()
        code, text = self.switch_to_b()
        self.assertNotEqual(code, 0, text)
        self.assertIn("--auth-forget", text)
        self.assertIn(f"({name} --plan max_20x)", text)
        self.assertEqual(files(), before)

    def unbind_a(self, identity, name):
        """A as captured before its account binding was known, with this local identity."""
        saved, entries = self.records(), live.load_vault(self.store)
        for entry in (saved["max-a"]["entry"], entries["max-a"]):
            entry.pop("claude_identity", None)
            entry["identity"] = identity
        self.accounts[0]["name"] = name
        self.store.write("accounts.json", {"accounts": self.accounts}, replace=True)
        self.store.write(renewal.REGISTRY, renewal.seal(saved, KEY), replace=True)
        self.store.write("vault.json", live.encrypt_vault(entries, KEY, SALT), replace=True)

    def test_switch_refuses_while_a_login_saved_under_a_label_may_be_the_one(self):
        self.install("cli_owned", oauth("a", 1))
        self.unbind_a({"name": "Work account"}, "Work account")
        self.write_cli(oauth("a", 2))
        for _ in range(2):
            self.assert_refused("Work account")
        # The way out named in the message also takes the label.
        renewal.forget(self.store, self.accounts, "Work account")
        code, text = self.switch_to_b()
        self.assertEqual(code, 0, text)

    def test_refresh_lets_a_switch_refused_for_a_label_continue(self):
        self.install("cli_owned", oauth("a", 1))
        self.unbind_a({"name": "Work account"}, "Work account")
        self.write_cli(oauth("a", 2))
        self.assert_refused("Work account")
        import saved_refresh
        saved_refresh.refresh(self.store, self.accounts)
        code, text = self.switch_to_b()
        self.assertEqual(code, 0, text)
        self.assertEqual(self.records()["max-a"]["auth"]["claudeAiOauth"]["refreshToken"], "FAKE-A-REFRESH-2")

    def test_switch_refuses_when_the_profile_names_no_email(self):
        self.install("cli_owned", oauth("a", 1))
        self.unbind_a({"email": IDS["a"][1]}, IDS["a"][1])
        self.write_cli(oauth("a", 2))
        self.profile.side_effect = lambda method, url, token: (
            {**profile_for(token), "account": {"uuid": IDS["a"][0]}} if "-A-" in token else profile_for(token))
        self.assert_refused(IDS["a"][1])

    def test_switch_refuses_when_the_same_subscription_changed_plan(self):
        self.install("cli_owned", oauth("a", 1))
        self.write_cli(oauth("a", 2))
        self.profile.side_effect = lambda method, url, token: (
            {**profile_for(token), "organization": {"uuid": ORG, "organization_type": "claude_pro"}}
            if "-A-" in token else profile_for(token))
        self.assert_refused(IDS["a"][1])
        renewal.forget(self.store, self.accounts, IDS["a"][1])
        code, text = self.switch_to_b()
        self.assertEqual(code, 0, text)

    def test_switch_refuses_when_an_unbound_subscription_changed_plan(self):
        self.install("cli_owned", oauth("a", 1))
        self.unbind_a({"email": IDS["a"][1]}, IDS["a"][1])
        self.write_cli(oauth("a", 2))
        self.profile.side_effect = lambda method, url, token: (
            {**profile_for(token), "organization": {"uuid": ORG, "organization_type": "claude_pro"}}
            if "-A-" in token else profile_for(token))
        self.assert_refused(IDS["a"][1])

    def test_refusal_names_only_the_subscription_the_login_can_be(self):
        # D is held too, but the profile shows the login is A's.
        self.accounts.append({"id": "max-d", "name": "d@example.test", "plan": "max_20x"})
        self.store.write("accounts.json", {"accounts": self.accounts}, replace=True)
        self.install("cli_owned", oauth("a", 1))
        saved, entries = self.records(), live.load_vault(self.store)
        entry = {**ownership.entry_for({"claudeAiOauth": oauth("d", 1)}), "claude_identity": {
            "account_uuid": "00000000-0000-4000-8000-00000000000d", "organization_uuid": ORG}}
        saved["max-d"] = {**saved["max-a"], "auth": {"claudeAiOauth": oauth("d", 1)}, "entry": entry,
                          "state": "legacy_hold", "published": renewal.digest(entry)}
        entries["max-d"] = entry
        self.store.write(renewal.REGISTRY, renewal.seal(saved, KEY), replace=True)
        self.store.write("vault.json", live.encrypt_vault(entries, KEY, SALT), replace=True)
        self.write_cli(oauth("a", 2))
        self.profile.side_effect = lambda method, url, token: (
            {**profile_for(token), "organization": {"uuid": ORG, "organization_type": "claude_pro"}}
            if "-A-" in token else profile_for(token))
        self.assert_refused(IDS["a"][1])

    def test_forgetting_a_subscription_saved_twice_clears_the_refusal(self):
        # A is saved twice; D is also held but is a different subscription.
        self.accounts += [{"id": "max-a2", "name": "a second", "plan": "max_20x"},
                          {"id": "max-d", "name": "d@example.test", "plan": "max_20x"}]
        self.store.write("accounts.json", {"accounts": self.accounts}, replace=True)
        self.install("cli_owned", oauth("a", 1))
        saved, entries = self.records(), live.load_vault(self.store)
        for ident, name, bound in (("max-a2", "x", binding("a")), ("max-d", "d", {
                "account_uuid": "00000000-0000-4000-8000-00000000000d", "organization_uuid": ORG})):
            entry = {**ownership.entry_for({"claudeAiOauth": oauth(name, 1)}), "claude_identity": bound}
            saved[ident] = {**saved["max-a"], "auth": {"claudeAiOauth": oauth(name, 1)}, "entry": entry,
                            "state": "legacy_hold", "published": renewal.digest(entry)}
            entries[ident] = entry
        self.store.write(renewal.REGISTRY, renewal.seal(saved, KEY), replace=True)
        self.store.write("vault.json", live.encrypt_vault(entries, KEY, SALT), replace=True)
        self.write_cli(oauth("a", 2))
        code, text = self.switch_to_b()
        self.assertNotEqual(code, 0)
        self.assertIn("a second", text)
        self.assertNotIn("d@example.test", text)
        renewal.forget(self.store, self.accounts, IDS["a"][1])
        renewal.forget(self.store, self.accounts, "a second")
        code, text = self.switch_to_b()
        self.assertEqual(code, 0, text)
        self.assertEqual(self.records()["max-d"]["auth"]["claudeAiOauth"]["refreshToken"], "FAKE-D-REFRESH-1")

    def save_twice_without_renewal(self):
        """A second and third copy of A that only hold an access token, both bound to A."""
        self.accounts += [{"id": f"max-a{n}", "name": f"copy {n}", "plan": "max_20x"} for n in (2, 3)]
        self.store.write("accounts.json", {"accounts": self.accounts}, replace=True)
        entries = live.load_vault(self.store)
        for n in (2, 3):
            entries[f"max-a{n}"] = {**ownership.entry_for({"claudeAiOauth": oauth("x", n)}), "claude_identity": binding("a")}
        self.store.write("vault.json", live.encrypt_vault(entries, KEY, SALT), replace=True)

    def test_copies_without_renewal_do_not_hide_the_label_that_may_hold_the_login(self):
        self.install("cli_owned", oauth("a", 1))
        self.unbind_a({"name": "Work account"}, "Work account")
        self.save_twice_without_renewal()
        self.write_cli(oauth("a", 2))
        self.assert_refused("Work account")
        renewal.forget(self.store, self.accounts, "Work account")
        code, text = self.switch_to_b()
        self.assertEqual(code, 0, text)

    def test_copies_without_renewal_do_not_block_when_the_saved_email_differs(self):
        self.install("cli_owned", oauth("a", 1))
        self.unbind_a({"email": "d@example.test"}, "Work account")
        self.save_twice_without_renewal()
        self.write_cli(oauth("a", 2))
        code, text = self.switch_to_b()
        self.assertEqual(code, 0, text)

    def test_switch_refuses_when_the_matched_login_cannot_be_saved(self):
        self.install("cli_owned", oauth("a", 1))
        self.write_cli({**oauth("a", 2), "clientId": "not-a-uuid"})
        self.assert_refused(IDS["a"][1])
        renewal.forget(self.store, self.accounts, IDS["a"][1])
        code, text = self.switch_to_b()
        self.assertEqual(code, 0, text)

    def test_switch_still_works_when_the_saved_email_rules_the_login_out(self):
        self.install("cli_owned", oauth("a", 1))
        self.unbind_a({"email": IDS["a"][1]}, "Work account")
        self.write_cli(oauth("c", 1))
        self.profile.side_effect = lambda method, url, token: (
            {**profile_for("FAKE-A-ACCESS"), "account": {"uuid": "00000000-0000-4000-8000-00000000000c", "email": "c@example.test"}}
            if "-C-" in token else profile_for(token))
        code, text = self.switch_to_b()
        self.assertEqual(code, 0, text)

    def test_refresh_lets_a_refused_switch_continue(self):
        self.install("cli_owned", oauth("a", 1))
        saved, entries = self.records(), live.load_vault(self.store)
        del saved["max-a"]["entry"]["claude_identity"], entries["max-a"]["claude_identity"]
        self.store.write(renewal.REGISTRY, renewal.seal(saved, KEY), replace=True)
        self.store.write("vault.json", live.encrypt_vault(entries, KEY, SALT), replace=True)
        self.write_cli(oauth("a", 2))
        import saved_refresh
        saved_refresh.refresh(self.store, self.accounts)
        code, text = self.switch_to_b()
        self.assertEqual(code, 0, text)
        self.assertEqual(self.records()["max-a"]["auth"]["claudeAiOauth"]["refreshToken"], "FAKE-A-REFRESH-2")

    def test_switch_away_from_a_login_quotahop_does_not_save_still_works(self):
        self.install("cli_owned", oauth("a", 1))
        self.write_cli(oauth("c", 1))
        self.profile.side_effect = lambda method, url, token: (
            {**profile_for("FAKE-A-ACCESS"), "account": {"uuid": "00000000-0000-4000-8000-00000000000c", "email": "c@example.test"}}
            if "-C-" in token else profile_for(token))
        code, text = self.switch_to_b()
        self.assertEqual(code, 0, text)
        self.assertEqual(self.cli()["refreshToken"], "FAKE-B-REFRESH-1")

    def test_switch_to_the_active_login_never_overwrites_its_rotated_grant(self):
        self.install("ready", oauth("a", 1), "cli_owned", oauth("b", 1))
        self.write_cli(oauth("b", 1))
        self.rotate_during_target_check(oauth("b", 2))
        code, text = self.switch_to_b()
        self.assertEqual(code, 0, text)
        self.assertFalse(json.loads(text)["changed"])
        self.assertEqual(self.cli()["refreshToken"], "FAKE-B-REFRESH-2")
        self.assertEqual(self.records()["max-b"]["auth"]["claudeAiOauth"]["refreshToken"], "FAKE-B-REFRESH-2")

    def test_older_stopped_record_waits_for_an_ownership_check(self):
        for state in ("suspended", "in_flight"):
            with self.subTest(state):
                self.install("legacy", oauth("a", 1), "ready", oauth("b", 1))
                saved = self.records()
                saved["max-a"].update(state=state, next_at=time.time() - 1)
                self.store.write(renewal.REGISTRY, renewal.seal(saved, KEY), replace=True)
                self.write_cli(oauth("c", 1))  # Cannot be matched, so A may still be in use.
                ownership._seen.clear()
                renewal.cycle(self.store, KEY)
                self.renew.assert_not_called()
                self.assertEqual(self.records()["max-a"]["state"], "legacy_hold")

    def test_switch_returns_outgoing_grant_to_quotahop_renewal(self):
        self.install("cli_owned", oauth("a", 1))
        self.write_cli(oauth("a", 2))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = app.main(["--data-dir", str(Path(self.tmp.name) / "tool"), "--json", "--switch", "max-b"])
        self.assertEqual(code, 0, out.getvalue() + err.getvalue())
        self.assertIn("returned to QuotaHop", json.loads(out.getvalue())["message"])
        self.assertNotIn("FAKE-", out.getvalue() + err.getvalue())
        self.assertEqual(self.cli()["refreshToken"], "FAKE-B-REFRESH-1")  # full grant: Claude Code renews B
        saved = self.records()
        self.assertEqual(saved["max-b"]["state"], "cli_owned")
        # A comes back with Claude Code's latest copy, not the stale handed-over one.
        self.assertEqual((saved["max-a"]["state"], saved["max-a"]["auth"]["claudeAiOauth"]["refreshToken"]),
                         ("ready", "FAKE-A-REFRESH-2"))
        self.assertEqual(json.loads(self.creds.read_text())["designOauth"], {"accessToken": "FAKE-DESIGN"})
        self.assertFalse((self.claude / ".oauth_refresh.lock").exists())
        # The worker renews A when due and never touches B, which Claude Code holds.
        fresh = oauth("a", 3)
        self.renew.side_effect = None
        self.renew.return_value = ({"claudeAiOauth": fresh},
                                   {**ownership.entry_for({"claudeAiOauth": fresh}), "claude_identity": binding("a")})
        renewal.cycle(self.store, KEY, now=time.time() + 9 * 3600)
        self.renew.assert_called_once()
        self.assertEqual(self.renew.call_args.args[0]["claudeAiOauth"]["refreshToken"], "FAKE-A-REFRESH-2")
        self.assertEqual(self.records()["max-b"]["state"], "cli_owned")

    def test_expired_sign_in_stops_without_sending_the_refresh_token(self):
        ended = {**oauth("a", 1), "refreshTokenExpiresAt": int((time.time() - 60) * 1000)}
        self.install("ready", ended, "ready", oauth("b", 1))
        with patch("desktop_notify.send") as send:
            renewal.cycle(self.store, KEY)
        self.renew.assert_not_called()
        item = self.records()["max-a"]
        self.assertEqual((item["state"], item["reason"]), ("suspended", "refresh_expired"))
        self.assertIn("A@EXAMPLE.TEST".lower(), send.call_args[0][1])
        rendered = renewal.render_status(renewal.status(self.store, self.accounts))
        self.assertIn("refresh expired", rendered)

    def test_refusal_names_expiry_only_when_sign_in_has_ended(self):
        # 30 s left: still sent (not yet ended), but refused because it ends in flight.
        for offset, reason in ((30, "refresh_expired"), (5 * 86400, "refresh_refused")):
            self.install("ready", {**oauth("a", 1), "refreshTokenExpiresAt": int((time.time() + offset) * 1000)})
            saved = self.records()
            saved["max-a"]["next_at"] = time.time() - 1
            self.store.write(renewal.REGISTRY, renewal.seal(saved, KEY), replace=True)
            self.renew.side_effect = live.LiveError("refresh_refused", "fake")
            self.renew.reset_mock()
            with patch("desktop_notify.send"):
                renewal.cycle(self.store, KEY)
            self.renew.assert_called_once()
            self.assertEqual(self.records()["max-a"]["reason"], reason)

    def test_sign_in_ending_soon_warns_once_and_shows_in_status(self):
        soon = {**oauth("a", 1), "refreshTokenExpiresAt": int((time.time() + 2 * 86400) * 1000)}
        self.install("ready", soon, "cli_owned", {**oauth("b", 1), "refreshTokenExpiresAt": int((time.time() + 86400) * 1000)})
        self.write_cli({**oauth("b", 1), "refreshTokenExpiresAt": int((time.time() + 86400) * 1000)})
        with patch("desktop_notify.send") as send:
            renewal.cycle(self.store, KEY)
            renewal.cycle(self.store, KEY)  # the CLI mirror is rewritten here; no second warning
        send.assert_called_once()
        title, message = send.call_args[0]
        self.assertIn("sign-in ending", title.lower())
        self.assertIn(IDS["a"][1], message)
        self.assertIn("/login", message)
        self.assertNotIn("FAKE", message)
        self.renew.assert_not_called()
        status = renewal.status(self.store, self.accounts)
        row = next(r for r in status["accounts"] if r["id"] == "max-a")
        self.assertAlmostEqual(row["signin_expires_at"], time.time() + 2 * 86400, delta=60)
        self.assertIn("! sign-in ends in", renewal.render_status(status))

    def test_manual_login_elsewhere_takes_back_previous_account(self):
        self.install("cli_owned", oauth("a", 1), "suspended", oauth("b", 1))
        self.write_cli(oauth("b", 7))  # User ran /login as B in Claude Code.
        self.assertEqual(self.sync(), "max-b")
        saved = self.records()
        self.assertEqual(saved["max-a"]["state"], "ready")
        self.assertEqual((saved["max-b"]["state"], saved["max-b"]["auth"]["claudeAiOauth"]["refreshToken"]),
                         ("cli_owned", "FAKE-B-REFRESH-7"))

    def test_unattributable_cli_login_never_creates_a_second_owner(self):
        self.install("cli_owned", oauth("a", 1))
        self.write_cli({**oauth("a", 2), "accessToken": "FAKE-UNKNOWN-ACCESS"})
        self.assertIsNone(self.sync())
        self.assertEqual(self.records()["max-a"]["state"], "cli_owned")

    def test_same_refresh_token_in_cli_is_never_renewed_by_quotahop(self):
        shared = oauth("a", 1)
        self.install("ready", shared)
        self.write_cli(shared)
        self.assertEqual(self.sync(), "max-a")
        self.assertEqual(self.records()["max-a"]["state"], "cli_owned")

    def test_legacy_hold_released_only_when_cli_holds_another_account(self):
        self.install("legacy", oauth("a", 1), "legacy", oauth("b", 1))
        self.write_cli(oauth("b", 1))
        self.assertEqual(self.sync(), "max-b")
        saved = self.records()
        self.assertEqual(saved["max-a"]["state"], "ready")
        self.assertEqual(saved["max-b"]["state"], "cli_owned")

    def test_renewal_keeps_binding_without_a_post_refresh_profile_request(self):
        self.install("ready", oauth("a", 1), "cli_owned", oauth("b", 1))
        self.write_cli(oauth("b", 1))
        fresh = oauth("a", 2)
        self.renew.side_effect = None
        self.renew.return_value = ({"claudeAiOauth": fresh}, ownership.entry_for({"claudeAiOauth": fresh}))
        renewal.cycle(self.store, KEY, now=time.time() + 9 * 3600)
        item = self.records()["max-a"]
        self.assertEqual((item["state"], item["entry"]["claude_identity"]), ("ready", binding("a")))
        self.assertEqual(live.load_vault(self.store)["max-a"]["access_token"], "FAKE-A-ACCESS-2")

    def test_unlock_restarts_stopped_worker_only_when_grants_need_it(self):
        with patch.object(renewal, "start") as start:
            self.assertFalse(renewal.ensure_running(self.store, KEY))  # nothing enrolled
            self.install("ready", oauth("a", 1))
            self.assertTrue(renewal.ensure_running(self.store, KEY))
            start.assert_called_once_with(self.store, self.store.path, key=KEY)
            with renewal.worker_lock(self.store):  # already running
                self.assertFalse(renewal.ensure_running(self.store, KEY))
            start.side_effect = live.LiveError("worker_start", "fake")
            self.assertFalse(renewal.ensure_running(self.store, KEY))

    def test_explicit_stop_survives_unlocks_until_background_start(self):
        self.install("ready", oauth("a", 1))
        with patch.object(renewal, "start") as start:
            renewal.stop(self.store)  # worker not running: records the intent
            self.assertFalse(renewal.ensure_running(self.store, KEY))
            start.assert_not_called()
            self.store.delete(renewal.STOP)  # what --background start does
            self.assertTrue(renewal.ensure_running(self.store, KEY))

    def test_login_in_claude_code_adopts_a_captured_only_account(self):
        # B was only captured (access token, no QuotaHop grant); the user then
        # signed in as B in Claude Code. QuotaHop mirrors it and keeps it later.
        self.install("cli_owned", oauth("a", 1))
        saved = self.records()
        del saved["max-b"]
        self.store.write(renewal.REGISTRY, renewal.seal(saved, KEY), replace=True)
        self.write_cli(oauth("b", 4))
        self.assertEqual(self.sync(), "max-b")
        saved = self.records()
        self.assertEqual((saved["max-b"]["state"], saved["max-b"]["auth"]["claudeAiOauth"]["refreshToken"]),
                         ("cli_owned", "FAKE-B-REFRESH-4"))
        self.assertEqual(saved["max-a"]["state"], "ready")

    def test_refresh_lock_waits_for_claude_and_never_breaks_its_lock(self):
        (self.claude / ".oauth_refresh.lock").mkdir()
        with patch.object(ownership, "LOCK_WAIT", 0.3), self.assertRaises(live.LiveError) as caught:
            with ownership.refresh_locks(self.claude):
                pass
        self.assertEqual(caught.exception.code, "claude_refreshing")
        self.assertTrue((self.claude / ".oauth_refresh.lock").is_dir())
        (self.claude / ".oauth_refresh.lock").rmdir()
        with ownership.refresh_locks(self.claude):
            self.assertTrue((self.claude / ".oauth_refresh.lock").is_dir())
            self.assertTrue((self.claude.parent / ".claude.lock").is_dir())
        self.assertFalse((self.claude / ".oauth_refresh.lock").exists())
        self.assertFalse((self.claude.parent / ".claude.lock").exists())

    def test_switch_then_undo_moves_both_logins_back(self):
        a, b = oauth("a", 1), oauth("b", 1)
        self.install("cli_owned", a, b_oauth=b)
        self.write_cli(a)
        switch.switch(self.store, self.accounts, "max-b")
        self.assertEqual(self.cli(), b)
        states = lambda: [r["state"] for r in renewal.status(self.store, self.accounts)["accounts"]]
        self.assertEqual(states(), ["ready", "cli_owned"])
        self.assertIn("Restored", switch.switch(self.store, self.accounts, undo=True)["message"])
        self.assertEqual(self.cli(), a)
        self.assertEqual(states(), ["cli_owned", "ready"])
        self.assertFalse((self.store.path / switch.BACKUP).exists())
        self.assertEqual({k: v["state"] for k, v in self.records().items()}, {"max-a": "cli_owned", "max-b": "ready"})

    def test_undo_brings_back_a_login_whose_row_was_removed_after_the_switch(self):
        a, b = oauth("a", 1), oauth("b", 1)
        self.install("cli_owned", a, b_oauth=b)
        self.write_cli(a)
        switch.switch(self.store, self.accounts, "max-b")
        live.remove_account(self.store, IDS["a"][1])
        accounts = [account for account in self.accounts if account["id"] == "max-b"]
        self.assertIn("Restored", switch.switch(self.store, accounts, undo=True)["message"])
        self.assertEqual(self.cli(), a)
        self.assertFalse((self.store.path / switch.BACKUP).exists())
        # QuotaHop renews the login it replaced again, though it does not know the one put back.
        self.assertEqual(self.records()["max-b"]["state"], "ready")
        self.assertEqual([r["state"] for r in renewal.status(self.store, accounts)["accounts"]], ["ready"])
        self.renew.side_effect = None
        fresh = {"claudeAiOauth": oauth("b", 2)}
        self.renew.return_value = (fresh, ownership.entry_for(fresh))
        renewal.cycle(self.store, KEY, now=time.time() + 8 * 3600 - 200)
        self.renew.assert_called_once()
        self.assertEqual(self.records()["max-b"]["auth"], fresh)
        self.assertTrue(switch.switch(self.store, accounts, "max-b")["changed"])
        self.assertEqual(self.cli(), fresh["claudeAiOauth"])

    def test_undo_says_when_the_login_it_replaced_could_not_be_saved(self):
        a, b = oauth("a", 1), oauth("b", 1)
        real = app.Store.write
        for name in (renewal.REGISTRY, switch.BACKUP):
            with self.subTest(name):
                self.store.write("accounts.json", {"accounts": self.accounts}, replace=True)
                self.install("cli_owned", a, b_oauth=b)
                self.write_cli(a)
                switch.switch(self.store, self.accounts, "max-b")
                live.remove_account(self.store, IDS["a"][1])
                if name == switch.BACKUP:
                    live.remove_account(self.store, IDS["b"][1])

                def write(store, target, *args, **kwargs):
                    if target == name:
                        raise OSError("fake disk full")
                    return real(store, target, *args, **kwargs)
                with patch.object(app.Store, "write", write):
                    message = switch.switch(self.store, [], undo=True)["message"]
                self.assertIn("Restored", message)
                self.assertIn("could not be saved", message)
                self.assertEqual(self.cli(), a)

    def test_undo_keeps_the_only_copy_of_the_login_it_replaces(self):
        a, b = oauth("a", 1), oauth("b", 1)
        self.install("cli_owned", a, b_oauth=b)
        self.write_cli(a)
        switch.switch(self.store, self.accounts, "max-b")
        for name in "ab":
            live.remove_account(self.store, IDS[name][1])
        # Both rows are gone, so the undo record is the only place left; undo works both ways.
        for expected in (a, b, a):
            self.assertTrue(switch.switch(self.store, [], undo=True)["changed"])
            self.assertEqual(self.cli(), expected)

    def test_undo_that_failed_half_way_can_be_tried_again(self):
        a, b = oauth("a", 1), oauth("b", 1)
        self.install("cli_owned", a, b_oauth=b)
        self.write_cli(a)
        switch.switch(self.store, self.accounts, "max-b")
        record = self.store.read(switch.BACKUP)
        real, failed = switch.JsonFile.write, []

        def write(file, *args):
            if file.path == self.meta and not failed:
                failed.append(1)
                raise OSError("fake disk full")
            return real(file, *args)
        with patch.object(switch.JsonFile, "write", write), self.assertRaises(live.LiveError):
            switch.switch(self.store, self.accounts, undo=True)
        self.assertEqual(self.cli(), b)
        self.assertEqual(self.store.read(switch.BACKUP), record)
        with patch.object(renewal, "commit_claude_handoff", side_effect=OSError("fake")), self.assertRaises(live.LiveError):
            switch.switch(self.store, self.accounts, undo=True)
        self.assertEqual((self.cli(), self.store.read(switch.BACKUP)), (b, record))
        self.assertTrue(switch.switch(self.store, self.accounts, undo=True)["changed"])
        self.assertEqual(self.cli(), a)
        self.assertEqual({k: v["state"] for k, v in self.records().items()}, {"max-a": "cli_owned", "max-b": "ready"})

    def test_failed_undo_keeps_its_record_when_other_fields_changed_meanwhile(self):
        for when in (self.creds, self.meta):  # before our first write; between the two
            with self.subTest(before=when.name):
                a, b = oauth("a", 1), oauth("b", 1)
                self.install("cli_owned", a, b_oauth=b)
                self.write_cli(a)
                switch.switch(self.store, self.accounts, "max-b")
                record = self.store.read(switch.BACKUP)
                real, failed = switch.JsonFile.write, []

                def write(file, *args):
                    if file.path == when and not failed:
                        failed.append(1)
                        value = self.cli() if when == self.meta else {**self.cli(), "rateLimitTier": "new-tier"}
                        self.creds.write_text(json.dumps({"designOauth": {"accessToken": "FAKE-DESIGN-2"}, "claudeAiOauth": value}))
                        if when == self.meta:
                            raise OSError("fake disk full")
                    return real(file, *args)
                with patch.object(switch.JsonFile, "write", write), self.assertRaises(live.LiveError):
                    switch.switch(self.store, self.accounts, undo=True)
                self.assertEqual((self.cli()["accessToken"], self.store.read(switch.BACKUP)), (b["accessToken"], record))
                self.assertTrue(switch.switch(self.store, self.accounts, undo=True)["changed"])
                self.assertEqual(self.cli(), a)
                self.assertEqual(json.loads(self.creds.read_text())["designOauth"], {"accessToken": "FAKE-DESIGN-2"})
                self.assertEqual({k: v["state"] for k, v in self.records().items()}, {"max-a": "cli_owned", "max-b": "ready"})

    def test_failed_undo_keeps_the_new_record_while_the_other_login_is_still_installed(self):
        a, b = oauth("a", 1), oauth("b", 1)
        self.install("cli_owned", a, b_oauth=b)
        self.write_cli(a)
        switch.switch(self.store, self.accounts, "max-b")
        record, real, calls = self.store.read(switch.BACKUP), switch.JsonFile.write, []

        def write(file, *args):
            calls.append(file.path)
            if len(calls) > 1:  # The second write and the rollback both fail.
                raise OSError("fake disk full")
            return real(file, *args)
        with patch.object(switch.JsonFile, "write", write), self.assertRaisesRegex(live.LiveError, "rollback could not finish"):
            switch.switch(self.store, self.accounts, undo=True)
        self.assertEqual(self.cli(), a)
        self.assertNotEqual(self.store.read(switch.BACKUP), record)

    def test_failed_switch_keeps_the_earlier_undo_record(self):
        # That record can hold the only copy of a login QuotaHop does not manage.
        a, b, c = oauth("a", 1), oauth("b", 1), oauth("c", 1)
        self.install("ready", a, b_oauth=b)
        self.meta.write_text(json.dumps({"oauthAccount": {"emailAddress": "c@example.test"}}))
        self.write_cli(c)
        switch.switch(self.store, self.accounts, "max-b")
        record, real = self.store.read(switch.BACKUP), switch.JsonFile.write
        self.assertNotIn("account_id", switch.read_backup(self.store, KEY, (self.creds, self.meta)))

        def write(file, *args):
            if file.path == self.meta:
                raise OSError("fake disk full")
            return real(file, *args)
        with patch.object(switch.JsonFile, "write", write), self.assertRaises(live.LiveError):
            switch.switch(self.store, self.accounts, "max-a")
        self.assertEqual((self.cli(), self.store.read(switch.BACKUP)), (b, record))
        self.assertTrue(switch.switch(self.store, self.accounts, undo=True)["changed"])
        self.assertEqual(self.cli(), c)

    def test_failed_switch_reports_its_own_error_when_the_record_cannot_be_put_back(self):
        a, b = oauth("a", 1), oauth("b", 1)
        self.install("cli_owned", a, b_oauth=b)
        self.write_cli(a)
        switch.switch(self.store, self.accounts, "max-b")
        real, records = self.store.write, []

        def store_write(name, *args, **kwargs):
            if name == switch.BACKUP:
                records.append(1)
                if len(records) > 1:
                    raise OSError("fake disk full")
            return real(name, *args, **kwargs)
        with patch.object(self.store, "write", store_write), \
                patch.object(switch, "apply", side_effect=live.LiveError("switch_refused", "the first error")), \
                self.assertRaisesRegex(live.LiveError, "the first error"):
            switch.switch(self.store, self.accounts, undo=True)
        self.assertEqual(len(records), 2)

    def test_switch_stops_unchanged_when_the_earlier_undo_record_cannot_be_read(self):
        a, b = oauth("a", 1), oauth("b", 1)
        self.install("cli_owned", a, b_oauth=b)
        self.write_cli(a)
        switch.switch(self.store, self.accounts, "max-b")
        record, real = self.store.read(switch.BACKUP), self.store.read

        def read(name):
            if name == switch.BACKUP:
                raise OSError("fake read error")
            return real(name)
        with patch.object(self.store, "read", read), self.assertRaises(live.LiveError):
            switch.switch(self.store, self.accounts, "max-a")
        self.assertEqual((self.cli(), self.store.read(switch.BACKUP)), (b, record))
        self.assertTrue(switch.switch(self.store, self.accounts, "max-a")["changed"])

    def test_automatic_switch_passes_over_a_login_kept_by_the_last_retry(self):
        # B's last retry gained seven minutes: reports may use them, a switch would strand Claude Code.
        old, short = oauth("b", 1), oauth("b", 2)
        old["expiresAt"], short["expiresAt"] = int((time.time() - 60) * 1000), int((time.time() + 420) * 1000)
        a = oauth("a", 1)
        self.install("cli_owned", a, b_oauth=old)
        saved = self.records()
        saved["max-b"].update(next_at=time.time() - 1, retry={"count": len(renewal.RETRY_DELAYS), "since": 5.0, "code": "auth_expiry"})
        self.store.write(renewal.REGISTRY, renewal.seal(saved, KEY), replace=True)
        self.write_cli(a)
        self.renew.side_effect = None
        self.renew.return_value = ({"claudeAiOauth": short}, ownership.entry_for({"claudeAiOauth": short}))
        renewal.cycle(self.store, KEY)
        self.assertEqual(self.records()["max-b"]["state"], "suspended")
        self.assertEqual(live.load_vault(self.store)["max-b"]["access_token"], short["accessToken"])
        with patch.object(live, "fetch", return_value={"five_hour": {"utilization": 10, "resets_at": None}, "seven_day": None}) as fetch:
            with self.assertRaisesRegex(live.LiveError, "1 auth not ready"):
                switch.switch(self.store, self.accounts, automatic=True, exclude={"max-a"})
            fetch.assert_not_called()
            self.assertEqual(self.cli(), a)
            # Also when it drops under the limit while usage is being checked.
            passes = iter((False, True))
            with patch.object(renewal, "last_minutes", side_effect=lambda *a: next(passes)), self.assertRaises(live.LiveError):
                switch.switch(self.store, self.accounts, automatic=True, exclude={"max-a"})
            fetch.assert_called_once()
            self.assertEqual((self.cli(), list(passes)), (a, []))
            self.assertTrue(switch.switch(self.store, self.accounts, "max-b")["changed"])  # Asked for by name.

    def test_panel_confirmation_refuses_a_login_that_reached_its_last_minutes(self):
        # Previewed just over the limit, confirmed just under it: the preview's check is out of date.
        a, short = oauth("a", 1), oauth("b", 1)
        short["expiresAt"] = int((time.time() + 610) * 1000)
        self.install("cli_owned", a, b_oauth=short)
        saved = self.records()
        saved["max-b"].update(state="suspended", reason="retries_exhausted")
        self.store.write(renewal.REGISTRY, renewal.seal(saved, KEY), replace=True)
        self.write_cli(a)
        now = dt.datetime.now(dt.timezone.utc)
        source = usage_panel.Source(self.store.path)
        source.key, source.locked = KEY, False
        entries = live.load_vault(self.store)
        confirmation = {"target": {"id": "max-b", "plan": "max_20x"}, "expires_at": now + dt.timedelta(seconds=60),
                        "current": credential_state.fingerprint(entries["max-a"], "claude"),
                        "target_state": credential_state.fingerprint(entries["max-b"], "claude")}
        later = now.timestamp() + 20
        with patch.object(source, "check", return_value=True), \
             patch.object(live, "fetch", return_value={"five_hour": {"utilization": 10, "resets_at": None}, "seven_day": None}):
            with patch.object(switch.time, "time", return_value=later), self.assertRaisesRegex(live.LiveError, "^Not switched: that login ends soon"):
                panel_switch.execute(source, confirmation, now + dt.timedelta(seconds=20))
            self.assertEqual(self.cli(), a)
            self.assertTrue(panel_switch.execute(source, confirmation, now)["changed"])  # Still over the limit.
            # One that still renews may be short: Claude Code renews it.
            saved["max-b"].update(state="ready", next_at=now.timestamp() + 60)
            saved["max-b"].pop("reason")
            self.store.write(renewal.REGISTRY, renewal.seal(saved, KEY), replace=True)
            self.write_cli(a)
            with patch.object(switch.time, "time", return_value=later):
                self.assertTrue(panel_switch.execute(source, confirmation, now + dt.timedelta(seconds=20))["changed"])


if __name__ == "__main__":
    unittest.main()
