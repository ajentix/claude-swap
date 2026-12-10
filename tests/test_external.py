"""External account sources: config, the shared store, switching and card rows."""

from __future__ import annotations

import json
import sys
import time

import pytest
from rich.text import Text

from claude_swap import external
from claude_swap.tui import widgets

ROWS = [
    {"account": "a@example.com", "active": True, "plan": None, "note": "", "error": "",
     "windows": [{"name": "Claude 5h", "used_pct": 20.0, "resets_at": "2099-01-01T08:00:00Z", "note": ""},
                 {"name": "Claude 7d", "used_pct": None, "resets": None, "note": "blocked"}]},
    {"account": "b@example.com", "active": False, "windows": [{"name": "Gemini 7d", "used_pct": 100}]},
]


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(external, "get_backup_root", lambda: tmp_path)
    return tmp_path


def py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def source(tmp_path, rows=ROWS, *, every=60.0, switch=True, name="agy") -> external.Source:
    data = tmp_path / f"{name}.json"
    data.write_text(json.dumps(rows), "utf-8")
    counter = tmp_path / f"{name}.runs"
    list_code = (f"import pathlib,sys; c=pathlib.Path({str(counter)!r}); "
                 f"c.write_text(str(int(c.read_text() or 0)+1) if c.exists() else '1'); "
                 f"sys.stdout.write(pathlib.Path({str(data)!r}).read_text())")
    switch_cmd = py("import sys; print('switched to ' + sys.argv[1])") + ["{account}"] if switch else []
    return external.Source(name=name, list_cmd=tuple(py(list_code)), switch_cmd=tuple(switch_cmd),
                           every=every, timeout=30, title=name, label=name)


def runs(tmp_path, name="agy") -> int:
    path = tmp_path / f"{name}.runs"
    return int(path.read_text()) if path.exists() else 0


class TestConfig:
    def test_builtin_sources_without_a_file(self, root):
        sources = external.load_sources()
        assert [s.name for s in sources] == ["agy", "google-ai-ultra", "codex", "plans"]
        assert all(s.providers and not s.list_cmd for s in sources)
        assert [s.merge for s in sources] == [False, False, False, False]

    def test_file_replaces_disables_and_adds(self, root):
        (root / external.CONFIG_NAME).write_text(
            '[[source]]\nname = "plans"\nlist = ["z"]\nevery = 30\n\n'
            '[[source]]\nname = "codex"\nenabled = false\n\n'
            '[[source]]\nname = "mine"\nlist = ["x"]\nswitch = ["y", "{account}"]\nlabel = "me"\nmerge = true\n\n'
            '[[source]]\nname = "broken"\nlist = "not a list"\n', "utf-8")
        agy, ultra, plans, mine = external.load_sources()
        assert agy == external.BUILTIN[0]
        assert ultra == external.BUILTIN[1]
        assert (plans.list_cmd, plans.providers, plans.every, plans.title) == (("z",), (), 30.0, "Coding plans")
        assert (mine.list_cmd, mine.switch_cmd, mine.label, mine.merge, mine.title) == (
            ("x",), ("y", "{account}"), "me", True, "mine")

