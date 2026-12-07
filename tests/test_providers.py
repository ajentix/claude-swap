"""Provider payloads, process isolation, native credential adapters and cache."""

from __future__ import annotations

import base64
import ctypes as ct
import io
import json
import sqlite3
import sys
import time
from datetime import datetime
from http.client import IncompleteRead
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from claude_swap import cli as main_cli
from claude_swap.providers import agy, agy_keyring, api, claude, codex, coding_credentials, common, quota


def jwt(**claims):
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


def codex_document(email):
    return {"auth_mode": "chatgpt", "tokens": {
        "account_id": "workspace", "id_token": jwt(email=email, sub=email),
        "access_token": f"access-{email}", "refresh_token": f"refresh-{email}",
    }}


def agy_document(email):
    return {"auth_method": "consumer", "id_token_email": email, "id_token": jwt(email=email),
            "token": {"access_token": "test-access", "refresh_token": "test-refresh",
                      "expiry": "2026-11-18T21:30:00Z"}}


def test_agy_reads_legacy_stash_and_switches_after_backing_up(monkeypatch, tmp_path):
    store = agy.AgyAccounts(tmp_path / ".cswap")
    active = store.parse(agy_document("first@example.com"))
    target = store.parse(agy_document("second@example.com"))
    common.write_json(Path.home() / ".nova/agy/legacy.json", target.data)
    monkeypatch.setattr(store, "read_active", lambda: active)

    def write_live(updated):
        assert common.read_json(store.directory / "first@example.com.json") == active.data
        assert updated == target

    monkeypatch.setattr(store, "write_active", write_live)
    assert [(row.label, row.active) for row in store.roster()[0]] == [
        ("second@example.com", False), ("first@example.com", True),
    ]
    assert store.switch("1") == "second@example.com"


def test_agy_rejects_conflicting_oauth_identity(tmp_path):
    data = agy_document("first@example.com")
    data["id_token_email"] = "second@example.com"
    with pytest.raises(common.ProviderError, match="conflicting email"):
        agy.AgyAccounts(tmp_path).parse(data)


def test_windows_credential_round_trip_preserves_metadata(monkeypatch):
    original_blob = b'{"old": true}'
    buffer = (ct.c_ubyte * len(original_blob)).from_buffer_copy(original_blob)
    entry = agy_keyring.Credential(Type=1, TargetName=agy_keyring.TARGET, Persist=3,
                                   CredentialBlobSize=len(buffer), CredentialBlob=buffer,
                                   UserName="existing-user")
    writes, frees = [], []

    def read(target, kind, flags, out):
        assert (target, kind, flags) == (agy_keyring.TARGET, 1, 0)
        ct.cast(out, ct.POINTER(ct.POINTER(agy_keyring.Credential)))[0] = ct.pointer(entry)
        return 1

    def write(ptr, flags):
        credential = ct.cast(ptr, ct.POINTER(agy_keyring.Credential)).contents
        writes.append((credential.UserName, credential.Persist, credential.TargetName,
                       ct.string_at(credential.CredentialBlob, credential.CredentialBlobSize)))
        return 1

    monkeypatch.setattr(agy_keyring, "_windows_api", lambda: SimpleNamespace(
        CredReadW=read, CredWriteW=write, CredFree=lambda entry: frees.append(bool(entry)),
    ))
    assert agy_keyring.windows_read() == original_blob
    agy_keyring.windows_write(b'{"updated": true}')
    assert writes == [("existing-user", 3, agy_keyring.TARGET, b'{"updated": true}')]
    assert frees == [True, True]


def test_agy_quota_is_scoped_and_uses_no_window_on_windows(monkeypatch, tmp_path):
    store = agy.AgyAccounts(tmp_path)
    login = store.parse(agy_document("first@example.com"))
    account = agy.Account("1", login.label, login, True)
    monkeypatch.setattr(agy.agy_keyring, "available_ram", lambda: agy.MIN_RAM)
    monkeypatch.setattr(agy.shutil, "which", lambda _: "agy")
    monkeypatch.setenv("OPENAI_API_KEY", "must-stay-out-of-child")
    staged_home = []

    def usage(executable, profile, env):
        assert profile != Path.home()
        assert env["HOME"] == env["USERPROFILE"] == str(profile)
        assert env["SSH_TTY"] == "cswap"
        assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
        assert "OPENAI_API_KEY" not in env
        assert common.read_json(profile / store.relative_auth) == login.data
        staged_home.append(profile)
        return {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
            {"name": "Gemini", "buckets": [{"window": "weekly", "remaining_fraction": .77,
                                           "reset_time": "2026-11-18T21:30:00Z"}]},
            {"name": "Claude and GPT", "buckets": [{"window": "5h", "disabled": True}]},
        ]}}}

    monkeypatch.setattr(agy, "_scoped_usage", usage)
    monkeypatch.setattr(store, "write_active", lambda _: pytest.fail("unexpected live write"))
    result = agy.agy_quota(store, account)
    assert result.status == "ok" and result.active
    assert [(item.name, item.remaining_pct, item.disabled) for item in result.windows] == [
        ("Gemini 7d", 77, False), ("Claude and GPT 5h", None, True),
    ]
    assert not staged_home[0].exists()
    monkeypatch.setattr(agy.agy_keyring, "available_ram", lambda: agy.MIN_RAM - 1)
    assert agy.agy_quota(store, account).status == "skipped"
    monkeypatch.setattr(common.sys, "platform", "win32")
    assert common.process_options() == {"creationflags": 0x08000000}


