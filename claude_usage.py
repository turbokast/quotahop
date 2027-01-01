"""One-shot subscription report with encrypted, access-token-only captures."""
import argparse
import datetime as dt
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import sys
import unicodedata
import uuid

import live_usage
import muse_usage
import account_identity

UTC = dt.timezone.utc
LIMIT = 1024 * 1024
PLANS = {"max_20x": "Max 20×", "team_premium": "Team Premium",
         "codex": "Codex subscription", "muse_code": "Muse Code"}
PROVIDERS = {"max_20x": "claude", "team_premium": "claude", "codex": "codex", "muse_code": "muse_code"}
PROVIDER_GROUPS = {"codex": "OpenAI", "claude": "Anthropic", "muse_code": "Meta"}
SORT_COLUMNS = ("recommended", "name", "plan", "5h", "7d", "5h-reset", "7d-reset", "status")
UNSUPPORTED = (
    "No saved access token for this account. While it is your current Claude Code or Codex "
    "account, run --capture claude or --capture codex. No login or refresh is performed."
)
READ_ONLY_ENDPOINTS = live_usage.READ_ONLY_ENDPOINTS
UsageClient = live_usage.UsageClient


class UsageError(Exception):
    """Only fixed, non-sensitive messages may be supplied."""


def clean_text(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 80:
        raise UsageError("Names must contain 1–80 characters.")
    if any(unicodedata.category(c).startswith("C") for c in value):
        raise UsageError("Control characters are not allowed in names.")
    return value.strip()


def reject_secrets(value):
    """Reject credential-shaped input, never echo offending keys or values."""
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = re.sub(r"[^a-z]", "", key.lower())
            if any(s in normalized for s in (
                "token", "password", "secret", "cookie", "authorization",
                "credential", "sessionkey", "apikey",
            )):
                raise UsageError("Credential fields are prohibited; supply usage data only.")
            reject_secrets(key)
            reject_secrets(item)
    elif isinstance(value, list):
        for item in value:
            reject_secrets(item)
    elif isinstance(value, str):
        if re.search(r"sk-ant-|\bBearer\s|\beyJ[A-Za-z0-9_-]+\.", value, re.I):
            raise UsageError("Credential-like content is prohibited.")


def decode(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError()
            result[key] = value
        return result

    try:
        if len(raw) > LIMIT:
            raise ValueError()
        value = json.loads(raw, object_pairs_hook=unique,
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        reject_secrets(value)
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise UsageError("Invalid JSON, duplicate fields, or input larger than 1 MiB.") from None


def timestamp(value):
    try:
        if not isinstance(value, str):
            raise ValueError()
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError()
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        raise UsageError("Reset and capture timestamps must be ISO 8601 with a timezone.") from None


def number(value, percentage=False):
    if value is None:
        return None
    try:
        valid = type(value) in (int, float) and math.isfinite(value) and value >= 0
    except OverflowError:
        valid = False
    if not valid:
        raise UsageError("Usage values must be finite, non-negative numbers or null.")
    if percentage and value > 100:
        raise UsageError("Usage percentages must be between 0 and 100.")
    return value


def window(value):
    if value is None:
        return {"utilization": None, "resets_at": None}
    if not isinstance(value, dict):
        raise UsageError("A usage window must be an object or null.")
    reset = value.get("resets_at")
    return {"utilization": number(value.get("utilization"), percentage=True),
            "resets_at": timestamp(reset).isoformat() if reset is not None else None}


def parse_usage(value):
    """Parse a manually supplied usage response; never interpret tokens as limits."""
    if not isinstance(value, dict):
        raise UsageError("Usage must be a JSON object.")
    reject_secrets(value)
    result = {name: window(value.get(name)) for name in ("five_hour", "seven_day")}
    result["model_windows"] = {
        key: window(item) for key, item in value.items()
        if re.fullmatch(r"(?:five_hour|seven_day)_[a-z0-9_]{1,40}", key)
    }
    extra = value.get("extra_usage")
    result["extra_usage"] = None
    if extra is not None:
        if not isinstance(extra, dict) or type(extra.get("is_enabled")) not in (bool, type(None)):
            raise UsageError("Extra usage must contain a boolean is_enabled or null.")
        result["extra_usage"] = {
            "is_enabled": extra.get("is_enabled"),
            "utilization": number(extra.get("utilization")),
            "used_credits": number(extra.get("used_credits")),
            "monthly_limit": number(extra.get("monthly_limit")),
        }
    return result


def epoch(value, milliseconds=False):
    if value is None:
        return None
    value = number(value)
    try:
        return dt.datetime.fromtimestamp(value / (1000 if milliseconds else 1), UTC).isoformat()
    except (ValueError, OverflowError, OSError):
        raise UsageError("Invalid epoch timestamp in usage data.") from None


def parse_codex(value):
    if not isinstance(value, dict):
        raise UsageError("Codex usage must be an object.")
    reject_secrets(value)
    if not any(k in value for k in ("rate_limit", "additional_rate_limits", "credits", "code_review_rate_limit")):
        raise UsageError("No recognized Codex subscription limits returned.")
    result = parse_usage({})
    result["credits"] = None

    def limits(raw, label, main=False):
        if raw is None:
            return
        if not isinstance(raw, dict):
            raise UsageError("Invalid Codex rate-limit block.")
        for slot in ("primary_window", "secondary_window"):
            item = raw.get(slot)
            if item is None:
                continue
            if not isinstance(item, dict):
                raise UsageError("Invalid Codex usage window.")
            seconds = number(item.get("limit_window_seconds"))
            parsed = {"utilization": number(item.get("used_percent"), percentage=True),
                      "resets_at": epoch(item.get("reset_at"))}
            target = {18000: "five_hour", 604800: "seven_day"}.get(seconds)
            if main and target and result[target] == window(None):
                result[target] = parsed
            else:
                span = "duration unknown" if seconds is None else f"{seconds / 60:g}m"
                result["model_windows"][f"{label} {slot} ({span})"] = parsed

    limits(value.get("rate_limit"), "Codex", main=True)
    limits(value.get("code_review_rate_limit"), "Code review")
    additional = value.get("additional_rate_limits") or []
    if not isinstance(additional, list) or len(additional) > 100:
        raise UsageError("Invalid additional Codex limits.")
    for i, item in enumerate(additional):
        if not isinstance(item, dict):
            raise UsageError("Invalid additional Codex limit.")
        label = clean_text(item.get("limit_name") or item.get("metered_feature") or f"Allowance {i + 1}")
        limits(item.get("rate_limit"), f"{label} [{i + 1}]")
    credits = value.get("credits")
    if credits is not None:
        if not isinstance(credits, dict):
            raise UsageError("Invalid Codex credits.")
        result["credits"] = {}
        for key in ("has_credits", "unlimited"):
            flag = credits.get(key)
            if flag is not None and type(flag) is not bool:
                raise UsageError("Invalid Codex credit flag.")
            result["credits"][key] = flag
        balance = credits.get("balance")
        if isinstance(balance, str):
            if not re.fullmatch(r"[0-9]{1,20}(?:\.[0-9]{1,10})?", balance):
                raise UsageError("Invalid Codex credit balance.")
        else:
            number(balance)
        result["credits"]["balance"] = balance
    return result


def muse_snapshot(value):
    """Accept an already-exported MSP usage/read result, never launch a host."""
    if not isinstance(value, dict):
        raise UsageError("Expected a Muse usage/read result object.")
    reject_secrets(value)
    usage = value.get("usage")
    if not isinstance(usage, dict) or usage.get("observedAtMs") is None:
        raise UsageError("Muse has no timestamped subscription observation in this result.")
    raw = {}
    for key, dest in (("window", "five_hour"), ("weekly", "seven_day")):
        item = usage.get(key)
        if item is None:
            continue
        if not isinstance(item, dict):
            raise UsageError("Invalid Muse usage window.")
        if key == "window" and item.get("windowDurationMins") != 300:
            raise UsageError("Muse window is not five hours; cannot label it as a 5h snapshot.")
        raw[dest] = {"utilization": item.get("usedPercent"),
                     "resets_at": epoch(item.get("resetsAtMs"), milliseconds=True)}
    if not raw:
        raise UsageError("Muse observation contains no usage windows.")
    snapshot = {"captured_at": epoch(usage["observedAtMs"], milliseconds=True), "usage": raw}
    if usage.get("tier") is not None:
        snapshot["reported_plan"] = clean_text(usage["tier"])
    return validate_snapshot(snapshot)


def parse_muse_portal(value, now=None):
    """Weighted subscription counters from the selected Meta portal team."""
    from decimal import Decimal
    now = now or dt.datetime.now(UTC)
    if not isinstance(value, dict):
        raise UsageError("Meta subscription quota must be an object.")
    reject_secrets(value)
    quota = value.get("subscription_quota")
    if quota is None:
        raise live_usage.LiveError("no_subscription", "Selected Meta team has no subscription quota; API spending is not substituted.")
    if not isinstance(quota, dict):
        raise UsageError("Invalid Meta subscription-quota response.")

    def amount(raw):
        if raw is None:
            return None
        if isinstance(raw, str) and re.fullmatch(r"[0-9]{1,80}", raw):
            return Decimal(raw)
        if type(raw) is int and 0 <= raw < 10**80:
            return Decimal(raw)
        raise UsageError("Meta weighted counters must be non-negative integers or decimal integer strings.")

    result = parse_usage({})
    result["reported_plan"] = clean_text(quota["tier"]) if quota.get("tier") is not None else None
    result["notes"] = []
    for prefix, target in (("window", "five_hour"), ("weekly", "seven_day")):
        used = amount(quota.get(prefix + "_weighted_used"))
        limit = amount(quota.get(prefix + "_weighted_limit"))
        reset = amount(quota.get(prefix + "_resets_at"))
        parsed = window(None)
        if used is not None and limit is not None and limit > 0:
            # Preserve the reported ratio, including overage; never clamp to 100.
            parsed["utilization"] = float(used * 100 / limit)
        elif limit == 0:
            result["notes"].append(prefix + ": zero allowance; percentage unknown.")
        if reset is not None:
            parsed["resets_at"] = epoch(int(reset))
            if timestamp(parsed["resets_at"]) <= now:
                # Do not assume stale nonzero counters have reset to zero.
                parsed = window(None)
                result["notes"].append(prefix + ": expired reset; current usage withheld.")
        elif used not in (None, Decimal(0)):
            parsed = window(None)
            result["notes"].append(prefix + ": nonzero usage without a reset; current usage withheld.")
        if prefix == "window":
            seconds = amount(quota.get("window_duration_secs"))
            if seconds != 18000:
                span = "duration unknown" if seconds is None else f"{seconds / 60:g}m"
                result["model_windows"][f"Muse subscription ({span})"] = parsed
                continue
        result[target] = parsed
    return result


def validate_snapshot(value):
    if (not isinstance(value, dict) or not {"captured_at", "usage"} <= set(value)
            or set(value) - {"captured_at", "usage", "reported_plan"}):
        raise UsageError("Snapshot requires captured_at and usage; only reported_plan is optional.")
    captured = timestamp(value["captured_at"])
    if captured > dt.datetime.now(UTC) + dt.timedelta(minutes=1):
        raise UsageError("Snapshot capture time is in the future.")
    parsed = parse_usage(value["usage"])
    # Store only accepted, non-sensitive metrics, not the original response.
    usage = {k: parsed[k] for k in ("five_hour", "seven_day", "extra_usage")}
    usage.update(parsed["model_windows"])
    result = {"captured_at": captured.isoformat(), "usage": usage}
    if value.get("reported_plan") is not None:
        reject_secrets(value["reported_plan"])
        result["reported_plan"] = clean_text(value["reported_plan"])
    return result


def default_accounts():
    return [{"id": f"max-{i}", "name": f"Max {i}", "plan": "max_20x"}
            for i in range(1, 3)] + [
        {"id": f"team-{i}", "name": f"Team {i}", "plan": "team_premium"}
        for i in range(1, 6)]


def validate_accounts(value):
    if not isinstance(value, dict) or set(value) != {"accounts"}:
        raise UsageError("Configuration must contain only an accounts array.")
    accounts = value["accounts"]
    if not isinstance(accounts, list) or len(accounts) > 100:
        raise UsageError("Configure up to 100 accounts.")
    seen = set()
    current_muse = False
    for account in accounts:
        if (not isinstance(account, dict) or not {"id", "name", "plan"} <= set(account)
                or set(account) - {"id", "name", "plan", "source"}):
            raise UsageError("Each account requires id, name, and plan; only source is optional, never credentials.")
        ident = account["id"]
        if not isinstance(ident, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", ident):
            raise UsageError("Account IDs must use lowercase letters, digits, and hyphens.")
        if ident in {"accounts", "vault", "vault-rekey", "switch-backup", "renewal", "renewal-status", "renewal-stop", "renewal-lock", "panel-lock", "auto-switch"} or ident in seen:
            raise UsageError("Account IDs must be unique and cannot use reserved storage names.")
        seen.add(ident)
        account["name"] = clean_text(account["name"])
        if not isinstance(account["plan"], str) or account["plan"] not in PLANS:
            raise UsageError("Plan must be max_20x, team_premium, codex, or muse_code.")
        if "source" in account:
            if account["plan"] != "muse_code" or account["source"] != "cli_current":
                raise UsageError("Only Muse Code supports source: cli_current.")
            if current_muse:
                raise UsageError("Only one Muse row may use the current CLI login; it cannot represent multiple accounts.")
            current_muse = True
    return accounts


class Store:
    """Owned private directory, descriptor-relative access, no symlink following."""

    def __init__(self, path, create=False, *, maintenance=False):
        self.maintenance = maintenance
        path = Path(os.path.abspath(path))
        self.path = path
        if any(p in {".claude", "claude", ".aws", ".codex", "codex", "muse", ".muse", ".git"} for p in path.parts):
            raise UsageError("Data directory cannot be inside a protected application directory.")
        fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
        try:
            for index, component in enumerate(path.parts[1:]):
                final = index == len(path.parts) - 2
                if final and create:
                    try:
                        os.mkdir(component, mode=0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                dir_fd=fd)
                os.close(fd)
                fd = child
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise UsageError("Data directory must be owned by you with permissions 0700.")
            self.fd = fd
        except BaseException:
            os.close(fd)
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        os.close(self.fd)

    @staticmethod
    def check_name(name):
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,39}\.json", name):
            raise UsageError("Invalid storage filename.")

    def read(self, name):
        self.check_rekey()
        self.check_name(name)
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
                raise UsageError("Data files must be private regular files (0600), without hard links.")
            return decode(stream.read(LIMIT + 1))

    def write(self, name, value, replace=False):
        self.check_rekey()
        self.check_name(name)
        temp = ".tmp-" + uuid.uuid4().hex
        payload = (json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=self.fd)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            if replace:
                # Replacing a link changes only our directory entry, never its target.
                os.replace(temp, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
            else:
                os.link(temp, name, src_dir_fd=self.fd, dst_dir_fd=self.fd,
                        follow_symlinks=False)
            os.fsync(self.fd)
        finally:
            try:
                os.unlink(temp, dir_fd=self.fd)
            except FileNotFoundError:
                pass

    def delete(self, name):
        self.check_rekey()
        self.check_name(name)
        try:
            # Unlink only our directory entry; never follow a symlink to its target.
            os.unlink(name, dir_fd=self.fd)
            os.fsync(self.fd)
        except FileNotFoundError:
            pass

    def check_rekey(self):
        if self.maintenance:
            return
        try:
            os.stat("vault-rekey.json", dir_fd=self.fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        raise UsageError("A password change is unfinished. Run --change-password and enter the NEW password to finish it; other vault operations are blocked.")


def duration(seconds):
    if seconds <= 0:
        return "elapsed"
    if seconds < 60:
        return "<1m"
    minutes = int(seconds // 60)
    days, minutes = divmod(minutes, 1440)
    hours, minutes = divmod(minutes, 60)
    if days:
        return f"{days}d {hours}h"
    return f"{hours}h {minutes}m" if hours else f"{minutes}m"


def reset_text(value, now):
    if value is None:
        return "—"
    reset = timestamp(value)
    return f"{duration((reset - now).total_seconds())} · {reset.astimezone():%d %b %H:%M %Z}"


def percent(value):
    return "—" if value is None else f"{value:g}%"


def report(accounts, store, now, entries=None, fresh=frozenset()):
    results = []
    entries = entries or {}
    seen = set()
    for account in accounts:
        provider = PROVIDERS[account["plan"]]
        if provider == "muse_code" and account.get("source") == "cli_current" and entries.get(account["id"], {}).get("kind") != "cli_owned":
            import muse_cli_usage
            current = muse_cli_usage.report(now)["accounts"][0]
            current.update({k: v for k, v in account.items() if k != "name"})
            if not current.get("identity"):
                current["name"] = account["name"]
            results.append(current)
            continue
        row = {**account, "plan_verified": False, "live": False, "captured_at": None,
               "provider": provider, "reported_plan": None,
               "status": "not_configured", "message": UNSUPPORTED, "usage": None}
        identity = account_identity.saved(entries.get(account["id"], {}))
        if identity:
            row.update(identity=identity, name=account_identity.label(identity))
        owned_muse = provider == "muse_code" and entries.get(account["id"], {}).get("kind") == "cli_owned"
        if owned_muse:
            row.update(quota_scope="owned_muse_cli_login", cli_account_verified=True)
        elif provider == "muse_code":
            row.update(message="Run --capture with this account ID to save a Meta portal session and explicitly select its subscription team.",
                       quota_scope="selected_meta_portal_team", cli_account_verified=False)
        try:
            if account["id"] in entries:
                cached, checked = False, None
                if provider == "claude":
                    import quota_cache
                    parsed, checked, cached = quota_cache.fetch(store, account["id"], entries[account["id"]], seen,
                                                                       fresh=account["id"] in fresh)
                else:
                    raw = live_usage.fetch(entries[account["id"]], seen, provider)
                if owned_muse:
                    import muse_cli_usage
                    parsed, reported_plan = muse_cli_usage.parse(raw)
                elif provider != "claude":
                    parsed = (parse_muse_portal(raw) if provider == "muse_code" else
                          parse_codex(raw) if provider == "codex" else parse_usage(raw))
                if provider == "codex" and raw.get("plan_type") is not None:
                    row.update(reported_plan=clean_text(raw["plan_type"]), plan_verified=True)
                if provider == "muse_code":
                    if owned_muse:
                        row.update(reported_plan=reported_plan, quota_scope="owned_muse_cli_login", cli_account_verified=True)
                    else:
                        row.update(reported_plan=parsed.pop("reported_plan"),
                                   portal_team=entries[account["id"]]["team_name"])
                    if raw.get("identity"):
                        row.update(identity=raw["identity"], name=account_identity.label(raw["identity"]))
                    row["plan_verified"] = row["reported_plan"] is not None
                row.update(status="recent" if cached else "live", live=not cached,
                           message=(muse_cli_usage.NOTICE if owned_muse else muse_usage.NOTICE if provider == "muse_code" else
                                    live_usage.CODEX_NOTICE if provider == "codex" else live_usage.NOTICE),
                           captured_at=checked or dt.datetime.now(UTC).isoformat(), usage=parsed)
                if cached:
                    row["message"] = "Recent successful usage check reused for up to 60 seconds to avoid endpoint throttling. No new request made."
            else:
                snapshot = validate_snapshot(store.read(account["id"] + ".json"))
                row.update(status="snapshot", message="Manual snapshot; not a live check.",
                           reported_plan=snapshot.get("reported_plan"),
                           captured_at=snapshot["captured_at"], usage=parse_usage(snapshot["usage"]))
        except FileNotFoundError:
            pass
        except UsageError as exc:
            row.update(status="error", error_code="invalid_data", message=str(exc))
        except live_usage.LiveError as exc:
            row.update(status="error", error_code=exc.code, message=str(exc))
            if exc.retry_after is not None:
                row["retry_after_seconds"] = math.ceil(exc.retry_after)
        except OSError:
            row.update(status="error", message="Unable to read private snapshot.")
        results.append(row)
    return {"schema_version": 1, "generated_at": now.isoformat(),
            "live": bool(results) and all(row["live"] for row in results),
            "live_accounts": sum(row["live"] for row in results),
            "accounts": results}


def concurrent_report(accounts, store, now, entries, jobs=4):
    """Keep duplicate credentials in one worker so existing deduplication applies."""
    groups, local = {}, []
    for account in accounts:
        entry = entries.get(account["id"])
        if account.get("source") == "cli_current" and (entry or {}).get("kind") != "cli_owned":
            key = ("muse-current",)
        elif entry is None:
            local.append(account)
            continue
        elif entry.get("provider") == "muse_code" and entry.get("kind") != "cli_owned":
            key = ("portal", entry["session_cookie"], entry["team_id"])
        else:
            key = ("token", entry.get("access_token"))
        groups.setdefault(key, []).append(account)
    if jobs == 1 or len(groups) < 2:
        return report(accounts, store, now, entries)
    import parallel_usage
    from functools import partial
    rows = report(local, store, now, entries)["accounts"] if local else []
    batches = list(groups.values())
    tasks = [partial(report, batch, store, now, {a["id"]: entries[a["id"]] for a in batch if a["id"] in entries})
             for batch in batches]
    results = parallel_usage.run(tasks, workers=jobs, timeout=2 * live_usage.TIMEOUT + 2)
    for batch, result in zip(batches, results):
        if result is not None:
            rows.extend(result["accounts"])
            continue
        for account in batch:
            identity = account_identity.saved(entries.get(account["id"], {}))
            rows.append({**account, "name": account_identity.label(identity) or account["name"],
                         "provider": PROVIDERS[account["plan"]], "status": "error", "live": False,
                         "plan_verified": False, "reported_plan": None, "captured_at": None, "usage": None,
                         "error_code": "worker_failed", "message": "Usage check timed out or its worker stopped. No retry performed."})
    by_id = {row["id"]: row for row in rows}
    rows = [by_id[account["id"]] for account in accounts]
    return {"schema_version": 1, "generated_at": now.isoformat(), "accounts": rows,
            "live": bool(rows) and all(row["live"] for row in rows),
            "live_accounts": sum(row["live"] for row in rows)}


def current_usage(row, now):
    """Only direct readings and explicitly identified, short-lived cache hits."""
    if row.get("live") and row["status"] == "live":
        return True
    if row.get("status") == "recent" and row.get("captured_at"):
        import quota_cache
        return 0 <= (now - timestamp(row["captured_at"])).total_seconds() < quota_cache.TTL
    return False


def error_label(row):
    return {"rate_limited": "THROTTLED", "authentication_error": "AUTH ERROR",
            "token_expired": "EXPIRED", "timeout": "TIMEOUT", "network_error": "NETWORK",
            "tls_error": "TLS ERROR", "http_error": "HTTP ERROR", "invalid_data": "BAD DATA",
            "worker_failed": "CHECK FAILED", "check_in_progress": "CHECKING",
            "cache_error": "CACHE ERROR", "duplicate_account": "DUPLICATE",
            "account_mismatch": "WRONG ACCOUNT", "provider_mismatch": "WRONG PROVIDER",
            "redirect_blocked": "REDIRECTED", "prohibited_endpoint": "BLOCKED",
            "invalid_credentials": "BAD TOKEN", "unsupported": "UNSUPPORTED"}.get(row.get("error_code"), "ERROR")


MIN_HEADROOM = 5  # percent; below this an account is a last resort, not a switch target


def recommendation(row, now):
    """Use-it-or-lose-it priority from observed windows, never inferred resets.

    Unused weekly allowance is lost at the weekly reset, so usable accounts
    are ordered earliest weekly reset first (earliest-deadline-first wastes
    the least allowance). The five-hour window only decides whether an account
    is usable now. Accounts below MIN_HEADROOM come after usable ones so a
    switch does not land on a nearly empty account. Percentages across plans
    are relative headroom, not comparable token counts. Missing windows are
    ignored (e.g. weekly-only Codex).

    Tiers: 0 usable, 1 nearly empty or unknown deadline, 2 exhausted, 3 unknown.
    """
    name = row["name"].casefold()
    if not current_usage(row, now):
        return (3, 0, 0, name)
    usage = row.get("usage") or {}
    windows = [usage[key] for key in ("five_hour", "seven_day")
               if usage.get(key) and usage[key].get("utilization") is not None]
    if not windows:
        return (3, 0, 0, name)
    remaining = min(max(0, 100 - window["utilization"]) for window in windows)

    def seconds(window):
        reset = window.get("resets_at")
        return (timestamp(reset) - now).total_seconds() if reset is not None else None

    blocked = [window for window in windows if window["utilization"] >= 100]
    if blocked:
        resets = [seconds(window) for window in blocked]
        # Every exhausted window must reset before the account is usable.
        wait = max(resets) if all(s is not None and s > 0 for s in resets) else float("inf")
        return (2, wait, 0, name)
    if remaining < MIN_HEADROOM:
        return (1, -remaining, 0, name)
    weekly = usage.get("seven_day") or {}
    deadline = seconds(weekly) if weekly.get("utilization") is not None else None
    if deadline is None or deadline <= 0:
        # An unstarted weekly window has nothing at risk yet: after real deadlines.
        return (0, float("inf"), -remaining, name)
    return (0, deadline, -remaining, name)


def sort_report(data, column="recommended", reverse=False, *, now=None):
    """Sort within provider groups; missing values stay last in either direction."""
    now = now or (timestamp(data["generated_at"]) if data.get("generated_at") else dt.datetime.now(UTC))
    def value(row):
        if column == "name":
            return row["name"].casefold()
        if column == "plan":
            return (row.get("reported_plan") or PLANS[row["plan"]]).casefold()
        if column == "status":
            return row["status"]
        window_name = "five_hour" if column.startswith("5h") else "seven_day"
        window = (row.get("usage") or {}).get(window_name) or {}
        if column.endswith("-reset"):
            reset = window.get("resets_at")
            return timestamp(reset) if reset is not None else None
        return window.get("utilization")

    ordered = []
    for provider in PROVIDER_GROUPS:
        group = [row for row in data["accounts"] if row["provider"] == provider]
        if column == "recommended":
            ranked = [(recommendation(row, now), row) for row in group]
            for tier in range(4):
                ordered.extend(row for _, row in sorted(
                    [item for item in ranked if item[0][0] == tier],
                    key=lambda item: item[0][1:], reverse=reverse))
            continue
        known = [row for row in group if value(row) is not None]
        missing = [row for row in group if value(row) is None]
        ordered.extend(sorted(known, key=value, reverse=reverse))
        ordered.extend(missing)
    return {**data, "accounts": ordered}


def color_enabled(mode):
    return mode == "always" or (mode == "auto" and sys.stdout.isatty()
                                and "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb")


def display_width(text):
    return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1
               for c in text)


def wrap_cells(text, width):
    """Wrap by terminal cells (including CJK/combining characters), not bytes."""
    result, line, used = [], '', 0
    for char in text:
        size = display_width(char)
        if used + size > width and line:
            # Break an email at its @ or a dot, not in the middle of a word.
            at = line.rfind('@') if line.rfind('@') > 2 else line.rfind('.')
            if at > 2 and (line[at] == '@' or at >= width // 2) and ' ' not in line[at:]:
                result.append(line[:at])
                line = line[at:] + char
                used = display_width(line)
                continue
            space = line.rfind(' ')
            if space >= width // 2:
                result.append(line[:space])
                line = line[space + 1:]
                used = display_width(line)
            else:
                result.append(line)
                line, used = '', 0
        line += char
        used += size
    return result + [line]


def fit_terminal(text, stream=None):
    """Wrap prose at spaces for a terminal; piped output is never changed.

    A long word (an email, a path without spaces) stays whole so it can be copied."""
    stream = stream or sys.stdout
    if not stream.isatty():
        return text
    try:
        width = int(os.environ.get("COLUMNS") or 0) or os.get_terminal_size(stream.fileno()).columns
    except (OSError, ValueError, TypeError):
        width = 0
    width = max(20, width or shutil.get_terminal_size((100, 24)).columns)
    lines = text.split("\n")
    result = []
    for line in lines:
        if display_width(line) <= width:
            result.append(line)
            continue
        indent = line[:len(line) - len(line.lstrip())]
        current = indent
        for word in line.split():
            if current.strip() and display_width(current) + 1 + display_width(word) > width:
                result.append(current)
                current = indent + ("  " if len(lines) > 1 else "")
            current += (" " if current.strip() else "") + word
        result.append(current)
    return "\n".join(result)


def first_reset(rows, now):
    """(row, seconds) for the exhausted subscription that is usable again soonest.

    None when nothing is exhausted or any exhausted one has no known reset:
    that one could be first."""
    waits = [(rank[1], index) for index, row in enumerate(rows) if (rank := recommendation(row, now))[0] == 2]
    if not waits or max(waits)[0] == float("inf"):
        return None
    return rows[min(waits)[1]], min(waits)[0]


def render(data, now, *, verbose=False, color=False, width=None, ranked=False):
    width = max(12, width if width is not None else shutil.get_terminal_size((100, 24)).columns)
    def paint(text, code):
        return f"\033[{code}m{text}\033[0m" if color else text

    def usage_color(value):
        return "90" if value is None else "31" if value >= 80 else "33" if value >= 50 else "32"

    status_styles = {"live": ("●", "32"), "recent": ("◷", "36"), "error": ("✕", "31"),
                     "snapshot": ("◷", "36"), "not_configured": ("○", "90"),
                     "unsupported": ("!", "33")}
    rows = [["Account", "Plan*" if verbose else "Plan", "5h Used", "↻ 5h Reset (local)", "7d Used",
             "↻ 7d Reset (local)", "Status"]]
    show_selection = data.get("selection_checked", False)
    if show_selection:
        rows[0] += ["CLI", "Switch"]
    styles = []
    for row in data["accounts"]:
        usage = row["usage"] or parse_usage({})
        five, seven = usage["five_hour"], usage["seven_day"]
        label = PLANS[row["plan"]] + ("*" if verbose else "")
        if row.get("reported_plan"):
            provider_name = {"claude": "Claude", "codex": "Codex", "muse_code": "Muse"}[row["provider"]]
            reported = row["reported_plan"]
            label = (reported if reported.startswith(provider_name + " ") else provider_name + " " + reported) + (" (saved)" if not row["live"] else "")
        icon, status_color = status_styles[row["status"]]
        rows.append([row["name"], label, percent(five["utilization"]),
                     reset_text(five["resets_at"], now), percent(seven["utilization"]),
                     reset_text(seven["resets_at"], now), icon + " " + (error_label(row) if row["status"] == "error" else row["status"].upper())])
        styles.append(["1", "90", usage_color(five["utilization"]), "90",
                       usage_color(seven["utilization"]), "90", status_color])
        if show_selection:
            selected = row.get("selected")
            state = row.get("switch_readiness", "not_switchable")
            readiness = {"ready": "✓ Ready", "expired": "! Expired", "expiring": "! Expiring",
                         "expiry_unknown": "? Expiry", "scope_missing": "! Scope", "unverified": "? Check",
                         "identity_unverified": "? Identity",
                         "exhausted": "◷ At limit", "usage_unknown": "? Usage", "not_captured": "○ Capture",
                         "not_switchable": "—"}[state]
            if state == "ready" and row.get("credential_expires_at"):
                readiness += " · " + duration(row["credential_expires_at"] - now.timestamp())
            rows[-1] += ["▶ SELECTED" if selected is True else "○ Standby" if selected is False else "? Unknown", readiness]
            styles[-1] += ["1;36;7" if selected is True else "90", "32" if state == "ready" else "90" if state == "not_switchable" else "33"]
            if selected is True:
                styles[-1][0] = "1;36"
    widths = [max(display_width(row[i]) for row in rows) for i in range(len(rows[0]))]
    compact = sum(widths) + 3 * len(widths) + 1 > width
    stacked = compact and width < 76
    if compact and not stacked:
        compact_rows = [['Account', 'Plan', '5h · ↻', '7d · ↻', 'State']]
        compact_styles = []
        for account, cells, codes in zip(data['accounts'], rows[1:], styles):
            usage = account['usage'] or parse_usage({})
            windows = []
            for key in ('five_hour', 'seven_day'):
                item = usage[key]
                reset = item['resets_at']
                remaining = duration((timestamp(reset) - now).total_seconds()) if reset else '—'
                windows.append(percent(item['utilization']) + ' · ' + remaining)
            marker = ('▶ ' if account.get('selected') is True else '○ ' if account.get('selected') is False else '? ') if show_selection else ''
            state = cells[6]
            readiness = account.get('switch_readiness')
            if show_selection and account['status'] in ('live', 'recent') and readiness == 'ready':
                state += ' ✓'
            elif show_selection and account['status'] == 'error' and readiness in ('expired', 'expiring'):
                state = '✕ ' + readiness.capitalize()
            if account['status'] == 'not_configured':
                state = '○ Sign in'
            compact_rows.append([marker + cells[0], cells[1], *windows, state])
            compact_styles.append(['1;36;7' if account.get('selected') is True else codes[0], codes[1], codes[2], codes[4], codes[6]])
        rows, styles = compact_rows, compact_styles
        def columns():
            """Every column but the account name at its full text, within reason."""
            return [min(cap, max(display_width(r[i]) for r in rows)) for i, cap in ((1, 20), (2, 17), (3, 17), (4, 16))]

        if 24 + sum(columns()) + 16 > width:
            # Around 80 columns: shorter plan and reset texts keep every cell
            # but the account name on one line.
            short = {'Team Premium': 'Team', 'Codex subscription': 'Codex'}
            for cells in rows[1:]:
                cells[1] = short.get(cells[1], cells[1])
                cells[2:4] = [re.sub(r'(\d+[dh]) (\d+)[hm]$', lambda m: f"{m[1]}{int(m[2]):02}", cell).replace(' · ', ' ') for cell in cells[2:4]]
        others = columns()
        while sum(others) + 20 + 16 > width:
            others[others.index(max(others))] -= 1  # Only an unusually long plan name gets here.
        name = max(display_width(r[0]) for r in rows)
        widths = [min(max(20, min(name, 34)), width - 16 - sum(others)), *others]
    lines = ["Subscription usage · Claude / Codex / Muse Code", ""] if verbose else []
    def table_row(row, codes):
        wrapped = [wrap_cells(cell, cell_width) for cell, cell_width in zip(row, widths)]
        return '\n'.join(table_line([parts[line] if line < len(parts) else '' for parts in wrapped], codes)
                         for line in range(max(map(len, wrapped))))

    def table_line(row, codes):
        cells = []
        for index, (cell, width, code) in enumerate(zip(row, widths, codes)):
            padding = " " * (width - display_width(cell))
            padded = padding + cell if not compact and index in (2, 4) else cell + padding
            cells.append(" " + paint(padded, code) + " ")
        edge = paint("│", "90")
        return edge + edge.join(cells) + edge

    def border(left, join, right):
        return paint(left + join.join("─" * (width + 2) for width in widths) + right, "90")

    for provider, title in PROVIDER_GROUPS.items():
        group = [(cells, codes) for account, cells, codes in zip(data["accounts"], rows[1:], styles)
                 if account["provider"] == provider]
        if not group:
            continue
        if lines and lines[-1]:
            lines.append("")
        provider_color = {"codex": "1;36", "claude": "1;33", "muse_code": "1;34"}[provider]
        if stacked:
            title_text = ('─ ' + title + ' ')[:width - 2]
            lines.append(paint('╭' + title_text + '─' * (width - 2 - display_width(title_text)) + '╮', provider_color))
            for offset, (cells, codes) in enumerate(group):
                if offset:
                    lines.append(paint('├' + '─' * (width - 2) + '┤', '90'))
                content = [(cells[0], codes[0]), (cells[1], codes[1]),
                           ('5h: ' + cells[2] + ' · ↻ ' + cells[3], codes[2]),
                           ('7d: ' + cells[4] + ' · ↻ ' + cells[5], codes[4]),
                           (cells[6], codes[6])]
                if show_selection:
                    content += [(cells[7] + ' · ' + cells[8], codes[7])]
                for text, code in content:
                    for part in wrap_cells(text, width - 4):
                        lines.append(paint('│ ', '90') + paint(part + ' ' * (width - 4 - display_width(part)), code) + paint(' │', '90'))
            lines.append(paint('╰' + '─' * (width - 2) + '╯', '90'))
            continue
        inner_width = sum(widths) + 3 * len(widths) - 1
        lines.extend([paint("╭─ ", "90") + paint(title, provider_color)
                      + paint(" " + "─" * (inner_width - display_width(title) - 3) + "╮", "90"),
                      table_row(rows[0], ["1"] * len(widths)), border("├", "┼", "┤")])
        lines.extend(table_row(row, codes) for row, codes in group)
        lines.append(border("╰", "┴", "╯"))
    if not data["accounts"]:
        lines.extend(wrap_cells('No accounts configured.', width) if stacked else
                     [border("╭", "┬", "╮"), table_row(rows[0], ["1"] * len(widths)), border("╰", "┴", "╯")])
    if any(a["status"] == "recent" for a in data["accounts"]):
        lines.extend(wrap_cells('◷ RECENT: successful check reused for up to 60s; no new request.', width))
    if any(a.get("error_code") == "rate_limited" for a in data["accounts"]):
        delay = max(a.get("retry_after_seconds", 300) for a in data["accounts"] if a.get("error_code") == "rate_limited")
        lines.extend(wrap_cells('THROTTLED: usage endpoint HTTP 429; quota unknown, not exhausted. Retry in ' + duration(delay) + '.', width))
    if not verbose:
        if any(a["status"] == "not_configured" for a in data["accounts"]):
            lines.extend(wrap_cells('○ Sign in: sign in to that account in its own CLI, then run quotahop --capture claude (or codex).'
                                    ' Remove a row you do not need with --remove NAME.', width))
        if any(a["status"] == "error" and a.get("error_code") != "rate_limited" for a in data["accounts"]):
            lines.extend(wrap_cells('✕ What went wrong and what to do: quotahop --verbose', width))
    if data.get("renewal_running") is False:
        lines.extend(paint(part, '31') for part in wrap_cells(
            '! Background renewal is off, so saved logins will expire. Start it: quotahop --background start', width))
    stopped = [a for a in data["accounts"] if a.get("renewal_state") == "suspended"]
    for row in stopped:
        lines.extend(paint(part, '33') for part in wrap_cells(
            f"! Renewal stopped for {row['name']} · {PLANS[row['plan']]}. Sign in again: quotahop --reauth {shlex.quote(row['name'])}", width))
    if show_selection:
        if ranked and any(sum(a["provider"] == p and current_usage(a, now) for a in data["accounts"]) > 1 for p in PROVIDER_GROUPS):
            lines += [''] + wrap_cells('Each group is listed best to use first.', width)
        lines += [''] + [paint(part, '1;36') for part in wrap_cells(
            '▶ Selected CLI login  ·  ○ Standby  ·  ? Unverified' + ('  ·  ↻ Until reset' if compact else ''), width)]
        lines.extend(wrap_cells('● LIVE: usage fetched · ✓ Ready: Claude switching candidate, not renewal status', width))
        lines.extend(paint(part, '90') for part in wrap_cells(
            'Selection follows CLI files; already-running sessions may use another login.', width))
    if not verbose:
        return "\n".join(lines)
    table, lines = lines, []
    if data.get("credential_sync"):
        lines += ["", data["credential_sync"]["limitation"]]
        for note in data["credential_sync"]["notes"]:
            lines.append((note.get("account_id", "Current Claude CLI") + ": " + note["message"]))
    lines += ["", "* Configured plan label. Account names/emails come from captured identity or your labels. — means unknown, never zero."]
    if any(a["provider"] == "claude" for a in data["accounts"]):
        lines.append(live_usage.NOTICE)
    if any(a["provider"] == "codex" for a in data["accounts"]):
        lines.append(live_usage.CODEX_NOTICE)
    if any(a["provider"] == "muse_code" and a.get("quota_scope") not in ("current_muse_cli_login", "owned_muse_cli_login") for a in data["accounts"]):
        lines.append(muse_usage.NOTICE)
    if any(a.get("quota_scope") in ("current_muse_cli_login", "owned_muse_cli_login") for a in data["accounts"]):
        import muse_cli_usage
        lines.append(muse_cli_usage.NOTICE)
    if any(row["status"] == "not_configured" for row in data["accounts"]):
        lines.append(UNSUPPORTED)
    for row in data["accounts"]:
        if row["status"] in ("error", "unsupported"):
            lines.append(f"{row['name']} · {PLANS[row['plan']]}: {row['message']}")
        if row["usage"] is None:
            if row["provider"] == "muse_code" and row["status"] == "not_configured":
                lines.append(f"{row['name']}: {row['message']}")
            continue
        captured = timestamp(row["captured_at"])
        lines.append(f"\n{row['name']} · {PLANS[row['plan']]} — {row['status'].upper()} {captured.astimezone():%Y-%m-%d %H:%M:%S %Z} "
                     f"(age {duration(max(0, (now - captured).total_seconds()))})")
        if compact:
            for key, label in (('five_hour', '5h'), ('seven_day', '7d')):
                item = row['usage'][key]
                lines.append(f"  {label}: {percent(item['utilization'])}; reset {reset_text(item['resets_at'], now)}")
        if row.get("portal_team"):
            lines.append(f"  Meta portal team: {row['portal_team']}. Mapping to a Muse CLI login is not verified.")
        if row.get("quota_scope") == "current_muse_cli_login":
            lines.append("  Uses the current Muse CLI login; switching that login changes the account reported here.")
        for note in row["usage"].get("notes", []):
            lines.append("  " + note)
        for key, item in row["usage"]["model_windows"].items():
            lines.append(f"  {key}: {percent(item['utilization'])}; reset {reset_text(item['resets_at'], now)}")
        credits = row["usage"].get("credits")
        if credits is not None:
            lines.append(f"  Codex credits: balance {credits['balance'] if credits['balance'] is not None else '—'}; "
                         f"available {credits['has_credits']}; unlimited {credits['unlimited']}")
        extra = row["usage"]["extra_usage"]
        if extra is not None:
            enabled = {True: "enabled", False: "disabled", None: "unknown"}[extra["is_enabled"]]
            used = "—" if extra["used_credits"] is None else f"{extra['used_credits']:g}"
            limit = "—" if extra["monthly_limit"] is None else f"{extra['monthly_limit']:g}"
            if extra["is_enabled"] is False and extra["utilization"] is None and used == limit == "—":
                lines.append("  Extra usage: disabled")
                continue
            lines.append(f"  Extra usage: {enabled}; {percent(extra['utilization'])}; "
                         f"{used} / {limit} raw credit units (currency/unit scale unverified)")
    if any(row["status"] == "snapshot" for row in data["accounts"]):
        lines.append("\nSnapshots are historical observations. Elapsed resets do not imply 0% current usage.")
    return "\n".join(table) + "\n" + fit_terminal("\n".join(lines))


class AlphabeticalHelpFormatter(argparse.RawDescriptionHelpFormatter):
    """Sort by the primary long option, keeping aliases beside that option."""

    def __init__(self, prog):
        width = min(100, max(60, shutil.get_terminal_size((100, 24)).columns))
        super().__init__(prog, width=width, max_help_position=31)

    def add_arguments(self, actions):
        super().add_arguments(sorted(actions, key=lambda action: next(
            (option for option in action.option_strings if option.startswith("--")), action.dest)))


class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's default echoes unrecognized arguments, which could be secrets.
        # Name only our own options, never anything that was typed.
        import difflib
        options = [o for action in self._actions if action.help != argparse.SUPPRESS
                   for o in action.option_strings if o.startswith("--")]
        hint = ""
        known = re.match(r"argument (?:-\w/)?(--[a-z-]+)", message)
        if known and known[1] in options:
            other = re.search(r"not allowed with argument (--[a-z-]+)", message)
            hint = (f"{known[1]} needs a value. " if "expected one argument" in message else
                    f"{known[1]} cannot be combined with {other[1]}. " if other and other[1] in options else
                    f"{known[1]} does not accept that value. ")
        elif message.startswith("unrecognized arguments: "):
            typed = next((w.split("=")[0] for w in message.split()[2:] if w.startswith("--")), "")
            close = difflib.get_close_matches(typed, options, 1, 0.75)
            hint = f"Did you mean {close[0]}? " if close else ""
        raise UsageError(f"Invalid command arguments. {hint}Use --help; never pass credentials.")


def add_account(store, accounts, email, plan, name=None):
    """A new subscription row for this email; its ID is derived, never typed."""
    import account_picker
    import hashlib
    email = clean_text(email)
    reject_secrets(email)
    identity = account_identity.extract(email=email)
    if not identity.get("email"):
        raise UsageError("--add takes the subscription's email address.")
    email = identity["email"].lower()
    if plan is None:
        raise account_picker.PlanNeeded(list(PLANS), "New subscription: which plan is it?")
    if any(a["plan"] == plan and email.casefold() in account_picker.emails(a, {}) for a in accounts):
        raise UsageError(f"{email} already has a {PLANS[plan]} subscription saved.")
    ident = PROVIDERS[plan].replace("_", "-") + "-" + hashlib.sha256(
        (email.casefold() + "\0" + plan).encode()).hexdigest()[:16]
    updated = validate_accounts({"accounts": accounts + [{"id": ident, "name": name or email, "plan": plan}]})
    store.write("accounts.json", {"accounts": updated}, replace=True)
    return {"message": f"Added {email} · {PLANS[plan]}. Sign in for background renewal with --auth-enroll {email}, "
                       "or save the current CLI login with --capture.", "account_id": ident}


def switch_target(accounts, entries, selector, plan):
    """The Claude row for this email; its Codex and Muse rows can never be switched to."""
    import account_picker
    try:
        return account_picker.match([a for a in accounts if PROVIDERS[a["plan"]] == "claude"], entries, selector, plan)
    except account_picker.Ambiguous:
        raise
    except UsageError:
        try:
            account_picker.match(accounts, entries, selector, plan)
        except account_picker.Ambiguous:
            pass
        raise UsageError("Only Claude subscriptions can be switched, and none is saved for this email. Codex and Muse authentication is never changed.") from None


def capture_account(store, accounts, selector, plan, args):
    """Save the current CLI login for an email (or claude/codex/muse to detect it)."""
    import account_picker
    aliases = {"claude": "claude", "codex": "codex", "muse": "muse_code"}
    account = {}
    if selector not in aliases:
        try:
            account = account_picker.match(accounts, {}, selector, plan)
        except account_picker.Ambiguous as exc:
            # The login file says which of an email's Claude plans is signed in.
            if {PROVIDERS[a["plan"]] for a in exc.candidates} != {"claude"}:
                raise
            hint = live_usage.read_access_token((args.credential_file or live_usage.default_source("claude")).expanduser(),
                                                "claude", include_identity=False, include_plan=True)["plan_hint"]
            found = [a for a in exc.candidates if a["plan"] == hint]
            if len(found) != 1:
                raise
            account, plan = found[0], hint
        except UsageError:
            # Older vaults can show decoded identity before their plain
            # configuration labels have been renamed by a recapture.
            try:
                entries = account_identity.for_report(live_usage.load_vault(store))
            except FileNotFoundError:
                entries = {}
            try:
                account = account_picker.match(accounts, entries, selector, plan)
            except UsageError:
                account = {}
    provider = (PROVIDERS[plan] if plan else PROVIDERS[account["plan"]] if account else aliases.get(selector))
    if provider is None:
        raise account_picker.PlanNeeded(list(PLANS), "New subscription: which plan is it?")
    if selector in aliases and provider != aliases[selector]:
        raise UsageError("Plan does not match the selected provider.")
    if account.get("source") == "cli_current":
        raise UsageError("This row reads the current Muse CLI login automatically; capture is unnecessary. Remove source from its configuration to use a portal capture instead.")
    # Keep a Claude email as typed: choose() then checks it against the current
    # login and can tell the email's Max plan from its Team seat.
    target = selector if provider == "claude" and not plan and account.get("id") != selector else account.get("id", selector)
    if provider == "muse_code":
        if args.credential_file:
            raise UsageError("Muse uses a portal cookie entered privately, not a CLI credential file.")
        captured = live_usage.capture(store, target, None, provider, args.muse_team,
                                      named=True, plan=plan, name=args.name)
        return captured, "Meta portal session and selected team saved in encrypted vault. Only portal GETs were performed; no CLI authentication, refresh, or inference."
    if args.muse_team:
        raise UsageError("--muse-team requires a Muse Code account.")
    print(fit_terminal(live_usage.CODEX_NOTICE if provider == "codex" else live_usage.NOTICE, sys.stderr), file=sys.stderr)
    captured = live_usage.capture(store, target, (args.credential_file or live_usage.default_source(provider)).expanduser(),
                                  provider, named=True, plan=plan, name=args.name)
    return captured, "Access token captured into encrypted vault. Source credentials unchanged; no login, network request, or refresh performed."


def main(argv=None):
    parser = SafeParser(
        usage="%(prog)s [ACTION] [OPTIONS]",
        formatter_class=AlphabeticalHelpFormatter,
        description=("QuotaHop — Claude, Codex and Muse Code subscription usage.\n"
                     "No action: fetch each configured account once, show the table, and exit.\n"
                     "Choose at most one action. Reports never run inference, login or token renewal;\n"
                     "an unlock restarts a stopped renewal worker unless you stopped it explicitly."),
        epilog="""Account selectors:
  EMAIL is the email that identifies the subscription. When one email has
  several subscriptions (e.g. Max and a Team seat), you choose with ↑/↓ and Enter.
  --capture also accepts claude, codex or muse to detect the current account.

Examples:
  %(prog)s --setup
  %(prog)s --capture claude
  %(prog)s --reauth you@example.com
  %(prog)s --capture codex
  %(prog)s --sort 7d --reverse
  %(prog)s --switch-next --dry-run
  %(prog)s --change-password
  %(prog)s --panel
  %(prog)s --json

Authentication:
  --auth-enroll starts background maintenance after a separate sign-in.
  Private Claude/Codex grants: automatic renewal.
  Muse: expiry tracking, no device-token renewal.
  --switch gives the target's Claude grant to Claude Code, which renews it while
  active, and takes the previous login back for QuotaHop renewal.
  --background enable-autostart restarts renewal at desktop login (login keyring).
  --muse-cli-current uses a bootstrap POST, not a read-only API contract.
  Enter passwords only at hidden prompts, never in arguments or configuration.

Report states:
  LIVE = usage fetched. LIVE + checkmark = Claude switching candidate.
  Readiness is not renewal status; inspect --background status separately.

Exit codes:
  0 success; 1 retrieval/restart error; 2 input/vault error;
  3 unconfigured/unsupported accounts; 130 interrupted.
  Historical snapshots can exit 0: scripts should also check JSON's live field.

Full guide: https://github.com/turbokast/quotahop/blob/main/USAGE.md
""")
    parser.add_argument("--data-dir", type=Path, metavar="DIR", default=Path(__file__).absolute().parent / ".usage-data",
                        help="private storage directory (default: .usage-data beside the checkout)")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--setup", action="store_true", help="create the optional seven-Claude-account template; keep existing settings")
    actions.add_argument("--panel", action="store_true", help="open a compact foreground panel; refresh while open; q closes, l locks")
    actions.add_argument("--lock", action="store_true", help="lock open panels, stop this vault's worker until --background start, and clear its five-minute unlock cache (an autostart key stays; see disable-autostart)")
    actions.add_argument("--change-password", "--reset-password", action="store_true",
                         help="set a new vault password; preserve credentials (current password or cached unlock required)")
    actions.add_argument("--background", choices=("start", "status", "stop", "enable-autostart", "disable-autostart"),
                         help="start, inspect or stop independent auth maintenance; no quota polling. "
                              "enable-autostart keeps the vault key in your desktop login keyring so renewal restarts at login")
    actions.add_argument("--auth-enroll", metavar="EMAIL", help="sign in separately for a saved subscription and start background renewal")
    actions.add_argument("--reauth", metavar="EMAIL",
                         help="sign in to a subscription again (e.g. after renewal stopped); the old grant is replaced only once the new sign-in succeeds")
    actions.add_argument("--auth-forget", metavar="EMAIL", help="forget an independent renewal grant; retain the last access token; no logout")
    actions.add_argument("--refresh", action="store_true", help="sync an already-renewed current CLI token and report usage; no OAuth renewal")
    actions.add_argument("--import", dest="import_id", metavar="EMAIL",
                         help="import a historical usage snapshot from stdin; never treated as live")
    actions.add_argument("--capture", metavar="EMAIL",
                         help="save current Claude/Codex access-only credentials, or enter a Muse portal cookie privately")
    actions.add_argument("--add", metavar="EMAIL", help="add a subscription for this email; asks which plan")
    actions.add_argument("--remove", metavar="EMAIL", help="remove a subscription, its captured token, renewal grant and snapshot")
    actions.add_argument("--switch", metavar="EMAIL", help="switch shared Claude Code subscription auth; preserve Design/MCP and other settings")
    actions.add_argument("--switch-next", action="store_true", help="switch Claude to the best available subscription using the report ranking")
    actions.add_argument("--auto-switch", choices=("enable", "disable", "status", "run", "hook", "worker"),
                         metavar="{enable,disable,status,run}",
                         help="when a Claude Code session hits a usage limit, switch to the next subscription and ask stopped "
                              "sessions to resume: enable/disable the Claude Code hook, show status, or run queued work now")
    actions.add_argument("--undo-switch", action="store_true", help="restore previous shared Claude Code auth from the encrypted undo record")
    actions.add_argument("--import-muse", metavar="EMAIL", help="import a historical Muse usage/read export from stdin")
    actions.add_argument("--muse-cli-current", action="store_true",
                         help="check the current Muse login with one bootstrap POST; no setup or vault needed")
    parser.add_argument("--plan", choices=tuple(PLANS), metavar="PLAN",
                        help="limit --switch-next to one plan; in scripts, answers the subscription picker without a terminal")
    parser.add_argument("--provider", choices=("claude", "codex", "muse"),
                        help="provider for --switch-next (default: claude; Codex/Muse switching unavailable)")
    parser.add_argument("--dry-run", action="store_true", help="preview --switch, --switch-next or --undo-switch without changing Claude auth")
    parser.add_argument("--name", metavar="NAME", help="display name for --add or --capture when identity is unavailable")
    parser.add_argument("--credential-file", type=Path, metavar="FILE",
                        help="read-only Claude/Codex source for --capture (default: provider CLI credentials)")
    parser.add_argument("--muse-team", metavar="ID", help="Meta portal team ID for --capture; otherwise select interactively")
    parser.add_argument("--json", action="store_true", help="emit structured JSON with full details and no credentials")
    parser.add_argument("--panel-interval", type=int, metavar="SECONDS", help="--panel refresh interval, 30–3600 seconds (default: 60)")
    parser.add_argument("--jobs", type=int, choices=range(1, 9), default=4, metavar="1-8",
                        help="concurrent foreground account checks (default: 4; use 1 for sequential checks)")
    parser.add_argument("--sort", choices=SORT_COLUMNS, default="recommended", metavar="COLUMN",
                        help="sort within groups: recommended (default), name, plan, 5h, 7d, 5h-reset, 7d-reset, status")
    parser.add_argument("--reverse", action="store_true", help="sort descending within each provider group; unknowns stay last")
    parser.add_argument("--from-keyring", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--color", choices=("auto", "always", "never"), default="auto",
                        help="terminal colours (default: auto; respects NO_COLOR and redirected output)")
    parser.add_argument("--verbose", "-v", action="store_true",
                        help="show notices, exact local resets, model allowances and error details")
    args = None
    try:
        args = parser.parse_args(argv)
        if args.provider and not args.switch_next:
            raise UsageError("--provider is only valid with --switch-next.")
        if args.provider in ("codex", "muse"):
            raise UsageError("Switching is currently supported for Claude only. Codex/Muse authentication was not changed.")
        if args.panel_interval is not None and (not args.panel or not 30 <= args.panel_interval <= 3600):
            raise UsageError("--panel-interval requires --panel and must be 30–3600 seconds.")
        if args.panel and (args.json or args.verbose):
            raise UsageError("--panel is interactive; omit --json and --verbose. Press d for details.")
        if args.credential_file and not args.capture:
            raise UsageError("--credential-file is only valid with --capture.")
        if args.muse_team and not args.capture:
            raise UsageError("--muse-team is only valid with --capture.")
        if args.plan and not (args.add or args.capture or args.remove or args.switch or args.switch_next or args.auth_enroll
                              or args.auth_forget or args.reauth or args.import_id or args.import_muse):
            raise UsageError("--plan is only valid with an account action or --switch-next.")
        if args.dry_run and not (args.switch or args.undo_switch or args.switch_next):
            raise UsageError("--dry-run is only valid with --switch, --switch-next, or --undo-switch.")
        if args.switch_next and (args.sort != "recommended" or args.reverse):
            raise UsageError("--switch-next always uses the recommended ranking; omit --sort and --reverse.")
        if args.name and not (args.add or args.capture):
            raise UsageError("--name is only valid with --add or --capture.")
        if args.panel:
            import usage_panel
            return usage_panel.run(args.data_dir, interval=args.panel_interval or 60,
                                   jobs=args.jobs, sort=args.sort, reverse=args.reverse,
                                   color=color_enabled(args.color))
        if args.muse_cli_current:
            import muse_cli_usage
            data = muse_cli_usage.report(dt.datetime.now(UTC))
            data = sort_report(data, args.sort, args.reverse)
            print(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) if args.json else render(data, dt.datetime.now(UTC), verbose=args.verbose, color=color_enabled(args.color)))
            return 0 if data["live"] else 1
        if args.auto_switch == "hook":
            # Fire-and-forget from Claude Code: never prompt, print or fail it.
            try:
                import auto_switch
                raw = sys.stdin.buffer.read(auto_switch.MAX_HOOK_INPUT + 1)
                with Store(args.data_dir) as store:
                    auto_switch.hook(store, args.data_dir, raw)
            except Exception:
                pass
            return 0
        if args.auto_switch in ("enable", "disable"):
            import auto_switch
            with Store(args.data_dir) as store:
                validate_accounts(store.read("accounts.json"))
            result = auto_switch.enable(args.data_dir) if args.auto_switch == "enable" else auto_switch.disable()
            print(json.dumps(result, ensure_ascii=False) if args.json else fit_terminal(result["message"]))
            return 0
        with Store(args.data_dir, create=args.setup, maintenance=args.change_password) as store:
            if args.change_password:
                import vault_password
                result = vault_password.change(store, args.data_dir)
                print(json.dumps(result) if args.json else fit_terminal(result["message"]))
                return 1 if result.get("background_error") else 0
            if args.lock:
                import auth_renewal
                import usage_panel
                usage_panel.lock_panels(store)
                auth_renewal.stop(store)
                live_usage.lock_vault(store)
                message = "Vault locked. The next command needing saved credentials will ask for your passphrase."
                if set(auth_renewal.saved_states(store).values()) - {"needs_enrollment"}:
                    message += " Background renewal is off until you run --background start; saved logins expire without it."
                import login_keyring
                if login_keyring.enabled():
                    message += " Autostart is still enabled: the login keyring keeps the key. Use --background disable-autostart to remove it."
                print(json.dumps({"message": message}) if args.json else fit_terminal(message))
                return 0
            if args.setup:
                try:
                    store.write("accounts.json", {"accounts": default_accounts()})
                except FileExistsError:
                    # Idempotent setup validates existing data without changing it.
                    validate_accounts(store.read("accounts.json"))
                message = "Seven-account template ready (existing config preserved). Use --capture EMAIL (or --capture claude) for each account while it is current."
                print(json.dumps({"message": message, "live": False}) if args.json else fit_terminal(message))
                return 0
            accounts = validate_accounts(store.read("accounts.json"))
            import account_picker
            if args.background or args.auth_enroll is not None or args.auth_forget is not None or args.reauth is not None:
                import auth_renewal
                if args.background == "status":
                    result = auth_renewal.status(store, accounts)
                elif args.background == "stop":
                    result = auth_renewal.stop(store)
                elif args.background == "start" and args.from_keyring:
                    import login_keyring
                    result = login_keyring.start_from_keyring(store, args.data_dir)
                elif args.background == "start":
                    result = auth_renewal.start(store, args.data_dir)
                elif args.background == "enable-autostart":
                    import login_keyring
                    result = login_keyring.enable(store, args.data_dir)
                elif args.background == "disable-autostart":
                    import login_keyring
                    result = login_keyring.disable()
                elif args.auth_enroll is not None or args.reauth is not None:
                    result = account_picker.run(lambda sel, plan: auth_renewal.enroll_and_start(
                        store, args.data_dir, accounts, sel, plan or args.plan, replace=args.reauth is not None),
                        args.auth_enroll if args.reauth is None else args.reauth)
                else:
                    result = account_picker.run(lambda sel, plan: auth_renewal.forget(store, accounts, sel, plan or args.plan),
                                                args.auth_forget)
                print(json.dumps(result, ensure_ascii=False) if args.json else fit_terminal(auth_renewal.render_status(result)))
                return 1 if result.get("background_error") else 0
            if args.auto_switch:
                import auto_switch
                if args.auto_switch == "status":
                    result = auto_switch.status(store)
                    print(json.dumps(result, ensure_ascii=False) if args.json else fit_terminal(auto_switch.render_status(result)))
                    return 0
                worker = args.auto_switch == "worker"
                result = auto_switch.run(store, accounts, interactive=not worker,
                                         settle=auto_switch.SETTLE_SECONDS if worker else 0)
                print(json.dumps(result, ensure_ascii=False) if args.json else fit_terminal(result["message"]))
                return 0 if result["outcome"] in ("idle", "switched", "resumed", "not_at_limit", "busy") else 1
            if args.switch is not None or args.undo_switch or args.switch_next:
                import claude_switch
                if not args.json:
                    print(fit_terminal(claude_switch.NOTICE, sys.stderr), file=sys.stderr)
                if args.switch is not None:
                    # Resolve the email first so a picker never runs under the switch's locks.
                    entries = account_identity.for_report(live_usage.load_vault(store))
                    chosen = account_picker.run(lambda sel, plan: switch_target(
                        accounts, entries, sel, plan or args.plan), args.switch)
                    selector, plan = chosen["id"], chosen["plan"]
                else:
                    selector, plan = None, args.plan
                result = claude_switch.switch(store, accounts, selector, plan,
                                              dry_run=args.dry_run, undo=args.undo_switch,
                                              automatic=args.switch_next, jobs=args.jobs)
                result["interface_notice"] = claude_switch.NOTICE
                label = result["account_name"] + (" · " + PLANS[result["plan"]] if "plan" in result else "")
                print(json.dumps(result, ensure_ascii=False) if args.json else fit_terminal(f"{label}: {result['message']}"))
                return 0
            if args.remove is not None:
                removed = account_picker.run(lambda sel, plan: live_usage.remove_account(
                    store, sel, plan=plan or args.plan, verbose=args.verbose and not args.json), args.remove)
                message = f"Removed {removed['name']} · {PLANS[removed['plan']]} from this tool, including any saved token and snapshot."
                print(json.dumps({"message": message, "account_id": removed["id"]}) if args.json else fit_terminal(message))
                return 0
            if args.add is not None:
                result = account_picker.run(lambda email, plan: add_account(store, accounts, email, plan or args.plan, args.name), args.add)
                print(json.dumps(result) if args.json else fit_terminal(result["message"]))
                return 0
            if args.capture is not None:
                clean_text(args.capture)
                reject_secrets(args.capture)
                captured, message = account_picker.run(lambda sel, plan: capture_account(
                    store, accounts, sel, plan or args.plan, args), args.capture)
                result = {"message": message, **captured}
                print(json.dumps(result) if args.json else fit_terminal(f"Captured {captured['account_name']} · {PLANS[captured['plan']]}. {message}"))
                return 0
            if args.import_id is not None or args.import_muse is not None:
                ident = account_picker.run(lambda sel, plan: account_picker.match(
                    accounts, {}, sel, plan or args.plan or ("muse_code" if args.import_muse else None)),
                    args.import_id or args.import_muse)["id"]
                if args.import_muse and next(a["plan"] for a in accounts if a["id"] == ident) != "muse_code":
                    raise UsageError("--import-muse requires a Muse Code account.")
                raw = decode(sys.stdin.buffer.read(LIMIT + 1))
                value = muse_snapshot(raw) if args.import_muse else validate_snapshot(raw)
                store.write(ident + ".json", value, replace=True)
                message = "Manual snapshot saved. It is not a live usage check."
                print(json.dumps({"message": message, "live": False}) if args.json else fit_terminal(message))
                return 0
            refresh_notes = None
            if args.refresh:
                import saved_refresh
                entries, refresh_notes = saved_refresh.refresh(store, accounts)
            else:
                entries = live_usage.load_vault(store, verbose=args.verbose and not args.json, accounts=accounts,
                                                ensure_renewal=True)
            entries = account_identity.for_report(entries)
            import credential_state
            before = credential_state.current(accounts, entries)
            now = dt.datetime.now(UTC)
            data = concurrent_report(accounts, store, now, entries, args.jobs)
            data = credential_state.annotate(data, entries, before, credential_state.current(accounts, entries), dt.datetime.now(UTC))
            if refresh_notes is not None:
                data["credential_sync"] = {"notes": refresh_notes, "oauth_renewal": False,
                    "limitation": "Only an already-renewed current Claude CLI token can be synchronized. Inactive Claude accounts require recapture. Independent Claude/Codex renewal and Muse expiry tracking are managed separately by --background."}
                unverified = {n["account_id"] for n in refresh_notes if n["state"] == "binding_unavailable"}
                for row in data["accounts"]:
                    if row["id"] in unverified and row["switch_readiness"] == "ready":
                        row["switch_readiness"] = "identity_unverified"
            import auth_renewal
            data = sort_report(auth_renewal.annotate(store, data), args.sort, args.reverse)
            now = dt.datetime.now(UTC)
        print(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) if args.json else render(
            data, now, verbose=args.verbose, color=color_enabled(args.color), ranked=args.sort == "recommended" and not args.reverse))
        statuses = {a["status"] for a in data["accounts"]}
        return 1 if "error" in statuses else 3 if statuses & {"not_configured", "unsupported"} else 0
    except BrokenPipeError:
        return 0
    except (UsageError, live_usage.LiveError, OSError, ValueError, OverflowError) as exc:
        message = str(exc) if isinstance(exc, (UsageError, live_usage.LiveError)) else (
            "Cannot access private data. Run --setup first; check ownership, permissions, and symlinks."
        )
        if args is not None and args.json:
            print(json.dumps({"error": message, "live": False}))
        else:
            print(fit_terminal("quotahop: " + message, sys.stderr), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
