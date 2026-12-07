"""Codex auto-switch: the decision rules, cooldown and dry-run."""

from __future__ import annotations

import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from claude_swap.providers import codex_auto
from claude_swap.providers.codex_policy import Policy, load_policies, set_policy
from claude_swap.providers.common import ProviderAccountQuota, QuotaWindow


def row(account, five, week, *, active=False, status="ok", disabled=False):
    windows = (QuotaWindow("5h", None if five is None else 100 - five, disabled=disabled),
               QuotaWindow("7d", None if week is None else 100 - week))
    return ProviderAccountQuota("codex", account, None, active, True, windows=windows,
                               status=status, login_ref=account)


class TestDecide:
    def test_stays_under_the_lines(self):
        d = codex_auto.decide([row("a", 50, 40, active=True), row("b", 0, 0)])
        assert (d.kind, d.exit_code) == ("no-switch", 2)

    def test_leaves_at_the_5h_line_for_the_most_room(self):
        d = codex_auto.decide([row("a", 92, 40, active=True), row("b", 50, 50), row("c", 10, 20)])
        assert (d.kind, d.source, d.target, d.exit_code) == ("switch", "a", "c", 0)

    def test_weekly_line_is_separate(self):
        rows = [row("a", 10, 93, active=True), row("b", 0, 0)]
        assert codex_auto.decide(rows, 90, 97).kind == "no-switch"
        assert codex_auto.decide(rows, 90, 92).target == "b"

    def test_margin_stops_ping_pong(self):
        d = codex_auto.decide([row("a", 91, 0, active=True), row("b", 89, 0)])
        assert d.kind == "blocked"  # b is under the line by 1 point and has barely more left (11% vs 9%)
        assert codex_auto.decide([row("a", 91, 0, active=True), row("b", 85, 0)]).kind == "blocked"
        assert codex_auto.decide([row("a", 91, 0, active=True), row("b", 80, 0)]).target == "b"

    def test_nan_is_rejected_and_scoped_windows_are_not_switch_lines(self):
        from dataclasses import replace

        active = row("a", 20, 0, active=True)
        candidate = row("b", 0, 0)
        assert codex_auto.decide([active, candidate], float("nan")).kind == "error"
        active = replace(active, windows=active.windows + (QuotaWindow("Spark 7d", 0, disabled=True),))
        assert codex_auto.decide([active, candidate]).kind == "no-switch"

    def test_all_over_moves_only_for_meaningfully_more_left(self):
        assert codex_auto.decide([row("a", 99, 0, active=True), row("b", 95, 0)]).target == "b"  # 5% vs 1%
        assert codex_auto.decide([row("a", 96, 0, active=True), row("b", 95, 0)]).kind == "blocked"
        assert codex_auto.decide([row("a", 100, 0, active=True), row("b", 99.9, 0)]).kind == "blocked"  # 0.1% vs 0%
        assert codex_auto.decide([row("a", 100, 0, active=True), row("b", 98.5, 0)]).target == "b"  # 1.5% vs 0%

    def test_blocked_window_counts_as_at_limit(self):
        d = codex_auto.decide([row("a", None, 20, active=True, disabled=True), row("b", 0, 0)])
        assert d.target == "b"

    def test_unknown_active_usage_holds(self):
        d = codex_auto.decide([row("a", None, None, active=True, status="error"), row("b", 0, 0)])
        assert d.kind == "no-switch"

    def test_no_active_login_is_an_error(self):
        assert codex_auto.decide([row("b", 0, 0)]).exit_code == 1

    def test_priority_and_hold_preserve_eligibility_rules(self, tmp_path):
        rows = [row("active", 95, 30, active=True), row("best", 0, 0), row("preferred", 30, 30)]
        set_policy(tmp_path, "preferred", priority=5)
        policies = load_policies(tmp_path)
        decision = codex_auto.decide(rows, policies=policies)
        assert decision.target == "preferred"
        assert [item.result for item in decision.assessments] == ["active", "eligible", "selected"]

        set_policy(tmp_path, "preferred", held=True)
        rows[-1] = replace(rows[-1], account="renamed")
        decision = codex_auto.decide(rows, policies=load_policies(tmp_path))
        assert decision.target == "best"
        assert decision.assessments[-1].result == "held"
        assert load_policies(tmp_path)["preferred"] == Policy(priority=5, held=True)