@pytest.mark.skipif(sys.platform == "win32", reason="uses a POSIX executable script")
def test_agy_authentication_message_kills_the_child(tmp_path):
    executable = tmp_path / "fake-agy"
    executable.write_text(f"#!{sys.executable}\nimport sys, time\n"
                          "sys.stderr.write('Authentication required\\n'); sys.stderr.flush()\n"
                          "time.sleep(25)\n", encoding="utf-8")
    executable.chmod(0o700)
    before = time.monotonic()
    with pytest.raises(common.ProviderError, match="re-login needed"):
        agy._scoped_usage(str(executable), tmp_path, common.child_environment())
    assert time.monotonic() - before < 5


def test_windows_auth_abort_uses_taskkill_tree_without_a_window(monkeypatch):
    calls = []
    monkeypatch.setattr(agy.subprocess, "run", lambda argv, **opts: calls.append((argv, opts)))
    monkeypatch.setattr(agy.sys, "platform", "win32")
    agy._kill_tree(SimpleNamespace(pid=27, poll=lambda: 1))
    [(args, options)] = calls
    assert args == ["taskkill", "/T", "/F", "/PID", "27"]
    assert options["creationflags"] == 0x08000000


def test_codex_add_switch_and_scoped_run(monkeypatch, tmp_path):
    store = codex.CodexAccounts(tmp_path)
    first, second = codex_document("first@example.com"), codex_document("second@example.com")
    common.write_json(store.active_path, first)
    assert store.add("personal") == "personal"
    common.write_json(store.active_path, second)
    assert store.switch("personal") == "personal"
    assert common.read_json(store.active_path) == first
    assert common.read_json(store.directory / "second@example.com.json") == second

    def run(command, *, env, **options):
        assert command == ["codex", "-c", 'cli_auth_credentials_store="file"', "--version"]
        profile = Path(env["CODEX_HOME"])
        assert common.read_json(profile / "auth.json") == second
        assert "OPENAI_API_KEY" not in env
        if sys.platform == "win32":
            assert options["creationflags"] == 0x08000000
        return CompletedProcess(command, 0)

    monkeypatch.setattr(codex.CodexAccounts, "command", "codex")
    monkeypatch.setattr("claude_swap.providers.accounts.shutil.which", lambda _: "codex")
    monkeypatch.setattr("claude_swap.providers.accounts.subprocess.run", run)
    assert store.run("second@example.com", ["--version"]) == 0
    assert common.read_json(store.active_path) == first


def test_codex_usage_http_and_redaction(monkeypatch, tmp_path):
    store = codex.CodexAccounts(tmp_path)
    login = store.parse(codex_document("first@example.com"))

    def get(url, headers):
        assert url == "https://chatgpt.com/backend-api/wham/usage"
        assert headers["ChatGPT-Account-Id"] == "workspace"
        return {"plan_type": login.secrets[0], "rate_limit": {
            "primary_window": {"used_percent": 34, "limit_window_seconds": 604800,
                               "reset_at": 1795060800},
        }}

    monkeypatch.setattr(codex, "get_usage", get)
    result = codex.codex_quota(codex.Account("1", login.label, login))
    assert result.plan == "<key>"
    assert [(item.name, item.remaining_pct) for item in result.windows] == [("7d", 66)]


@pytest.mark.parametrize("provider,response,windows", [
    ("kimi-coding", {"usages": {"limit_5h": {"used_ratio": .2}, "7d": {"used_ratio": .5}}},
     [("5h", 80), ("7d", 50)]),
    ("zai-glm", {"data": {"limits": [{"unit": 6, "number": 1, "percentage": 50},
                                      {"unit": 5, "percentage": 60}]}}, [("7d", 50), ("mo", 40)]),
    ("opencode-go", {"usage": {"rolling": {"percent": 45}, "weekly": {"percent": 63},
                               "monthly": {"percent": 25}}}, [("5h", 55), ("7d", 37), ("mo", 75)]),
])
def test_coding_plan_quota_parsing(monkeypatch, tmp_path, provider, response, windows):
    settings = tmp_path / "providers.toml"
    settings.write_text(f"[{provider}.personal]\napi_key_env = 'TEST_PROVIDER_KEY'\nsession = 'test-session'\n")
    monkeypatch.setenv("TEST_PROVIDER_KEY", "test-key")

    def get(url, headers):
        if provider == "zai-glm" and url == api.ZAI_SUBSCRIPTIONS_URL:
            assert headers["Authorization"] == "test-key"
            return {"data": []}
        if provider == "zai-glm" and url == api.ZAI_CREDITS_URL:
            assert headers["Authorization"] == "Bearer test-key"
            return {"code": 200, "success": True, "data": {"fiveHourResets": [], "weekResets": []}}
        assert url == api.CODING_ENDPOINTS[provider][0]
        assert headers["Authorization"] == ("test-key" if provider == "zai-glm" else "Bearer test-key")
        if provider == "opencode-go":
            assert headers["x-opencode-session"] == "test-session"
        return response

    monkeypatch.setattr(api, "get_usage", get)
    job, = api.coding_plan_jobs(tmp_path, provider)
    row = job()
    assert row.account == "personal" and row.status == "ok"
    assert [(item.name, item.remaining_pct) for item in row.windows] == windows


