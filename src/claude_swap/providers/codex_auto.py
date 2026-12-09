from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from claude_swap.fsutil import atomic_write_text, read_text_with_retry
from claude_swap.oauth import reset_clock_string

from .codex_policy import NAMES, Policy, decision_lock, load_families, load_policies
from .common import ProviderAccountQuota, QuotaWindow, home

COOLDOWN_S = 300.0
MARGIN_PCT = 10.0
RESCUE_MIN_GAIN_PCT = 1.0
STATE_NAME = ".auto-state.json"
LEGACY_STATE_NAME = "auto_state.json"

FAMILIES = {"gemini": "Gemini", "claude": "Claude and GPT"}

SWITCHED, ERROR, NOTHING, BLOCKED = 0, 1, 2, 3


@dataclass(frozen=True)
class Decision:
    kind: str
    reason: str
    source: str | None = None
    target: str | None = None
    assessments: tuple[Assessment, ...] = ()

    @property
    def exit_code(self) -> int:
        return {"switch": SWITCHED, "no-switch": NOTHING, "blocked": BLOCKED}.get(self.kind, ERROR)


@dataclass(frozen=True)
class Assessment:
    account: str
    priority: int
    held: bool
    room: float | None
    remaining: float | None
    result: str
    threshold: float | None = None


def _weekly(window: QuotaWindow) -> bool:
    period = window.name.rsplit(" ", 1)[-1]
    return period.endswith("d")


def _line(window: QuotaWindow, threshold: float, weekly_threshold: float) -> float:
    return weekly_threshold if _weekly(window) else threshold


def _account_lines(
    account_policy: Policy,
    threshold: float,
    weekly_threshold: float | None,
) -> tuple[float, float]:
    effective = threshold if account_policy.threshold is None else account_policy.threshold
    effective_weekly = effective if weekly_threshold is None else weekly_threshold
    return effective, effective_weekly


def _ordinary_windows(row: ProviderAccountQuota, families: tuple[str, ...] | None = None) -> list[QuotaWindow]:
    if row.provider == "agy":
        groups = [FAMILIES[name] for name in families or FAMILIES]
        return [
            w for w in row.windows
            if any(re.fullmatch(re.escape(group) + r" [0-9]+[mhd]", w.name) for group in groups)
        ]
    return [
        w for w in row.windows
        if re.fullmatch(r"[0-9]+[mhd]", w.name) or w.name in {"credits", "Codex"}
    ]


def room(
    row: ProviderAccountQuota,
    threshold: float,
    weekly_threshold: float,
    families: tuple[str, ...] | None = None,
) -> float | None:
    windows = _ordinary_windows(row, families)
    rooms = [
        _line(w, threshold, weekly_threshold) - (100 - w.remaining_pct)
        for w in windows
        if w.remaining_pct is not None and not w.disabled
    ]
    if any(w.disabled for w in windows):
        rooms.append(-100.0)
    return min(rooms) if rooms else None


def left(row: ProviderAccountQuota, families: tuple[str, ...] | None = None) -> float | None:
    values = [
        0.0 if w.disabled else w.remaining_pct
        for w in _ordinary_windows(row, families)
        if w.disabled or w.remaining_pct is not None
    ]
    return min(values) if values else None


def earliest_reset(row: ProviderAccountQuota, families: tuple[str, ...] | None = None) -> float:
    stamps = []
    for w in _ordinary_windows(row, families):
        if w.resets_at and (w.disabled or (w.remaining_pct is not None and w.remaining_pct <= 0)):
            try:
                stamps.append(datetime.fromisoformat(w.resets_at).timestamp())
            except ValueError:
                pass
    return max(stamps) if stamps else float("inf")


def _held_until(
    row: ProviderAccountQuota,
    threshold: float,
    weekly_threshold: float,
    families: tuple[str, ...] | None = None,
) -> str:
    over = [
        w for w in _ordinary_windows(row, families)
        if w.resets_at and (
            w.disabled
            or (w.remaining_pct is not None and _line(w, threshold, weekly_threshold) - (100 - w.remaining_pct) <= 0)
        )
    ]
    parts = []
    try:
        last = max(over, key=lambda w: datetime.fromisoformat(w.resets_at)) if over else None
        if last is not None:
            parts.append(
                f"{last.name} resets "
                + reset_clock_string(datetime.fromisoformat(last.resets_at), datetime.now(timezone.utc))
            )
    except (TypeError, ValueError):
        pass
    credits = row.reset_credits
    if credits is not None and credits.available_count:
        parts.append(f"{credits.available_count} reset credit{'' if credits.available_count == 1 else 's'} left")
    return "; " + ", ".join(parts) if parts else ""