class TestSingleLogin:
    def test_a_lone_login_at_its_line_says_when_it_reopens_and_the_credits_left(self):
        from claude_swap.providers.common import ResetCredits

        five = QuotaWindow("5h", 0.0, "2099-01-01T13:49:14+00:00")
        week = QuotaWindow("7d", 84.0, "2099-01-07T08:49:14+00:00")
        alone = ProviderAccountQuota("codex", "a", None, True, True, windows=(five, week), login_ref="a",
                                     reset_credits=ResetCredits(1))
        d = codex_auto.decide([alone])
        assert d.kind == "blocked" and d.exit_code == codex_auto.BLOCKED
        assert d.reason.startswith("a reached its line and there is no other saved login; 5h resets ")
        assert d.reason.endswith(", 1 reset credit left")  # the 7d, under its line, is not what holds it
        assert codex_auto.decide([replace(alone, windows=(replace(five, remaining_pct=50.0), week))]).kind == "no-switch"

    def test_with_other_logins_the_reason_still_says_none_is_eligible(self):
        d = codex_auto.decide([row("a", 95, 0, active=True), replace(row("b", 0, 0), status="error")])
        assert (d.kind, d.reason) == ("blocked", "a reached its line and no saved login is eligible")


class TestTick:
    @pytest.fixture
    def env(self, tmp_path, monkeypatch):
        from claude_swap.providers import codex, quota

        rows = [row("a", 95, 0, active=True), row("b", 0, 0)]
        switched = []

        class Store:
            def __init__(self, _root):
                pass

            def roster(self):
                return [SimpleNamespace(label=r.account, active=r.active, login=SimpleNamespace(identity=r.account))
                        for r in rows], None

            def switch(self, identifier, *, expected_identity, expected_active):
                assert expected_identity == "b" and expected_active == "a"
                switched.append(identifier)
                return identifier

        def collect(providers, *, root, refresh_login, codex_accounts):
            assert providers == ("codex",) and len(codex_accounts[0]) == len(rows)
            return rows

        monkeypatch.setattr(quota, "collect_quota", collect)
        monkeypatch.setattr(quota, "invalidate_quota", lambda provider, root=None: None)
        monkeypatch.setattr(codex, "CodexAccounts", Store)
        return tmp_path, switched

    def test_switches_then_cools_down(self, env):
        root, switched = env
        assert codex_auto.tick(root=root).kind == "switch"
        assert switched == ["b"] and codex_auto.last_switch(root) > time.time() - 5
        again = codex_auto.tick(root=root)
        assert again.kind == "no-switch" and "cooling down" in again.reason
        assert switched == ["b"]

    def test_dry_run_never_switches(self, env):
        root, switched = env
        d = codex_auto.tick(root=root, dry_run=True)
        assert d.kind == "no-switch" and d.target == "b" and switched == []
        assert d.assessments[-1].result == "selected"


def agy_row(account, gemini, claude, *, active=False):
    windows = tuple(QuotaWindow(f"{family} {period}", None if used is None else 100 - used)
                    for family, used in (("Gemini", gemini), ("Claude and GPT", claude))
                    for period in ("5h", "7d"))
    return ProviderAccountQuota("agy", account, None, active, True, windows=windows, login_ref=account)


