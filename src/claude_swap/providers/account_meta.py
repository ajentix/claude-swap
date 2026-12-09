from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from claude_swap.mappings import normalize_path

from .common import ProviderError, read_json, write_json

META_NAME = ".account-meta.json"


@dataclass(frozen=True)
class AccountMeta:
    aliases: dict[str, str] = field(default_factory=dict)
    order: tuple[str, ...] = ()
    mappings: dict[str, str] = field(default_factory=dict)

    @property
    def is_empty(self) -> bool:
        return not (self.aliases or self.order or self.mappings)


def meta_path(directory: Path) -> Path:
    return directory / META_NAME


def load_meta(directory: Path) -> AccountMeta:
    try:
        raw = read_json(meta_path(directory)) or {}
    except (OSError, ValueError):
        raise ProviderError("Cannot read local account metadata") from None
    raw_aliases = raw.get("aliases", {})
    raw_order = raw.get("order", [])
    raw_mappings = raw.get("mappings", {})
    if not isinstance(raw_aliases, dict) or not isinstance(raw_order, list) or not isinstance(raw_mappings, dict):
        raise ProviderError("Cannot read local account metadata")
    aliases = {
        str(k): str(v)
        for k, v in raw_aliases.items()
        if isinstance(k, str) and k and isinstance(v, str) and v
    }
    order = tuple(dict.fromkeys(item for item in raw_order if isinstance(item, str) and item))
    mappings = {
        str(k): str(v)
        for k, v in raw_mappings.items()
        if isinstance(k, str) and k and isinstance(v, str) and v
    }
    return AccountMeta(aliases=aliases, order=order, mappings=mappings)


def save_meta(directory: Path, meta: AccountMeta) -> None:
    path = meta_path(directory)
    if meta.is_empty:
        path.unlink(missing_ok=True)
        return
    payload: dict[str, object] = {}
    if meta.aliases:
        payload["aliases"] = dict(sorted(meta.aliases.items()))
    if meta.order:
        payload["order"] = list(meta.order)
    if meta.mappings:
        payload["mappings"] = dict(sorted(meta.mappings.items()))
    write_json(path, payload)


def prune_identity(meta: AccountMeta, identity: str) -> AccountMeta:
    aliases = {k: v for k, v in meta.aliases.items() if k != identity}
    order = tuple(item for item in meta.order if item != identity)
    mappings = {k: v for k, v in meta.mappings.items() if v != identity}
    return AccountMeta(aliases=aliases, order=order, mappings=mappings)


def resolve_mapped_identity(meta: AccountMeta, cwd: str | Path) -> tuple[str, str] | None:
    target = Path(normalize_path(cwd))
    best: tuple[str, str] | None = None
    best_len = -1
    for key, identity in meta.mappings.items():
        candidate = Path(key)
        if candidate == target or candidate in target.parents:
            if len(key) > best_len:
                best = (key, identity)
                best_len = len(key)
    return best
