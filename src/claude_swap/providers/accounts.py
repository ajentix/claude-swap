from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path

from claude_swap.exceptions import LockError
from claude_swap.locking import FileLock
from claude_swap.mappings import normalize_path
from claude_swap.models import normalize_alias

from .account_meta import (
    AccountMeta,
    load_meta,
    prune_identity,
    resolve_mapped_identity,
    save_meta,
)
from .codex_policy import Policy, remove_policy
from .common import ProviderError, display_text, process_options, read_json, write_json


@dataclass(frozen=True)
class Login:
    identity: str = field(repr=False)
    label: str
    data: dict = field(repr=False)
    secrets: tuple[str, ...] = field(repr=False)


@dataclass(frozen=True)
class Account:
    number: str
    label: str
    login: Login = field(repr=False)
    active: bool = False
    path: Path | None = None
    alias: str = ""


@dataclass(frozen=True)
class AddResult:
    number: str
    label: str
    alias: str
    identity: str = field(repr=False)
    created: bool = True


@dataclass(frozen=True)
class RemoveResult:
    number: str
    label: str
    alias: str
    identity: str = field(repr=False)
    was_active: bool = False
    removed_paths: tuple[Path, ...] = ()


@dataclass(frozen=True)
class SwitchResult:
    from_label: str | None
    to_label: str
    to_number: str
    switched: bool
    strategy: str = "direct"


def _valid_label(label: str) -> bool:
    return (
        re.fullmatch(r"[A-Za-z0-9_+%@.-][A-Za-z0-9_+%@. -]{0,119}", label) is not None
        and label == label.strip(" .")
        and not label.isdecimal()
        and label.split(".", 1)[0].upper() not in {
            "CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
            *(f"LPT{i}" for i in range(1, 10)),
        }
    )


def _apply_order(items: list[tuple[Login, str, bool, Path]], order: tuple[str, ...]) -> list[tuple[Login, str, bool, Path]]:
    if not order:
        return items
    rank = {identity: index for index, identity in enumerate(order)}
    return sorted(items, key=lambda item: (item[0].identity not in rank, rank.get(item[0].identity, 0)))


