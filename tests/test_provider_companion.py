"""cswap auto's companion loop for the Antigravity and Codex logins."""

from __future__ import annotations

from types import SimpleNamespace

from claude_swap.providers import companion
from claude_swap.providers.codex_auto import Decision


def make(monkeypatch, tmp_path, decisions, *, saved=None, dry_run=False, pin=None):
    saved = saved or {"agy": 3, "codex": 0}
    events, ticks, holds = [], [], []

    class Store:
        def __init__(self, provider):
            self.provider = provider

        def roster(self):
            return [SimpleNamespace(path=object(), active=i == 0) for i in range(saved[self.provider])], None

        def hold_pin(self):
            holds.append(True)
            return pin

    monkeypatch.setattr(companion.ProviderAuto, "_store", lambda self, provider: Store(provider))

    def fake_tick(**kwargs):
        ticks.append((kwargs["provider"], kwargs["dry_run"], kwargs["threshold"], kwargs["weekly_threshold"]))
        return decisions.pop(0)

    monkeypatch.setattr(companion, "tick", fake_tick)
    auto = companion.ProviderAuto(events.append, threshold=85, weekly_threshold=97, interval=10,
                                  dry_run=dry_run, root=tmp_path)
    return auto, events, ticks, holds


def test_every_product_with_a_login_is_checked_with_the_auto_lines(monkeypatch, tmp_path):
    auto, events, ticks, _ = make(monkeypatch, tmp_path, [Decision("no-switch", "a under its lines")])
    auto.tick()
    assert ticks == [("agy", False, 85, 97)]  # no Codex login at all: nothing to check
    assert events == [] and auto.interval == companion.MIN_INTERVAL_S


def test_a_single_login_is_checked_and_its_block_reported_once(monkeypatch, tmp_path):
    # 2026-12-02: one Codex login was skipped and its 5h window ran out with nothing said.
    reason = "a reached its line and there is no other saved login; 5h resets 22:49, 1 reset credit left"
    decisions = [Decision("no-switch", "a under its lines"), Decision("blocked", reason, "a"),
                 Decision("no-switch", "a under its lines"), Decision("blocked", reason, "a")]
    auto, events, ticks, _ = make(monkeypatch, tmp_path, decisions, saved={"agy": 1, "codex": 1})
    auto.tick()
    auto.tick()
    assert [t[0] for t in ticks] == ["agy", "codex", "agy", "codex"]
    assert [(e.provider, e.kind, e.reason) for e in events] == [("codex", "blocked", reason)]
    assert events[0].human() == f"Codex blocked: {reason}"


def test_a_switch_is_always_reported_and_a_repeated_block_once(monkeypatch, tmp_path):
    decisions = [Decision("switch", "a reached its line", "a", "b"),
                 Decision("blocked", "no saved login is eligible", "b"),
                 Decision("blocked", "no saved login is eligible", "b"),
                 Decision("no-switch", "b under its lines", "b"),
                 Decision("blocked", "no saved login is eligible", "b")]
    auto, events, _, _ = make(monkeypatch, tmp_path, decisions)
    for _ in range(5):
        auto.tick()
    assert [(e.kind, e.target) for e in events] == [("switch", "b"), ("blocked", None), ("blocked", None)]
    assert events[0].human() == "Antigravity switch -> b: a reached its line"
    assert events[0].to_json()["kind"] == "provider-switch"


def test_dry_run_reports_what_it_would_do_and_never_holds_the_pin(monkeypatch, tmp_path):
    decisions = [Decision("no-switch", "dry-run: would switch to b. a reached its line", "a", "b")]
    auto, events, _, holds = make(monkeypatch, tmp_path, decisions, dry_run=True, pin="restored")
    auto.hold()
    auto.tick()
    assert holds == [] and [(e.kind, e.target) for e in events] == [("would-switch", "b")]


def test_a_restored_pin_is_reported(monkeypatch, tmp_path):
    auto, events, _, holds = make(monkeypatch, tmp_path, [], pin="A running agy wrote a back; restored b")
    auto.hold()
    assert holds == [True] and [(e.provider, e.kind) for e in events] == [("agy", "kept")]


def test_the_loop_survives_a_failing_pass_and_stops(monkeypatch, tmp_path):
    auto, _, _, _ = make(monkeypatch, tmp_path, [])
    monkeypatch.setattr(companion, "HOLD_EVERY_S", 0.01)
    calls = []

    def boom():
        calls.append(True)
        if len(calls) >= 3:
            auto.stop()
        raise RuntimeError

    monkeypatch.setattr(auto, "hold", boom)
    thread = auto.start()
    thread.join(5)
    assert not thread.is_alive() and len(calls) == 3