class TestBuiltin:
    def test_rows_from_providers(self, root, monkeypatch):
        from claude_swap.providers import quota
        from claude_swap.providers.common import ProviderAccountQuota, QuotaWindow, ResetCredits

        rows = [
            ProviderAccountQuota("agy", "a@example.com", "1", True, True, windows=(
                QuotaWindow("Claude and GPT 5h", 80.0, "2099-01-01T08:00:00+00:00"),
                QuotaWindow("Gemini 7d", None, None, disabled=True))),
            ProviderAccountQuota("codex", "a@example.com", "1", False, True, plan="plus",
                                 windows=(QuotaWindow("5h", 40.0),),
                                 reset_credits=ResetCredits(available_count=2)),
            ProviderAccountQuota("kimi-coding", "CodexBar", windows=(QuotaWindow("7d", 90.0),)),
            ProviderAccountQuota("zai-glm", "-", status="unconfigured"),
        ]
        monkeypatch.setattr(quota, "collect_quota", lambda providers, refresh=False: [
            r for r in rows if r.provider in providers])
        agy, _ultra, codex, plans = external.BUILTIN
        (a,) = external.fetch(agy)
        assert (a.account, a.active, a.switchable) == ("a@example.com", True, True)
        assert [(w.name, w.used_pct, w.note) for w in a.windows] == [("Claude 5h", 20.0, ""), ("Gemini 7d", None, "blocked")]
        assert a.windows[0].resets_at == "2099-01-01T08:00:00+00:00"
        (c,) = external.fetch(codex)
        assert (c.plan, c.note, [w.name for w in c.windows]) == ("plus", "", ["5h"])
        assert c.reset_credits == {"available": 2, "next_expiry": None}
        (k,) = external.fetch(plans)  # the unconfigured plan stays hidden
        assert (k.account, [w.name for w in k.windows], k.switchable) == ("kimi-coding", ["Kimi 7d"], False)
    def test_nothing_configured_hides_the_source(self, root, monkeypatch):
        from claude_swap.providers import quota
        from claude_swap.providers.common import ProviderAccountQuota

        monkeypatch.setattr(quota, "collect_quota", lambda providers, refresh=False: [
            ProviderAccountQuota(p, "-", status="unconfigured") for p in providers])
        plans = next(s for s in external.BUILTIN if s.name == "plans")
        assert external.fetch(plans) == []

    def test_switch_uses_the_login_store(self, root, monkeypatch):
        from claude_swap.providers import quota

        calls = []

        from types import SimpleNamespace

        live = {"identity": "b"}

        class Store:
            def __init__(self, _root):
                pass

            def read_active(self):
                return SimpleNamespace(identity=live["identity"])

            def roster(self):
                return [SimpleNamespace(label=f"{i}@example.com", login=SimpleNamespace(identity=i)) for i in "ab"], None

            def switch(self, identifier):
                calls.append(identifier)
                live["identity"] = identifier[0]
                return identifier

        monkeypatch.setitem(quota.SWITCHERS, "codex", Store)
        monkeypatch.setattr(quota, "invalidate_quota", lambda provider, root=None: calls.append(f"invalidate {provider}"))
        by_name = {s.name: s for s in external.BUILTIN}
        assert external.switch(by_name["codex"], "a@example.com") == (True, "Active codex account a@example.com. Restart a running codex to use it")
        assert calls == ["a@example.com", "invalidate codex"]
        assert external.switch(by_name["codex"], "a@example.com") == (True, "codex account a@example.com is already active")
        assert external.switch(by_name["plans"], "kimi-coding") == (False, "plans is view-only")


class TestStore:
    def test_runs_once_then_serves_the_store_while_fresh(self, root):
        src = source(root)
        first = external.fetch(src)
        assert [a.account for a in first] == ["a@example.com", "b@example.com"]
        assert first[0].active and first[0].switchable and first[0].fetched_at
        assert first[0].windows[1].used_pct is None and first[0].windows[1].note == "blocked"
        assert external.fetch(src) == first
        assert runs(root) == 1
        external.fetch(src, force=True)
        assert runs(root) == 2

    def test_due_after_the_interval(self, root):
        src = source(root, every=60)
        external.fetch(src)
        assert not external.due(src)
        assert external.due(src, now=time.time() + 61)

    def test_claimed_entry_is_not_run_again(self, root):
        src = source(root)
        assert external._claim(src, False)
        assert external.fetch(src) == []
        assert external.fetch(src, force=True) == []
        assert runs(root) == 0

    def test_failed_run_keeps_last_rows_with_the_error(self, root):
        src = source(root)
        previous = external.fetch(src)
        from unittest.mock import patch
        from subprocess import CompletedProcess

        with patch.object(external, "_run", return_value=CompletedProcess([], 1, "", "private-value")):
            rows = external.fetch(src, force=True)
        assert [a.account for a in rows] == ["a@example.com", "b@example.com"]
        assert [a.error for a in rows] == ["list command exited with status 1"] * 2
        assert [a.fetched_at for a in rows] == [a.fetched_at for a in previous]
        assert external.fetch(src) == rows and not external.due(src)

    def test_replacing_command_discards_the_old_selection(self, root):
        from dataclasses import replace

        src = source(root)
        assert external.fetch(src)
        assert not external.stored(replace(src, switch_cmd=("new", "{account}")))

    def test_failed_first_run_is_one_error_row(self, root):
        broken = external.Source(name="x", list_cmd=tuple(py("print('not json')")), timeout=30)
        (row,) = external.fetch(broken)
        assert (row.account, row.error) == ("-", "list output is not JSON")

    def test_mark_active_moves_the_marker(self, root):
        src = source(root)
        external.fetch(src)
        claim = external._claim(src, True)
        external.mark_active(src, "b@example.com")
        external._finish(src, claim, ROWS, "")
        assert [a.active for a in external.stored(src)] == [False, True]