def test_existing_codexbar_key_yields_to_explicit_configuration(monkeypatch, tmp_path):
    config = Path.home() / ".config/codexbar/config.json"
    common.write_json(config, {"providers": [{"id": "zai", "apiKey": "codexbar-test-key", "enabled": True}]})
    original = config.read_bytes()
    for name in api.CODING_ENDPOINTS["zai-glm"][1]:
        monkeypatch.delenv(name, raising=False)

    requests = []

    def get(url, headers):
        requests.append((url, headers["Authorization"]))
        return {"data": {"limits": [{"unit": 3, "percentage": 20}]}}

    monkeypatch.setattr(api, "get_usage", get)
    job, = api.coding_plan_jobs(tmp_path, "zai-glm")
    assert job().account == "CodexBar"
    monkeypatch.setenv("ZAI_CODING_PLAN_API_KEY", "explicit-test-key")
    job, = api.coding_plan_jobs(tmp_path, "zai-glm")
    assert job().account == "default"
    (tmp_path / "providers.toml").write_text('[zai-glm.personal]\napi_key = "toml-test-key"\n')
    job, = api.coding_plan_jobs(tmp_path, "zai-glm")
    assert job().account == "personal"
    url = api.CODING_ENDPOINTS["zai-glm"][0]
    assert [r for r in requests if r[0] == url] == [(url, key) for key in ("codexbar-test-key", "explicit-test-key", "toml-test-key")]
    assert config.read_bytes() == original


def test_kimi_cli_credentials_use_only_the_official_regional_host(monkeypatch, tmp_path):
    monkeypatch.delenv("KIMI_CODE_HOME", raising=False)
    config = tmp_path / ".kimi-code/config.toml"
    config.parent.mkdir()
    config.write_text('[providers."managed:kimi-code"]\nbase_url = "https://api.kimi.ai/coding/v1"\napi_key = "test-key"\n')
    assert coding_credentials.local_coding_credential("kimi-coding", tmp_path) == (
        "test-key", "Kimi CLI", "https://api.kimi.ai/coding/v1/usages",
    )
    config.write_text('[providers."managed:kimi-code"]\nbase_url = "https://api.kimi.ai.example.org/coding"\napi_key = "test-key"\n')
    assert coding_credentials.local_coding_credential("kimi-coding", tmp_path) == ("", "-", None)


