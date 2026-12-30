"""Which saved subscription does Claude Code hold, and what may a switch replace?

The rules one by one, through sync() (the worker) and mirror_outgoing() (a
switch): real encrypted files, only the profile answer is fake.
"""
import os
import time
import unittest
from unittest.mock import patch

import auth_renewal as renewal
import cli_ownership as ownership
import live_usage as live
import test_cli_ownership
from test_cli_ownership import KEY, SALT, oauth

ORG = test_cli_ownership.ORG
OTHER_ORG = "00000000-0000-4000-8000-0000000000ee"
EXPIRED = {"expiresAt": 1000}


def person(name):
    return f"00000000-0000-4000-8000-0000000000{ord(name):02x}"


def bound(name, org=ORG):
    return {"account_uuid": person(name), "organization_uuid": org}


class RulesTests(unittest.TestCase):
    write_cli = test_cli_ownership.OwnershipTests.write_cli
    cli = test_cli_ownership.OwnershipTests.cli
    records = test_cli_ownership.OwnershipTests.records
    sync = test_cli_ownership.OwnershipTests.sync

    def setUp(self):
        test_cli_ownership.setUpModule()
        self.addCleanup(test_cli_ownership.tearDownModule)
        test_cli_ownership.OwnershipTests.setUp(self)
        self.accounts, self.saved, self.vault = [], {}, {}
        self.profile.side_effect = AssertionError("unexpected profile request")

    def row(self, ident, state=None, grant=None, *, plan="max_20x", name=None, who=None, identity=None, vault=None, **extra):
        """One saved subscription. state None: only an access token, nothing to renew."""
        self.accounts.append({"id": ident, "name": name or ident, "plan": plan})
        grant = grant or oauth(ident, 1)
        entry = ownership.entry_for({"claudeAiOauth": grant})
        if who:
            entry["claude_identity"] = who
        if identity:
            entry["identity"] = identity
        if state:
            self.saved[ident] = {"origin": renewal.ORIGINS["claude"], "auth": {"claudeAiOauth": grant}, "entry": entry,
                                 "state": state, "next_at": 0, "published": renewal.digest(entry), "updated_at": 1,
                                 "ownership": "cli" if state == "cli_owned" else "private", **extra}
        self.vault[ident] = entry if vault is None else vault

    def codex_row(self):
        tokens = {"id_token": "FAKE-CODEX-ID-TOKEN", "access_token": "FAKE-CODEX-ACCESS-TOKEN", "refresh_token": "FAKE-CODEX-REFRESH", "account_id": "00000000-0000-4000-8000-0000000000cc"}
        entry = {"provider": "codex", "access_token": "FAKE-CODEX-ACCESS-TOKEN", "expires_at": time.time() + 9000, "account_id": "00000000-0000-4000-8000-0000000000cc"}
        self.accounts.append({"id": "codex-1", "name": "c@example.test", "plan": "codex"})
        self.saved["codex-1"] = {"origin": renewal.ORIGINS["codex"], "auth": {"tokens": tokens}, "entry": entry, "state": "ready",
                                 "next_at": 0, "published": renewal.digest(entry), "updated_at": 1}
        self.vault["codex-1"] = entry

    def save(self, cli):
        self.store.write("accounts.json", {"accounts": self.accounts}, replace=True)
        self.store.write(renewal.REGISTRY, renewal.seal(self.saved, KEY), replace=True)
        self.store.write("vault.json", live.encrypt_vault(self.vault, KEY, SALT), replace=True)
        self.write_cli(cli)

    def server_says(self, name="z", org=ORG, kind="claude_max", email=None):
        self.profile.side_effect = None
        self.profile.return_value = {"account": {"uuid": person(name), "email": email or f"{name}@example.test"},
                                     "organization": {"uuid": org, "organization_type": kind}}

    def states(self):
        return {ident: (item["state"], item["auth"]["claudeAiOauth"]["refreshToken"]) for ident, item in self.records().items()}

    def files(self):
        return [self.store.read(name) for name in (renewal.REGISTRY, "vault.json")]

    def leave(self):
        """What a switch away does: the row holding the login (or None), or the set of names it refuses for."""
        with renewal.vault_lock(self.store):
            try:
                return ownership.mirror_outgoing(self.store, KEY)
            except live.LiveError as exc:
                self.assertEqual(exc.code, "login_unmatched")
                named = str(exc).split("last held (")[1].split("), switch")[0]
                return set(named.split(" or "))

    # What Claude Code holds, without asking the server.

    def test_a_known_access_token_names_the_row_from_either_file(self):
        for where in ("vault", "registry"):
            with self.subTest(where):
                self.accounts, self.saved, self.vault = [], {}, {}
                stale = ownership.entry_for({"claudeAiOauth": oauth("old", 9)})
                self.row("a", "cli_owned", oauth("a", 1), vault=stale if where == "registry" else None)
                self.row("b", "ready", vault=stale)
                if where == "vault":
                    self.vault["a"] = ownership.entry_for({"claudeAiOauth": oauth("a", 5)})
                login = {**oauth("a", 1 if where == "registry" else 5), "refreshToken": "FAKE-NEW-REFRESH"}
                self.save(login)
                self.assertEqual(self.sync(), "a")
                self.assertEqual(self.states()["a"], ("cli_owned", "FAKE-NEW-REFRESH"))

    def test_a_known_refresh_token_names_the_row(self):
        self.row("a", "cli_owned")
        self.row("b", "ready")
        self.save({**oauth("a", 1), "accessToken": "FAKE-A-ACCESS-2"})
        self.assertEqual(self.sync(), "a")
        self.assertEqual(self.vault_token("a"), "FAKE-A-ACCESS-2")

    def vault_token(self, ident):
        return live.load_vault(self.store)[ident]["access_token"]

    def test_a_login_without_a_refresh_token_is_not_taken_for_a_row_without_renewal(self):
        self.row("a", "cli_owned")
        self.row("b")  # Neither side has a refresh token; that is no match.
        self.save({**oauth("z", 1), "refreshToken": None})
        self.server_says("z")
        self.assertIsNone(self.sync())
        self.assertEqual(self.states(), {"a": ("cli_owned", "FAKE-A-REFRESH-1")})

    def test_another_persons_login_is_not_taken_for_the_only_row(self):
        self.row("a", "cli_owned", who=bound("a"))
        self.save(oauth("z", 1))
        self.server_says("z")
        self.assertIsNone(self.sync())
        self.assertEqual(self.states(), {"a": ("cli_owned", "FAKE-A-REFRESH-1")})

    def test_nothing_is_asked_when_there_is_nothing_to_renew(self):
        self.row("a")
        self.save(oauth("z", 1))
        self.assertIsNone(self.sync())

    # Asking the server.

    def test_the_server_names_the_row_by_person_organisation_and_plan(self):
        rows = (("a", "max_20x", bound("p")), ("b", "team_premium", bound("p", OTHER_ORG)), ("c", "max_20x", bound("q")))
        for kind, org, name, expected in (("claude_max", ORG, "p", "a"), ("claude_team", OTHER_ORG, "p", "b"),
                                          ("claude_max", ORG, "q", "c"), ("claude_max", OTHER_ORG, "p", None),
                                          ("claude_team", ORG, "p", None), ("claude_pro", ORG, "p", None)):
            with self.subTest(kind=kind, org=org, name=name):
                self.accounts, self.saved, self.vault = [], {}, {}
                for ident, plan, who in rows:
                    self.row(ident, "ready", plan=plan, who=who)
                self.save(oauth("z", 1))
                self.server_says(name, org, kind)
                self.assertEqual(self.sync(), expected)

    def test_a_binding_in_either_file_is_enough(self):
        for where in ("vault", "registry"):
            with self.subTest(where):
                self.accounts, self.saved, self.vault = [], {}, {}
                self.row("a", "cli_owned", who=bound("a") if where == "registry" else None)
                plain = ownership.entry_for({"claudeAiOauth": oauth("a", 1)})
                self.vault["a"] = {**plain, "claude_identity": bound("a")} if where == "vault" else plain
                self.save(oauth("a", 2))
                self.server_says("a")
                self.assertEqual(self.sync(), "a")

    def test_a_login_with_no_usable_expiry_or_seconds_left_is_not_asked_about(self):
        for expiry in (None, "soon", 1000, (time.time() + 10) * 1000):
            with self.subTest(expiry=expiry):
                self.accounts, self.saved, self.vault = [], {}, {}
                self.row("a", "cli_owned", name="a@example.test", who=bound("a"))
                self.row("b", "ready")
                self.save({**oauth("a", 2), "expiresAt": expiry})
                before = self.files()
                self.assertEqual(self.leave(), {"a@example.test --plan max_20x"})
                self.assertEqual(self.files(), before)

    def test_an_unusable_server_answer_leaves_every_held_row_possible(self):
        good = {"account": {"uuid": person("a"), "email": "a@example.test"},
                "organization": {"uuid": ORG, "organization_type": "claude_max"}}
        for answer in ({**good, "account": None}, {**good, "organization": None}, {}, {**good, "account": {"uuid": "no"}}, {**good, "organization": "text"},
                       live.LiveError("rate_limited", "fake")):
            with self.subTest(answer=answer):
                self.accounts, self.saved, self.vault = [], {}, {}
                self.row("a", "cli_owned", who=bound("a"))
                self.row("d", "legacy_hold", who=bound("d"), plan="team_premium")
                self.row("b", "ready")
                self.save(oauth("a", 2))
                self.profile.side_effect = [answer, answer]
                before = self.files()
                self.assertEqual(self.leave(), {"a --plan max_20x", "d --plan team_premium"})
                self.assertEqual(self.files(), before)

    def test_an_unsafe_login_file_or_an_override_is_not_read(self):
        self.row("a", "cli_owned", who=bound("a"))
        self.save(None)  # Read normally, this would take A back.
        before, link = self.files(), self.claude / "second-name"
        for unsafe, undo in ((lambda: self.creds.chmod(0o640), lambda: self.creds.chmod(0o600)),
                             (lambda: os.link(self.creds, link), link.unlink),
                             (lambda: (self.creds.rename(link), self.creds.symlink_to(link)), lambda: link.replace(self.creds)),
                             (lambda: os.environ.update(ANTHROPIC_API_KEY="FAKE"), lambda: os.environ.pop("ANTHROPIC_API_KEY"))):
            unsafe()
            with self.assertRaises((live.LiveError, OSError)):
                ownership.read_cli()
            self.assertIsNone(self.sync())
            self.assertEqual(self.files(), before)
            undo()
        self.sync()
        self.assertEqual(self.states()["a"][0], "ready")

    # Which rows an unmatched login may be.

    def test_a_row_of_another_organisation_does_not_block_despite_the_same_email(self):
        self.row("a", "cli_owned", name="a@example.test", who=bound("a", OTHER_ORG))
        self.save(oauth("z", 1))
        self.server_says("a")
        self.assertIsNone(self.leave())

    def test_an_unbound_row_on_another_plan_does_not_block_despite_the_same_email(self):
        self.row("a", "cli_owned", name="a@example.test", plan="team_premium")
        self.save(oauth("z", 1))
        self.server_says("a")
        self.assertIsNone(self.leave())

    def test_an_unbound_row_blocks_unless_an_email_rules_it_out(self):
        for name, identity, blocks in (("Work", None, True), ("Work", {"name": "Person"}, True),
                                       ("A@Example.test", None, True), ("d@example.test", None, False),
                                       ("Work", {"email": "d@example.test"}, False),
                                       ("d@example.test", {"email": "a@example.test"}, True),
                                       ("a@example.test", {"email": "d@example.test"}, True)):
            with self.subTest(name=name, identity=identity):
                self.accounts, self.saved, self.vault = [], {}, {}
                self.row("a", "legacy_hold", name=name, identity=identity)
                self.save(oauth("z", 1))
                self.server_says("a", email="a@EXAMPLE.test")
                self.assertEqual(self.leave(), {f"{name} --plan max_20x"} if blocks else None)

    def test_an_email_in_either_file_can_rule_a_row_out_or_in(self):
        for vault, registry, blocks in (("d", None, False), (None, "d", False), ("d", "a", True), ("a", "d", True)):
            with self.subTest(vault=vault, registry=registry):
                self.accounts, self.saved, self.vault = [], {}, {}
                self.row("a", "cli_owned", name="Work", identity=registry and {"email": f"{registry}@example.test"})
                self.vault["a"] = {**ownership.entry_for({"claudeAiOauth": oauth("a", 1)}),
                                   **({"identity": {"email": f"{vault}@example.test"}} if vault else {})}
                self.save(oauth("z", 1))
                self.server_says("a")
                self.assertEqual(self.leave(), {"Work --plan max_20x"} if blocks else None)

    def test_only_rows_claude_code_may_hold_block(self):
        for state, blocks in (("cli_owned", True), ("legacy_hold", True), ("ready", False), ("suspended", False),
                              ("reauth_required", False), ("in_flight", False)):
            with self.subTest(state):
                self.accounts, self.saved, self.vault = [], {}, {}
                self.row("a", state)
                self.row("d", "cli_owned", who=bound("d"))  # Held, but certainly another login.
                self.save(oauth("z", 1))
                self.server_says("z")
                self.assertEqual(self.leave(), {"a --plan max_20x"} if blocks else None)

    def test_a_login_saved_twice_names_every_renewable_copy_even_a_stopped_one(self):
        self.row("a", "suspended", who=bound("a"))
        self.row("a2", "ready", who=bound("a"))
        self.row("a3", who=bound("a"))  # Nothing to lose here.
        self.row("d", "cli_owned", who=bound("d"))
        self.save(oauth("z", 1))
        self.server_says("a")
        self.assertEqual(self.leave(), {"a --plan max_20x", "a2 --plan max_20x"})

    def test_a_binding_in_either_file_rules_a_row_out_despite_the_same_email(self):
        for where in ("vault", "registry"):
            with self.subTest(where):
                self.accounts, self.saved, self.vault = [], {}, {}
                self.row("a", "cli_owned", name="a@example.test", who=bound("a", OTHER_ORG) if where == "registry" else None)
                plain = ownership.entry_for({"claudeAiOauth": oauth("a", 1)})
                self.vault["a"] = {**plain, "claude_identity": bound("a", OTHER_ORG)} if where == "vault" else plain
                self.save(oauth("z", 1))
                self.server_says("a")
                self.assertIsNone(self.leave())

    def test_two_rows_with_the_same_access_token_are_told_apart_by_the_refresh_token(self):
        same = oauth("s", 1)
        self.row("a", "ready", {**same, "refreshToken": "FAKE-OTHER-REFRESH"})
        self.row("b", "cli_owned", same)
        self.save(same)
        self.assertEqual(self.sync(), "b")
        self.assertEqual(self.states()["a"], ("ready", "FAKE-OTHER-REFRESH"))

    # What a switch may replace.

    def test_a_saved_login_is_left_without_a_request_or_a_write(self):
        self.row("a", "cli_owned")
        self.row("b", "ready")
        self.save({**oauth("a", 1), "accessToken": "FAKE-A-ACCESS-2"})
        before = self.files()
        self.assertEqual(self.leave(), "a")
        self.assertEqual(self.files(), before)

    def test_a_login_that_cannot_be_renewed_or_is_signed_out_never_blocks(self):
        for login in ({**oauth("z", 1), "refreshToken": None}, {**oauth("z", 1), "refreshToken": ""}, None):
            with self.subTest(login=login):
                self.accounts, self.saved, self.vault = [], {}, {}
                self.row("a", "cli_owned")
                self.save(login)
                before = self.files()
                self.assertIsNone(self.leave())
                self.assertEqual(self.files(), before)

    def test_a_stopped_row_never_blocks_leaving_a_login_that_cannot_be_checked(self):
        # On purpose: refusing would keep people from leaving a dead login.
        self.row("a", "suspended", who=bound("a"))
        self.save(oauth("a", 2))
        self.profile.side_effect = live.LiveError("rate_limited", "fake")
        self.assertIsNone(self.leave())
        self.assertEqual(self.states(), {"a": ("suspended", "FAKE-A-REFRESH-1")})

    def test_a_new_sign_in_replaces_a_row_whose_renewal_stopped_or_broke_off(self):
        for state in ("suspended", "in_flight", "reauth_required"):
            with self.subTest(state):
                self.accounts, self.saved, self.vault = [], {}, {}
                self.row("a", state, who=bound("a"))
                self.row("d", "cli_owned", who=bound("d"))
                self.save(oauth("a", 2))
                self.server_says("a")
                self.assertEqual(self.leave(), "a")
                self.assertEqual(self.states(), {"a": ("cli_owned", "FAKE-A-REFRESH-2"), "d": ("ready", "FAKE-D-REFRESH-1")})

    def test_a_switch_asks_again_although_the_worker_just_looked(self):
        self.row("a", "cli_owned", who=bound("a"))
        self.save(oauth("a", 2))
        self.profile.side_effect = live.LiveError("rate_limited", "fake")
        with renewal.vault_lock(self.store):
            self.assertIsNone(ownership.sync(self.store, KEY))
        self.server_says("a")
        self.assertEqual(self.leave(), "a")
        self.assertEqual(self.states(), {"a": ("cli_owned", "FAKE-A-REFRESH-2")})

    def test_codex_rows_are_passed_over(self):
        self.row("a", "cli_owned", who=bound("a"))
        self.codex_row()
        self.save(oauth("a", 1))
        self.assertEqual(self.leave(), "a")
        self.write_cli(oauth("a", 2))
        self.server_says("a")
        self.assertEqual(self.leave(), "a")
        self.write_cli(None)
        self.assertIsNone(self.sync())
        self.assertEqual(self.records()["codex-1"], self.saved["codex-1"])

    def test_nothing_held_never_blocks(self):
        self.row("a", "ready")
        self.save(oauth("z", 1))
        self.assertIsNone(self.leave())

    def test_a_login_without_a_usable_access_token_blocks(self):
        self.row("a", "cli_owned")
        self.row("b", "ready")
        self.save({**oauth("z", 1), "accessToken": 5})
        self.assertEqual(self.leave(), {"a --plan max_20x"})
        self.assertEqual(self.states()["a"][0], "cli_owned")

    def test_a_second_sign_in_beside_our_own_grant_is_left_alone(self):
        # QuotaHop renews its own grant for A; Claude Code has a separate one.
        self.row("a", "ready", who=bound("a"))
        self.row("d", "cli_owned", who=bound("d"))
        self.save(oauth("z", 1))
        self.server_says("a")
        self.assertEqual(self.leave(), "a")
        self.assertEqual(self.states(), {"a": ("ready", "FAKE-A-REFRESH-1"), "d": ("ready", "FAKE-D-REFRESH-1")})
        self.assertEqual(self.vault_token("a"), "FAKE-A-ACCESS-1")

    # Taking logins back and mirroring.

    def test_signing_out_of_claude_code_returns_the_login(self):
        for login in (None, {}, {"accessToken": ""}):
            with self.subTest(login=login):
                self.accounts, self.saved, self.vault = [], {}, {}
                self.row("a", "cli_owned")
                self.row("d", "legacy_hold")
                self.save(login)
                self.assertIsNone(self.sync())
                self.assertEqual({state for state, _ in self.states().values()}, {"ready"})

    def test_only_held_logins_are_returned(self):
        for state in ("suspended", "in_flight", "reauth_required", "ready"):
            with self.subTest(state):
                self.accounts, self.saved, self.vault = [], {}, {}
                self.row("a", state, reason="refresh_refused")
                self.row("b", "cli_owned")
                self.save(None)
                self.sync()
                self.assertEqual(self.records()["a"], self.saved["a"])
                self.assertEqual(self.states()["b"][0], "ready")

    def test_an_unusable_login_returns_nothing(self):
        self.row("a", "cli_owned")
        self.save({"accessToken": 5})
        self.assertIsNone(self.sync())
        self.assertEqual(self.states()["a"][0], "cli_owned")

    def test_a_returned_login_is_due_for_renewal_and_keeps_its_details(self):
        grant = oauth("a", 1)
        self.row("a", "legacy_hold", grant, who=bound("a"), identity={"email": "old@example.test"}, blocked="network_unavailable",
                 reason="refresh_refused", retry={"count": 2, "since": 1, "code": "auth_timeout"})
        self.vault["a"] = {**self.vault["a"], "identity": {"email": "a@example.test"}}
        self.save(None)
        self.sync()
        item, expiry = self.records()["a"], grant["expiresAt"] / 1000
        self.assertEqual((item["state"], item["ownership"], item["next_at"]), ("ready", "private", expiry - 300))
        self.assertFalse({"blocked", "reason", "retry"} & set(item))
        self.assertEqual(item["entry"], live.load_vault(self.store)["a"])
        self.assertEqual((item["entry"]["claude_identity"], item["entry"]["identity"]), (bound("a"), {"email": "a@example.test"}))
        self.assertEqual(item["published"], renewal.digest(item["entry"]))

    def test_a_returned_login_missing_from_the_vault_is_put_back_with_its_details(self):
        self.row("a", "cli_owned", who=bound("a"))
        del self.vault["a"]
        self.save(None)
        self.sync()
        entry = live.load_vault(self.store)["a"]
        self.assertEqual((entry["claude_identity"], entry["scopes"]), (bound("a"), ["user:inference", "user:profile"]))

    def test_a_grant_still_in_claude_code_under_another_row_is_not_taken_back(self):
        self.row("a", "cli_owned", oauth("a", 1))
        self.row("b", vault=ownership.entry_for({"claudeAiOauth": {**oauth("b", 1)}}))
        self.save({**oauth("b", 1), "refreshToken": "FAKE-A-REFRESH-1"})
        self.assertEqual(self.sync(), "b")
        self.assertEqual(self.states(), {"a": ("cli_owned", "FAKE-A-REFRESH-1"), "b": ("cli_owned", "FAKE-A-REFRESH-1")})

    def test_a_mirrored_login_keeps_its_details_and_its_sign_in_warning(self):
        for where in ("vault", "registry"):
            with self.subTest(where):
                self.accounts, self.saved, self.vault = [], {}, {}
                details = {"who": bound("a"), "identity": {"email": "a@example.test"}}
                self.row("a", "cli_owned", signin_warned=123, blocked="network_unavailable", **details)
                if where == "registry":
                    del self.vault["a"]
                else:
                    self.vault["a"] = {**self.vault["a"], "identity": {"email": "newer@example.test"}}
                self.save({**oauth("a", 2), "refreshToken": "FAKE-A-REFRESH-1"})
                self.assertEqual(self.sync(), "a")
                item = self.records()["a"]
                email = "a@example.test" if where == "registry" else "newer@example.test"
                self.assertEqual((item["entry"]["claude_identity"], item["entry"]["identity"]), (bound("a"), {"email": email}))
                self.assertEqual((item["state"], item["ownership"], item["signin_warned"], item["next_at"]), ("cli_owned", "cli", 123, 0))
                self.assertNotIn("blocked", item)
                self.assertEqual(item["entry"], live.load_vault(self.store)["a"])
                self.assertEqual(item["published"], renewal.digest(item["entry"]))

    def test_an_access_only_login_returns_the_others_and_is_not_mirrored(self):
        self.row("a", "cli_owned")
        self.row("b")
        self.save({**oauth("b", 1), "refreshToken": None})
        self.assertEqual(self.sync(), "b")
        self.assertEqual(self.states(), {"a": ("ready", "FAKE-A-REFRESH-1")})

    # What an undo does with the login it replaces.

    def test_a_replaced_login_goes_back_to_the_one_row_that_holds_it(self):
        stale = ownership.entry_for({"claudeAiOauth": oauth("a", 0)})
        for state in ("cli_owned", "legacy_hold"):
            self.accounts, self.saved, self.vault = [], {}, {}
            self.row("a", state, vault=stale, blocked="network_unavailable")
            self.row("b", "cli_owned")
            self.save(oauth("z", 1))
            self.assertTrue(ownership.return_replaced(self.store, KEY, oauth("a", 1)))
            self.assertEqual({i: item["state"] for i, item in self.records().items()}, {"a": "ready", "b": "cli_owned"})
            self.assertEqual(self.vault_token("a"), "FAKE-A-ACCESS-1")
            self.assertNotIn("blocked", self.records()["a"])

    def test_a_replaced_login_that_is_not_one_waiting_row_changes_nothing(self):
        self.row("a", "ready")
        self.row("b", "cli_owned", oauth("b", 1))
        self.row("c", "cli_owned", oauth("b", 1))  # The same login, saved twice.
        self.save(oauth("z", 1))
        before = self.files()
        for login, saved_here in ((oauth("a", 1), True), (oauth("b", 1), True), (oauth("z", 1), False),
                                  ({**oauth("a", 1), "refreshToken": None}, False)):
            self.assertEqual(ownership.return_replaced(self.store, KEY, login), saved_here)
            self.assertEqual(self.files(), before)

    def test_the_worker_looks_again_only_when_the_file_changed_or_after_five_minutes(self):
        self.row("a", "cli_owned")
        self.save(oauth("a", 1))
        clock = [1000.0]
        with patch.object(ownership.time, "monotonic", lambda: clock[0]), renewal.vault_lock(self.store):
            looks = []
            for step in (0, 5, 294, 1):
                clock[0] += step
                looks.append(ownership.sync(self.store, KEY))
            self.assertEqual(looks, ["a", None, None, "a"])
            size = self.creds.stat().st_size
            self.write_cli({**oauth("a", 1), "accessToken": "FAKE-A-ACCESS-2"})  # Same length, as a renewal is.
            self.assertEqual(self.creds.stat().st_size, size)
            self.assertEqual(ownership.sync(self.store, KEY), "a")
            self.assertEqual(self.vault_token("a"), "FAKE-A-ACCESS-2")


if __name__ == "__main__":
    unittest.main()