class TestSwitch:
    def test_substitutes_the_account(self, root):
        from unittest.mock import patch
        from subprocess import CompletedProcess

        src = source(root)
        with patch.object(external, "_run", return_value=CompletedProcess([], 0, "private-value", "")) as run:
            ok, message = external.switch(src, "b@example.com")
        assert run.call_args.args[0][-1] == "b@example.com"
        assert ok and message == "switched agy to b@example.com"

    def test_malformed_windows_do_not_break_rendering(self, root):
        src = external.Source("mine")
        row, = external._parse(src, [{"account": "a", "switchable": True, "windows": [
            {"used_pct": float("nan")}, {"used_pct": 200}, {"used_pct": True},
        ]}], None)
        assert not row.switchable
        assert [w.used_pct for w in row.windows] == [None, None, None]
        assert external._parse(src, [{"account": "a", "windows": 123}], None)[0].windows == ()

    def test_view_only_source(self, root):
        src = source(root, switch=False)
        assert external.switch(src, "a@example.com") == (False, "agy is view-only")
        assert not external.fetch(src)[0].switchable


class TestRows:
    def test_one_row_per_window_on_the_shared_column(self, root):
        acc = external.fetch(source(root))[0]
        assert widgets.ext_label_width(acc, "agy") == len("agy Claude 5h")
        text = widgets.ext_rows(acc, "agy", 120, 16).plain
        status, *lines = text.strip("\n").split("\n")
        assert status.startswith("    agy · Last read ") and status.endswith(" KST")
        assert len(lines) == 2
        assert lines[0].startswith("    agy Claude 5h   ") and "20%" in lines[0]
        assert "active" not in text  # the header carries it
        assert lines[1].startswith("    agy Claude 7d   ") and "blocked" in lines[1]
        assert lines[0].index("━") == lines[1].index("─")  # bars start on the same column

    def test_reset_reads_like_a_claude_row(self, root):
        soon = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 2 * 3600 + 120))
        acc = external.ExternalAccount("agy", "a@example.com", windows=(
            external.ExternalWindow("Claude 5h", 10.0, external._iso(soon)),))
        line = widgets.ext_rows(acc, "agy", 120, 14).plain.strip("\n")
        assert "resets 2h 1m" in line or "resets 2h 2m" in line
        assert " · " in line.split("resets", 1)[1]  # the clock follows, like "resets 2h 13m · 20:39"

    def test_card_header_and_full_window(self, root):
        acc = external.fetch(source(root))[1]
        card = widgets.external_card_text(acc, 120, prefix="agy", label_w=14)
        assert isinstance(card, Text)
        header, status, row = card.plain.split("\n")
        assert header.strip().startswith("b@example.com")
        assert "Last read " in status
        assert row.startswith("    agy Gemini 7d ") and "100%" in row and "(!)" in row


