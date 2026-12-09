from __future__ import annotations

import json
import sys
from pathlib import Path

from claude_swap import __version__
from claude_swap.fsutil import atomic_write_text
from claude_swap.models import get_timestamp, normalize_account_threshold, normalize_alias

from .accounts import LocalAccounts
from .codex_policy import Policy, load_policies, set_policy
from .common import ProviderError

FORMAT_VERSION = 1


def export_provider_accounts(
    store: LocalAccounts,
    destination: str,
    *,
    account: str | None = None,
) -> int:
    accounts, _ = store.roster()
    if account is not None:
        selected, _ = store._resolve(account, accounts)
        targets = [selected]
    else:
        targets = accounts
    if not targets:
        raise ProviderError(f"No {store.provider} accounts to export")
    policies = load_policies(store.directory.parent, store.provider)
    entries = []
    for item in targets:
        policy = policies.get(item.login.identity, Policy())
        record: dict[str, object] = {
            "label": item.label,
            "data": item.login.data,
        }
        if item.alias:
            record["alias"] = item.alias
        if policy != Policy():
            record["policy"] = policy.to_dict()
        entries.append(record)
    envelope = {
        "schemaVersion": FORMAT_VERSION,
        "provider": store.provider,
        "exportedAt": get_timestamp(),
        "swapVersion": __version__,
        "accounts": entries,
    }
    serialized = json.dumps(envelope, indent=2) + "\n"
    if destination == "-":
        sys.stdout.write(serialized)
        sys.stdout.flush()
        return len(entries)
    out_path = Path(destination).expanduser()
    if out_path.is_dir():
        raise ProviderError(f"Export destination must be a file path, not a directory: {out_path}")
    atomic_write_text(out_path, serialized, follow_symlinks=False)
    return len(entries)


def _read_import_text(source: str) -> str:
    if source == "-":
        try:
            return sys.stdin.read()
        except UnicodeDecodeError:
            raise ProviderError("Import input is not valid UTF-8 text") from None
    in_path = Path(source).expanduser()
    if not in_path.exists():
        raise ProviderError(f"Import file not found: {in_path}")
    if in_path.is_dir():
        raise ProviderError(f"Import source must be a file path, not a directory: {in_path}")
    try:
        return in_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise ProviderError(f"Could not read import file: {in_path}") from None


def import_provider_accounts(
    store: LocalAccounts,
    source: str,
    *,
    force: bool = False,
) -> dict[str, int]:
    try:
        envelope = json.loads(_read_import_text(source))
    except ValueError:
        raise ProviderError("Import file is not valid JSON") from None
    if not isinstance(envelope, dict):
        raise ProviderError("Import file must be a JSON object")
    if envelope.get("schemaVersion") != FORMAT_VERSION:
        raise ProviderError(f"Unsupported export schemaVersion: {envelope.get('schemaVersion')!r}")
    if envelope.get("provider") != store.provider:
        raise ProviderError(
            f"Export is for provider {envelope.get('provider')!r}, not {store.provider!r}"
        )
    raw_accounts = envelope.get("accounts")
    if not isinstance(raw_accounts, list) or not raw_accounts:
        raise ProviderError("Export file has no accounts to import")
    validated = []
    seen_identities: set[str] = set()
    seen_aliases: set[str] = set()
    for item in raw_accounts:
        if not isinstance(item, dict) or not isinstance(item.get("data"), dict):
            raise ProviderError("Each imported account must be a JSON object with login data")
        login = store.parse(item["data"])
        if login.identity in seen_identities:
            raise ProviderError(f"Duplicate account in export: {login.label}")
        seen_identities.add(login.identity)
        label = item.get("label") if isinstance(item.get("label"), str) and item["label"].strip() else None
        raw_alias = item.get("alias")
        alias = None
        if raw_alias is not None:
            if not isinstance(raw_alias, str):
                raise ProviderError("Imported alias must be a string")
            try:
                alias = normalize_alias(raw_alias)
            except ValueError as exc:
                raise ProviderError(str(exc)) from None
            if alias in seen_aliases:
                raise ProviderError(f"Duplicate alias in export: {alias}")
            seen_aliases.add(alias)
        policy_obj = None
        raw_policy = item.get("policy")
        if raw_policy is not None:
            if not isinstance(raw_policy, dict):
                raise ProviderError("Imported policy must be a JSON object")
            priority = raw_policy.get("priority", 0)
            held = raw_policy.get("held", False)
            raw_threshold = raw_policy.get("threshold")
            if type(priority) is not int or type(held) is not bool:
                raise ProviderError("Imported policy has invalid priority or held flag")
            threshold = None
            if raw_threshold is not None:
                try:
                    threshold = normalize_account_threshold(raw_threshold)
                except ValueError as exc:
                    raise ProviderError(str(exc)) from None
            policy_obj = Policy(priority, held, threshold)
        validated.append((login, label, alias, policy_obj))

    counts = {"imported": 0, "overwritten": 0, "skipped": 0}
    with store._lock():
        for login, label, alias, policy_obj in validated:
            accounts, _ = store.roster()
            existing = next((a for a in accounts if a.login.identity == login.identity and a.path is not None), None)
            if existing is not None and not force:
                counts["skipped"] += 1
                continue
            target_label = label if store.provider == "codex" else None
            store._save(login, accounts, target_label)
            if alias is not None:
                refreshed, _ = store.roster()
                try:
                    store._set_alias_unlocked(login.identity, alias, refreshed)
                except ProviderError:
                    pass
            if policy_obj is not None:
                set_policy(
                    store.directory.parent,
                    login.identity,
                    priority=policy_obj.priority,
                    held=policy_obj.held,
                    threshold=policy_obj.threshold,
                    clear_threshold=policy_obj.threshold is None,
                    provider=store.provider,
                )
            if existing is not None:
                counts["overwritten"] += 1
            else:
                counts["imported"] += 1
    return counts