class TestAgy:
    def test_every_group_counts_by_default(self):
        rows = [agy_row("a", 10, 100, active=True), agy_row("b", 0, 0)]
        assert codex_auto.decide(rows).target == "b"

    def test_family_limits_the_check_to_the_groups_in_use(self):
        rows = [agy_row("a", 10, 100, active=True), agy_row("b", 0, 0)]
        decision = codex_auto.decide(rows, families=("gemini",))
        assert decision.kind == "no-switch" and "under its lines" in decision.reason
        rows = [agy_row("a", 95, 0, active=True), agy_row("b", 0, 100), agy_row("c", 50, 0)]
        assert codex_auto.decide(rows, families=("gemini",)).target == "b"
        assert codex_auto.decide(rows).target == "c"

    def test_no_active_login_names_antigravity(self):
        assert codex_auto.decide([agy_row("b", 0, 0)]).reason == "no active Antigravity login"
        assert codex_auto.decide([], provider="agy").reason == "no active Antigravity login"

    def test_state_and_policy_files_are_not_saved_logins(self, tmp_path, monkeypatch):
        from claude_swap.providers import agy
        from claude_swap.providers.codex_policy import load_families, set_families

        store = agy.AgyAccounts(tmp_path)
        monkeypatch.setattr(store, "read_active", lambda: None)
        set_policy(tmp_path, "someone", priority=2, provider="agy")
        set_families(tmp_path, ("gemini",), provider="agy")
        codex_auto.record_switch(tmp_path, provider="agy")
        assert store.roster() == ([], None)
        assert load_policies(tmp_path, "agy") == {"someone": Policy(priority=2)}
        assert load_policies(tmp_path) == {}
        assert load_families(tmp_path, "agy") == ("gemini",)
        assert set_families(tmp_path, None, provider="agy") is None
        assert load_families(tmp_path, "agy") is None

    def test_tick_holds_instead_of_error_when_refresh_is_pending(self, tmp_path, monkeypatch):
        from claude_swap.providers import agy, quota

        class Store:
            def __init__(self, _root):
                pass

            def roster(self):
                return [SimpleNamespace(label="a", active=True, login=SimpleNamespace(identity="a"))], None

            def hold_pin(self):
                return None

        pending = [ProviderAccountQuota("agy", "-", status="pending", error="Quota refresh already in progress")]
        monkeypatch.setattr(quota, "collect_quota", lambda providers, *, root, refresh=False: pending)
        monkeypatch.setattr(agy, "AgyAccounts", Store)
        decision = codex_auto.tick(root=tmp_path, provider="agy")
        assert decision.kind == "no-switch" and decision.source == "a"
        assert "Quota refresh already in progress" in decision.reason

    def test_tick_uses_saved_agy_families_unless_overridden(self, tmp_path, monkeypatch):
        from claude_swap.providers import agy, quota
        from claude_swap.providers.codex_policy import set_families

        rows = [agy_row("a", 10, 100, active=True), agy_row("b", 0, 0)]

        class Store:
            def __init__(self, _root):
                pass

            def roster(self):
                return [SimpleNamespace(label=r.account, active=r.active, login=SimpleNamespace(identity=r.account))
                        for r in rows], None

            def hold_pin(self):
                return None

        monkeypatch.setattr(quota, "collect_quota", lambda providers, *, root, refresh=False: rows)
        monkeypatch.setattr(agy, "AgyAccounts", Store)
        set_families(tmp_path, ("gemini",), provider="agy")
        assert codex_auto.tick(root=tmp_path, provider="agy", dry_run=True).kind == "no-switch"
        assert "under its lines" in codex_auto.tick(root=tmp_path, provider="agy", dry_run=True).reason
        overridden = codex_auto.tick(root=tmp_path, provider="agy", families=("claude",), dry_run=True)
        assert overridden.target == "b"

    def test_agy_policy_cli_persists_and_resets_families(self, tmp_path, monkeypatch, capsys):
        import json
        from claude_swap.providers import agy, cli as pcli

        monkeypatch.setattr(pcli, "home", lambda: tmp_path)
        monkeypatch.setattr(agy.AgyAccounts, "read_active", lambda self: None)
        assert pcli.provider_command("agy", ["policy", "--family", "gemini", "--json"], "cswap") == 0
        assert json.loads(capsys.readouterr().out)["families"] == ["gemini"]
        assert pcli.provider_command("agy", ["policy", "--json"], "cswap") == 0
        assert json.loads(capsys.readouterr().out)["families"] == ["gemini"]
        assert pcli.provider_command("agy", ["policy", "--family", "all", "--json"], "cswap") == 0
        assert json.loads(capsys.readouterr().out)["families"] == ["gemini", "claude"]

    def test_tick_switches_the_agy_login(self, tmp_path, monkeypatch):
        from claude_swap.providers import agy, quota

        rows = [agy_row("a", 95, 0, active=True), agy_row("b", 0, 0)]
        switched, refreshes, held = [], [], []

        class Store:
            def __init__(self, _root):
                pass

            def roster(self):
                return [SimpleNamespace(label=r.account, active=r.active, login=SimpleNamespace(identity=r.account))
                        for r in rows], None

            def switch(self, identifier, *, expected_identity, expected_active):
                assert expected_identity == "b" and expected_active == "a"
                switched.append(identifier)
                return identifier

            def hold_pin(self):
                held.append(True)

        def collect(providers, *, root, refresh=False):
            assert providers == ("agy",)
            refreshes.append(refresh)
            return rows if refresh else [replace(r, login_ref=None) for r in rows]  # a cache from before login_ref

        monkeypatch.setattr(quota, "collect_quota", collect)
        monkeypatch.setattr(quota, "invalidate_quota", lambda provider, root=None: None)
        monkeypatch.setattr(agy, "AgyAccounts", Store)
        assert codex_auto.tick(root=tmp_path, provider="agy").kind == "switch"
        assert switched == ["b"] and refreshes == [False, True] and held == [True]
        assert codex_auto.last_switch(tmp_path, "agy") > time.time() - 5
        assert codex_auto.last_switch(tmp_path) == 0.0