class TestHeader:
    def test_product_segments_in_claude_order(self):
        acc = external.ExternalAccount("codex", "a@example.com", active=True, plan="plus",
                                       note="2 reset credits", product="Codex")
        assert widgets.ext_header_bits(acc, "Codex").plain == (
            "   ● Codex active   · Codex Plus   · Codex 2 reset credits")
        plan = external.ExternalAccount("plans", "zai-glm", plan="pro", product="GLM")
        assert widgets.ext_header_bits(plan, "").plain == "   · GLM Pro"

    def test_standalone_card_header(self):
        acc = external.ExternalAccount("agy", "b@example.com", active=True, product="agy",
                                       windows=(external.ExternalWindow("Claude 5h", 5.0),))
        header = widgets.external_card_text(acc, 120, prefix="agy").plain.split("\n")[0]
        assert header == "    b@example.com   ● agy active"


class TestCodex:
    def test_window_label_from_its_length(self):
        from claude_swap.providers.codex import window_label

        assert [window_label(s, "5h") for s in (18000, 604800, 2592000, 7200, 90, None, True)] == [
            "5h", "7d", "30d", "2h", "2m", "5h", "5h"]

    def test_free_plan_month_window_and_team_credit_pool(self):
        from claude_swap.providers.codex import parse_codex

        windows, plan = parse_codex({
            "plan_type": "free",
            "rate_limit": {"primary_window": {"used_percent": 30, "limit_window_seconds": 2592000,
                                              "reset_at": 4102444800}, "secondary_window": None},
        }, ())
        assert plan == "free"
        assert [(w.name, w.remaining_pct) for w in windows] == [("30d", 70.0)]
        windows, _ = parse_codex({
            "plan_type": "enterprise", "rate_limit": None,
            "spend_control": {"individual_limit": {"remaining_percent": 64, "resets_at": "2099-01-01T00:00:00Z"}},
        }, ())
        assert [(w.name, w.remaining_pct) for w in windows] == [("credits", 64.0)]

    def test_a_block_marks_the_full_window_and_keeps_the_others_figures(self):
        from claude_swap.providers.codex import parse_codex

        # 2026-12-02 wham/usage after a 5h block: the week had 84% left.
        windows, _ = parse_codex({"plan_type": "plus", "rate_limit": {
            "allowed": False, "limit_reached": True,
            "primary_window": {"used_percent": 100, "limit_window_seconds": 18000, "reset_at": 4102444800},
            "secondary_window": {"used_percent": 16, "limit_window_seconds": 604800, "reset_at": 4102444900}}}, ())
        assert [(w.name, w.remaining_pct, w.disabled) for w in windows] == [("5h", 0.0, False), ("7d", 84.0, False)]
        # Blocked with no window at its limit: the reason is not in the figures, so every window reads blocked.
        windows, _ = parse_codex({"rate_limit": {
            "allowed": False, "primary_window": {"used_percent": 40, "limit_window_seconds": 18000},
            "secondary_window": {"used_percent": 10, "limit_window_seconds": 604800}}}, ())
        assert [w.disabled for w in windows] == [True, True]
        windows, _ = parse_codex({"rate_limit": {"limit_reached": True}}, ())
        assert [(w.name, w.disabled) for w in windows] == [("Codex", True)]

    def test_cloudflare_403_is_an_edge_block(self, monkeypatch):
        import io
        from urllib.error import HTTPError

        from claude_swap.providers import api
        from claude_swap.providers.common import ProviderError

        def opener(*_a, **_k):
            class O:
                def open(self, request, timeout):
                    raise HTTPError(request.full_url, 403, "Forbidden", {},
                                    io.BytesIO(b"<!DOCTYPE html><html><title>Just a moment...</title> cf-chl"))
            return O()

        monkeypatch.setattr(api, "build_opener", opener)
        with pytest.raises(ProviderError, match="edge"):
            api.get_usage("https://chatgpt.com/backend-api/wham/usage", {})


