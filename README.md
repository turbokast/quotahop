# QuotaHop

**Know what’s left. Pick what’s next.**

[![Tests](https://github.com/turbokast/quotahop/actions/workflows/tests.yml/badge.svg)](https://github.com/turbokast/quotahop/actions/workflows/tests.yml)
[![CodeQL](https://github.com/turbokast/quotahop/actions/workflows/codeql.yml/badge.svg)](https://github.com/turbokast/quotahop/actions/workflows/codeql.yml)
[![MIT license](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)

Your **Claude, Codex, and Muse Code subscription quotas** in one terminal report.
See what’s available, when it resets, and which Claude subscription to use next.
Runs locally on Ubuntu. No inference requests, hosted service, or telemetry.

- **One command, one report.** Five-hour and weekly usage, local reset times, and model allowances.
- **Useful defaults.** Accounts grouped by provider and ranked by spare capacity and reset urgency.
- **Readable anywhere.** Compact tables, colours, selected-login markers, and JSON for scripts.
- **Herdr panel.** Keep quotas beside your work in an optional compact, live terminal split.
- **Private accounts.** An encrypted vault, five-minute unlock cache, and separate entries for personal and Team subscriptions sharing an email.
- **Optional renewal.** A background worker keeps independently held Claude and Codex logins alive and returns the login you switch away from to its own renewal.
- **Explicit switching.** Preview, switch, and undo Claude subscription changes while preserving unrelated configuration.
- **Optional auto-switch.** When a Claude Code session hits a usage limit, switch to the next subscription and ask stopped sessions to resume.

[Quick start](#quick-start) · [Everyday commands](#everyday-commands) · [Herdr plugin](#herdr-plugin) · [Renewal](#independent-sign-in-and-renewal) · [Full guide](USAGE.md) · [Security](SECURITY.md) · [Contributing](CONTRIBUTING.md) · [Code of conduct](CODE_OF_CONDUCT.md)

## What’s supported

| Provider | Subscription usage | Global CLI switching | Independent renewal |
|---|---|---|---|
| Anthropic | Claude Max 20× and Team Premium seats | Yes, with preview and undo | Yes, with verified native builds |
| OpenAI | Codex subscriptions; windows exposed by the account | — | Yes, via native Codex |
| Meta | Muse Code subscription quotas | — | Separate sign-in and expiry tracking only |

This is an **unofficial personal utility**. Usage endpoints are undocumented
first-party interfaces; access, policies, and response formats can change.
Missing data stays unknown, never invented as zero. Team seats each need their
own credentials; organisation API spending is not subscription quota.
See [interface research](RESEARCH.md) for evidence and limitations.

## Quick start

Requires Ubuntu/Linux and **Python 3.12+**. Install `python3-venv` if needed.

```sh
git clone https://github.com/turbokast/quotahop.git
cd quotahop
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
./quotahop --setup
```

Setup creates private `.usage-data/` storage and a template of two Max 20× and
five Team Premium rows. It makes no network requests and preserves existing
configuration. Capture accounts into those slots, remove unused rows, or add more.

Messages and the examples in the guides say `quotahop`. To use that name from any folder:

```sh
mkdir -p ~/.local/bin && ln -s "$PWD/quotahop" ~/.local/bin/quotahop
```

While the account you want is already signed in through its normal CLI:

```sh
./quotahop --capture claude
./quotahop --capture codex
./quotahop
```

Each capture reads the **current** login. Switch accounts through your usual
workflow, then capture again to save another subscription. Names and emails are
detected where available. Max and Team subscriptions with the same email stay
separate.

**Every command identifies a subscription by its email.** When one email has
several subscriptions (say a personal Max plan and a Team seat), QuotaHop shows
a picker: choose with ↑/↓ and Enter, or Esc to cancel. New subscriptions are
asked for their plan the same way. Without a terminal, the command lists the
choices and changes nothing (scripts can answer with `--plan`).

On first capture, **create a vault password** of at least 12 characters. There
is no default password. Subsequent commands reuse the unlock for five minutes
where the Linux keyring is available. Passwords and tokens never belong in
command arguments, config, issues, or screenshots.

Captures copy access tokens only and leave provider auth untouched. They do not
renew tokens; recapture after your normal login when one expires, or use
[independent enrollment](#independent-sign-in-and-renewal). A Claude login you
make once in Claude Code can also become renewable without enrollment (see
[renewal](#independent-sign-in-and-renewal)).

## Everyday commands

```sh
./quotahop                          # Fetch once, show the table, exit
./quotahop --verbose                # Exact local resets, model limits and errors
./quotahop --json                   # Full structured details, no credentials
./quotahop --sort 7d --reverse       # Sort within each provider group
./quotahop --remove 'you@example.com'       # Picker if the email has several subscriptions
./quotahop --change-password        # Preserve credentials; choose a new password
./quotahop --lock                   # Lock panels, stop renewal until --background start, clear the cached unlock
./quotahop --auto-switch enable     # Switch automatically when a session hits a limit
./quotahop --help                   # Alphabetical options and examples
./quotahop --data-dir DIR --setup   # Keep data in another private (0700) directory
```

| Indicator | Meaning |
|---|---|
| `● LIVE` | Usage was fetched successfully. |
| `◷ RECENT` | A successful Claude check, less than 60 seconds old, was reused. |
| `● LIVE ✓` / `✓ Ready` | Also a Claude switching candidate: token valid for over a minute, required scope if known, and quota headroom. |
| `▶` | Matches the selected CLI credentials; already-running sessions may use another login. |
| `—` | The provider did not supply this metric. |
| `EXPIRED` | The saved access token has expired. A grant QuotaHop maintains recovers on its own once the worker runs; otherwise recapture or re-enroll. |
| `THROTTLED` | The usage endpoint returned HTTP 429. Subscription quota is unknown; wait for the displayed cooldown. |
| Auth error / Timeout / Network | The check failed; this does not mean the subscription is exhausted. See `--verbose` and the [error labels](USAGE.md#error-labels). |

**Ready does not mean automatic renewal is enabled.** Use `--background status`
for renewal state. A switch verifies the target’s identity before installing it.

Reports never run inference or login and never renew a token themselves. After
an unlock they may restart a stopped renewal worker (unless you stopped it
explicitly) and, for Claude logins Claude Code holds, copy its already-renewed
access token into the encrypted vault. Claude reports, panels and switches share a private 60-second usage cache, so
running a report followed by `--switch-next` does not immediately query all seven
accounts again. Cache hits keep the original check time, expire at reset boundaries,
and never survive a credential change. HTTP 429 starts a shared cooldown of at
least five minutes (longer when requested by the server). No retries are made. Failed checks never become zero usage or exhausted quota.

The default ranking is **use it or lose it**: usable accounts are ordered by
earliest weekly reset, because unused weekly allowance is lost at that reset.
Ties go to the most usable headroom (the smaller of five-hour and weekly
remaining). Accounts under 5% headroom, then exhausted and unavailable accounts,
rank below usable ones. Percentages across plans are not equal token allowances.

## Herdr plugin

Keep the combined report in a small terminal panel. Requires Herdr 0.9.1+ and
your configured QuotaHop command on PATH:

```sh
herdr plugin install turbokast/quotahop/plugins/herdr
herdr plugin action invoke turbokast.quotahop.open
```

The 32-column panel shows **remaining usage for Active and Next** subscriptions
per provider, with separate five-hour and weekly percentages and the account name
and plan each belongs to (fewer names in a short pane). It refreshes every
60 seconds while open. Focus it and press `u` to unlock,
`r` to refresh, `d` for details, `p` to pause, or `q` to close. Use ↑/↓ to select a
provider, Enter to preview its Next account, and Enter again to confirm a Claude
switch (Esc cancels). Codex/Muse switching is unavailable. It keeps the vault
key in memory until locked/closed; `quotahop --lock` locks open panels too.
Unlocking can restart a stopped renewal worker, which then outlives the panel.
No credentials are copied into Herdr. Ordinary reports remain one-shot.
If the active login cannot be verified, **Best?** shows the best saved candidate's
remaining quota without claiming it is a different login; switching stays blocked.
`~` marks a recent cached check. The panel pauses requests during endpoint cooldowns.
It is a tab-local split; Herdr does not yet provide a global pinned plugin widget.

You can also run `./quotahop --panel` in any interactive terminal.
See the [plugin guide](plugins/herdr/README.md) for configuration, controls,
security boundaries and marketplace publication, and the
[panel reference](USAGE.md#side-panel) for every label and warning.

## Switch Claude subscriptions

```sh
./quotahop --switch-next --dry-run
./quotahop --switch-next
./quotahop --switch-next --provider claude
./quotahop --switch 'you@example.com'
./quotahop --undo-switch
```

These explicit actions change the **shared Claude Code subscription login**.
They preserve Claude Design, MCP auth, and unrelated configuration, without
symlinks or global environment changes. When QuotaHop holds the target's full
grant, Claude Code receives it and renews it while it is active; the login you
switch away from returns to QuotaHop's background renewal in the same command
([ownership](#independent-sign-in-and-renewal)). A target that was only captured
gets an access-only login, valid until its token expires. Running sessions adopt
the new login when they next read their credentials. `--undo-switch` goes back to
the previous login, using its latest renewed copy when QuotaHop holds it. Codex and Muse
switching are not implemented.

## Add Muse Code

Check your current Muse CLI login without a vault or setup:

```sh
./quotahop --muse-cli-current
```

To include it in the combined report:

```sh
./quotahop --add 'you@example.com'      # choose Muse Code
```

Add `"source": "cli_current"` to that row in `.usage-data/accounts.json`, retaining
its private permissions. That row follows your current Muse login. For separate
saved accounts, use independent enrollment or the [portal setup](USAGE.md#muse-code-setup--real-portal-subscription-quota).

**The CLI route uses a bootstrap POST, not a documented read-only API.** It sends
`{"onboard":false}`, requires an existing key, compares the returned key, and
discards returned credentials. Observed key reuse is not a guarantee about
future server behaviour. The portal alternative uses GETs only; it is
tested with mocked responses, not a live portal session.

## Independent sign-in and renewal

Requires the native provider CLI and `bubblewrap` (`sudo apt install bubblewrap`).
Enrollment signs in separately inside a filesystem/PID sandbox and does not read
Claude Code's or Codex's credential files. If isolation cannot be established,
enrollment fails.

```sh
./quotahop --add 'you@example.com'           # Asks which plan
./quotahop --auth-enroll 'you@example.com'   # Picker if the email has several subscriptions
./quotahop --reauth 'you@example.com'        # Sign in again after renewal stopped
./quotahop --background status
./quotahop --background stop
```

Name the subscription by its email; add a new one with `--add` first.

**Successful enrollment starts a background worker.** Claude and Codex grants
QuotaHop holds renew before expiry. Muse tracks expiry but cannot automatically
renew its device token. The worker keeps the vault key in memory and never polls
quota or switches global auth.

**Every Claude grant has exactly one renewal owner.** `--switch`/`--switch-next`
gives the target's full grant to Claude Code, which renews it while it is active
(`cli_owned`). The previous login comes back to QuotaHop in the same switch,
taken from Claude Code's latest copy while holding Claude Code's own refresh
locks, and is renewed in the background again (`ready`). Running sessions re-read
the file under those locks, so they move to the new login and never refresh the
old one. If you `/login` in Claude Code yourself, the worker notices, takes back
the previous account and adopts the new login, **including accounts you only
captured**, as long as it can attribute the login by exact token or a verified
account/organisation match. So you can sign in once in Claude Code and QuotaHop
keeps it renewable; switching never costs a login. A refresh that fails part way
is retried automatically with the same grant (2 min, 5 min, 15 min, 30 min, then
hourly, about 4.6 hours in all), and a refreshed login the sandboxed CLI saved
before failing is kept. Only if every retry fails does the account stop.

**Lifecycle.** A reboot stops the worker. Any interactive unlock (a report, or `u`
in the panel) restarts it when grants need maintenance, **except** after an
explicit `--background stop` or `--lock`, which stay in effect until
`--background start`. To restart it at desktop login without unlocking, opt in
with `--background enable-autostart` (stores the vault key in your login keyring
and adds `~/.config/autostart/quotahop-renewal.desktop`; undo with
`--background disable-autostart`). Read the [trade-offs](USAGE.md#renewal-after-reboot)
first. `--background status` shows per-account states (`ready`, `blocked`,
`retrying`, `cli_owned`, `legacy_hold`, `suspended`, `reauth_required`, `needs_enrollment`;
see the [state table](USAGE.md#status)).

**When to sign in again.** Only for `suspended` or `reauth_required` grants, or an
expired/revoked refresh token: run `--reauth EMAIL`. It signs in afresh and
replaces the old grant only once the new sign-in succeeds, so a cancelled or
failed sign-in leaves everything as it was. It does not log out or revoke the old
session, and refuses a login Claude Code currently holds (switch away first). An `EXPIRED` access token on a maintained grant recovers
on its own. `legacy_hold` grants resume renewal once the CLI is confirmed to hold
a different login.

**Native builds.** Claude Code 2.1.296's Linux binary and Muse 1.4.6-R6000.1 are
pinned to inspected SHA-256 hashes; other builds, even of the same version, are
refused until verified. QuotaHop finds the pinned Claude build on your PATH, among
sibling versions, or in a retained copy it keeps under
`${XDG_DATA_HOME:-~/.local/share}/quotahop/` so that Claude Code pruning old
versions cannot stop renewal. If none verifies, renewal pauses as `blocked`
(grants intact, retried every 10 minutes) instead of suspending. A renewal that
falls due while the network is unreachable is also held as `blocked` and retried
every two minutes, since nothing was sent; a grant that does become `suspended`
(retries exhausted, sign-in ended, or a definitive mismatch) raises a desktop notification,
as does a Claude sign-in that ends within three days. Read-only
capture does not need these binaries. See the
[renewal guide](USAGE.md#optional-background-authentication-renewal).

## Change the vault password

```sh
./quotahop --change-password
# Alias: ./quotahop --reset-password
```

Supply the current password or use an unexpired cached unlock, then enter and
confirm a new password. Account definitions, credentials, renewable grants, and
switch undo history are preserved. A running worker is paused and restarted
with the new key; a stopped worker is not started by the change itself (your next
unlock restarts it unless you stopped it explicitly). A key stored by autostart is
updated.

If interrupted, run the command again and enter the **new** password to finish
the encrypted recovery transaction. Do not delete `vault-rekey.json` manually.
If only the worker restart fails, run `--background start` with the new password.

A forgotten password cannot decrypt a locked vault after the unlock cache expires.
There is no recovery backdoor or silent deletion of saved credentials.

## Contribute

```sh
.venv/bin/python -B -m unittest discover -s tests -v
```

Tests use fake credentials and mocked provider responses; they do not prove live
access. The optional native sandbox check requires the local provider CLI and
bubblewrap. CI runs the suite on Python 3.12 and 3.14, plus CodeQL and dependency
review, and Dependabot opens update PRs. Changes are reviewed before merging.
See [CONTRIBUTING.md](CONTRIBUTING.md) for a short guide, the
[code of conduct](CODE_OF_CONDUCT.md), and [SECURITY.md](SECURITY.md) for private
vulnerability reports. Never include real account data or vault files in a
contribution.

More detail: [USAGE.md](USAGE.md) · [RESEARCH.md](RESEARCH.md).

## License

[MIT](LICENSE). Not affiliated with Anthropic, OpenAI, or Meta.
Endpoint research began with [DSado88/claude-tracker](https://github.com/DSado88/claude-tracker);
QuotaHop uses its own Python implementation and authentication isolation design.
