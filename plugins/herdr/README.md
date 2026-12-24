# QuotaHop for Herdr

A small, live **Claude / Codex / Muse Code** quota panel alongside your work.
Uses your existing QuotaHop installation and vault. Linux, Python 3.12+, Herdr
0.9.1+. No Python packages beyond QuotaHop's own, separate account store, or hosted service.

```text
QUOTAHOP · remaining
              5h      7d
  Codex
  Active       —     74%
    sam@example.test · Pro
  Next    No other sub

› Claude
  Active     88%     65%
    sam@example.test · Max
  Next      100%     60%
    ops@example.test · Team

  Muse
  Active     71%     77%
    sam@example.test
  Next    No other sub
```

Illustrative values. The default view shows only **usage remaining** on the
active subscription and the best available alternative for each provider.
Five-hour and weekly allowances stay separate; missing data stays unknown.
Full account names, reset times and the whole account list are behind **d**.

## Install and open

First [install and configure QuotaHop](../../README.md#quick-start). Ensure
`quotahop --help` includes `--panel` and that `quotahop` is on your PATH, or
configure its absolute path below. The plugin intentionally uses that existing
installation so installing or updating a Herdr plugin cannot replace your vault.

```sh
herdr plugin install turbokast/quotahop/plugins/herdr
herdr plugin action invoke turbokast.quotahop.open
```

The action opens a right split and aims for 32 columns on a wide terminal.
It keeps focus in your current pane. Focus QuotaHop with Herdr's usual pane
navigation; press **u** to unlock if the five-minute cache has expired.
Each invocation opens a new panel; close unused ones with **q**.

For a plain split, or to choose another placement:

```sh
herdr plugin pane open --plugin turbokast.quotahop --entrypoint usage --direction right --no-focus
```

The panel belongs to a **tab**. Herdr plugin v1 does not provide a global pinned
status widget across all tabs/workspaces. Open one where you work; normal Herdr
move/resize controls also apply. No startup hook or automatic pane creation is
installed.

For local development, register this directory instead of the GitHub install:

```sh
herdr plugin link /absolute/path/to/quotahop/plugins/herdr
```

Linked plugins use local edits immediately. To move from a link to a GitHub
install, first `herdr plugin unlink turbokast.quotahop`. Reinstall the GitHub
source to update it. Neither operation deletes the QuotaHop vault.

## Controls and display

| Key | Action |
|---|---|
| `↑` / `↓`, `j` / `k` | Select a provider in the summary; scroll in details. |
| Enter | Preview the selected provider's Next subscription; Enter again confirms. Claude only. |
| Escape | Cancel a confirmation; otherwise close the panel. |
| `u` | Unlock the panel using the existing vault/cache. May restart a stopped renewal worker (not after an explicit stop). |
| `r` | Check now; recent Claude results can be reused, and HTTP 429 cooldowns cannot be bypassed. |
| `p` | Pause/resume quota checks; cancel any active batch. |
| `d` | Toggle the full account list, used percentages, plans, resets and errors. |
| Page Up / Page Down | Scroll when accounts or details exceed the pane height. |
| `l` | Lock this panel and clear its displayed report. |
| `q` / Ctrl-C | Close and release the panel's unlock (`q` cancels first if confirming). |

**Active** means the subscription verified against the current CLI credentials
(Claude by access token, Codex by ChatGPT account ID). **Next** uses the same
ranking as the CLI, excluding the active subscription, expired credentials,
exhausted quotas and unverified alternatives. Claude alternatives must also be
ready to switch. It never switches automatically. If selection cannot be
verified, Active says **Unverified**; with only one saved account, **Saved?**
shows that account's quota without claiming it is active, and with several,
**Best?** shows the best saved candidate while switching stays blocked. A `~`
after a label marks a reused recent check. Snapshots and failed retrievals are
never presented as available quota.

Under each line that shows an account is its name and plan, shortened with `…`. A short
pane names only the selected provider, or none; `d` shows every name in full.
Emails are therefore visible in screen recordings and shared screens.

When no alternative qualifies, Next explains why: `No other sub`,
`All N expired · re-enroll`, `Expired · renewing`, `Expired · renewal paused`,
`Throttled · quota unknown`, `Check failed · quota unknown`,
`N expired · rest unusable`, `At quota limit`, or `Usage/auth unverified`. A
failed row shows its error label (`EXPIRED`, `THROTTLED`, `AUTH ERROR`,
`DUPLICATE`, `WRONG ACCOUNT`, …). Footer warnings read
`! Renewal off: quotahop --background start`,
`! Renewal paused (n): CLI or network`,
`! Renewal stopped (n): quotahop --reauth EMAIL`, and `! CLI sync: …`. The
[usage guide](../../USAGE.md#side-panel) explains each.

The selected provider has a highlighted heading. **Enter** shows the exact account,
plan and remaining quota before changing anything; **Enter again** confirms,
**Esc** cancels. Confirmation expires after 60 seconds and quota checks pause while
it is open. Switching rereads the vault, checks the target's live quota and profile,
and refuses changed credentials or a changed current login. It never silently
substitutes a different account. The panel's existing unlock is reused.

Only **Claude** has a supported switching implementation. Codex and Muse show
“View only”; Enter never modifies their authentication. A confirmed Claude
switch changes the shared subscription login, preserving Design/MCP and other
configuration. Existing CLI sessions may need to reload credentials. The normal
encrypted undo record remains available through `quotahop --undo-switch`.

CLI equivalent for provider-scoped best-account selection:

```sh
quotahop --switch-next --provider claude --dry-run
quotahop --switch-next --provider claude
```

The CLI may retain the current account if it is already best. The panel instead
confirms the particular alternative shown as Next. Neither supports Codex/Muse
switching yet; explicit requests for those providers fail before opening the vault.

In details, accounts keep the normal report's recommended order within groups.
`▶` (cyan) means selected in current CLI files; `○` means standby and `?` means
selection could not be verified. Already-running CLI sessions can retain another
login. `✓` means a Claude switching candidate, **not** automatic renewal.
Yellow/red indicate low remaining usage; `◷` marks imported snapshots in details.

The default view hides routine refresh notices. Paused, failed or stale checks
show a warning and the report age. Details show refresh timing and exact local
reset timestamps; past resets display `due` without inventing a fresh quota.
`NO_COLOR` is respected.

## Optional configuration

```sh
herdr plugin config-dir turbokast.quotahop
```

Create `config.json` inside the printed directory, containing only the settings
you want to override:

```json
{
  "quotahop_path": "/absolute/path/to/quotahop/quotahop",
  "data_dir": "/absolute/path/to/existing/.usage-data",
  "interval_seconds": 60
}
```

Paths must be absolute. With no config, the plugin runs `quotahop` from PATH,
using that installation's existing default vault. Refresh intervals can be
30–3600 seconds and are measured **after** a batch finishes. No tokens,
passwords or shell commands belong in plugin config.

Optional Herdr keybinding (add yourself to your Herdr configuration):

```toml
[[keys.command]]
key = "prefix+u"
type = "plugin_action"
command = "turbokast.quotahop.open"
description = "open quota panel"
```

## Authentication and lifecycle

Only an explicitly opened panel polls usage. Ordinary `quotahop` still fetches
once and exits. The panel itself starts no service, timer, native login,
inference or token renewal, and only an explicit confirmed switch changes Claude
authentication. **Unlocking (`u`) can restart the shared renewal worker** when
grants need maintenance, unless it was stopped explicitly with
`quotahop --background stop` or `--lock`. That worker is a separate process that
outlives the panel; closing the panel stops only its own check workers.

After unlocking, **the panel retains its derived vault key in memory until
locked or closed**. It does not extend the five-minute cache for other commands.
Each check rereads the encrypted vault to see credentials updated by renewal.
`quotahop --lock` also signals all panels for this vault to lock and clear
their displays, checked about once per second, and stops the worker. A password
change invalidates the panel's old key on its next check. `l` locks only this
panel, leaving the normal cache and renewal worker alone.

After a confirmed Claude switch, Claude Code renews the new login while it is
active and the previous login returns to QuotaHop's background renewal, so
neither is refreshed by both. The panel follows Claude Code's newer access token
for grants it holds using read-only file reads and a verified account/organisation
profile (at most one profile GET per check).

The panel uses the same provider clients as the report, including the **Muse
CLI bootstrap POST** when that source is configured. Repeated checks therefore
repeat that documented limitation; the plugin does not add any endpoints.
Quota checks never write provider authentication. Full reports stay in memory and
are never sent to Herdr's marketplace. Parsed Claude metrics are cached privately in
QuotaHop's data directory for up to 60 seconds, shared with reports and switching.
Reused readings are marked `~` and retain their original check time. HTTP 429
causes a shared cooldown, never a claim that subscription quota is exhausted.

## Publishing

This plugin lives with QuotaHop because its UI and CLI need to stay compatible.
A second repository would add release coordination without improving isolation.

Herdr accepts subdirectory manifests. Publishing this directory on QuotaHop's
default branch and adding the GitHub topic **`herdr-plugin`** makes it eligible
for discovery. The marketplace automatically refreshes, normally every 30 minutes;
there is no approval or PR submission queue. A listing is not an endorsement.
See the official [plugin reference](https://herdr.dev/docs/plugins/) and
[marketplace publishing guide](https://herdr.dev/docs/marketplace/).