class TestPlanByHand:
    def test_set_wins_over_provider_and_star_is_the_default(self, root):
        src = source(root, rows=[{"account": "a@example.com", "plan": "pro", "windows": []},
                                 {"account": "b@example.com", "windows": []}])
        external.set_plan("agy", "*", "Pro")
        external.set_plan("agy", "a@example.com", "Ultra")
        a, b = external.fetch(src)
        assert (a.plan, b.plan) == ("Ultra", "Pro")
        external.set_plan("agy", "a@example.com", None)
        external.set_plan("agy", "*", None)
        a, b = external.stored(src)
        assert (a.plan, b.plan) == ("pro", None)
        assert external.plan_overrides() == {}

    def test_command(self, root, capsys):
        assert external.plan_command(["agy", "a@example.com", "Ultra"], "cswap") == 0
        assert external.plan_overrides() == {"agy": {"a@example.com": "Ultra"}}
        external.plan_command([], "cswap")
        assert "agy  a@example.com  Ultra" in capsys.readouterr().out
        with pytest.raises(SystemExit):
            external.plan_command(["nope", "x", "y"], "cswap")
        external.plan_command(["agy", "a@example.com", "--unset"], "cswap")
        assert external.plan_overrides() == {}


def test_account_read_without_windows_keeps_its_last_bars(root):
    src = source(root, rows=[{"account": "a@example.com", "windows": [{"name": "Claude 5h", "used_pct": 40}]}])
    (first,) = external.fetch(src)
    (root / "agy.json").write_text(json.dumps([{"account": "a@example.com", "error": "needs RAM", "windows": []}]), "utf-8")
    (a,) = external.fetch(src, force=True)
    assert [(w.name, w.used_pct) for w in a.windows] == [("Claude 5h", 40.0)]
    assert a.error == "needs RAM; showing the last reading"
    assert a.fetched_at == first.fetched_at


def test_a_dead_login_drops_its_last_bars(root):
    src = source(root, rows=[{"account": "a@example.com", "windows": [{"name": "Claude 5h", "used_pct": 40}]}])
    external.fetch(src)
    error = "re-login needed: sign in to this account with agy, then run cswap agy add"
    (root / "agy.json").write_text(json.dumps([{"account": "a@example.com", "error": error, "windows": []}]), "utf-8")
    (a,) = external.fetch(src, force=True)
    assert a.windows == () and a.error == error


