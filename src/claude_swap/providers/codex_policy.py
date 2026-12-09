from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from claude_swap.locking import FileLock
from claude_swap.models import normalize_account_threshold

from .common import ProviderError, read_json, write_json


@dataclass(frozen=True)
class Policy:
    priority: int = 0
    held: bool = False
    threshold: float | None = None

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {"priority": self.priority, "held": self.held}
        if self.threshold is not None:
            data["threshold"] = self.threshold
        return data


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
        policies: dict[str, Policy] = {}
        for identity, item in data.items():
            if not isinstance(item, dict):
                raise ValueError
            priority = item.get("priority", 0)
            held = item.get("held", False)
            raw_threshold = item.get("threshold")
            if type(priority) is not int or type(held) is not bool:
                raise ValueError
            threshold = None if raw_threshold is None else normalize_account_threshold(raw_threshold)
            policies[identity] = Policy(priority, held, threshold)
        return policies
    except (OSError, ValueError):
        raise ProviderError(f"Cannot read {NAMES[provider]} auto-switch policies") from None


def _write_policies(path: Path, policies: dict[str, Policy]) -> None:
    if policies:
        write_json(path, {key: value.to_dict() for key, value in policies.items()})
    else:
        path.unlink(missing_ok=True)


def set_policy(
    root: Path,
    identity: str,
    *,
    priority: int | None = None,
    held: bool | None = None,
    threshold: object | None = None,
    clear_threshold: bool = False,
    provider: str = "codex",
) -> Policy:
    parsed_threshold: float | None = None
    if threshold is not None:
        try:
            parsed_threshold = normalize_account_threshold(threshold)
        except ValueError as exc:
            raise ProviderError(str(exc)) from None
    path = _path(root, provider)
    with decision_lock(root, provider):
        policies = load_policies(root, provider)
        previous = policies.get(identity, Policy())
        next_threshold = (
            None
            if clear_threshold
            else (previous.threshold if threshold is None else parsed_threshold)
        )
        updated = Policy(
            previous.priority if priority is None else priority,
            previous.held if held is None else held,
            next_threshold,
        )
        if updated == Policy():
            policies.pop(identity, None)
        else:
            policies[identity] = updated
        _write_policies(path, policies)
        return updated


def remove_policy(root: Path, identity: str, provider: str = "codex") -> bool:
    path = _path(root, provider)
    with decision_lock(root, provider):
        policies = load_policies(root, provider)
        if identity not in policies:
            return False
        policies.pop(identity, None)
        _write_policies(path, policies)
        return True


def load_families(root: Path, provider: str = "agy") -> tuple[str, ...] | None:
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
