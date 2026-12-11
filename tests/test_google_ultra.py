"""Google AI Ultra (via omp) quota, doctor, watch and omp coding-plan discovery."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from datetime import datetime

import pytest

from claude_swap import external
from claude_swap.providers import coding_credentials, common, doctor, google_ultra, quota


def _completed(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(["omp"], returncode, stdout=stdout, stderr=stderr)


def test_shared_pool_limits_collapse_to_single_monthly_window():
    payload = {
        "generatedAt": 1796920586609,
        "reports": [
            {
                "provider": "google-ai-ultra",
                "fetchedAt": 1796920586609,
                "limits": [
                    {
                        "id": "gemini-4-neon:tokens",
                        "label": "Neon",
                        "window": {"id": "allowance", "label": "Allowance", "resetsAt": 1796950000000},
                        "amount": {"usedFraction": 0.125, "remainingFraction": 0.875},
                        "status": "ok",
                    },
                    {
                        "id": "gemini-4-pro:tokens",
                        "label": "Pro",
                        "window": {"id": "allowance", "label": "Allowance", "resetsAt": 1796950000000},
                        "amount": {"usedFraction": 0.126},
                        "status": "ok",
                    },
                ],
                "metadata": {"accountId": "10270001", "email": "User@Example.com"},
            }
        ],
        "accountsWithoutUsage": [
            {
                "provider": "google-ai-ultra",
                "email": "user@example.com",
                "accountId": "10270001",
                "refreshExpires": 1797524136897,
            }
        ],
        "disabledCredentials": [],
    }
    rows = google_ultra.parse_google_ultra_usage(payload)
    assert len(rows) == 1
    row = rows[0]
    assert row.provider == "google-ai-ultra"
    assert row.account == "user@example.com"
    assert row.plan == "Ultra"
    assert row.status == "ok"
    assert row.login_ref == "10270001"
    assert row.fetched_at == pytest.approx(1796920586.609)
    assert len(row.windows) == 1
    win = row.windows[0]
    assert win.name == "Monthly"
    assert win.remaining_pct == 87.5
    assert win.resets_at == common.timestamp(1796950000000)
    assert win.disabled is False


def test_diverged_model_limits_preserve_labels_and_dedupe_duplicates():
    payload = {
        "generatedAt": 1796920586609,
        "reports": [
            {
                "provider": "google-ai-ultra",
                "fetchedAt": 1796920586609,
                "limits": [
                    {
                        "id": "gemini-4-neon:tokens",
                        "label": "Neon",
                        "window": {"resetsAt": 1796950000000},
                        "amount": {"remainingFraction": 0.8},
                        "status": "ok",
                    },
                    {
                        "id": "gemini-4-neon:requests",
                        "label": "Neon",
                        "window": {"resetsAt": 1796950000000},
                        "amount": {"remainingFraction": 0.6},
                        "status": "ok",
                    },
                    {
                        "id": "gemini-4-pro:tokens",
                        "label": "Pro",
                        "window": {"resetsAt": 1796960000000},
                        "amount": {"remainingFraction": 0.0},
                        "status": "exhausted",
                    },
                    {
                        "id": "gemini-4-flash:tokens",
                        "window": {"resetsAt": 1796970000000},
                        "amount": {"usedFraction": 0.25},
                        "status": "ok",
                    },
                ],
                "metadata": {"accountId": "10270002"},
            }
        ],
        "accountsWithoutUsage": [],
        "disabledCredentials": [],
    }
    (row,) = google_ultra.parse_google_ultra_usage(payload)
    assert row.account == "10270002"
    assert [(w.name, w.remaining_pct, w.disabled) for w in row.windows] == [
        ("Neon", 80.0, False),
        ("Pro", 0.0, True),
        ("gemini-4-flash:tokens", 75.0, False),
    ]


def test_disabled_credentials_emit_blocked_monthly_window():
    payload = {
        "generatedAt": 1796920586609,
        "reports": [],
        "accountsWithoutUsage": [
            {
                "provider": "google-ai-ultra",
                "email": "paused@example.com",
                "accountId": "10270003",
                "refreshExpires": 1797524136897,
            }
        ],
        "disabledCredentials": [
            {
                "provider": "google-ai-ultra",
                "email": "paused@example.com",
                "accountId": "10270003",
                "disabledCause": "allowance exhausted",
                "disabledUntil": 1797524136897,
            }
        ],
    }
    (row,) = google_ultra.parse_google_ultra_usage(payload)
    assert row.account == "paused@example.com"
    assert row.plan == "Ultra"
    assert row.status == "ok"
    assert row.error == "allowance exhausted"
    assert len(row.windows) == 1
    win = row.windows[0]
    assert win.name == "Monthly"
    assert win.remaining_pct == 0.0
    assert win.disabled is True
    assert win.resets_at == common.timestamp(1797524136897)


def test_accounts_without_usage_valid_and_expired_refresh():
    now = datetime(2026, 12, 11, 12, 0, tzinfo=common.KST)
    future_ms = int(datetime(2026, 12, 18, 12, 30, tzinfo=common.KST).timestamp() * 1000)
    past_ms = int(datetime(2026, 12, 10, 12, 0, tzinfo=common.KST).timestamp() * 1000)
    payload = {
        "generatedAt": int(now.timestamp() * 1000),
        "reports": [],
        "disabledCredentials": [],
        "accountsWithoutUsage": [
            {
                "provider": "google-ai-ultra",
                "email": "pending@example.com",
                "accountId": "10270004",
                "refreshExpires": future_ms,
            },
            {
                "provider": "google-ai-ultra",
                "email": "expired@example.com",
                "accountId": "10270005",
                "refreshExpires": past_ms,
            },
            {
                "provider": "google-ai-ultra",
                "email": "norotate@example.com",
                "accountId": "10270006",
            },
        ],
    }
    pending, expired, no_expiry = google_ultra.parse_google_ultra_usage(
        payload, now=now, local_usage="omp 42 req · 1.2M tok"
    )
    assert pending.status == "unknown" and pending.error is None
    assert pending.note == "relogin 12-18 12:30 KST"
    assert [(w.name, w.remaining_pct, w.note) for w in pending.windows] == [
        ("Monthly", None, "no Google meter yet (omp 42 req · 1.2M tok)")
    ]
    assert expired.status == "error" and expired.windows == ()
    assert expired.error == "re-login needed (omp /login google-ai-ultra)"
    assert no_expiry.status == "unknown" and no_expiry.error is None and no_expiry.note is None
    assert [(w.name, w.remaining_pct, w.note) for w in no_expiry.windows] == [
        ("Monthly", None, "no Google meter yet (omp 42 req · 1.2M tok)")
    ]

def test_missing_agent_dir_or_binary_is_unconfigured_without_spawning(monkeypatch, tmp_path):
    spawned = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: spawned.append((a, kw)))
    monkeypatch.setattr(google_ultra.shutil, "which", lambda _name: "/usr/bin/omp")

    (row,) = google_ultra.collect_google_ultra(user_home=tmp_path)
    assert row.provider == "google-ai-ultra"
    assert row.account == "-"
    assert row.status == "unconfigured"
    assert spawned == []

    # Agent dir present, binary missing -> still unconfigured and no subprocess spawned
    (tmp_path / ".omp" / "agent").mkdir(parents=True)
    monkeypatch.setattr(google_ultra.shutil, "which", lambda _name: None)
    (row2,) = google_ultra.collect_google_ultra(user_home=tmp_path)
    assert row2.status == "unconfigured"
    assert spawned == []


@pytest.mark.parametrize(
    "effect,expected_fragment",
    [
        (_completed(stderr="auth failed Bearer ya29.supersecrettoken123456\n", returncode=1), "omp usage failed"),
        (_completed(stdout="not-json", returncode=0), "invalid JSON"),
        (subprocess.TimeoutExpired(["omp"], 20), "timed out"),
    ],
)
def test_subprocess_errors_are_sanitized(monkeypatch, tmp_path, effect, expected_fragment):
    agent_dir = tmp_path / ".omp" / "agent"
    agent_dir.mkdir(parents=True)
    monkeypatch.setattr(google_ultra, "find_omp_binary", lambda _h=None: "/fake/omp")

    seen_env = {}

    def fake_run(cmd, **kwargs):
        seen_env.update(kwargs.get("env") or {})
        assert kwargs.get("stdin") is subprocess.DEVNULL
        if isinstance(effect, Exception):
            raise effect
        return effect

    monkeypatch.setattr(subprocess, "run", fake_run)
    (row,) = google_ultra.collect_google_ultra(user_home=tmp_path)
    assert row.status == "error"
    assert expected_fragment in (row.error or "")
    assert "supersecrettoken" not in (row.error or "")
    assert seen_env.get("PI_CODING_AGENT_DIR") == str(agent_dir)


def test_quota_collection_runs_omp_once_for_multi_account_and_applies_plan_override(monkeypatch, tmp_path):
    (tmp_path / ".omp" / "agent").mkdir(parents=True)
    monkeypatch.setattr(google_ultra, "find_omp_binary", lambda _h=None: "/fake/omp")
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr(external, "get_backup_root", lambda: tmp_path)
    external.set_plan("google-ai-ultra", "a@example.com", "Ultra Custom")

    calls = []
    payload = {
        "generatedAt": 1796920586609,
        "reports": [
            {
                "provider": "google-ai-ultra",
                "fetchedAt": 1796920586609,
                "limits": [{"id": "neon", "label": "Neon", "amount": {"remainingFraction": 0.9}, "status": "ok"}],
                "metadata": {"accountId": "101", "email": "a@example.com"},
            },
            {
                "provider": "google-ai-ultra",
                "fetchedAt": 1796920586609,
                "limits": [{"id": "neon", "label": "Neon", "amount": {"remainingFraction": 0.5}, "status": "ok"}],
                "metadata": {"accountId": "102", "email": "b@example.com"},
            },
        ],
        "accountsWithoutUsage": [],
        "disabledCredentials": [],
    }

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return _completed(stdout=json.dumps(payload))

    monkeypatch.setattr(subprocess, "run", fake_run)
    rows = quota.collect_quota(("google-ai-ultra",), root=tmp_path, refresh=True)
    assert len(calls) == 1
    assert [(r.account, r.plan, r.windows[0].remaining_pct) for r in rows] == [
        ("a@example.com", "Ultra Custom", 90.0),
        ("b@example.com", "Ultra", 50.0),
    ]
    assert quota.PROVIDER_TTL["google-ai-ultra"] == 120


def test_omp_coding_credential_fallback_for_kimi_and_zai(monkeypatch, tmp_path):
    spawned = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: spawned.append(a))
    monkeypatch.setattr(coding_credentials, "find_omp_binary", lambda _h=None: "/fake/omp")

    # Without ~/.omp/agent -> does not spawn
    assert coding_credentials.local_coding_credential("kimi-coding", tmp_path) == ("", "-", None)
    assert spawned == []

    # With empty ~/.omp/agent (no models.yml or agent.db) -> does not spawn
    agent_dir = tmp_path / ".omp" / "agent"
    agent_dir.mkdir(parents=True)
    assert coding_credentials.local_coding_credential("zai-glm", tmp_path) == ("", "-", None)
    assert spawned == []

    # With models.yml present -> spawns `omp token <provider>` isolated to agent_dir
    (agent_dir / "models.yml").write_text("providers: {}\n", encoding="utf-8")

    def fake_run(cmd, **kwargs):
        spawned.append((cmd, kwargs.get("env", {}).get("PI_CODING_AGENT_DIR")))
        if cmd[2] == "kimi-code":
            return _completed(stdout="synthetic-kimi-key\n")
        if cmd[2] == "zai":
            return _completed(stdout="synthetic-zai-key\n")
        return _completed(returncode=1)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert coding_credentials.local_coding_credential("kimi-coding", tmp_path) == ("synthetic-kimi-key", "omp", None)
    assert coding_credentials.local_coding_credential("zai-glm", tmp_path) == ("synthetic-zai-key", "omp", None)
    assert coding_credentials.local_coding_credential("opencode-go", tmp_path) == ("", "-", None)
    assert spawned == [
        (["/fake/omp", "token", "kimi-code"], str(agent_dir)),
        (["/fake/omp", "token", "zai"], str(agent_dir)),
    ]

    # CodexBar takes precedence over omp
    codexbar_cfg = tmp_path / ".config" / "codexbar" / "config.json"
    codexbar_cfg.parent.mkdir(parents=True)
    codexbar_cfg.write_text(json.dumps({"providers": [{"id": "zai", "apiKey": "codexbar-zai-key"}]}), encoding="utf-8")
    assert coding_credentials.local_coding_credential("zai-glm", tmp_path) == ("codexbar-zai-key", "CodexBar", None)


def test_doctor_offline_and_live_google_ultra(monkeypatch, tmp_path):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)

    # No ~/.omp/agent -> unconfigured, no subprocess
    spawned = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: spawned.append(a))
    (unconf,) = doctor.diagnose(("google-ai-ultra",), live=False, root=tmp_path)
    assert unconf.status == "unconfigured"
    assert "omp login google-ai-ultra" in (unconf.action or "")
    assert spawned == []

    # With ~/.omp/agent and offline `omp usage accounts --json`
    (tmp_path / ".omp" / "agent").mkdir(parents=True)
    monkeypatch.setattr(google_ultra, "find_omp_binary", lambda _h=None: "/fake/omp")

    def fake_run(cmd, **kwargs):
        assert cmd[1:3] == ["usage", "accounts"]
        return _completed(
            stdout=json.dumps(
                {"accounts": [{"provider": "google-ai-ultra", "identityKey": "account:10279999"}]}
            )
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    (offline,) = doctor.diagnose(("google-ai-ultra",), live=False, root=tmp_path)
    assert (offline.provider, offline.account, offline.source, offline.status) == (
        "google-ai-ultra",
        "10279999",
        "omp",
        "configured",
    )

    # With --live: matches offline accountId via login_ref
    monkeypatch.setattr(
        doctor,
        "collect_quota",
        lambda providers, **kwargs: [
            common.ProviderAccountQuota(
                "google-ai-ultra",
                "user@example.com",
                plan="AI Ultra",
                status="error",
                error="re-login needed (omp /login google-ai-ultra)",
                login_ref="10279999",
            )
        ],
    )
    (live_row,) = doctor.diagnose(("google-ai-ultra",), live=True, root=tmp_path)
    assert live_row.quota_status == "error"
    assert live_row.detail == "re-login needed (omp /login google-ai-ultra)"
    assert "omp login google-ai-ultra" in (live_row.action or "")


def test_external_watch_hides_unconfigured_and_renders_configured_and_omp_coding_plan(monkeypatch, tmp_path):
    monkeypatch.setattr(external, "get_backup_root", lambda: tmp_path)
    by_name = {s.name: s for s in external.BUILTIN}
    ultra = by_name["google-ai-ultra"]
    plans = by_name["plans"]

    # Unconfigured -> hidden
    monkeypatch.setattr(
        quota,
        "collect_quota",
        lambda providers, refresh=False: [common.ProviderAccountQuota(p, "-", status="unconfigured") for p in providers],
    )
    assert external.fetch(ultra, force=True) == []
    assert external.switch(ultra, "user@example.com") == (False, "google-ai-ultra is view-only")

    # Configured -> shown cleanly, and omp coding plan uses clean account name without "omp" suffix
    rows = [
        common.ProviderAccountQuota(
            "google-ai-ultra",
            "user@example.com",
            plan="Ultra",
            note="relogin 12-18 01:15 KST",
            windows=(common.QuotaWindow("Monthly", None, None, note="no Google meter yet"),),
            fetched_at=1796920586.0,
        ),
        common.ProviderAccountQuota(
            "kimi-coding",
            "omp",
            windows=(common.QuotaWindow("7d", 90.0),),
            fetched_at=1796920586.0,
        ),
    ]
    monkeypatch.setattr(quota, "collect_quota", lambda providers, refresh=False: [r for r in rows if r.provider in providers])
    (u_acc,) = external.fetch(ultra, force=True)
    assert (u_acc.account, u_acc.plan, u_acc.product, u_acc.note, u_acc.error, u_acc.switchable) == (
        "user@example.com",
        "Ultra",
        "Ultra",
        "relogin 12-18 01:15 KST",
        "",
        False,
    )
    assert [(w.name, w.used_pct, w.note) for w in u_acc.windows] == [("Monthly", None, "no Google meter yet")]

    from claude_swap.tui import widgets
    rendered = widgets.external_card_text(u_acc, 100, prefix=ultra.label).plain
    assert "⚠" not in rendered
    assert "Ultra Monthly" in rendered
    assert "no Google meter yet" in rendered
    assert "relogin 12-18 01:15 KST" in rendered
    (k_acc,) = external.fetch(plans, force=True)
    assert k_acc.account == "kimi-coding"
    assert [(w.name, w.used_pct) for w in k_acc.windows] == [("Kimi 7d", 10.0)]


def test_monthly_429_and_independent_account_cooldown(tmp_path):
    agent = tmp_path / "agent"
    agent.mkdir()
    db = sqlite3.connect(agent / "agent.db")
    db.executescript('''
        CREATE TABLE auth_credentials(id, provider, identity_key);
        CREATE TABLE auth_credential_blocks(credential_id, provider_key, block_scope, blocked_until_ms);
        INSERT INTO auth_credentials VALUES(1, 'google-ai-ultra', 'account:123');
        INSERT INTO auth_credential_blocks VALUES(1, 'google-ai-ultra:oauth', '', 1900000000000);
    ''')
    db.close()
    now = datetime.fromisoformat("2026-12-12T08:03:00+09:00")
    logs = tmp_path / "logs"
    logs.mkdir()
    path = logs / "omp.2026-12-12.42.log"
    event = dict(timestamp="2026-12-12T08:02:50+09:00", provider=google_ultra.PROVIDER,
                 message="agent turn ended with provider error", errorStatus=429, errorMessage="rate limited")
    path.write_text(json.dumps(event))
    os.utime(path, (now.timestamp(), now.timestamp()))
    assert google_ultra._monthly_denial(agent, now) is None
    event["errorMessage"] = "You've reached your monthly Google AI Ultra allowance in third-party apps."
    path.write_text(json.dumps(event))
    os.utime(path, (now.timestamp(), now.timestamp()))
    denial = google_ultra._monthly_denial(agent, now)
    assert denial and denial.minute == 2
    payload = {"accountsWithoutUsage": [
        {"provider": google_ultra.PROVIDER, "accountId": key} for key in ("123", "456")
    ]}
    a, b = google_ultra.parse_google_ultra_usage(
        payload, now=now, denial=denial, blocked=google_ultra._blocked_logins(agent, now),
    )
    assert a.status == "blocked" and b.status == "unknown"
    assert "third-party" in a.windows[0].note and b.windows[0].remaining_pct is None
    success = dict(event, timestamp=now.isoformat(), message="agent_end maintenance routing", stopReason="stop")
    path.write_text(json.dumps(event) + "\n" + json.dumps(success))
    os.utime(path, (now.timestamp(), now.timestamp()))
    assert google_ultra._monthly_denial(agent, now) is None

def test_watch_refreshes_both_legacy_google_caches_once(tmp_path, monkeypatch):
    monkeypatch.setattr(external, "get_backup_root", lambda: tmp_path)
    monkeypatch.setattr(quota, "home", lambda: tmp_path)
    source = next(s for s in external.BUILTIN if s.name == google_ultra.PROVIDER)
    now = quota.time.time()
    old = {"provider": source.name, "account": "user@example.com", "status": "ok",
           "windows": [{"name": "Monthly", "remaining_pct": None, "resets_at": None,
                        "note": "no Google meter yet"}]}
    quota.write_json(tmp_path / "quota_cache.json", {source.name: {"fetched_at": now, "rows": [old]}})
    external._write_store({}, source.name, {"at": now, "rows": [old]})
    calls = []

    def jobs(root):
        calls.append(root)
        return [lambda: common.ProviderAccountQuota(
            source.name, old["account"], status="blocked", error="OMP cooldown",
            windows=(common.QuotaWindow("Monthly", None, None, note="OMP third-party limit hit (429)"),),
        )]

    monkeypatch.setattr(quota, "google_ultra_jobs", jobs)
    assert not external.stored(source)
    for _ in range(2):
        assert "429" in external.fetch(source)[0].windows[0].note
        assert quota.collect_quota((source.name,))[0].status == "blocked"
    assert calls == [tmp_path]