class LocalAccounts:
    provider: str
    command: str
    relative_auth: Path

    def __init__(self, root: Path) -> None:
        self.directory = root / self.provider

    def parse(self, data: dict) -> Login:
        raise NotImplementedError

    def read_active(self) -> Login | None:
        raise NotImplementedError

    def write_active(self, login: Login) -> None:
        raise NotImplementedError

    def environment(self, profile: Path) -> dict[str, str]:
        raise NotImplementedError

    def stash_paths(self) -> list[Path]:
        if not self.directory.exists():
            return []
        return sorted(
            (item for item in self.directory.glob("*.json") if not item.name.startswith(".")),
            key=lambda item: item.stem.casefold(),
        )

    def _current(self) -> tuple[Login | None, str | None]:
        try:
            return self.read_active(), None
        except ProviderError as exc:
            return None, str(exc)
        except (OSError, ValueError):
            return None, "Cannot read the active login"

    def _safe_meta(self) -> AccountMeta:
        try:
            return load_meta(self.directory)
        except ProviderError:
            return AccountMeta()

    def saved_roster(self) -> list[Account]:
        meta = self._safe_meta()
        raw_items: list[tuple[Login, str, bool, Path]] = []
        seen: set[str] = set()
        for path in self.stash_paths():
            try:
                data = read_json(path)
                if data is None:
                    continue
                login = self.parse(data)
            except (ProviderError, OSError, ValueError):
                continue
            if login.identity in seen:
                continue
            seen.add(login.identity)
            label = path.stem if self.provider == "codex" else login.label
            label = display_text(label, *login.secrets) or "account"
            raw_items.append((login, label, False, path))
        ordered = _apply_order(raw_items, meta.order)
        return [
            Account(str(idx), label, login, False, path, meta.aliases.get(login.identity, ""))
            for idx, (login, label, _, path) in enumerate(ordered, 1)
        ]

    def roster(self) -> tuple[list[Account], str | None]:
        active, error = self._current()
        meta = self._safe_meta()
        raw_items: list[tuple[Login, str, bool, Path]] = []
        seen: set[str] = set()
        invalid = False
        for path in self.stash_paths():
            try:
                data = read_json(path)
                if data is None:
                    continue
                login = self.parse(data)
            except (ProviderError, OSError, ValueError):
                invalid = True
                continue
            if login.identity in seen:
                continue
            seen.add(login.identity)
            is_active = active is not None and active.identity == login.identity
            label = path.stem if self.provider == "codex" else login.label
            label = display_text(label, *login.secrets, *(active.secrets if is_active else ())) or "account"
            raw_items.append((active if is_active else login, label, is_active, path))
        ordered = _apply_order(raw_items, meta.order)
        accounts = [
            Account(str(idx), label, login, is_active, path, meta.aliases.get(login.identity, ""))
            for idx, (login, label, is_active, path) in enumerate(ordered, 1)
        ]
        if active and active.identity not in seen:
            accounts.append(
                Account(
                    str(len(accounts) + 1),
                    active.label,
                    active,
                    True,
                    None,
                    meta.aliases.get(active.identity, ""),
                )
            )
        return accounts, error or ("Some saved logins could not be read" if invalid else None)

    def _resolve(self, identifier: str, accounts: list[Account] | None = None) -> tuple[Account, list[Account]]:
        if accounts is None:
            accounts, _ = self.roster()
        token = identifier.strip()
        lowered = token.casefold()
        tiers = (
            [a for a in accounts if token == a.number],
            [a for a in accounts if a.alias and a.alias.casefold() == lowered],
            [a for a in accounts if a.label.casefold() == lowered],
            [a for a in accounts if a.login.label.casefold() == lowered],
            [a for a in accounts if "@" not in token and "@" in a.label and a.label.partition("@")[0].casefold() == lowered],
        )
        for matches in tiers:
            if len(matches) == 1:
                return matches[0], accounts
            if len(matches) > 1:
                raise ProviderError("Account selector is ambiguous")
        raise ProviderError("Account not found")

    def resolve(self, identifier: str) -> Account:
        account, _ = self._resolve(identifier)
        return account

    def _save(self, login: Login, accounts: list[Account], label: str | None = None) -> str:
        match = next((a for a in accounts if a.login.identity == login.identity and a.path), None)
        label = label or (match.label if match else login.label)
        if not _valid_label(label) or display_text(label, *login.secrets) != label:
            raise ProviderError("Use a short account name without credentials or special characters")
        if any(
            acc.path and acc.label.casefold() == label.casefold() and acc.login.identity != login.identity
            for acc in accounts
        ):
            raise ProviderError("That account name belongs to another login. Save the current login with a unique name")
        path = self.directory / f"{label}.json"
        existing = read_json(path)
        if existing is not None and self.parse(existing).identity != login.identity:
            raise ProviderError("That account name belongs to another login")
        write_json(path, login.data)
        if match and match.path.parent == self.directory and match.path != path:
            if not match.path.samefile(path):
                match.path.unlink(missing_ok=True)
        return label

    def _validate_alias_unlocked(self, identity: str, alias: str, accounts: list[Account]) -> str:
        try:
            normalized = normalize_alias(alias)
        except ValueError as exc:
            raise ProviderError(str(exc)) from None
        meta = load_meta(self.directory)
        for other_id, other_alias in meta.aliases.items():
            if other_id != identity and other_alias.casefold() == normalized:
                raise ProviderError(f"Alias '{normalized}' is already in use")
        for acc in accounts:
            if acc.login.identity != identity and acc.label.casefold() == normalized:
                raise ProviderError(f"Alias '{normalized}' conflicts with account '{acc.label}'")
        return normalized

    def _set_alias_unlocked(self, identity: str, alias: str | None, accounts: list[Account]) -> str:
        meta = load_meta(self.directory)
        aliases = dict(meta.aliases)
        if alias is None:
            aliases.pop(identity, None)
            save_meta(self.directory, replace(meta, aliases=aliases))
            return ""
        normalized = self._validate_alias_unlocked(identity, alias, accounts)
        aliases[identity] = normalized
        save_meta(self.directory, replace(meta, aliases=aliases))
        return normalized

    def _lock(self) -> FileLock:
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        return FileLock(self.directory / ".lock")

    def add_account(self, label: str | None = None, *, alias: str | None = None) -> AddResult:
        with self._lock():
            active = self.read_active()
            if not active:
                raise ProviderError("No local login found. Sign in with the provider CLI first")
            before, _ = self.roster()
            if alias is not None:
                self._validate_alias_unlocked(active.identity, alias, before)
            existed = any(a.login.identity == active.identity and a.path is not None for a in before)
            saved_label = self._save(active, before, label)
            saved_alias = ""
            if alias is not None:
                after_save, _ = self.roster()
                saved_alias = self._set_alias_unlocked(active.identity, alias, after_save)
            after, _ = self.roster()
            entry = next((a for a in after if a.login.identity == active.identity), None)
            number = entry.number if entry else str(len(after))
            final_alias = entry.alias if entry else saved_alias
            return AddResult(number, saved_label, final_alias, active.identity, not existed)

    def add(self, label: str | None = None, *, alias: str | None = None) -> str:
        return self.add_account(label, alias=alias).label

    def _after_remove(self, account: Account) -> None:
        return None

    def _matching_stash_paths(self, identity: str) -> list[Path]:
        matched: list[Path] = []
        for path in self.stash_paths():
            try:
                data = read_json(path)
                if data is not None and self.parse(data).identity == identity:
                    matched.append(path)
            except (ProviderError, OSError, ValueError):
                continue
        return matched

    def remove(self, identifier: str) -> RemoveResult:
        with self._lock():
            account, _ = self._resolve(identifier)
            files = self._matching_stash_paths(account.login.identity)
            if not files:
                raise ProviderError(f"{account.label} is only active in the live login and has no saved backup")
            for path in files:
                path.unlink(missing_ok=True)
            meta = load_meta(self.directory)
            save_meta(self.directory, prune_identity(meta, account.login.identity))
            remove_policy(self.directory.parent, account.login.identity, self.provider)
            self._clear_plan_override(account.label)
            self._after_remove(account)
            return RemoveResult(
                number=account.number,
                label=account.label,
                alias=account.alias,
                identity=account.login.identity,
                was_active=account.active,
                removed_paths=tuple(files),
            )

    def _clear_plan_override(self, label: str) -> None:
        from claude_swap import external

        try:
            external.set_plan(self.provider, label, None)
        except (OSError, LockError):
            pass

    def _before_switch(self, target: Account) -> object:
        return None

    def _rollback_switch(self, state: object) -> None:
        return None

    def switch(
        self,
        identifier: str,
        *,
        expected_identity: str | None = None,
        expected_active: str | None = None,
        force: bool = False,
    ) -> str:
        with self._lock():
            account, accounts = self._resolve(identifier)
            current = self._current()[0] if force else self.read_active()
            if expected_identity is not None and account.login.identity != expected_identity:
                raise ProviderError("The selected login changed. List accounts and try again")
            if expected_active is not None and (current is None or current.identity != expected_active):
                raise ProviderError("The active login changed. List accounts and try again")
            if current and current.identity == account.login.identity:
                self._before_switch(account)
                return account.label
            if account.path is None:
                raise ProviderError("The active login changed. List accounts and try again")
            if current and not force:
                self._save(current, accounts)
            if not force and self.read_active() != current:
                raise ProviderError("The active login changed. List accounts and try again")
            rollback = self._before_switch(account)
            try:
                self.write_active(account.login)
            except BaseException:
                self._rollback_switch(rollback)
                raise
            return account.label

    def rotate_target(self, policies: dict[str, Policy] | None = None) -> Account:
        policies = policies or {}
        accounts, _ = self.roster()
        if not accounts:
            raise ProviderError(f"No {self.provider} accounts found")
        active_index = next((idx for idx, acc in enumerate(accounts) if acc.active), -1)
        ordered = (
            accounts[active_index + 1:] + accounts[:active_index]
            if active_index >= 0
            else list(accounts)
        )
        for candidate in ordered:
            if candidate.path is None:
                continue
            if policies.get(candidate.login.identity, Policy()).held:
                continue
            return candidate
        raise ProviderError(f"No other eligible saved {self.provider} account to switch to")

    def set_alias(self, identifier: str, alias: str) -> tuple[Account, str]:
        with self._lock():
            account, accounts = self._resolve(identifier)
            normalized = self._set_alias_unlocked(account.login.identity, alias, accounts)
            return replace(account, alias=normalized), normalized

    def unset_alias(self, identifier: str) -> Account:
        with self._lock():
            account, accounts = self._resolve(identifier)
            if not account.alias:
                raise ProviderError(f"{account.label} has no alias set")
            self._set_alias_unlocked(account.login.identity, None, accounts)
            return replace(account, alias="")

    def list_aliases(self) -> list[tuple[str, str, str]]:
        accounts, _ = self.roster()
        return [(acc.number, acc.alias, acc.label) for acc in accounts if acc.alias]

    def swap_accounts(self, first: str, second: str) -> tuple[Account, Account]:
        with self._lock():
            accounts, _ = self.roster()
            acc_a, _ = self._resolve(first, accounts)
            acc_b, _ = self._resolve(second, accounts)
            if acc_a.path is None or acc_b.path is None:
                raise ProviderError("Save the active login with add before reordering accounts")
            saved = [acc for acc in accounts if acc.path is not None]
            order = [acc.login.identity for acc in saved]
            idx_a = order.index(acc_a.login.identity)
            idx_b = order.index(acc_b.login.identity)
            order[idx_a], order[idx_b] = order[idx_b], order[idx_a]
            meta = load_meta(self.directory)
            save_meta(self.directory, replace(meta, order=tuple(order)))
            updated, _ = self.roster()
            new_a = next(acc for acc in updated if acc.login.identity == acc_a.login.identity)
            new_b = next(acc for acc in updated if acc.login.identity == acc_b.login.identity)
            return new_a, new_b

    def move_account(self, identifier: str, slot: int) -> tuple[Account, int, bool]:
        with self._lock():
            accounts, _ = self.roster()
            account, _ = self._resolve(identifier, accounts)
            if account.path is None:
                raise ProviderError("Save the active login with add before reordering accounts")
            saved = [acc for acc in accounts if acc.path is not None]
            if slot < 1 or slot > len(saved):
                raise ProviderError(f"Slot must be between 1 and {len(saved)}")
            order = [acc.login.identity for acc in saved]
            src_index = order.index(account.login.identity)
            dst_index = slot - 1
            if src_index == dst_index:
                return account, slot, False
            order[src_index], order[dst_index] = order[dst_index], order[src_index]
            meta = load_meta(self.directory)
            save_meta(self.directory, replace(meta, order=tuple(order)))
            updated, _ = self.roster()
            moved = next(acc for acc in updated if acc.login.identity == account.login.identity)
            return moved, slot, True

    def map_directory(self, identifier: str, target_dir: str | Path) -> tuple[Account, str, str | None]:
        with self._lock():
            account, accounts = self._resolve(identifier)
            key = normalize_path(target_dir)
            meta = load_meta(self.directory)
            previous_id = meta.mappings.get(key)
            previous_label = next((a.label for a in accounts if a.login.identity == previous_id), None)
            mappings = dict(meta.mappings)
            mappings[key] = account.login.identity
            save_meta(self.directory, replace(meta, mappings=mappings))
            return account, key, previous_label

    def unmap_directory(self, target_dir: str | Path) -> tuple[bool, str]:
        with self._lock():
            key = normalize_path(target_dir)
            meta = load_meta(self.directory)
            if key not in meta.mappings:
                return False, key
            mappings = dict(meta.mappings)
            mappings.pop(key, None)
            save_meta(self.directory, replace(meta, mappings=mappings))
            return True, key

    def list_mappings(self) -> list[tuple[str, Account | None, str]]:
        accounts, _ = self.roster()
        by_id = {acc.login.identity: acc for acc in accounts}
        meta = self._safe_meta()
        return [(path, by_id.get(identity), identity) for path, identity in sorted(meta.mappings.items())]

    def account_for_directory(self, cwd: str | Path) -> Account | None:
        meta = self._safe_meta()
        resolved = resolve_mapped_identity(meta, cwd)
        if resolved is None:
            return None
        _, identity = resolved
        accounts, _ = self.roster()
        return next((acc for acc in accounts if acc.login.identity == identity), None)

    def purge(self) -> int:
        with self._lock():
            removed = 0
            for path in self.stash_paths():
                try:
                    data = read_json(path)
                    if data is not None:
                        self.parse(data)
                except (ProviderError, OSError, ValueError):
                    pass
                path.unlink(missing_ok=True)
                removed += 1
            if self.directory.exists():
                for item in list(self.directory.iterdir()):
                    if item.name == ".lock" or item.name.endswith(".lock"):
                        continue
                    if item.is_file():
                        item.unlink(missing_ok=True)
            return removed

    def run(self, identifier: str | None, args: list[str]) -> int:
        if identifier is None:
            account = self.account_for_directory(os.getcwd())
            if account is None:
                raise ProviderError(
                    f"No {self.provider} account mapped for {os.getcwd()}. "
                    f"Pass an account or run: cswap {self.provider} map <account>"
                )
        else:
            account, _ = self._resolve(identifier)
        return self._run_account(account, args)

    def _run_account(self, account: Account, args: list[str]) -> int:
        executable = shutil.which(self.command)
        if not executable:
            raise ProviderError(f"{self.command} CLI is not installed")
        with tempfile.TemporaryDirectory(prefix=f"cswap-{self.provider}-") as tmp:
            profile = Path(tmp)
            staged = profile / self.relative_auth
            write_json(staged, account.login.data)
            result = subprocess.run([executable, *args], env=self.environment(profile), **process_options())
            self.preserve_session_login(account, staged)
            return result.returncode

    def _save_login_data(self, data: dict, *, label: str | None = None, alias: str | None = None) -> AddResult:
        login = self.parse(data)
        with self._lock():
            before, _ = self.roster()
            if alias is not None:
                self._validate_alias_unlocked(login.identity, alias, before)
            existed = any(a.login.identity == login.identity and a.path is not None for a in before)
            saved_label = self._save(login, before, label)
            saved_alias = ""
            if alias is not None:
                after_save, _ = self.roster()
                saved_alias = self._set_alias_unlocked(login.identity, alias, after_save)
            after, _ = self.roster()
            entry = next((a for a in after if a.login.identity == login.identity), None)
            number = entry.number if entry else str(len(after))
            final_alias = entry.alias if entry else saved_alias
            return AddResult(number, saved_label, final_alias, login.identity, not existed)

    def preserve_session_login(self, account: Account, staged: Path) -> None:
        data = read_json(staged)
        if data is None or data == account.login.data:
            return
        updated = self.parse(data)
        if updated.identity != account.login.identity:
            return
        path = getattr(account, "path", None)
        with self._lock():
            current = self.read_active()
            if current and current.identity == updated.identity:
                if self.provider in ("codex", "agy") and current.data == account.login.data:
                    self.write_active(updated)
                    if self.provider == "agy" and path and read_json(path) == account.login.data:
                        self._save(updated, [account])
                return
            if path and read_json(path) == account.login.data:
                self._save(updated, [account])