def decide(
    rows: list[ProviderAccountQuota],
    threshold: float = 90,
    weekly_threshold: float | None = None,
    *,
    margin: float = MARGIN_PCT,
    policies: dict[str, Policy] | None = None,
    families: tuple[str, ...] | None = None,
    provider: str | None = None,
) -> Decision:
    base_weekly = threshold if weekly_threshold is None else weekly_threshold
    name = NAMES[provider or (rows[0].provider if rows else "codex")]
    if not all(math.isfinite(line) and 0 <= line <= 100 for line in (threshold, base_weekly)):
        return Decision("error", "Thresholds must be between 0 and 100 percent")
    active = next((r for r in rows if r.active), None)
    if active is None:
        return Decision("error", f"no active {name} login")
    policies = policies or {}

    def policy(row: ProviderAccountQuota) -> Policy:
        return policies.get(row.login_ref or "", Policy())

    def row_room(row: ProviderAccountQuota) -> float | None:
        t_line, w_line = _account_lines(policy(row), threshold, weekly_threshold)
        return room(row, t_line, w_line, families)

    active_t, active_w = _account_lines(policy(active), threshold, weekly_threshold)
    active_room = room(active, active_t, active_w, families)
    assessments = []
    for row in rows:
        account_policy = policy(row)
        headroom = row_room(row)
        if row.active:
            result = "active"
        elif account_policy.held:
            result = "held"
        elif not row.switchable or row.status != "ok" or headroom is None:
            result = "quota unavailable"
        elif headroom <= 0:
            result = "at or over line"
        elif active_room is not None and headroom - active_room < margin:
            result = "insufficient improvement"
        else:
            result = "eligible"
        assessments.append(
            Assessment(
                row.account,
                account_policy.priority,
                account_policy.held,
                headroom,
                left(row, families),
                result,
                account_policy.threshold,
            )
        )

    def decision(kind: str, reason: str, target: str | None = None) -> Decision:
        assessed = tuple(
            replace(item, result="selected") if target is not None and item.account == target else item
            for item in assessments
        )
        return Decision(kind, reason, active.account, target, assessed)

    if active.status != "ok" or active_room is None:
        return decision("no-switch", f"{active.account}: usage unknown ({active.error or active.status})")
    if active_room > 0:
        return decision("no-switch", f"{active.account} under its lines ({active_room:.0f} points left)")
    candidates = [
        r for r in rows
        if not r.active and r.switchable and r.status == "ok"
        and not policy(r).held and row_room(r) is not None
    ]
    if not candidates:
        others = any(not r.active for r in rows)
        return decision(
            "blocked",
            f"{active.account} reached its line and "
            f"{'no saved login is eligible' if others else 'there is no other saved login'}"
            + _held_until(active, active_t, active_w, families),
        )
    under = [
        r for r in candidates
        if (cand_room := row_room(r)) is not None and cand_room > 0 and cand_room - active_room >= margin
    ]
    if under:
        best = max(
            under,
            key=lambda r: (policy(r).priority, row_room(r) or -1000.0, left(r, families) or 0.0),
        )
        best_room = row_room(best) or 0.0
        return decision(
            "switch",
            f"{active.account} reached its line; {best.account} has "
            f"{best_room:.0f} points before its lines (priority {policy(best).priority})",
            best.account,
        )
    if any((cand_room := row_room(r)) is not None and cand_room > 0 for r in candidates):
        return decision("blocked", "No login below its lines has enough additional room")
    now_left = left(active, families) or 0.0
    min_gain = min(max(now_left, RESCUE_MIN_GAIN_PCT), 3.0)
    rescue = [r for r in candidates if (left(r, families) or 0.0) >= now_left + min_gain]
    if rescue:
        best = max(rescue, key=lambda r: (policy(r).priority, left(r, families) or 0.0))
        return decision(
            "switch",
            f"{best.account} has more quota left "
            f"({left(best, families):.0f}% vs {now_left:.0f}%, priority {policy(best).priority})",
            best.account,
        )
    return decision(
        "blocked",
        "every login is over its lines and none has meaningfully more left"
        + _held_until(active, active_t, active_w, families),
    )


