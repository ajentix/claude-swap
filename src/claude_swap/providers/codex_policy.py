"""Per-login auto-switch policy for Codex and Antigravity logins, keyed by login identity."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from claude_swap.locking import FileLock

from .common import ProviderError, read_json, write_json


@dataclass(frozen=True)
class Policy:
    priority: int = 0
    held: bool = False


POLICY_NAME = ".account-policy.json"
CONFIG_NAME = ".auto-config.json"
AGY_FAMILIES = ("gemini", "claude")
NAMES = {"codex": "Codex", "agy": "Antigravity"}


def _path(root: Path, provider: str) -> Path:
    return root / provider / POLICY_NAME


def decision_lock(root: Path, provider: str = "codex") -> FileLock:
    return FileLock(root / provider / ".auto-state.lock")


def load_policies(root: Path, provider: str = "codex") -> dict[str, Policy]:
    try:
        data = read_json(_path(root, provider)) or {}
        policies = {}
        for identity, item in data.items():
            if not isinstance(item, dict):
                raise ValueError
            priority, held = item.get("priority", 0), item.get("held", False)
            if type(priority) is not int or type(held) is not bool:
                raise ValueError
            policies[identity] = Policy(priority, held)
        return policies
    except (OSError, ValueError):
        raise ProviderError(f"Cannot read {NAMES[provider]} auto-switch policies") from None


def set_policy(root: Path, identity: str, *, priority: int | None = None,
               held: bool | None = None, provider: str = "codex") -> Policy:
    path = _path(root, provider)
    with decision_lock(root, provider):
        policies = load_policies(root, provider)
        previous = policies.get(identity, Policy())
        updated = Policy(previous.priority if priority is None else priority,
                         previous.held if held is None else held)
        if updated == Policy():
            policies.pop(identity, None)
        else:
            policies[identity] = updated
        write_json(path, {key: vars(value) for key, value in policies.items()})
        return updated


def load_families(root: Path, provider: str = "agy") -> tuple[str, ...] | None:
    """Saved Antigravity quota groups watched by auto-switch, or None for all."""
    try:
        data = read_json(root / provider / CONFIG_NAME) or {}
        raw = data.get("families")
        if raw is None:
            return None
        if not isinstance(raw, list) or not raw or not all(item in AGY_FAMILIES for item in raw):
            raise ValueError
        ordered = tuple(dict.fromkeys(raw))
        return None if set(ordered) == set(AGY_FAMILIES) else ordered
    except (OSError, ValueError):
        raise ProviderError(f"Cannot read {NAMES[provider]} auto-switch config") from None


def set_families(root: Path, families: tuple[str, ...] | None, provider: str = "agy") -> tuple[str, ...] | None:
    path = root / provider / CONFIG_NAME
    cleaned = None
    if families is not None:
        ordered = tuple(dict.fromkeys(families))
        if not ordered or not all(item in AGY_FAMILIES for item in ordered):
            raise ProviderError("Invalid Antigravity quota group")
        cleaned = None if set(ordered) == set(AGY_FAMILIES) else ordered
    with decision_lock(root, provider):
        data = read_json(path) or {}
        if cleaned is None:
            data.pop("families", None)
        else:
            data["families"] = list(cleaned)
        if data:
            write_json(path, data)
        else:
            path.unlink(missing_ok=True)
        return cleaned
