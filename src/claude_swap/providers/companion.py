"""Antigravity and Codex alongside ``cswap auto``.

The engine in ``autoswitch.py`` moves Claude Code accounts. This loop runs next
to it, so one ``cswap auto`` (the CLI or the TUI's auto screen) also moves the
agy and Codex logins before a limit, with the rules of ``cswap agy auto`` and
``cswap codex auto`` (``codex_auto.tick``) and the same switch lines, and keeps
the agy login it chose when an older agy writes its own back
(``AgyAccounts.hold_pin``). A product with a single login has nowhere to go
but is still checked, so reaching its line is reported once, with when it
reopens and the reset credits left. Dry-run decides and reports, and changes
nothing.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from claude_swap.exceptions import LockError

from .common import ProviderError, home
from .codex_auto import Decision, tick
from . import codex_autoreset
from .codex_policy import NAMES

PROVIDERS = ("agy", "codex")
HOLD_EVERY_S = 5.0
MIN_INTERVAL_S = 60.0


@dataclass(frozen=True)
class ProviderEvent:
    provider: str
    kind: str  # "switch", "blocked", "error", "kept", "would-switch"
    reason: str
    source: str | None = None
    target: str | None = None

    def human(self) -> str:
        arrow = f" -> {self.target}" if self.target and self.kind in ("switch", "would-switch") else ""
        return f"{NAMES[self.provider]} {self.kind}{arrow}: {self.reason}"

    def to_json(self) -> dict:
        return {"kind": f"provider-{self.kind}", "provider": self.provider, "reason": self.reason,
                "from": self.source, "to": self.target}


class ProviderAuto:
    def __init__(self, emit: Callable[[ProviderEvent], None], *, threshold: float,
                 weekly_threshold: float | None, interval: float, dry_run: bool,
                 root: Path | None = None) -> None:
        self.emit = emit
        self.threshold = threshold
        self.weekly_threshold = weekly_threshold
        self.interval = max(MIN_INTERVAL_S, interval)
        self.dry_run = dry_run
        self.root = root
        self._stop = threading.Event()
        self._last: dict[str, tuple[str, str]] = {}

    def _store(self, provider: str):
        from .agy import AgyAccounts
        from .codex import CodexAccounts

        return (AgyAccounts if provider == "agy" else CodexAccounts)(home() if self.root is None else self.root)

    def hold(self) -> None:
        if self.dry_run:
            return
        try:
            message = self._store("agy").hold_pin()
        except (ProviderError, LockError, OSError, ValueError):
            return
        if message:
            self.emit(ProviderEvent("agy", "kept", message))

    def tick(self) -> None:
        for provider in PROVIDERS:
            try:
                accounts, _ = self._store(provider).roster()
                if not any(account.path is not None or account.active for account in accounts):
                    continue
                decision = tick(threshold=self.threshold, weekly_threshold=self.weekly_threshold,
                                dry_run=self.dry_run, provider=provider, root=self.root)
            except (ProviderError, LockError, OSError, ValueError) as exc:
                decision = Decision("error", str(exc) if isinstance(exc, ProviderError)
                                    else "Could not access the local login store")
            kind = decision.kind
            if kind == "no-switch" and decision.reason.startswith("dry-run: would switch"):
                kind = "would-switch"
            key = (kind, decision.reason)
            repeated = self._last.get(provider) == key
            self._last[provider] = key
            if kind == "switch" or (kind in ("blocked", "error", "would-switch") and not repeated):
                self.emit(ProviderEvent(provider, kind, decision.reason, decision.source, decision.target))
            if provider == "codex" and kind == "blocked":
                self._reset()

    def _reset(self) -> None:
        """A blocked Codex login with nowhere to go: the reset-credit policy, if it is on."""
        try:
            result = codex_autoreset.check(root=self.root, dry_run=self.dry_run)
        except (ProviderError, LockError, OSError, ValueError):
            return
        kind = {"reset": "reset", "would-reset": "would-reset", "unknown": "error", "error": "error"}.get(result.kind)
        key = (f"reset-{result.kind}", result.reason)
        if kind and (kind == "reset" or self._last.get("codex-reset") != key):
            self.emit(ProviderEvent("codex", kind, result.reason))
        self._last["codex-reset"] = key

    def run(self) -> None:
        """Hold the agy pin every few seconds and decide every interval, until stop()."""
        due = 0.0
        while not self._stop.is_set():
            try:
                self.hold()
                if time.monotonic() >= due:
                    due = time.monotonic() + self.interval
                    self.tick()
            except Exception:  # a failing pass must not end the loop the Claude engine runs beside
                pass
            self._stop.wait(HOLD_EVERY_S)

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.run, name="cswap-provider-auto", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()