def test_opencode_go_legacy_auth_and_unconfigured_row(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.delenv("OPENCODE_DB", raising=False)
    for name in api.CODING_ENDPOINTS["opencode-go"][1]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(api, "get_usage", lambda *_: pytest.fail("unexpected request without a Go credential"))
    auth = tmp_path / "opencode/auth.json"
    common.write_json(auth, {"opencode": {"type": "api", "key": "legacy-zen-test-key"}})
    job, = api.coding_plan_jobs(tmp_path, "opencode-go")
    assert job().status == "unconfigured"
    common.write_json(auth, {"opencode-go": {"type": "api", "key": "legacy-go-test-key"}})

    def get(url, headers):
        assert url == "https://opencode.ai/zen/go/v1/usage"
        assert headers["Authorization"] == "Bearer legacy-go-test-key"
        return {"usage": {"rolling": {"status": "rate-limited", "percent": 80},
                          "weekly": {"percent": 10}, "monthly": {"percent": 20}}}

    monkeypatch.setattr(api, "get_usage", get)
    job, = api.coding_plan_jobs(tmp_path, "opencode-go")
    row = job()
    assert row.status == "ok" and row.account == "OpenCode"
    assert [w.remaining_pct for w in row.windows] == [0, 90, 80]


def test_opencode_go_current_database_selects_the_active_go_login(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.delenv("OPENCODE_DB", raising=False)
    directory = tmp_path / "opencode"
    directory.mkdir()
    database = directory / "opencode.db"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE credential (integration_id TEXT, active INTEGER, value TEXT)")
        db.executemany("INSERT INTO credential VALUES (?, ?, ?)", [
            ("opencode", 1, json.dumps({"type": "key", "key": "generic-test-key"})),
            ("opencode-go", 0, json.dumps({"type": "key", "key": "inactive-test-key"})),
            ("opencode-go", 1, json.dumps({"type": "oauth", "access": "fresh-test-token",
                                          "expires": int(time.time() * 1000) + 60000})),
        ])
    original = database.read_bytes()
    assert coding_credentials.local_coding_credential("opencode-go", tmp_path) == (
        "fresh-test-token", "OpenCode", None,
    )
    assert database.read_bytes() == original
    with sqlite3.connect(database) as db:
        db.execute("UPDATE credential SET active = 1 WHERE integration_id = 'opencode-go'")
    with pytest.raises(common.ProviderError, match="Multiple active OpenCode credentials"):
        coding_credentials.local_coding_credential("opencode-go", tmp_path)


def test_http_denial_does_not_expose_body_or_headers(monkeypatch):
    def fail(request, timeout):
        assert request.get_method() == "GET"
        raise HTTPError(request.full_url, 403, "secret-from-reason", {}, io.BytesIO(b"secret-from-body"))

    monkeypatch.setattr(api, "build_opener", lambda *_: SimpleNamespace(open=fail))
    with pytest.raises(common.ProviderError, match=r"^HTTP 403: access denied or subscription unavailable$"):
        api.get_usage(api.CODING_ENDPOINTS["opencode-go"][0], {"Authorization": "secret-from-header"})


def test_opencode_entitlement_error_has_a_fixed_message(monkeypatch):
    def fail(request, timeout):
        body = io.BytesIO(b'{"error":{"type":"EntitlementError","message":"secret-from-body"}}')
        raise HTTPError(request.full_url, 403, "Forbidden", {}, body)

    monkeypatch.setattr(api, "build_opener", lambda *_: SimpleNamespace(open=fail))
    with pytest.raises(common.ProviderError, match=r"^HTTP 403: OpenCode Go subscription required$"):
        api.get_usage(api.CODING_ENDPOINTS["opencode-go"][0], {"Authorization": "secret-from-header"})


def test_claude_uses_only_usage_endpoint_and_ignores_header_probe_data(monkeypatch):
    creds = json.dumps({"claudeAiOauth": {"accessToken": "test-token", "refreshToken": "test-refresh"}})
    row = common.ProviderAccountQuota("claude", "one@example.com")

    def get(url, headers):
        assert url == "https://api.anthropic.com/api/oauth/usage?cedar_ember=1"
        assert headers["Authorization"] == "Bearer test-token"
        return {"five_hour": {"utilization": 11}, "limits": [
            {"scope": {"model": {"display_name": "Fable"}}, "percent": 43},
        ]}

    monkeypatch.setattr(claude, "get_usage", get)
    result = claude._claude_row(row, creds, {})
    assert [(item.name, item.remaining_pct) for item in result.windows] == [("5h", 89), ("Fable 7d", 57)]

    def fail(*_):
        raise common.ProviderError("HTTP 429")

    monkeypatch.setattr(claude, "get_usage", fail)
    previous = {"source": claude.oauth.USAGE_SOURCE_HEADERS, "five_hour": {"pct": 2}}
    result = claude._claude_row(row, creds, previous)
    assert result.status == "error" and not result.windows


def test_quota_cache_filters_refreshes_and_invalidates_per_provider(monkeypatch, tmp_path):
    calls = []

    def jobs(provider, root, switcher):
        calls.append(provider)
        return [lambda: common.ProviderAccountQuota(provider, "personal", windows=(common.window("5h", 72),))]

    monkeypatch.setattr(quota, "_jobs", jobs)
    first = quota.collect_quota(("agy", "codex", "agy"), root=tmp_path)
    assert [row.provider for row in first] == ["agy", "codex"]
    assert sorted(calls) == ["agy", "codex"]
    assert quota.collect_quota(("agy",), root=tmp_path) == first[:1]
    assert len(calls) == 2
    quota.collect_quota(("agy",), root=tmp_path, refresh=True)
    quota.invalidate_quota("codex", tmp_path)
    quota.collect_quota(("agy", "codex"), root=tmp_path)
    assert calls[2:] == ["agy", "codex"]


def test_quota_cache_shared_between_readers_and_honors_retry_after(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    entered, release = Event(), Event()
    calls = []
    retry = time.time() + 600

    def measure():
        calls.append("read")
        entered.set()
        assert release.wait(5)
        return common.ProviderAccountQuota("codex", "one", status="error", retry_at=retry, http_status=429)

    monkeypatch.setattr(quota, "_jobs", lambda *_args, **_kwargs: [measure])
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(quota.collect_quota, ("codex",), refresh=True, root=tmp_path)
        assert entered.wait(5)
        second = quota.collect_quota(("codex",), refresh=True, root=tmp_path)
        assert second[0].status == "pending"
        release.set()
        assert first.result(timeout=5)[0].http_status == 429
    cached, = quota.collect_quota(("codex",), refresh=True, root=tmp_path)
    assert cached.retry_at == retry and calls == ["read"]


def test_http_retry_after_accepts_a_duration_and_a_date():
    assert api.retry_at("14", now=1) == 15
    assert api.retry_at("Thu, 01 Jan 1970 00:01:00 GMT", now=1) == 60
    assert api.retry_at("inf", now=1) is None


def test_invalidation_keeps_pending_read_and_provider_backoff(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    entered, release = Event(), Event()
    calls = []
    retry = time.time() + 600

    def measure():
        calls.append("read")
        entered.set()
        assert release.wait(3)
        return common.ProviderAccountQuota("codex", "old", status="error", retry_at=retry, http_status=429)

    monkeypatch.setattr(quota, "_jobs", lambda *_args, **_kwargs: [measure])
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(quota.collect_quota, ("codex",), refresh=True, root=tmp_path)
        try:
            assert entered.wait(3)
            quota.invalidate_quota("codex", tmp_path)
            pending, = quota.collect_quota(("codex",), refresh=True, root=tmp_path)
            assert (pending.account, pending.status) == ("-", "pending")
        finally:
            release.set()
        first.result(timeout=3)
    deferred, = quota.collect_quota(("codex",), refresh=True, root=tmp_path)
    assert (deferred.account, deferred.status, deferred.retry_at) == ("-", "backoff", retry)
    assert calls == ["read"]


def test_response_truncation_uses_the_same_safe_error_as_other_network_errors(monkeypatch):
    from contextlib import nullcontext

    def broken(_):
        raise IncompleteRead(b"private-response-fragment")

    monkeypatch.setattr(api, "build_opener", lambda *_: SimpleNamespace(
        open=lambda *_, **__: nullcontext(SimpleNamespace(read=broken)),
    ))
    with pytest.raises(common.ProviderError, match="endpoint unavailable") as error:
        api.post_reset(api.ZAI_CREDITS_URL, {"Authorization": "private-credential"}, {})
    assert "private" not in str(error.value)


@pytest.mark.parametrize("blocked_endpoint", [api.ZAI_SUBSCRIPTIONS_URL, api.ZAI_CREDITS_URL])
def test_zai_auxiliary_rate_limit_preserves_main_quota(monkeypatch, blocked_endpoint):
    deadline = time.time() + 90
    calls = []

    def get(url, headers):
        calls.append(url)
        if url == blocked_endpoint:
            raise common.ProviderError("HTTP 429: rate limited", status_code=429, retry_after=deadline)
        return {"data": {"limits": [{"unit": 3, "percentage": 50}]}}

    monkeypatch.setattr(api, "get_usage", get)
    url = api.CODING_ENDPOINTS["zai-glm"][0]
    row = api._coding_plan_row("zai-glm", "personal", url, {"api_key": "test-key"})
    assert row.status == "ok" and row.windows[0].remaining_pct == 50
    assert row.retry_at == deadline
    assert calls[-1] == blocked_endpoint


def test_reset_clock_uses_korea_date():
    now = datetime.fromisoformat("2026-11-19T00:01:00+09:00")
    assert common.reset_clock("2026-11-18T15:30:00+00:00", now) == "00:30"
    assert common.reset_clock("2026-11-19T15:30:00+00:00", now) == "11-20 00:30"


def test_legacy_list_keeps_accounts_contract(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["cswap", "list", "--json"])
    monkeypatch.setattr(main_cli, "_use_native_tls", lambda: None)
    main_cli.main()
    payload = json.loads(capsys.readouterr().out)
    assert payload["schemaVersion"] == 1
    assert payload["accounts"] == []
    assert "activeAccountNumber" in payload


def test_zai_plan_is_the_subscription_product_name(monkeypatch, tmp_path):
    (tmp_path / "providers.toml").write_text("[zai-glm.personal]\napi_key_env = 'TEST_PROVIDER_KEY'\n")
    monkeypatch.setenv("TEST_PROVIDER_KEY", "test-key")

    def get(url, headers):
        if url == api.ZAI_SUBSCRIPTIONS_URL:
            return {"data": [{"productName": "GLM Coding Pro", "valid": "true"}]}
        return {"data": {"level": "pro", "limits": [{"unit": 3, "number": 5, "percentage": 10}]}}

    monkeypatch.setattr(api, "get_usage", get)
    job, = api.coding_plan_jobs(tmp_path, "zai-glm")
    assert job().plan == "GLM Coding Pro"


class TestAgyPin:
    def _store(self, monkeypatch, tmp_path, *emails):
        store = agy.AgyAccounts(tmp_path / ".cswap")
        logins = {email: store.parse(agy_document(email)) for email in emails}
        for email, login in logins.items():
            common.write_json(store.directory / f"{email}.json", login.data)
        live = {"login": logins[emails[0]]}
        monkeypatch.setattr(store, "read_active", lambda: live["login"])
        monkeypatch.setattr(store, "write_active", lambda login: live.update(login=login))
        return store, logins, live

    def test_switch_pins_and_a_written_back_login_is_replaced(self, monkeypatch, tmp_path):
        store, logins, live = self._store(monkeypatch, tmp_path, "old@example.com", "new@example.com")
        store.switch("new@example.com")
        assert store.hold_pin() is None
        refreshed = store.parse({**agy_document("old@example.com"),
                                 "token": {"access_token": "refreshed", "refresh_token": "test-refresh"}})
        live["login"] = refreshed  # an agy started on the old login refreshed its token
        message = store.hold_pin()
        assert "wrote old@example.com back" in message and "restored new@example.com" in message
        assert live["login"].identity == logins["new@example.com"].identity
        saved = common.read_json(store.directory / "old@example.com.json")
        assert saved["token"]["access_token"] == "refreshed"  # the fresh token is kept
        assert [a.label for a in store.roster()[0]] == ["new@example.com", "old@example.com"]

    def test_a_new_sign_in_releases_the_pin(self, monkeypatch, tmp_path):
        store, logins, live = self._store(monkeypatch, tmp_path, "old@example.com", "new@example.com")
        store.switch("new@example.com")
        live["login"] = store.parse(agy_document("third@example.com"))
        assert store.hold_pin() is None
        assert live["login"].label == "third@example.com"
        assert not (store.directory / agy.PIN_NAME).exists()


def test_agy_quota_reads_http_while_the_token_is_valid(monkeypatch, tmp_path):
    store = agy.AgyAccounts(tmp_path)
    document = agy_document("first@example.com")
    document["token"]["expiry"] = "2099-01-01T00:00:00Z"
    login = store.parse(document)
    account = SimpleNamespace(label="first@example.com", number="1", active=True, login=login)
    calls = []

    def post(method, body, access):
        calls.append((method, body.get("project"), access))
        if method == "loadCodeAssist":
            return {"cloudaicompanionProject": "aicode-consumers"}
        return {"groups": [{"displayName": "Gemini Models", "buckets": [
            {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 0.25, "resetTime": "2099-01-01T05:00:00Z"},
            {"bucketId": "gemini-weekly", "window": "weekly", "remainingFraction": 0.5}]}]}

    monkeypatch.setattr(agy, "_post", post)
    monkeypatch.setattr(agy.shutil, "which", lambda _name: pytest.fail("the agy CLI must not start"))
    row = agy.agy_quota(store, account)
    assert row.status == "ok" and [(w.name, w.remaining_pct) for w in row.windows] == [("Gemini 5h", 25.0), ("Gemini 7d", 50.0)]
    assert calls[1] == ("retrieveUserQuotaSummary", "aicode-consumers", "test-access")


def test_agy_quota_asks_the_cli_when_http_refuses_the_token(monkeypatch, tmp_path):
    import urllib.error

    store = agy.AgyAccounts(tmp_path)
    document = agy_document("first@example.com")
    document["token"]["expiry"] = "2099-01-01T00:00:00Z"
    account = SimpleNamespace(label="first@example.com", number="1", active=True, login=store.parse(document))

    def refuse(method, body, access):
        raise urllib.error.HTTPError("u", 401, "no", {}, None)

    monkeypatch.setattr(agy, "_post", refuse)
    monkeypatch.setattr(agy.shutil, "which", lambda _name: None)
    monkeypatch.setattr(agy.agy_keyring, "available_ram", lambda: None)
    row = agy.agy_quota(store, account)
    assert row.status == "error" and row.error == "agy CLI is not installed"  # it went on to the CLI


def test_agy_sessions_take_the_account_installed_before_they_started(monkeypatch, tmp_path):
    from claude_swap.tui.dashboard import agy_sessions_note

    store = agy.AgyAccounts(tmp_path)
    for email in ("a@example.com", "b@example.com"):
        common.write_json(store.directory / f"{email}.json", store.parse(agy_document(email)).data)
    monkeypatch.setattr(store, "read_active", lambda: None)
    common.write_json(store.directory / agy.PIN_NAME, {"identity": "b@example.com", "at": 300,
                                                         "history": [[100, "a@example.com"], [300, "b@example.com"]]})
    monkeypatch.setattr(agy.agy_keyring, "agy_processes", lambda: [(1, 400), (2, 50), (3, 200)])
    sessions = store.sessions()
    assert sessions == [(None, 50), ("a@example.com", 200), ("b@example.com", 400)]
    note = agy_sessions_note(sessions)
    assert note.startswith("3 agy running: 1 on a@example.com, 1 on b@example.com, 1 from before cswap's record")
    assert agy_sessions_note([]) == ""


class TestAgyPinOrder:
    def test_the_pin_names_the_target_before_the_keyring_changes(self, monkeypatch, tmp_path):
        store = agy.AgyAccounts(tmp_path / ".cswap")
        logins = {email: store.parse(agy_document(email)) for email in ("old@example.com", "new@example.com")}
        for email, login in logins.items():
            common.write_json(store.directory / f"{email}.json", login.data)
        live = {"login": logins["old@example.com"]}
        seen = []

        def write_live(login):
            seen.append(common.read_json(store.directory / agy.PIN_NAME)["identity"])
            live["login"] = login

        monkeypatch.setattr(store, "read_active", lambda: live["login"])
        monkeypatch.setattr(store, "write_active", write_live)
        store.switch("new@example.com")
        assert seen == ["new@example.com"]  # a hold_pin() in between would only push toward the choice
        assert store.hold_pin() is None

    def test_a_failed_switch_puts_the_previous_pin_back(self, monkeypatch, tmp_path):
        store = agy.AgyAccounts(tmp_path / ".cswap")
        logins = {email: store.parse(agy_document(email)) for email in ("old@example.com", "new@example.com")}
        for email, login in logins.items():
            common.write_json(store.directory / f"{email}.json", login.data)
        monkeypatch.setattr(store, "read_active", lambda: logins["old@example.com"])
        common.write_json(store.directory / agy.PIN_NAME, {"identity": "old@example.com", "at": 1})

        def refuse(_login):
            raise agy.ProviderError("Cannot write Antigravity to Windows Credential Manager")

        monkeypatch.setattr(store, "write_active", refuse)
        with pytest.raises(agy.ProviderError):
            store.switch("new@example.com")
        assert common.read_json(store.directory / agy.PIN_NAME) == {"identity": "old@example.com", "at": 1}

    def test_repeated_hold_pin_restores_do_not_duplicate_history(self, monkeypatch, tmp_path):
        store = agy.AgyAccounts(tmp_path / ".cswap")
        logins = {email: store.parse(agy_document(email)) for email in ("old@example.com", "new@example.com")}
        for email, login in logins.items():
            common.write_json(store.directory / f"{email}.json", login.data)
        live = {"login": logins["old@example.com"]}
        monkeypatch.setattr(store, "read_active", lambda: live["login"])
        monkeypatch.setattr(store, "write_active", lambda login: live.update(login=login))
        store.switch("new@example.com")
        first_pin = common.read_json(store.directory / agy.PIN_NAME)
        assert [ident for _, ident in first_pin["history"]] == ["new@example.com"]
        for _ in range(5):
            live["login"] = logins["old@example.com"]
            assert store.hold_pin() is not None
        after_pin = common.read_json(store.directory / agy.PIN_NAME)
        assert after_pin["history"] == first_pin["history"]
        store.switch("old@example.com")
        final_pin = common.read_json(store.directory / agy.PIN_NAME)
        assert [ident for _, ident in final_pin["history"]] == ["new@example.com", "old@example.com"]

    def test_stale_expected_active_never_touches_the_pin(self, monkeypatch, tmp_path):
        store = agy.AgyAccounts(tmp_path / ".cswap")
        logins = {email: store.parse(agy_document(email)) for email in ("a@example.com", "b@example.com")}
        for email, login in logins.items():
            common.write_json(store.directory / f"{email}.json", login.data)
        monkeypatch.setattr(store, "read_active", lambda: logins["b@example.com"])
        common.write_json(store.directory / agy.PIN_NAME, {"identity": "b@example.com", "at": 42})
        with pytest.raises(agy.ProviderError, match="active login changed"):
            store.switch("a@example.com", expected_active="a@example.com")
        assert common.read_json(store.directory / agy.PIN_NAME) == {"identity": "b@example.com", "at": 42}


def test_agy_unused_window_has_no_reset():
    data = {"command": {"name": "usage", "data": {"groups": [{"displayName": "Gemini Models", "buckets": [
        {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 1, "resetTime": "2099-01-01T05:00:00Z"},
        {"bucketId": "gemini-weekly", "window": "weekly", "remainingFraction": 0.99, "resetTime": "2099-01-07T00:00:00Z"}]}]}}}
    five, week = agy.parse_agy(data)
    assert (five.remaining_pct, five.resets_at) == (100.0, None)
    assert week.resets_at is not None


def test_agy_quota_reads_plan_from_paid_or_current_tier(monkeypatch, tmp_path):
    store = agy.AgyAccounts(tmp_path)
    document = agy_document("first@example.com")
    document["token"]["expiry"] = "2099-01-01T00:00:00Z"
    account = SimpleNamespace(label="first@example.com", number="1", active=True, login=store.parse(document))

    def make_post(assist):
        def post(method, body, access):
            if method == "loadCodeAssist":
                return assist
            return {"groups": [{"displayName": "Gemini Models", "buckets": [
                {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 0.5}]}]}
        return post

    monkeypatch.setattr(agy, "_post", make_post({"paidTier": {"id": "g1-ultra-tier", "name": "Google AI Ultra"}}))
    assert agy.agy_quota(store, account).plan == "Ultra"
    monkeypatch.setattr(agy, "_post", make_post({"currentTier": {"id": "g1-pro-tier"}}))
    assert agy.agy_quota(store, account).plan == "Pro"
    monkeypatch.setattr(agy, "_post", make_post({"paidTier": {"id": "custom", "name": "test-access"}}))
    assert agy.agy_quota(store, account).plan == "<key>"


def test_agy_quota_preserves_refreshed_active_token_only_when_unchanged(monkeypatch, tmp_path):
    store = agy.AgyAccounts(tmp_path)
    original = store.parse(agy_document("first@example.com"))
    path = store.directory / "first@example.com.json"
    common.write_json(path, original.data)
    account = agy.Account("1", original.label, original, True, path)
    live = {"login": original}
    writes = []
    monkeypatch.setattr(store, "read_active", lambda: live["login"])
    monkeypatch.setattr(store, "write_active", lambda login: (writes.append(login), live.update(login=login)))
    monkeypatch.setattr(agy.agy_keyring, "available_ram", lambda: None)
    monkeypatch.setattr(agy.shutil, "which", lambda _: "agy")

    def renew(_exe, profile, _env):
        updated = {**original.data, "token": {**original.data["token"], "access_token": "renewed-access"}}
        common.write_json(profile / store.relative_auth, updated)
        return {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
            {"name": "Gemini", "buckets": [{"window": "5h", "remaining_fraction": 0.8}]}]}}}

    monkeypatch.setattr(agy, "_scoped_usage", renew)
    assert agy.agy_quota(store, account).status == "ok"
    assert len(writes) == 1 and live["login"].data["token"]["access_token"] == "renewed-access"
    assert common.read_json(path)["token"]["access_token"] == "renewed-access"

    # When the live keyring already moved ahead, the stale account refresh does not overwrite it.
    assert agy.agy_quota(store, account).status == "ok"
    assert len(writes) == 1


def test_agy_held_inactive_account_skips_cli_fallback(monkeypatch, tmp_path):
    from claude_swap.providers.codex_policy import set_policy

    store = agy.AgyAccounts(tmp_path)
    login = store.parse(agy_document("held@example.com"))
    set_policy(tmp_path, login.identity, held=True, provider="agy")
    monkeypatch.setattr(agy.shutil, "which", lambda _: pytest.fail("held inactive account must not spawn agy"))
    row = agy.agy_quota(store, agy.Account("2", login.label, login, active=False))
    assert row.status == "skipped" and "held" in (row.error or "").lower()


def test_agy_scoped_usage_prefers_usage_subcommand_and_falls_back_only_when_unknown(monkeypatch, tmp_path):
    seen = []
    payload = b'{"status":"SUCCESS","command":{"name":"usage","data":{"groups":[]}}}'

    def fake_run(_exe, args, _home, _env):
        seen.append(args)
        if args == ["usage", "--json"]:
            return b"", b"error: unknown command 'usage'", 1
        return payload, b"", 0

    monkeypatch.setattr(agy, "_run_usage_command", fake_run)
    assert agy._scoped_usage("agy", tmp_path, {})["status"] == "SUCCESS"
    assert seen == [["usage", "--json"], ["-p", "/usage", "--output-format", "json"]]

    seen.clear()
    monkeypatch.setattr(agy, "_run_usage_command", lambda _e, args, _h, _env: (seen.append(args) or (b"", b"network error", 1)))
    with pytest.raises(common.ProviderError, match="usage command failed"):
        agy._scoped_usage("agy", tmp_path, {})
    assert seen == [["usage", "--json"]]


def test_agy_default_cache_ttl_is_300s_while_codex_stays_60s(monkeypatch, tmp_path):
    now = [1000.0]
    calls = []
    monkeypatch.setattr(quota.time, "time", lambda: now[0])

    def jobs(provider, root, switcher):
        calls.append(provider)
        return [lambda: common.ProviderAccountQuota(provider, "one", windows=(common.window("5h", 80),))]

    monkeypatch.setattr(quota, "_jobs", jobs)
    quota.collect_quota(("agy", "codex"), root=tmp_path)
    assert sorted(calls) == ["agy", "codex"]
    calls.clear()
    now[0] += 120.0  # past 60s default, still inside agy's 300s TTL
    quota.collect_quota(("agy", "codex"), root=tmp_path)
    assert calls == ["codex"]
    calls.clear()
    quota.collect_quota(("agy",), root=tmp_path, max_age=60)  # explicit override still wins
    assert calls == ["agy"]
    calls.clear()
    now[0] += 301.0
    quota.collect_quota(("agy",), root=tmp_path)
    assert calls == ["agy"]


def test_agy_http_429_and_5xx_set_retry_at_and_status(monkeypatch, tmp_path):
    store = agy.AgyAccounts(tmp_path)
    document = agy_document("first@example.com")
    document["token"]["expiry"] = "2099-01-01T00:00:00Z"
    account = SimpleNamespace(label="first@example.com", number="1", active=True, login=store.parse(document))

    def fail_429_header(*_args):
        raise HTTPError("u", 429, "limit", {"Retry-After": "90"}, None)

    monkeypatch.setattr(agy, "_post", fail_429_header)
    before = time.time()
    row = agy.agy_quota(store, account)
    assert row.status == "error" and row.http_status == 429
    assert before + 85 <= (row.retry_at or 0) <= before + 100

    monkeypatch.setattr(agy, "_post", lambda *_args: (_ for _ in ()).throw(HTTPError("u", 429, "limit", {}, None)))
    before = time.time()
    row = agy.agy_quota(store, account)
    assert row.http_status == 429 and (row.retry_at or 0) >= before + agy.BACKOFF_429_S - 5

    monkeypatch.setattr(agy, "_post", lambda *_args: (_ for _ in ()).throw(HTTPError("u", 503, "down", {}, None)))
    before = time.time()
    row = agy.agy_quota(store, account)
    assert row.http_status == 503 and (row.retry_at or 0) >= before + agy.BACKOFF_5XX_S - 5
