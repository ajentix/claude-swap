"""Spend a Codex reset credit when the active login is blocked: ``cswap codex autoreset``.

Off until ``cswap codex autoreset --on``. When on, a check redeems one credit
(``reset.prepare_reset`` / ``redeem_reset``) only if all of these hold:

- the active Codex login is blocked: a window at its limit, or the whole limit blocked;
- no other saved login has quota left (moving to it costs nothing);
- the block lasts longer than ``MIN_WAIT_S`` (a block about to lift is waited out);
- this block has not been paid for. A block is its window and reset time, so a
  second check, another process or a reading that still shows the old block
  never pays again. An outcome left unknown is retried with the same request,
  which the provider deduplicates.

Each attempt is one line in ``codex/auto-resets.jsonl``. ``cswap watch`` checks
after each new Codex reading and ``cswap auto`` on every pass; both show an
attempt once. The credit resets the account's usage limits, so every host
signed in to that ChatGPT account is unblocked together.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from claude_swap.exceptions import LockError
from claude_swap.locking import FileLock

from .common import KST, ProviderAccountQuota, ProviderError, QuotaWindow, home, read_json, reset_clock, write_json

POLICY_NAME = ".auto-reset.json"
LOG_NAME = "auto-resets.jsonl"
MIN_WAIT_S = 15 * 60
MAX_ATTEMPTS = 3
FINAL = ("reset", "already_redeemed", "already_used", "no_credit", "nothing_to_reset")

# Exit codes for --once, as cswap auto --once: 0 reset, 1 error, 2 nothing to do, 3 held back.
CODES = {"reset": 0, "error": 1, "unknown": 1, "nothing": 2, "off": 2, "would-reset": 2, "skipped": 3}


@dataclass(frozen=True)
class AutoReset:
    kind: str  # reset, would-reset, unknown, error, skipped, nothing, off
    reason: str
    window: str | None = None
    reopens_at: str | None = None
    credits_left: int | None = None

    @property
    def exit_code(self) -> int:
        return CODES.get(self.kind, 1)

    def human(self) -> str:
        return f"Codex {self.kind}: {self.reason}"


def _dir(root: Path) -> Path:
    return root / "codex"


def enabled(root: Path | None = None) -> bool:
    policy = read_json(_dir(home() if root is None else root) / POLICY_NAME) or {}
    return policy.get("enabled") is True


def set_enabled(on: bool, root: Path | None = None) -> None:
    folder = _dir(home() if root is None else root)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_json(folder / POLICY_NAME, {"enabled": on})


def history(root: Path | None = None) -> list[dict]:
    """Every attempt, oldest first; unreadable lines are skipped."""
    path = _dir(home() if root is None else root) / LOG_NAME
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    entries = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def _record(root: Path, entry: dict) -> None:
    folder = _dir(root)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (folder / LOG_NAME).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=True) + "\n")


def _when(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


def blocking(row: ProviderAccountQuota) -> list[QuotaWindow]:
    """The main limit's windows keeping a login from working: at their limit, or blocked as a
    whole. A named model's extra limit ("Spark 5h") is not a reason to spend a credit."""
    return [w for w in row.windows if (re.fullmatch(r"[0-9]+[mhd]", w.name) or w.name == "Codex")
            and (w.disabled or (w.remaining_pct is not None and w.remaining_pct <= 0))]


