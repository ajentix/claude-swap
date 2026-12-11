"""Google AI Ultra subscription quota via the oh-my-pi (omp) CLI."""

from __future__ import annotations

import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from .common import (
    KST,
    ProviderAccountQuota,
    QuotaWindow,
    child_environment,
    display_text,
    email_label,
    object_dict,
    objects,
    process_options,
    reset_clock,
    timestamp,
)

PROVIDER = "google-ai-ultra"
CACHE_VERSION = 2
PLAN_NAME = "Ultra"
SIGN_IN_HINT = "Sign in with omp (/login google-ai-ultra)"
USAGE_TIMEOUT_S = 20
ACCOUNTS_TIMEOUT_S = 10
STATS_TIMEOUT_S = 5
_OMP_EXTRA_ENV = frozenset({"USERPROFILE", "HOMEDRIVE", "HOMEPATH", "HOME", "APPDATA", "LOCALAPPDATA"})


def find_omp_binary(user_home: Path | None = None) -> str | None:
    found = shutil.which("omp")
    if found:
        return found
    home_dir = Path.home() if user_home is None else user_home
    candidate = home_dir / ".bun" / "bin" / ("omp.exe" if sys.platform == "win32" else "omp")
    return str(candidate) if candidate.is_file() else None


def omp_agent_dir(user_home: Path | None = None) -> Path | None:
    explicit = os.environ.get("PI_CODING_AGENT_DIR", "").strip()
    if explicit:
        candidate = Path(explicit)
        if candidate.is_absolute():
            return candidate if candidate.is_dir() else None
    home_dir = Path.home() if user_home is None else user_home
    candidate = home_dir / ".omp" / "agent"
    return candidate if candidate.is_dir() else None


def omp_environment(agent_dir: Path) -> dict[str, str]:
    env = child_environment()
    for key, value in os.environ.items():
        if key.upper() in _OMP_EXTRA_ENV:
            env[key] = value
    env["PI_CODING_AGENT_DIR"] = str(agent_dir)
    return env


def _first_line(text: object) -> str | None:
    if not isinstance(text, str):
        return None
    for line in text.splitlines():
        cleaned = display_text(line)
        if cleaned:
            return cleaned
    return None


