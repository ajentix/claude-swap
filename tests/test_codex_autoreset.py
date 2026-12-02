"""cswap codex autoreset: a reset credit when the active Codex login is blocked."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from claude_swap.providers import codex_autoreset as auto
from claude_swap.providers import reset
from claude_swap.providers.common import ProviderAccountQuota, ProviderError, QuotaWindow, ResetCredits

NOW = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc).timestamp()


def at(minutes: float) -> str:
    return datetime.fromtimestamp(NOW + minutes * 60, timezone.utc).isoformat(timespec="seconds")


def login(account="a", five=0.0, week=84.0, *, active=True, credits=1, reopen=180, extra=None, status="ok"):
    windows = [QuotaWindow("5h", five, at(reopen)), QuotaWindow("7d", week, at(7 * 24 * 60))]
    if extra is not None:
        windows.append(QuotaWindow("Spark 5h", extra, at(reopen)))
    return ProviderAccountQuota("codex", account, "1" if active else "2", active, True, windows=tuple(windows),
                                status=status, login_ref=account,
                                reset_credits=None if credits is None else ResetCredits(credits))


@pytest.fixture
def redeem(monkeypatch, tmp_path):
    auto.set_enabled(True, tmp_path)
    calls = []
    outcomes = []

    def prepare(provider, identifier, *, retry=False, root=None, **_):
        calls.append(("prepare", provider, identifier, retry))
        return SimpleNamespace(retry=retry)

    def send(intent, *, root=None, **_):
        calls.append(("redeem", intent.retry))
        return outcomes.pop(0) if outcomes else "reset"

    monkeypatch.setattr(reset, "prepare_reset", prepare)
    monkeypatch.setattr(reset, "redeem_reset", send)
    return tmp_path, calls, outcomes


def test_off_by_default_and_dry_run_still_reports(tmp_path, monkeypatch):
    monkeypatch.setattr(reset, "redeem_reset", lambda *_a, **_k: pytest.fail("must not redeem"))
    assert auto.check(root=tmp_path, rows=[login()], now=NOW).kind == "off"
    preview = auto.check(root=tmp_path, rows=[login()], now=NOW, dry_run=True)
    assert preview.kind == "would-reset" and preview.window == "5h" and "1 of 1" in preview.reason


def test_a_block_is_paid_once_and_recorded(redeem):
    root, calls, _ = redeem
    first = auto.check(root=root, rows=[login()], now=NOW)
    assert (first.kind, first.window, first.credits_left, first.exit_code) == ("reset", "5h", 0, 0)
    assert "was blocked until" in first.reason and "used 1 reset credit, 0 left" in first.reason
    assert calls == [("prepare", "codex", "1", False), ("redeem", False)]
    # The next reading may still show the old block: it was paid for, so nothing happens.
    again = auto.check(root=root, rows=[login()], now=NOW + 120)
    assert again.kind == "nothing" and "was handled" in again.reason and len(calls) == 2
    (entry,) = auto.history(root)
    assert (entry["outcome"], entry["window"], entry["credits_left"], entry["reopens_at"]) == ("reset", "5h", 0, at(180))
    assert auto.describe(entry).startswith("Codex reset: a 5h was blocked until ")
    assert auto.news(NOW - 1, root) == [entry] and auto.news(NOW, root) == []
    # A later block is a new block.
    later = auto.check(root=root, rows=[login(reopen=600)], now=NOW + 3600)
    assert later.kind == "reset" and len(auto.history(root)) == 2


def test_held_back_when_waiting_or_switching_is_better_or_nothing_is_left(redeem):
    root, calls, _ = redeem
    soon = auto.check(root=root, rows=[login(reopen=14)], now=NOW)
    assert soon.kind == "skipped" and "within 15 minutes" in soon.reason and soon.exit_code == 3
    spare = auto.check(root=root, rows=[login(), login("b", 40.0, 10.0, active=False)], now=NOW)
    assert spare.kind == "skipped" and "b has quota left" in spare.reason
    assert auto.check(root=root, rows=[login(credits=0)], now=NOW).kind == "skipped"
    assert auto.check(root=root, rows=[login(five=35.0)], now=NOW).kind == "nothing"
    # A named model's own limit is no reason to spend the account's credit.
    assert auto.check(root=root, rows=[login(five=35.0, extra=0.0)], now=NOW).kind == "nothing"
    assert auto.check(root=root, rows=[login(status="error")], now=NOW).kind == "nothing"
    assert calls == [] and auto.history(root) == []


def test_unknown_retries_the_same_request_and_errors_stop_after_three(redeem):
    root, calls, outcomes = redeem
    outcomes[:] = ["unknown", "reset"]
    assert auto.check(root=root, rows=[login()], now=NOW).kind == "unknown"
    assert auto.check(root=root, rows=[login()], now=NOW + 90).kind == "reset"
    assert [c for c in calls if c[0] == "prepare"] == [("prepare", "codex", "1", False), ("prepare", "codex", "1", True)]

    calls.clear()
    outcomes[:] = ["no_credit"]
    blocked = login(reopen=900)
    assert auto.check(root=root, rows=[blocked], now=NOW + 7200).kind == "skipped"  # final: no credit
    assert auto.check(root=root, rows=[blocked], now=NOW + 7300).kind == "nothing"
    assert len([c for c in calls if c[0] == "redeem"]) == 1


def test_errors_before_sending_stop_after_three_attempts(redeem, monkeypatch):
    root, _, _ = redeem

    def refuse(*_a, **_k):
        raise ProviderError("Reset credit availability was not reported by the provider")

    monkeypatch.setattr(reset, "prepare_reset", refuse)
    kinds = [auto.check(root=root, rows=[login()], now=NOW + i).kind for i in range(4)]
    assert kinds == ["error", "error", "error", "skipped"]
    assert [e["outcome"] for e in auto.history(root)] == ["error"] * 3


def test_policy_file_is_not_a_saved_login(tmp_path, monkeypatch):
    from claude_swap.providers.codex import CodexAccounts

    auto.set_enabled(True, tmp_path)
    store = CodexAccounts(tmp_path)
    monkeypatch.setattr(store, "read_active", lambda: None)
    assert store.roster() == ([], None) and auto.enabled(tmp_path)
    auto.set_enabled(False, tmp_path)
    assert not auto.enabled(tmp_path)


def test_cswap_auto_spends_the_credit_once_and_says_so(redeem, monkeypatch):
    from claude_swap.providers import companion
    from claude_swap.providers.codex_auto import Decision

    root, calls, _ = redeem
    events = []
    rows = [login()]
    monkeypatch.setattr(companion, "tick", lambda **_: Decision("blocked", "a reached its line", "a"))
    monkeypatch.setattr(companion.ProviderAuto, "_store", lambda self, provider: SimpleNamespace(
        roster=lambda: ([SimpleNamespace(path=None, active=True)] if provider == "codex" else [], None)))
    original = auto.check
    monkeypatch.setattr(auto, "check", lambda **kw: original(rows=rows, now=NOW, **kw))
    runner = companion.ProviderAuto(events.append, threshold=90, weekly_threshold=None, interval=60,
                                    dry_run=False, root=root)
    runner.tick()
    runner.tick()
    assert [(e.kind, e.provider) for e in events] == [("blocked", "codex"), ("reset", "codex")]
    assert events[1].to_json()["kind"] == "provider-reset"
    assert len([c for c in calls if c[0] == "redeem"]) == 1