def check(*, root: Path | None = None, dry_run: bool = False, now: float | None = None,
          rows: list[ProviderAccountQuota] | None = None) -> AutoReset:
    """One look at Codex; redeem a credit when the policy says so."""
    root = home() if root is None else root
    now = time.time() if now is None else now
    if not enabled(root) and not dry_run:
        return AutoReset("off", "automatic reset is off (cswap codex autoreset --on)")
    if rows is None:
        from .quota import collect_quota

        rows = collect_quota(("codex",), root=root)
    active = next((r for r in rows if r.active and r.status == "ok"), None)
    if active is None:
        return AutoReset("nothing", "no current reading of the active Codex login")
    held = blocking(active)
    if not held:
        return AutoReset("nothing", f"{active.account} is not blocked")
    spare = next((r for r in rows if not r.active and r.switchable and r.status == "ok"
                  and r.windows and not blocking(r)), None)
    if spare is not None:
        return AutoReset("skipped", f"{active.account} is blocked but {spare.account} has quota left: switch to it")
    timed = [w for w in held if w.resets_at]
    last = max(timed, key=lambda w: _when(w.resets_at)) if timed else None
    name = last.name if last else held[0].name
    reopens = last.resets_at if last else None
    clock = reset_clock(reopens, datetime.fromtimestamp(now, KST)) if reopens else "an unknown time"
    if reopens and _when(reopens) - now <= MIN_WAIT_S:
        return AutoReset("skipped", f"{active.account} {name} reopens at {clock}, within "
                         f"{MIN_WAIT_S // 60} minutes: the credit is kept", name, reopens)
    credits = active.reset_credits
    left = credits.available_count if credits is not None else None
    if left == 0:
        return AutoReset("skipped", f"{active.account} {name} is blocked until {clock} and no reset credit is left",
                         name, reopens, 0)
    block = f"{active.login_ref or active.account}|{name}|{reopens or 'blocked'}"
    try:
        _dir(root).mkdir(parents=True, exist_ok=True, mode=0o700)
        with FileLock(_dir(root) / "auto-resets.lock", timeout=5):
            attempts = [e for e in history(root) if e.get("block") == block]
            done = next((e for e in attempts if e.get("outcome") in FINAL), None)
            if done is not None:
                return AutoReset("nothing", f"this block ({name} until {clock}) was handled at "
                                 f"{reset_clock(done.get('at_iso'), datetime.fromtimestamp(now, KST))}: "
                                 f"{done.get('outcome')}", name, reopens, left)
            if len(attempts) >= MAX_ATTEMPTS:
                return AutoReset("skipped", f"{len(attempts)} attempts on this block did not confirm a reset; "
                                 "check cswap reset codex --list", name, reopens, left)
            if dry_run:
                return AutoReset("would-reset", f"{active.account} {name} is blocked until {clock}: would use "
                                 f"1 of {left if left is not None else '?'} reset credits", name, reopens, left)
            from .reset import OUTCOMES, prepare_reset, redeem_reset

            retry = bool(attempts) and attempts[-1].get("outcome") == "unknown"
            detail = ""
            try:
                intent = prepare_reset("codex", active.number or active.account, retry=retry, root=root)
                outcome = redeem_reset(intent, root=root)
            except ProviderError as exc:
                outcome, detail = "error", str(exc)
            remaining = (left - 1 if outcome == "reset" and left else left)
            _record(root, {
                "at": now, "at_iso": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
                "block": block, "account": active.account, "window": name, "reopens_at": reopens,
                "outcome": outcome, "credits_left": remaining, **({"detail": detail} if detail else {}),
            })
    except LockError:
        return AutoReset("nothing", "another check is deciding this block", name, reopens, left)
    except OSError:
        return AutoReset("error", "could not read or write the automatic reset record", name, reopens, left)
    if outcome == "reset":
        return AutoReset("reset", f"{active.account} {name} was blocked until {clock}; used 1 reset credit, "
                         f"{remaining if remaining is not None else '?'} left", name, reopens, remaining)
    kind = "unknown" if outcome == "unknown" else "error" if outcome == "error" else "skipped"
    return AutoReset(kind, f"{active.account} {name} blocked until {clock}: "
                     f"{detail or OUTCOMES.get(outcome, outcome)}", name, reopens, remaining)


def news(since: float, root: Path | None = None) -> list[dict]:
    """Attempts recorded after ``since`` (epoch seconds), for a screen to show once."""
    return [e for e in history(root) if type(e.get("at")) in (int, float) and e["at"] > since]


def describe(entry: dict) -> str:
    """One line for an attempt read back from the log."""
    when = entry.get("reopens_at")
    clock = reset_clock(when, datetime.now(KST)) if isinstance(when, str) else "?"
    if entry.get("outcome") == "reset":
        return (f"Codex reset: {entry.get('account')} {entry.get('window')} was blocked until {clock}; "
                f"used 1 reset credit, {entry.get('credits_left', '?')} left")
    return f"Codex reset attempt: {entry.get('window')} blocked until {clock}: {entry.get('outcome')}"