def _epoch_seconds(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        epoch = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(epoch) or epoch <= 0:
        return None
    return epoch / 1000.0 if epoch >= 1e11 else epoch


def _fraction_pct(amount: dict) -> float | None:
    remaining = amount.get("remainingFraction")
    if remaining is not None and not isinstance(remaining, bool):
        try:
            pct = float(remaining) * 100.0
            if math.isfinite(pct):
                return round(min(100.0, max(0.0, pct)), 1)
        except (TypeError, ValueError, OverflowError):
            pass
    used = amount.get("usedFraction")
    if used is not None and not isinstance(used, bool):
        try:
            pct = 100.0 - float(used) * 100.0
            if math.isfinite(pct):
                return round(min(100.0, max(0.0, pct)), 1)
        except (TypeError, ValueError, OverflowError):
            pass
    return None


def _parse_windows(limits: list[dict]) -> tuple[QuotaWindow, ...]:
    parsed: list[tuple[str, float | None, str | None, bool]] = []
    for item in limits:
        amount = object_dict(item.get("amount"))
        win = object_dict(item.get("window"))
        remaining_pct = _fraction_pct(amount)
        resets_at = timestamp(win.get("resetsAt"))
        disabled = item.get("status") == "exhausted" and (remaining_pct is None or remaining_pct <= 0)
        label = display_text(item.get("label")) or display_text(item.get("id")) or "Allowance"
        parsed.append((label, remaining_pct, resets_at, disabled))
    if not parsed:
        return ()
    if len(parsed) >= 2:
        first_pct, first_reset, first_disabled = parsed[0][1], parsed[0][2], parsed[0][3]
        same_meta = all(r == first_reset and d == first_disabled for _, _, r, d in parsed)
        if same_meta:
            pcts = [p for _, p, _, _ in parsed]
            if all(p is None for p in pcts):
                return (QuotaWindow("Monthly", None, first_reset, first_disabled),)
            if all(p is not None for p in pcts) and max(pcts) - min(pcts) <= 0.1 + 1e-9:
                return (QuotaWindow("Monthly", first_pct, first_reset, first_disabled),)
    windows: list[QuotaWindow] = []
    seen_labels: set[str] = set()
    for label, remaining_pct, resets_at, disabled in parsed:
        if label in seen_labels:
            continue
        seen_labels.add(label)
        windows.append(QuotaWindow(label, remaining_pct, resets_at, disabled))
    return tuple(windows)


def _account_identity(source: dict) -> tuple[str, str | None, str | None]:
    email = email_label(source.get("email"))
    account_id = display_text(source.get("accountId"))
    label = email or account_id or PROVIDER
    return label, email, account_id


def _is_seen(
    label: str,
    email: str | None,
    account_id: str | None,
    seen_ids: set[str],
    seen_labels: set[str],
) -> bool:
    if account_id and account_id in seen_ids:
        return True
    if email and email in seen_labels:
        return True
    if label != PROVIDER and label in seen_labels:
        return True
    return False


def _mark_seen(
    label: str,
    email: str | None,
    account_id: str | None,
    seen_ids: set[str],
    seen_labels: set[str],
) -> None:
    if account_id:
        seen_ids.add(account_id)
    if email:
        seen_labels.add(email)
    if label != PROVIDER:
        seen_labels.add(label)


def _format_tokens(count: int) -> str:
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{count / 1_000:.0f}K"
    return str(count)


def _local_omp_usage_summary(binary: str, agent_dir: Path) -> str | None:
    """Best-effort local omp request/token summary while Google's quota meter returns empty."""
    try:
        proc = subprocess.run(
            [binary, "stats", "--summary", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=STATS_TIMEOUT_S,
            env=omp_environment(agent_dir),
            **process_options(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    start = proc.stdout.find("{")
    if start < 0:
        return None
    try:
        data = json.loads(proc.stdout[start:])
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    reqs = 0
    tokens = 0
    for row in objects(data.get("byModel")):
        if row.get("provider") != PROVIDER:
            continue
        r = row.get("totalRequests")
        inp = row.get("totalInputTokens")
        out = row.get("totalOutputTokens")
        if isinstance(r, (int, float)) and not isinstance(r, bool):
            reqs += int(r)
        if isinstance(inp, (int, float)) and not isinstance(inp, bool):
            tokens += int(inp)
        if isinstance(out, (int, float)) and not isinstance(out, bool):
            tokens += int(out)
    if reqs <= 0:
        return None
    return f"omp {reqs} req · {_format_tokens(tokens)} tok"


def _monthly_denial(agent_dir: Path, now: datetime) -> datetime | None:
    """OMP reports the monthly 429 per turn, without identifying the login."""
    latest = now - timedelta(days=1)
    denied = False
    logs = agent_dir.parent / "logs"
    for day in (latest.date(), now.date()):
        for path in logs.glob(f"omp.{day}.*.log"):
            try:
                if path.stat().st_mtime < latest.timestamp():
                    continue
                with path.open("rb") as stream:
                    for line in stream:
                        if b"google-ai-ultra" not in line:
                            continue
                        try:
                            event = object_dict(json.loads(line))
                            when = datetime.fromisoformat(str(event.get("timestamp")))
                        except (ValueError, RecursionError):
                            continue
                        if event.get("provider") != PROVIDER or not when.tzinfo or not latest < when <= now:
                            continue
                        if (event.get("message") == "agent turn ended with provider error"
                                and event.get("errorStatus") == 429
                                and "monthly Google AI Ultra allowance in third-party apps" in str(event.get("errorMessage"))):
                            latest, denied = when, True
                        elif (event.get("message") == "agent_end maintenance routing"
                              and event.get("stopReason") in ("stop", "toolUse")):
                            latest, denied = when, False
            except OSError:
                continue
    return latest.astimezone(KST) if denied else None


def _blocked_logins(agent_dir: Path, now: datetime) -> set[str]:
    """Read only identities with an active, provider-wide OMP cooldown."""
    try:
        uri = (agent_dir / "agent.db").absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as db:
            return {key for (key,) in db.execute(
                """SELECT a.identity_key FROM auth_credential_blocks b
                   JOIN auth_credentials a ON a.id = b.credential_id
                   WHERE a.provider = ? AND b.provider_key = ? AND b.block_scope = ''
                   AND b.blocked_until_ms > ?""",
                (PROVIDER, PROVIDER + ":oauth", now.timestamp() * 1000),
            )}
    except (OSError, sqlite3.Error):
        return set()


def parse_google_ultra_usage(
    payload: dict,
    *,
    now: datetime | None = None,
    local_usage: str | None = None,
    denial: datetime | None = None,
    blocked: set[str] | None = None,
) -> list[ProviderAccountQuota]:
    now_dt = datetime.now(KST) if now is None else now.astimezone(KST)
    default_fetched_at = _epoch_seconds(payload.get("generatedAt")) or time.time()
    rows: list[ProviderAccountQuota] = []
    seen_ids: set[str] = set()
    seen_labels: set[str] = set()
    for report in objects(payload.get("reports")):
        if report.get("provider") != PROVIDER:
            continue
        meta = object_dict(report.get("metadata"))
        label, email, account_id = _account_identity(meta)
        if _is_seen(label, email, account_id, seen_ids, seen_labels):
            continue
        _mark_seen(label, email, account_id, seen_ids, seen_labels)
        fetched_at = _epoch_seconds(report.get("fetchedAt")) or default_fetched_at
        windows = _parse_windows(objects(report.get("limits")))
        rows.append(
            ProviderAccountQuota(
                PROVIDER,
                label,
                plan=PLAN_NAME,
                windows=windows,
                status="ok",
                fetched_at=fetched_at,
                login_ref=account_id,
            )
        )

    for item in objects(payload.get("disabledCredentials")):
        if item.get("provider") != PROVIDER:
            continue
        label, email, account_id = _account_identity(item)
        if _is_seen(label, email, account_id, seen_ids, seen_labels):
            continue
        _mark_seen(label, email, account_id, seen_ids, seen_labels)
        resets_at = timestamp(item.get("disabledUntil"))
        cause = display_text(item.get("disabledCause")) or "allowance paused"
        rows.append(
            ProviderAccountQuota(
                PROVIDER,
                label,
                plan=PLAN_NAME,
                windows=(QuotaWindow("Monthly", 0.0, resets_at, disabled=True),),
                status="ok",
                error=cause,
                fetched_at=default_fetched_at,
                login_ref=account_id,
            )
        )

    for item in objects(payload.get("accountsWithoutUsage")):
        if item.get("provider") != PROVIDER:
            continue
        label, email, account_id = _account_identity(item)
        if _is_seen(label, email, account_id, seen_ids, seen_labels):
            continue
        _mark_seen(label, email, account_id, seen_ids, seen_labels)
        refresh_ts = timestamp(item.get("refreshExpires"))
        if refresh_ts and datetime.fromisoformat(refresh_ts).timestamp() <= now_dt.timestamp():
            rows.append(
                ProviderAccountQuota(
                    PROVIDER,
                    label,
                    plan=PLAN_NAME,
                    windows=(),
                    status="error",
                    error="re-login needed (omp /login google-ai-ultra)",
                    fetched_at=default_fetched_at,
                    login_ref=account_id,
                )
            )
        else:
            relogin_note = f"relogin {reset_clock(refresh_ts, now_dt)} KST" if refresh_ts else None
            meter_note = f"no Google meter yet ({local_usage})" if local_usage else "no Google meter yet"
            paused = bool(blocked and (f"account:{account_id}" in blocked or f"email:{email}" in blocked))
            if denial and (_epoch_seconds(item.get("authorizedAt")) or 0) <= denial.timestamp():
                meter_note = f"OMP third-party limit hit (429) {denial:%m-%d %H:%M} KST"
            rows.append(
                ProviderAccountQuota(
                    PROVIDER,
                    label,
                    plan=PLAN_NAME,
                    windows=(QuotaWindow("Monthly", None, None, note=meter_note),),
                    status="blocked" if paused else "unknown",
                    error="OMP cooldown" if paused else None,
                    note=relogin_note,
                    fetched_at=default_fetched_at,
                    login_ref=account_id,
                )
            )

    if not rows:
        return [ProviderAccountQuota(PROVIDER, "-", status="unconfigured", error=SIGN_IN_HINT)]
    return rows


def collect_google_ultra(user_home: Path | None = None) -> list[ProviderAccountQuota]:
    agent_dir = omp_agent_dir(user_home)
    if agent_dir is None:
        return [ProviderAccountQuota(PROVIDER, "-", status="unconfigured", error=SIGN_IN_HINT)]
    binary = find_omp_binary(user_home)
    if binary is None:
        return [ProviderAccountQuota(PROVIDER, "-", status="unconfigured", error=SIGN_IN_HINT)]
    try:
        proc = subprocess.run(
            [binary, "usage", "--provider", PROVIDER, "--no-extensions", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=USAGE_TIMEOUT_S,
            env=omp_environment(agent_dir),
            **process_options(),
        )
    except subprocess.TimeoutExpired:
        return [ProviderAccountQuota(PROVIDER, "-", status="error", error="omp usage timed out")]
    except (OSError, subprocess.SubprocessError):
        return [ProviderAccountQuota(PROVIDER, "-", status="error", error="Could not run omp")]
    if proc.returncode != 0:
        detail = _first_line(proc.stderr) or _first_line(proc.stdout)
        message = f"omp usage failed: {detail}" if detail else f"omp usage exited with status {proc.returncode}"
        return [ProviderAccountQuota(PROVIDER, "-", status="error", error=display_text(message) or "omp usage failed")]
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return [ProviderAccountQuota(PROVIDER, "-", status="error", error="omp usage returned invalid JSON")]
    if not isinstance(payload, dict):
        return [ProviderAccountQuota(PROVIDER, "-", status="error", error="omp usage returned invalid JSON")]
    reports = [r for r in objects(payload.get("reports")) if r.get("provider") == PROVIDER]
    disabled = [d for d in objects(payload.get("disabledCredentials")) if d.get("provider") == PROVIDER]
    without = [a for a in objects(payload.get("accountsWithoutUsage")) if a.get("provider") == PROVIDER]
    local_usage = _local_omp_usage_summary(binary, agent_dir) if not reports and not disabled and len(without) == 1 else None
    now = datetime.now(KST)
    return parse_google_ultra_usage(
        payload, now=now, local_usage=local_usage,
        denial=_monthly_denial(agent_dir, now) if without else None,
        blocked=_blocked_logins(agent_dir, now) if without else None,
    )


def google_ultra_jobs(root: Path, *, user_home: Path | None = None) -> list[Callable[[], ProviderAccountQuota]]:
    del root
    rows = collect_google_ultra(user_home=user_home)
    return [lambda row=row: row for row in rows]


def _identity_label(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.startswith("email:"):
        rest = raw[6:]
        return email_label(rest) or display_text(rest)
    if raw.startswith("account:"):
        return display_text(raw[8:])
    return display_text(raw)


def list_google_ultra_accounts(user_home: Path | None = None) -> tuple[list[str], str | None, str]:
    """Read local Google AI Ultra accounts from omp without network calls.

    Returns ``(accounts, error, state)`` where ``state`` is one of
    ``"ok"``, ``"unconfigured"``, ``"cli-missing"``, or ``"error"``.
    """
    agent_dir = omp_agent_dir(user_home)
    if agent_dir is None:
        return [], None, "unconfigured"
    binary = find_omp_binary(user_home)
    if binary is None:
        return [], None, "cli-missing"
    try:
        proc = subprocess.run(
            [binary, "usage", "accounts", "--provider", PROVIDER, "--no-extensions", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=ACCOUNTS_TIMEOUT_S,
            env=omp_environment(agent_dir),
            **process_options(),
        )
    except subprocess.TimeoutExpired:
        return [], "omp usage accounts timed out", "error"
    except (OSError, subprocess.SubprocessError):
        return [], "Could not run omp", "error"
    if proc.returncode != 0:
        detail = _first_line(proc.stderr) or _first_line(proc.stdout)
        message = f"omp usage accounts failed: {detail}" if detail else f"omp usage accounts exited with status {proc.returncode}"
        return [], display_text(message) or "omp usage accounts failed", "error"
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return [], "omp usage accounts returned invalid JSON", "error"
    if not isinstance(payload, dict):
        return [], "omp usage accounts returned invalid JSON", "error"
    accounts: list[str] = []
    seen: set[str] = set()
    for item in objects(payload.get("accounts")):
        if item.get("provider") != PROVIDER:
            continue
        label = _identity_label(item.get("identityKey")) or PROVIDER
        if label in seen:
            continue
        seen.add(label)
        accounts.append(label)
    if not accounts:
        return [], None, "unconfigured"
    return accounts, None, "ok"