class TestResetCreditsAndNotStarted:
    def test_watch_shows_scoped_glm_pack_counts(self, root, monkeypatch):
        from claude_swap.providers import quota
        from claude_swap.providers.common import ProviderAccountQuota, ResetCredits, QuotaWindow

        row = ProviderAccountQuota("zai-glm", "default", windows=(QuotaWindow("5h", 20),),
                                   reset_credits=ResetCredits(3, by_scope={"5h": 0, "7d": 3}))
        monkeypatch.setattr(quota, "collect_quota", lambda *_args, **_kwargs: [row])
        plans = next(s for s in external.BUILTIN if s.name == "plans")
        account, = external.fetch(plans)
        rows = widgets.ext_rows(account, "", 120, 12).plain
        assert "GLM resets" in rows and "7d 3" in rows and "5h 0" not in rows

    def test_claude_card_shows_credits_without_other_products(self):
        from claude_swap.models import AccountSnapshot
        from claude_swap.usage_store import UsageEntry

        account = AccountSnapshot(
            number="1", email="claude@example.com", org_name="", org_uuid="", is_active=True,
            kind="oauth", switchable=True,
            usage=UsageEntry(last_good={"five_hour": {"pct": 40}, "reset_credits": {"available_count": 0}}),
        )
        card = widgets.account_card_text(account, 120).plain
        assert "Claude resets" in card and card.rstrip().endswith("0")

    def test_claude_reading_keeps_its_reset_credits(self):
        from claude_swap import oauth

        result = oauth.build_usage_result({
            "five_hour": {"utilization": 10, "resets_at": "2099-01-01T00:00:00Z"},
            "cedar_ember": {"eligible": False},
        })
        assert result["reset_credits"]["available_count"] == 0
        # eligible: false (e.g. ineligible_reason "surface") is not the same as zero left
        assert widgets.reset_credit_text("Claude", result["reset_credits"]) == "Claude reset credits not offered"
        assert widgets.reset_credit_text("Claude", {"available_count": 0, "eligible": True}) == "Claude 0 reset credits"
        assert "reset_credits" not in (oauth.build_usage_result({"five_hour": {"utilization": 1}}) or {})

    def test_one_wording_for_every_product(self):
        detail = widgets.reset_credit_detail
        assert detail({"available": 0}) == "0"
        assert detail({"available_count": 0, "eligible": False}) == "not offered"
        assert detail({"available": 1, "next_expiry": "2099-12-13T06:36:00+00:00"}).startswith("1 until ")
        kinds = detail({"available_count": 4, "kinds": [
            {"kind": "7d", "count": 1, "expires": "2099-12-10T22:00:00+00:00"},
            {"kind": "Fable", "count": 3, "expires": "2099-03-09T07:59:00+00:00"}]})
        assert kinds.startswith("7d 1 until ") and ", Fable 3 until " in kinds
        acc = external.ExternalAccount("codex", "a@example.com", product="Codex",
                                       reset_credits={"available": 1, "next_expiry": None})
        assert "reset" not in widgets.ext_header_bits(acc, "Codex").plain  # the row carries it
        assert widgets.ext_rows(acc, "", 120, 12).plain.splitlines()[-1].strip() == "Codex resets 1"

    def test_an_unstarted_window_says_so(self):
        rows = widgets.usage_rows({"five_hour": {"pct": 0}}, time.time())
        assert rows[0][2] == "not started"
        acc = external.ExternalAccount("plans", "zai-glm", windows=(external.ExternalWindow("GLM 5h", 0.0),))
        assert "not started" in widgets.ext_rows(acc, "", 120, 10).plain


def test_claude_grants_are_told_apart_by_kind():
    from claude_swap.providers import claude_resets
    from claude_swap.providers.reset_credits import ResetOffer

    raw = {"cedar_ember": {"grants": [
        {"id": "w", "label": "One full limit reset (November 2026)", "clears": ["seven_day", "seven_day_overage_included"]},
        {"id": "f1", "label": "New model launch: one Fable reset", "clears": ["seven_day_overage_included"]},
        {"id": "f2", "label": "one more Fable reset at 12 months' tenure", "clears": ["seven_day_overage_included"]},
    ]}}
    offers = [ResetOffer("w", "2099-12-10T22:00:00+00:00"), ResetOffer("f1", "2099-03-09T07:59:00+00:00"),
              ResetOffer("f2", "2099-03-09T07:59:00+00:00")]
    assert claude_resets.kinds_of(raw, offers) == [
        {"kind": "7d", "count": 1, "expires": "2099-12-10T22:00:00+00:00"},
        {"kind": "Fable", "count": 2, "expires": "2099-03-09T07:59:00+00:00"},
    ]


def test_a_window_past_its_reset_shows_no_figure_and_when_it_ended():
    from datetime import datetime, timedelta, timezone

    from claude_swap.tui.widgets import external_card_text

    ended = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat(timespec="seconds")
    ahead = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(timespec="seconds")
    acc = external.ExternalAccount("agy", "a@example.com", windows=(
        external.ExternalWindow("Claude 5h", 100.0, ended), external.ExternalWindow("Gemini 5h", 40.0, ahead)))
    lines = external_card_text(acc, 140, label_w=12).plain.splitlines()
    claude = next(line for line in lines if "Claude 5h" in line)
    gemini = next(line for line in lines if "Gemini 5h" in line)
    assert "usage unknown" in claude and "reset 30m ago" in claude and "100%" not in claude
    assert "40%" in gemini and "resets 1h 59m" in gemini