def select_strategy_target(
    rows: list[ProviderAccountQuota],
    strategy: str,
    *,
    threshold: float = 90.0,
    weekly_threshold: float | None = None,
    policies: dict[str, Policy] | None = None,
    families: tuple[str, ...] | None = None,
) -> ProviderAccountQuota | None:
    policies = policies or {}

    def policy(row: ProviderAccountQuota) -> Policy:
        return policies.get(row.login_ref or "", Policy())

    def row_room(row: ProviderAccountQuota) -> float | None:
        t_line, w_line = _account_lines(policy(row), threshold, weekly_threshold)
        return room(row, t_line, w_line, families)

    candidates = [
        row for row in rows
        if not row.active and row.switchable and row.status == "ok" and not policy(row).held
    ]
    scored = [
        (row, row_room(row), left(row, families))
        for row in candidates
        if row_room(row) is not None and left(row, families) is not None
    ]
    if not scored:
        return None
    if strategy == "best":
        best_row, _, _ = max(
            scored,
            key=lambda item: (
                item[1] > 0,
                policy(item[0]).priority,
                item[1],
                item[2] or 0.0,
            ),
        )
        return best_row
    active_index = next((idx for idx, row in enumerate(rows) if row.active), -1)
    ordered = rows[active_index + 1:] + rows[:active_index + 1] if active_index >= 0 else list(rows)
    by_key = {(row.account, row.login_ref): (headroom, rem) for row, headroom, rem in scored}
    for row in ordered:
        entry = by_key.get((row.account, row.login_ref))
        if entry is not None and entry[0] > 0:
            return row
    for row in ordered:
        entry = by_key.get((row.account, row.login_ref))
        if entry is not None and (entry[1] or 0.0) > 0:
            return row
    return None


def _state_path(root: Path, provider: str = "codex") -> Path:
    return root / provider / STATE_NAME


def last_switch(root: Path | None = None, provider: str = "codex") -> float:
    path = _state_path(home() if root is None else root, provider)
    try:
        try:
            data = json.loads(read_text_with_retry(path))
        except FileNotFoundError:
            data = json.loads(read_text_with_retry(path.with_name(LEGACY_STATE_NAME)))
        stamp = data.get("switched_at")
        return float(stamp) if type(stamp) in (int, float) and math.isfinite(stamp) else 0.0
    except (OSError, ValueError, TypeError, AttributeError, OverflowError):
        return 0.0


def record_switch(root: Path | None = None, at: float | None = None, provider: str = "codex") -> None:
    path = _state_path(home() if root is None else root, provider)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_write_text(path, json.dumps({"switched_at": time.time() if at is None else at}))


def tick(
    *,
    threshold: float = 90,
    weekly_threshold: float | None = None,
    dry_run: bool = False,
    cooldown: float = COOLDOWN_S,
    root: Path | None = None,
    provider: str = "codex",
    families: tuple[str, ...] | None = None,
) -> Decision:
    from . import agy, codex, quota

    root = home() if root is None else root
    store = (codex.CodexAccounts if provider == "codex" else agy.AgyAccounts)(root)
    if provider == "agy" and not dry_run:
        store.hold_pin()
    roster, error = store.roster()
    accounts = {(account.label, account.login.identity, account.active) for account in roster}
    if provider == "codex":
        rows = quota.collect_quota(("codex",), root=root, refresh_login=not dry_run, codex_accounts=(roster, error))
    else:
        rows = quota.collect_quota((provider,), root=root)
        if {(r.account, r.login_ref, r.active) for r in rows if r.account != "-"} != accounts:
            rows = quota.collect_quota((provider,), root=root, refresh=True)
    raw_rows = rows
    rows = [r for r in rows if (r.account, r.login_ref, r.active) in accounts]
    active_account = next((account for account in roster if account.active), None)
    if active_account is not None and not any(r.active for r in rows):
        placeholder = next((r for r in raw_rows if r.status in ("pending", "backoff")), None)
        reason = placeholder.error or placeholder.status if placeholder else "waiting for fresh reading"
        return Decision("no-switch", f"{active_account.label}: usage unknown ({reason})", active_account.label)
    if provider == "agy" and families is None:
        families = load_families(root, provider)
    policies = load_policies(root, provider)
    decision = decide(rows, threshold, weekly_threshold, policies=policies, families=families, provider=provider)
    if decision.kind != "switch":
        return decision
    since = time.time() - last_switch(root, provider)
    if since < cooldown:
        return replace(
            decision,
            kind="no-switch",
            target=None,
            reason=f"cooling down after a switch ({cooldown - since:.0f}s left)",
        )
    if dry_run:
        return replace(
            decision,
            kind="no-switch",
            reason=f"dry-run: would switch to {decision.target}. " + decision.reason,
        )
    source = next((account for account in roster if account.active and account.label == decision.source), None)
    target = next((account for account in roster if not account.active and account.label == decision.target), None)
    if source is None or target is None:
        return Decision("blocked", f"{NAMES[provider]} logins changed during the quota check", decision.source)
    with decision_lock(root, provider):
        since = time.time() - last_switch(root, provider)
        if since < cooldown:
            return Decision("no-switch", f"cooling down after a switch ({cooldown - since:.0f}s left)", decision.source)
        if load_policies(root, provider) != policies:
            return replace(decision, kind="blocked", target=None, reason=f"{NAMES[provider]} account policies changed")
        store.switch(target.label, expected_identity=target.login.identity, expected_active=source.login.identity)
        record_switch(root, provider=provider)
    quota.invalidate_quota(provider, root)
    return decision
