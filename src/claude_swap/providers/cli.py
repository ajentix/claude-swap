from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from dataclasses import asdict

from claude_swap import external
from claude_swap.exceptions import LockError
from claude_swap.models import ACCOUNT_THRESHOLD_MAX, ACCOUNT_THRESHOLD_MIN

from .account_meta import load_meta
from .codex_policy import NAMES, Policy, load_families, load_policies, set_families, set_policy
from .common import ProviderError, home
from .doctor import diagnose, print_doctor_rows
from .quota import PROVIDERS, SWITCHERS, collect_quota, invalidate_quota, quota_payload
from .reset import OUTCOMES, RESET_PROVIDERS, prepare_reset, redeem_reset, reset_options
from .transfer import export_provider_accounts, import_provider_accounts
from .view import print_provider_list, print_provider_status, print_quota_rows


def _provider_metadata(root) -> dict[str, tuple[dict[str, str], dict[str, Policy]]]:
    meta: dict[str, tuple[dict[str, str], dict[str, Policy]]] = {}
    for name in SWITCHERS:
        try:
            aliases = load_meta(root / name).aliases
        except ProviderError:
            aliases = {}
        try:
            policies = load_policies(root, name)
        except ProviderError:
            policies = {}
        meta[name] = (aliases, policies)
    return meta


def quota_command(argv: list[str], prog: str) -> None:
    parser = argparse.ArgumentParser(prog=f"{prog} quota", description="Show remaining subscription quotas")
    parser.add_argument("--provider", action="append", choices=PROVIDERS)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args(argv)
    rows = collect_quota(args.provider or PROVIDERS, refresh=args.refresh)
    print_quota_rows(rows, args.json, metadata=_provider_metadata(home()))


def reset_command(argv: list[str], prog: str) -> int:
    parser = argparse.ArgumentParser(prog=f"{prog} reset", description="Use one subscription reset credit")
    parser.add_argument("provider", choices=PROVIDERS)
    parser.add_argument("account", help="Account number, alias, email or name from cswap quota")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--retry", action="store_true", help="Retry the same pending reset request")
    mode.add_argument("--list", action="store_true", help="List credits, their scope, and pending requests")
    mode.add_argument("--credit", type=int, help="Use the numbered credit from --list")
    parser.add_argument("--yes", action="store_true", help="Confirm the reset without a prompt")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.credit is not None and args.credit < 1:
        parser.error("--credit must be positive")
    if args.provider not in RESET_PROVIDERS:
        message = "This provider has scheduled quota renewal. Reset credit redemption is unavailable in cswap"
        print(
            json.dumps({"provider": args.provider, "status": "unsupported", "message": message})
            if args.json
            else message
        )
        return 1
    if not args.list and not args.yes and not sys.stdin.isatty():
        parser.error("Use --yes to explicitly confirm in non-interactive sessions")
    try:
        if args.list:
            options = reset_options(args.provider, args.account)
            credits = [
                {
                    "number": i,
                    "label": offer.label,
                    "windows": offer.windows,
                    "expires_at": offer.expires_at,
                    "remaining": offer.remaining,
                    "usable": offer.usable,
                }
                for i, offer in enumerate(options.offers, 1)
            ]
            if args.json:
                print(
                    json.dumps({
                        "provider": args.provider,
                        "account": options.target.label,
                        "inventory": asdict(options.credits) if options.credits else None,
                        "pending": options.pending_state,
                        "can_retry": bool(options.pending and options.pending_state == "unknown"),
                        "credits": credits,
                        "message": options.warning,
                    })
                )
            else:
                if options.pending_state:
                    print(f"Pending reset ({options.pending_state}). {options.warning or 'Use --retry when ready.'}")
                elif options.credits is None:
                    print("Reset credit availability was not reported")
                else:
                    print(f"{options.credits.available_count} reset credit(s) held")
                for item in credits:
                    windows = ", ".join(item["windows"]) or "Unspecified"
                    print(
                        f'{item["number"]}  {windows}  {item["expires_at"] or "-"}  '
                        f'{item["remaining"]} left  {"usable" if item["usable"] else "held"}'
                    )
            return 0
        intent = prepare_reset(args.provider, args.account, retry=args.retry, credit=args.credit)
        if not args.yes:
            print(f"{intent.prompt()} [y/N] ", end="", file=sys.stderr, flush=True)
            if input().strip().casefold() not in ("y", "yes"):
                print(json.dumps({"status": "cancelled"}) if args.json else "Reset cancelled")
                return 1
        outcome = redeem_reset(intent)
        message = OUTCOMES[outcome]
    except (EOFError, KeyboardInterrupt):
        outcome, message = "interrupted", "Interrupted. Check quota before trying again"
    except (ProviderError, LockError, OSError, ValueError) as exc:
        outcome = "error"
        message = str(exc) if isinstance(exc, ProviderError) else "Could not access the local reset state"
    if args.json:
        print(json.dumps({"provider": args.provider, "status": outcome, "message": message}))
    else:
        print(message, file=sys.stdout if outcome == "reset" else sys.stderr)
    return 0 if outcome in ("reset", "already_used", "already_redeemed") else 1


def _build_provider_parser(provider: str, prog: str) -> argparse.ArgumentParser:
    title = NAMES[provider]
    epilog = (
        f"Examples:\n"
        f"  {prog} {provider} list                    list accounts and quotas\n"
        f"  {prog} {provider} status                  show active account status\n"
        f"  {prog} {provider} switch                  rotate to next eligible account\n"
        f"  {prog} {provider} switch 2                switch to slot 2 (or email / alias)\n"
        f"  {prog} {provider} switch --strategy best  switch to account with most room\n"
        f"  {prog} {provider} add --alias main        save active login with alias\n"
        f"  {prog} {provider} remove 4 --yes          remove saved login\n"
        f"  {prog} {provider} disable 4               hold account out of auto-switch\n"
        f"  {prog} {provider} alias 1 work            set short alias\n"
        f"  {prog} {provider} threshold 1 80          set per-account switch threshold\n"
    )
    parser = argparse.ArgumentParser(
        prog=f"{prog} {provider}",
        description=f"Manage {title} logins, quotas, policies, and auto-switching.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=epilog,
    )
    commands = parser.add_subparsers(dest="command", required=False)

    commands.add_parser("help", help="Show this help")

    add = commands.add_parser("add", help="Back up the active login")
    if provider == "codex":
        add.add_argument("name", nargs="?", help="Optional account label")
    add.add_argument("--alias", metavar="NAME", help="Set a short alias for the account")
    add.add_argument("--json", action="store_true")

    login = commands.add_parser("login", help=f"Sign in to another {title} account in a scratch profile")
    if provider == "codex":
        login.add_argument("name", nargs="?", help="Optional account label")
        login.add_argument("--device-auth", action="store_true", help="Use Codex device auth flow")
        login.add_argument("--with-api-key", action="store_true", help="Read OpenAI API key from stdin")
    login.add_argument("--alias", metavar="NAME", help="Set a short alias for the account")
    login.add_argument("--json", action="store_true")

    listing = commands.add_parser("list", aliases=["ls"], help="Show accounts, policies, and quotas")
    listing.add_argument("--json", action="store_true")
    listing.add_argument("--refresh", action="store_true")
    listing.add_argument("--usable-first", action="store_true", help="Order usable accounts first")
    listing.add_argument("--no-quota", action="store_true", help="List accounts immediately without quota reads")

    status = commands.add_parser("status", help=f"Show the active {title} account")
    status.add_argument("--json", action="store_true")
    status.add_argument("--refresh", action="store_true")

    switch = commands.add_parser("switch", help="Switch to a saved login, rotate, or pick by strategy")
    switch.add_argument("account", nargs="?", help="Account number, alias, or email (omit to rotate)")
    switch.add_argument("--strategy", choices=("best", "next-available"), help="Pick target by remaining quota")
    switch.add_argument("--threshold", type=float, default=90.0, help="5-hour line for --strategy (default 90)")
    switch.add_argument("--weekly-threshold", type=float, help="Weekly line for --strategy")
    if provider == "agy":
        switch.add_argument("--family", action="append", choices=("gemini", "claude"), help="Quota group for --strategy")
    switch.add_argument("--force", action="store_true", help="Switch without backing up the outgoing active login")
    switch.add_argument("--json", action="store_true")

    remove = commands.add_parser("remove", aliases=["rm"], help="Remove a saved login")
    remove.add_argument("account", help="Account number, alias, or email")
    remove.add_argument("-y", "--yes", action="store_true", help="Remove without confirmation prompt")
    remove.add_argument("--json", action="store_true")

    disable = commands.add_parser("disable", help="Hold an account out of auto-rotation")
    disable.add_argument("account", help="Account number, alias, or email")
    disable.add_argument("--json", action="store_true")

    enable = commands.add_parser("enable", help="Return a held account to rotation")
    enable.add_argument("account", help="Account number, alias, or email")
    enable.add_argument("--json", action="store_true")

    priority = commands.add_parser("priority", help="Show or set account priority tier")
    priority.add_argument("account", nargs="?", help="Account number, alias, or email")
    priority.add_argument("tier", nargs="?", type=int, help="Higher numbers take precedence (default 0)")
    priority.add_argument("--unset", action="store_true", help="Reset priority to 0")
    priority.add_argument("--json", action="store_true")

    threshold = commands.add_parser("threshold", help="Show or set per-account switch-away threshold")
    threshold.add_argument("account", nargs="?", help="Account number, alias, or email")
    threshold.add_argument(
        "pct",
        nargs="?",
        help=f"Percent used ({ACCOUNT_THRESHOLD_MIN:g}-{ACCOUNT_THRESHOLD_MAX:g})",
    )
    threshold.add_argument("--unset", action="store_true", help="Clear the per-account threshold")
    threshold.add_argument("--json", action="store_true")

    alias = commands.add_parser("alias", help="Show, set, or unset a short display alias")
    alias.add_argument("account", nargs="?", help="Account number, alias, or email")
    alias.add_argument("name", nargs="?", help="Alias name")
    alias.add_argument("--unset", action="store_true", help="Remove the account's alias")
    alias.add_argument("--json", action="store_true")

    swap = commands.add_parser("swap", help="Exchange two accounts' slot numbers")
    swap.add_argument("first", help="First account")
    swap.add_argument("second", help="Second account")
    swap.add_argument("--json", action="store_true")

    move = commands.add_parser("move", help="Move an account to a specific slot number")
    move.add_argument("account", help="Account to move")
    move.add_argument("slot", type=int, help="Destination 1-based slot number")
    move.add_argument("--json", action="store_true")

    plan = commands.add_parser("plan", help="Show, set, or unset a display plan name")
    plan.add_argument("account", nargs="?", help="Account number, alias, email, or * for all")
    plan.add_argument("name", nargs="?", help='Plan label, e.g. "Ultra"')
    plan.add_argument("--unset", action="store_true", help="Remove the plan override")
    plan.add_argument("--json", action="store_true")

    map_cmd = commands.add_parser("map", help="Map a directory to an account for `run`, or list mappings")
    map_cmd.add_argument("account", nargs="?", help="Account number, alias, or email")
    map_cmd.add_argument("path", nargs="?", help="Directory to map (default: current directory)")
    map_cmd.add_argument("--json", action="store_true")

    unmap_cmd = commands.add_parser("unmap", help="Remove a directory mapping")
    unmap_cmd.add_argument("path", nargs="?", help="Directory to unmap (default: current directory)")
    unmap_cmd.add_argument("--json", action="store_true")

    run = commands.add_parser("run", help="Launch the CLI in a temporary account profile")
    run.add_argument("account", nargs="?", help="Account number, alias, or email (omit to use directory mapping)")

    policy = commands.add_parser("policy", help=f"Show or edit {title} auto-switch policy")
    policy.add_argument("account", nargs="?")
    policy.add_argument("--priority", type=int, help="Higher values take precedence")
    hold = policy.add_mutually_exclusive_group()
    hold.add_argument("--hold", action="store_const", const=True, dest="held")
    hold.add_argument("--release", action="store_const", const=False, dest="held")
    th_group = policy.add_mutually_exclusive_group()
    th_group.add_argument("--threshold", help=f"Per-account threshold ({ACCOUNT_THRESHOLD_MIN:g}-{ACCOUNT_THRESHOLD_MAX:g})")
    th_group.add_argument("--unset-threshold", action="store_true", help="Clear per-account threshold")
    if provider == "agy":
        policy.add_argument(
            "--family",
            action="append",
            choices=("gemini", "claude", "all"),
            help="default quota group(s) watched by auto-switch (all = both)",
        )
    policy.add_argument("--json", action="store_true")

    auto = commands.add_parser("auto", help="Switch to another saved login before a limit")
    auto.add_argument("--threshold", type=float, default=90, help="5-hour line, %% used (default 90)")
    auto.add_argument("--weekly-threshold", type=float, help="weekly line (default: --threshold)")
    auto.add_argument("--interval", type=float, default=60, help="seconds between checks (min 60)")
    auto.add_argument("--cooldown", type=float, default=300, help="seconds between automatic switches (default 300)")
    auto.add_argument("--once", action="store_true", help="one check; exit 0 switched, 1 error, 2 nothing, 3 blocked")
    auto.add_argument("--dry-run", action="store_true")
    auto.add_argument("--json", action="store_true")
    if provider == "agy":
        auto.add_argument(
            "--family",
            action="append",
            choices=("gemini", "claude"),
            help="quota group to watch: gemini or claude (Claude and GPT); default both",
        )

    doctor = commands.add_parser("doctor", help=f"Diagnose {title} logins and quota access")
    doctor.add_argument("--live", action="store_true", help="Also probe live quota endpoints")
    doctor.add_argument("--json", action="store_true")

    export_cmd = commands.add_parser("export", help=f"Export saved {title} accounts to JSON or stdout (-)")
    export_cmd.add_argument("path", help="Destination file path, or - for stdout")
    export_cmd.add_argument("--account", help="Limit export to a single account")

    import_cmd = commands.add_parser("import", help=f"Import {title} accounts from JSON or stdin (-)")
    import_cmd.add_argument("path", help="Source file path, or - for stdin")
    import_cmd.add_argument("--force", action="store_true", help="Overwrite existing saved logins")
    import_cmd.add_argument("--json", action="store_true")

    purge = commands.add_parser("purge", help=f"Remove all saved {title} logins and local policy data")
    purge.add_argument("-y", "--yes", action="store_true", help="Purge without confirmation prompt")
    purge.add_argument("--json", action="store_true")

    if provider == "agy":
        sessions = commands.add_parser("sessions", help="Show running agy sessions and which account each holds")
        sessions.add_argument("--json", action="store_true")

        pin = commands.add_parser("pin", help="Inspect, check, set, or release the active Antigravity keyring pin")
        pin_mode = pin.add_mutually_exclusive_group()
        pin_mode.add_argument("--set", dest="target", metavar="ACCOUNT", help="Pin a saved account")
        pin_mode.add_argument("--release", action="store_true", help="Release the current pin")
        pin_mode.add_argument("--check", action="store_true", help="Restore the pinned login if an old agy overwrote it")
        pin.add_argument("--json", action="store_true")

    if provider == "codex":
        autoreset = commands.add_parser("autoreset", help="Use a reset credit when the active login is blocked")
        turn = autoreset.add_mutually_exclusive_group()
        turn.add_argument("--on", action="store_const", const=True, dest="turn", help="turn the policy on")
        turn.add_argument("--off", action="store_const", const=False, dest="turn", help="turn the policy off")
        autoreset.add_argument("--dry-run", action="store_true", help="decide and report, never redeem")
        autoreset.add_argument("--json", action="store_true")

    return parser


def _confirm_action(prompt: str, *, assume_yes: bool, json_output: bool) -> bool:
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        raise ProviderError("Use --yes to confirm in non-interactive sessions")
    print(f"{prompt} [y/N] ", end="", file=sys.stderr, flush=True)
    try:
        answer = input().strip().casefold()
    except (EOFError, KeyboardInterrupt):
        return False
    if answer not in ("y", "yes"):
        if json_output:
            print(json.dumps({"status": "cancelled"}))
        else:
            print("Cancelled")
        return False
    return True


def _list_command(provider: str, args, store) -> int:
    root = store.directory.parent
    accounts, roster_error = store.roster()
    policies = load_policies(root, provider)
    plans = external.plan_overrides().get(provider, {})
    families = load_families(root, provider) if provider == "agy" else None
    pin_info = store.pin_status() if provider == "agy" else None
    sessions = store.session_details() if provider == "agy" else None
    rows = []
    if not args.no_quota:
        kwargs = {"agy_accounts": (accounts, roster_error)} if provider == "agy" else {"codex_accounts": (accounts, roster_error)}
        rows = collect_quota((provider,), refresh=args.refresh, root=root, **kwargs)
    if args.json:
        if args.no_quota:
            payload_accounts = [
                {
                    "provider": provider,
                    "account": acc.label,
                    "number": acc.number,
                    "active": acc.active,
                    "switchable": acc.path is not None,
                    "saved": acc.path is not None,
                    "alias": acc.alias or None,
                    "plan": plans.get(acc.label) or plans.get("*"),
                    "held": policies.get(acc.login.identity, Policy()).held,
                    "priority": policies.get(acc.login.identity, Policy()).priority,
                    "threshold": policies.get(acc.login.identity, Policy()).threshold,
                    "windows": [],
                    "status": "skipped",
                    "error": None,
                }
                for acc in accounts
            ]
            payload = {"schemaVersion": 1, "accounts": payload_accounts}
        else:
            payload = quota_payload(rows)
            by_label = {acc.label: acc for acc in accounts}
            for item in payload["accounts"]:
                acc = by_label.get(item["account"])
                if acc is not None:
                    pol = policies.get(acc.login.identity, Policy())
                    item["alias"] = acc.alias or None
                    item["saved"] = acc.path is not None
                    item["held"] = pol.held
                    item["priority"] = pol.priority
                    item["threshold"] = pol.threshold
        if provider == "agy":
            payload["pin"] = pin_info
            payload["sessions"] = sessions
            payload["families"] = list(families) if families is not None else ["gemini", "claude"]
        print(json.dumps(payload, ensure_ascii=True))
        return 0
    print_provider_list(
        provider,
        accounts,
        rows,
        policies,
        plans,
        pin_info=pin_info,
        sessions=sessions,
        families=families,
        usable_first=args.usable_first,
        show_quota=not args.no_quota,
    )
    return 0


def _status_command(provider: str, args, store) -> int:
    root = store.directory.parent
    accounts, roster_error = store.roster()
    policies = load_policies(root, provider)
    plans = external.plan_overrides().get(provider, {})
    families = load_families(root, provider) if provider == "agy" else None
    pin_info = store.pin_status() if provider == "agy" else None
    sessions = store.session_details() if provider == "agy" else None
    active = next((acc for acc in accounts if acc.active), None)
    active_row = None
    if active is not None:
        kwargs = {"agy_accounts": (accounts, roster_error)} if provider == "agy" else {"codex_accounts": (accounts, roster_error)}
        rows = collect_quota((provider,), refresh=args.refresh, root=root, **kwargs)
        active_row = next(
            (r for r in rows if r.login_ref == active.login.identity or r.account == active.label),
            None,
        )
    if args.json:
        policy = policies.get(active.login.identity, Policy()) if active else Policy()
        payload = {
            "schemaVersion": 1,
            "provider": provider,
            "active": None if active is None else {
                "number": active.number,
                "account": active.label,
                "alias": active.alias or None,
                "saved": active.path is not None,
                "plan": plans.get(active.label) or plans.get("*") or (active_row.plan if active_row else None),
                "held": policy.held,
                "priority": policy.priority,
                "threshold": policy.threshold,
                "windows": [asdict(w) for w in active_row.windows] if active_row else [],
                "status": active_row.status if active_row else None,
                "error": active_row.error if active_row else None,
            },
            "totalSaved": sum(1 for acc in accounts if acc.path is not None),
        }
        if provider == "agy":
            payload["pin"] = pin_info
            payload["sessions"] = sessions
            payload["families"] = list(families) if families is not None else ["gemini", "claude"]
        print(json.dumps(payload, ensure_ascii=True))
        return 0
    print_provider_status(
        provider,
        accounts,
        active_row,
        policies,
        plans,
        pin_info=pin_info,
        sessions=sessions,
        families=families,
    )
    return 0


def _switch_command(provider: str, args, store, parser: argparse.ArgumentParser) -> int:
    from .codex_auto import select_strategy_target

    if args.account is not None and args.strategy is not None:
        parser.error("Cannot combine an explicit account with --strategy")
    if args.strategy is not None:
        for threshold in (args.threshold, args.weekly_threshold):
            if threshold is not None and (not math.isfinite(threshold) or not 0 <= threshold <= 100):
                parser.error("Thresholds must be between 0 and 100 percent")
    root = store.directory.parent
    before = store._current()[0]
    before_label = before.label if before else None
    policies = load_policies(root, provider)
    if args.strategy is not None:
        accounts, roster_error = store.roster()
        kwargs = {"agy_accounts": (accounts, roster_error)} if provider == "agy" else {"codex_accounts": (accounts, roster_error)}
        rows = collect_quota((provider,), root=root, **kwargs)
        families = tuple(dict.fromkeys(getattr(args, "family", None) or ())) or (
            load_families(root, provider) if provider == "agy" else None
        )
        chosen = select_strategy_target(
            rows,
            args.strategy,
            threshold=args.threshold,
            weekly_threshold=args.weekly_threshold,
            policies=policies,
            families=families,
        )
        if chosen is None:
            raise ProviderError(f"No eligible {provider} account available for strategy '{args.strategy}'")
        target_id = chosen.account
        strategy = args.strategy
    elif args.account is None:
        target_id = store.rotate_target(policies).label
        strategy = "rotate"
    else:
        target_id = args.account
        strategy = "direct"

    label = store.switch(target_id, force=args.force)
    invalidate_quota(provider, root)
    after_accounts, _ = store.roster()
    active_after = next((acc for acc in after_accounts if acc.label == label), None)
    switched = before is None or (active_after is not None and before.identity != active_after.login.identity)
    if args.json:
        print(
            json.dumps({
                "provider": provider,
                "account": label,
                "number": active_after.number if active_after else None,
                "from": before_label,
                "switched": switched,
                "strategy": strategy,
                "status": "ok",
            })
        )
    else:
        if switched:
            print(f"Active {provider} account {label}")
        else:
            print(f"{provider} account {label} is already active")
    return 0


def _remove_command(provider: str, args, store) -> int:
    root = store.directory.parent
    target = store.resolve(args.account)
    label = f"{target.alias} ({target.label})" if target.alias else target.label
    active_note = " (currently active)" if target.active else ""
    if not _confirm_action(
        f"Remove saved {provider} account {target.number} {label}{active_note}?",
        assume_yes=args.yes,
        json_output=args.json,
    ):
        return 1
    result = store.remove(target.label)
    invalidate_quota(provider, root)
    external.drop_account(provider, result.label)
    if args.json:
        print(
            json.dumps({
                "provider": provider,
                "account": result.label,
                "number": result.number,
                "wasActive": result.was_active,
                "removedFiles": len(result.removed_paths),
                "status": "ok",
            })
        )
    else:
        print(f"Removed saved {provider} account {result.label}")
        if result.was_active:
            print(
                f"Note: {result.label} is still the live native {provider} login until you switch or sign out",
                file=sys.stderr,
            )
    return 0


def _toggle_hold(provider: str, args, store, *, held: bool) -> int:
    root = store.directory.parent
    account = store.resolve(args.account)
    updated = set_policy(root, account.login.identity, held=held, provider=provider)
    invalidate_quota(provider, root)
    if args.json:
        print(
            json.dumps({
                "provider": provider,
                "account": account.label,
                "number": account.number,
                **updated.to_dict(),
                "status": "ok",
            })
        )
    else:
        verb = "Disabled (held)" if held else "Enabled"
        print(f"{verb} {provider} account {account.number} ({account.label})")
    return 0


def _priority_command(provider: str, args, store, parser: argparse.ArgumentParser) -> int:
    if args.unset and args.tier is not None:
        parser.error("--unset does not take a TIER argument")
    if args.unset and args.account is None:
        parser.error("ACCOUNT is required with --unset")
    if args.account is not None and args.tier is None and not args.unset:
        parser.error("TIER is required (or pass --unset)")
    root = store.directory.parent
    if args.account is None:
        accounts, _ = store.roster()
        policies = load_policies(root, provider)
        rows = [
            {
                "number": acc.number,
                "account": acc.label,
                "alias": acc.alias or None,
                "priority": policies.get(acc.login.identity, Policy()).priority,
            }
            for acc in accounts
        ]
        if args.json:
            print(json.dumps({"provider": provider, "accounts": rows}))
        else:
            for row in rows:
                name = f"{row['alias']} ({row['account']})" if row["alias"] else row["account"]
                print(f"{row['number']}  {name}  priority {row['priority']}")
        return 0
    account = store.resolve(args.account)
    value = 0 if args.unset else args.tier
    updated = set_policy(root, account.login.identity, priority=value, provider=provider)
    invalidate_quota(provider, root)
    if args.json:
        print(json.dumps({"provider": provider, "account": account.label, **updated.to_dict(), "status": "ok"}))
    else:
        print(f"{provider} {account.label}: priority {updated.priority}")
    return 0


def _threshold_command(provider: str, args, store, parser: argparse.ArgumentParser) -> int:
    if args.unset and args.pct is not None:
        parser.error("--unset does not take a PCT argument")
    if args.unset and args.account is None:
        parser.error("ACCOUNT is required with --unset")
    if args.account is not None and args.pct is None and not args.unset:
        parser.error("PCT is required (or pass --unset)")
    root = store.directory.parent
    if args.account is None:
        accounts, _ = store.roster()
        policies = load_policies(root, provider)
        rows = [
            {
                "number": acc.number,
                "account": acc.label,
                "alias": acc.alias or None,
                "threshold": policies.get(acc.login.identity, Policy()).threshold,
            }
            for acc in accounts
        ]
        if args.json:
            print(json.dumps({"provider": provider, "accounts": rows}))
        else:
            overrides = [r for r in rows if r["threshold"] is not None]
            if not overrides:
                print(f"No per-account thresholds set for {provider}")
            for row in overrides:
                name = f"{row['alias']} ({row['account']})" if row["alias"] else row["account"]
                print(f"{row['number']}  {name}  {row['threshold']:g}%")
        return 0
    account = store.resolve(args.account)
    updated = set_policy(
        root,
        account.login.identity,
        threshold=None if args.unset else args.pct,
        clear_threshold=args.unset,
        provider=provider,
    )
    invalidate_quota(provider, root)
    if args.json:
        print(json.dumps({"provider": provider, "account": account.label, **updated.to_dict(), "status": "ok"}))
    else:
        if args.unset:
            print(f"{provider} {account.label}: threshold unset")
        else:
            print(f"{provider} {account.label}: threshold {updated.threshold:g}%")
    return 0


def _alias_command(provider: str, args, store, parser: argparse.ArgumentParser) -> int:
    if args.unset and args.name is not None:
        parser.error("--unset does not take a NAME argument")
    if args.unset and args.account is None:
        parser.error("ACCOUNT is required with --unset")
    if args.account is not None and not args.unset and not args.name:
        parser.error("NAME is required (or pass --unset)")
    root = store.directory.parent
    if args.account is None:
        rows = store.list_aliases()
        if args.json:
            print(
                json.dumps({
                    "provider": provider,
                    "aliases": [{"number": n, "alias": a, "account": lbl} for n, a, lbl in rows],
                })
            )
        elif not rows:
            print(f"No aliases set for {provider}")
        else:
            for num, alias_name, label in rows:
                print(f"{num}  {alias_name} ({label})")
        return 0
    if args.unset:
        account = store.unset_alias(args.account)
        invalidate_quota(provider, root)
        if args.json:
            print(json.dumps({"provider": provider, "account": account.label, "alias": None, "status": "ok"}))
        else:
            print(f"Removed alias for {provider} account {account.number} ({account.label})")
    else:
        account, normalized = store.set_alias(args.account, args.name)
        invalidate_quota(provider, root)
        if args.json:
            print(json.dumps({"provider": provider, "account": account.label, "alias": normalized, "status": "ok"}))
        else:
            print(f"Set alias '{normalized}' for {provider} account {account.number} ({account.label})")
    return 0


def _swap_command(provider: str, args, store) -> int:
    root = store.directory.parent
    acc_a, acc_b = store.swap_accounts(args.first, args.second)
    invalidate_quota(provider, root)
    if args.json:
        print(
            json.dumps({
                "provider": provider,
                "swapped": [
                    {"number": acc_a.number, "account": acc_a.label},
                    {"number": acc_b.number, "account": acc_b.label},
                ],
                "status": "ok",
            })
        )
    else:
        print(f"Swapped {provider} accounts:")
        for item in sorted((acc_a, acc_b), key=lambda x: int(x.number)):
            print(f"  {item.number}  {item.label}")
    return 0


def _move_command(provider: str, args, store) -> int:
    root = store.directory.parent
    moved, slot, changed = store.move_account(args.account, args.slot)
    if changed:
        invalidate_quota(provider, root)
    if args.json:
        print(
            json.dumps({
                "provider": provider,
                "account": moved.label,
                "number": str(slot),
                "changed": changed,
                "status": "ok",
            })
        )
    elif changed:
        print(f"Moved {provider} account {moved.label} to slot {slot}")
    else:
        print(f"{provider} account {moved.label} is already in slot {slot}")
    return 0


def _plan_command(provider: str, args, store, parser: argparse.ArgumentParser) -> int:
    if args.unset and args.name is not None:
        parser.error("--unset does not take a NAME argument")
    if args.unset and args.account is None:
        parser.error("ACCOUNT is required with --unset")
    if args.account is not None and not args.unset and not args.name:
        parser.error("NAME is required (or pass --unset)")
    root = store.directory.parent
    if args.account is None:
        plans = external.plan_overrides().get(provider, {})
        if args.json:
            print(json.dumps({"provider": provider, "plans": plans}))
        elif not plans:
            print(f"No plan names set for {provider}")
        else:
            for account_name, label in plans.items():
                print(f"{account_name}  {label}")
        return 0
    target = args.account
    if target != "*":
        try:
            target = store.resolve(target).label
        except ProviderError:
            pass
    external.set_plan(provider, target, None if args.unset else args.name)
    invalidate_quota(provider, root)
    if args.json:
        print(
            json.dumps({
                "provider": provider,
                "account": target,
                "plan": None if args.unset else args.name.strip(),
                "status": "ok",
            })
        )
    else:
        shown = "removed" if args.unset else f"set to {args.name.strip()}"
        print(f"{provider} {target}: plan {shown}")
    return 0


def _map_command(provider: str, args, store) -> int:
    if args.account is None:
        rows = store.list_mappings()
        if args.json:
            print(
                json.dumps({
                    "provider": provider,
                    "mappings": [
                        {
                            "path": path,
                            "account": acc.label if acc else None,
                            "number": acc.number if acc else None,
                            "missing": acc is None,
                        }
                        for path, acc, _ in rows
                    ],
                })
            )
        elif not rows:
            print(f"No directory mappings set for {provider}")
        else:
            for path, acc, _ in rows:
                target = f"#{acc.number} ({acc.label})" if acc else "(missing account)"
                print(f"{path} -> {target}")
        return 0
    target_dir = args.path or os.getcwd()
    account, key, previous = store.map_directory(args.account, target_dir)
    if args.json:
        print(
            json.dumps({
                "provider": provider,
                "path": key,
                "account": account.label,
                "number": account.number,
                "previous": previous,
                "status": "ok",
            })
        )
    else:
        prev_note = f" (was {previous})" if previous and previous != account.label else ""
        print(f"Mapped {key} -> {provider} #{account.number} ({account.label}){prev_note}")
    return 0


def _unmap_command(provider: str, args, store) -> int:
    target_dir = args.path or os.getcwd()
    removed, key = store.unmap_directory(target_dir)
    if args.json:
        print(json.dumps({"provider": provider, "path": key, "removed": removed, "status": "ok"}))
    elif removed:
        print(f"Unmapped {key}")
    else:
        print(f"No {provider} mapping for {key}")
    return 0


def _sessions_command(args, store) -> int:
    sessions = store.session_details()
    if args.json:
        print(json.dumps({"provider": "agy", "sessions": sessions}))
        return 0
    if not sessions:
        print("No running agy sessions found")
        return 0
    from datetime import datetime

    from .common import KST, reset_clock, timestamp

    now_dt = datetime.now(KST)
    for item in sessions:
        started = reset_clock(timestamp(item["started_at"]), now_dt)
        owner = item["account"] or "from before cswap's record"
        if item.get("alias"):
            owner = f"{item['alias']} ({owner})"
        print(f"pid {item['pid']:<6}  {owner}  started {started} KST")
    return 0


def _pin_command(args, store) -> int:
    if args.target is not None:
        label = store.set_pin(args.target)
        if args.json:
            print(json.dumps({"provider": "agy", "action": "set", "account": label, "status": "ok"}))
        else:
            print(f"Pinned agy account {label}")
        return 0
    if args.release:
        existed = store.clear_pin()
        if args.json:
            print(json.dumps({"provider": "agy", "action": "release", "released": existed, "status": "ok"}))
        else:
            print("Released agy pin" if existed else "No agy pin was set")
        return 0
    if args.check:
        restored = store.hold_pin()
        status = store.pin_status()
        if args.json:
            print(json.dumps({"provider": "agy", "action": "check", "restored": restored, **status}))
        else:
            print(restored or (f"Pinned to {status['account']} (active matches)" if status["pinned"] else "No agy pin is set"))
        return 0
    status = store.pin_status()
    if args.json:
        print(json.dumps({"provider": "agy", **status}))
    elif not status["pinned"]:
        print(f"No agy pin set (active: {status['active'] or 'none'})")
    else:
        state = "active matches" if status["matches"] else f"mismatch: active is {status['active'] or 'none'}"
        print(f"Pinned agy account: {status['account']} ({state})")
    return 0


def _purge_command(provider: str, args, store) -> int:
    root = store.directory.parent
    if not _confirm_action(
        f"Remove all saved {provider} logins, aliases, policies, and mappings?",
        assume_yes=args.yes,
        json_output=args.json,
    ):
        return 1
    removed = store.purge()
    invalidate_quota(provider, root)
    if args.json:
        print(json.dumps({"provider": provider, "removed": removed, "status": "ok"}))
    else:
        print(f"Purged {provider} data ({removed} saved login file(s) removed)")
    return 0


def provider_command(provider: str, argv: list[str], prog: str) -> int:
    parser = _build_provider_parser(provider, prog)
    if "--" in argv:
        split = argv.index("--")
        tail, argv = argv[split + 1:], argv[:split]
    else:
        tail = []
    if not argv:
        parser.print_help()
        return 0
    args = parser.parse_args(argv)
    if args.command in (None, "help"):
        parser.print_help()
        return 0
    if tail and args.command != "run":
        parser.error("Only run takes arguments after --")
    if args.command == "autoreset":
        return _autoreset(args)
    if args.command == "auto":
        for threshold in (args.threshold, args.weekly_threshold):
            if threshold is not None and (not math.isfinite(threshold) or not 0 <= threshold <= 100):
                parser.error("Thresholds must be between 0 and 100 percent")
        if not math.isfinite(args.interval) or args.interval <= 0:
            parser.error("Interval must be a finite positive number")
        if not math.isfinite(args.cooldown) or args.cooldown < 0:
            parser.error("Cooldown must be a finite non-negative number")
        return _auto(provider, args)
    if args.command == "doctor":
        rows = diagnose((provider,), live=args.live, root=home())
        print_doctor_rows(rows, args.json)
        return 0

    store = SWITCHERS[provider](home())
    try:
        if args.command in ("list", "ls"):
            return _list_command(provider, args, store)
        if args.command == "status":
            return _status_command(provider, args, store)
        if args.command == "policy":
            requested_families = getattr(args, "family", None)
            if requested_families and "all" in requested_families and len(set(requested_families)) > 1:
                parser.error("--family all cannot be combined with gemini or claude")
            editing = (
                args.priority is not None
                or args.held is not None
                or args.threshold is not None
                or args.unset_threshold
            )
            if args.account is None and editing:
                parser.error("Select an account when editing policy")
            return _policy(provider, args, store)
        if args.command == "switch":
            return _switch_command(provider, args, store, parser)
        if args.command in ("remove", "rm"):
            return _remove_command(provider, args, store)
        if args.command == "disable":
            return _toggle_hold(provider, args, store, held=True)
        if args.command == "enable":
            return _toggle_hold(provider, args, store, held=False)
        if args.command == "priority":
            return _priority_command(provider, args, store, parser)
        if args.command == "threshold":
            return _threshold_command(provider, args, store, parser)
        if args.command == "alias":
            return _alias_command(provider, args, store, parser)
        if args.command == "swap":
            return _swap_command(provider, args, store)
        if args.command == "move":
            return _move_command(provider, args, store)
        if args.command == "plan":
            return _plan_command(provider, args, store, parser)
        if args.command == "map":
            return _map_command(provider, args, store)
        if args.command == "unmap":
            return _unmap_command(provider, args, store)
        if args.command == "sessions":
            return _sessions_command(args, store)
        if args.command == "pin":
            return _pin_command(args, store)
        if args.command == "export":
            count = export_provider_accounts(store, args.path, account=args.account)
            if args.path != "-":
                print(f"Exported {count} {provider} account(s) to {args.path}", file=sys.stderr)
            return 0
        if args.command == "import":
            counts = import_provider_accounts(store, args.path, force=args.force)
            invalidate_quota(provider, store.directory.parent)
            if args.json:
                print(json.dumps({"provider": provider, **counts, "status": "ok"}))
            else:
                print(
                    f"Imported {counts['imported']}, overwritten {counts['overwritten']}, "
                    f"skipped {counts['skipped']} {provider} account(s)"
                )
            return 0
        if args.command == "purge":
            return _purge_command(provider, args, store)
        if args.command == "run":
            try:
                return store.run(args.account, tail)
            finally:
                invalidate_quota(provider, store.directory.parent)
        if args.command == "login":
            if provider == "codex":
                extra = []
                if args.device_auth:
                    extra.append("--device-auth")
                if args.with_api_key:
                    extra.append("--with-api-key")
                result = store.login(name=args.name, alias=args.alias, extra_args=extra)
            else:
                print(
                    "Starting an isolated Antigravity session. Sign in and exit to save the login without changing your active account.",
                    file=sys.stderr,
                )
                result = store.login(alias=args.alias)
            invalidate_quota(provider, store.directory.parent)
            if args.json:
                print(
                    json.dumps({
                        "provider": provider,
                        "number": result.number,
                        "account": result.label,
                        "alias": result.alias or None,
                        "created": result.created,
                        "status": "ok",
                    })
                )
            else:
                verb = "Added" if result.created else "Updated"
                print(f"{verb} {provider} account #{result.number} ({result.label})")
            return 0
        if args.command == "add":
            result = store.add_account(getattr(args, "name", None), alias=args.alias)
            invalidate_quota(provider, store.directory.parent)
            if args.json:
                print(
                    json.dumps({
                        "provider": provider,
                        "number": result.number,
                        "account": result.label,
                        "alias": result.alias or None,
                        "created": result.created,
                        "status": "ok",
                    })
                )
            else:
                action = "Saved" if result.created else "Updated"
                suffix = f" [alias: {result.alias}]" if result.alias else ""
                print(f"{action} {provider} account #{result.number} ({result.label}){suffix}")
            return 0
    except (ProviderError, LockError, OSError, ValueError) as exc:
        message = str(exc) if isinstance(exc, ProviderError) else "Could not access the local login store"
        if getattr(args, "json", False):
            print(json.dumps({"provider": provider, "status": "error", "error": message}))
        else:
            print(message, file=sys.stderr)
        return 1
    return 0


def _autoreset(args) -> int:
    from .codex_autoreset import check, enabled, set_enabled

    if args.turn is not None:
        set_enabled(args.turn)
    if args.turn is not None and not args.dry_run:
        state = "on" if enabled() else "off"
        result = check() if args.turn else None
        if args.json:
            print(
                json.dumps({
                    "provider": "codex",
                    "autoreset": state,
                    **({"kind": result.kind, "reason": result.reason} if result else {}),
                })
            )
        else:
            print(f"Codex automatic reset is {state}" + (f". {result.human()}" if result else ""))
        return 0 if result is None else result.exit_code
    try:
        result = check(dry_run=args.dry_run)
    except (ProviderError, LockError, OSError, ValueError) as exc:
        message = str(exc) if isinstance(exc, ProviderError) else "Could not read Codex quota"
        print(
            json.dumps({"provider": "codex", "kind": "error", "reason": message}) if args.json else message,
            file=sys.stdout if args.json else sys.stderr,
        )
        return 1
    if args.json:
        print(
            json.dumps({
                "provider": "codex",
                "autoreset": "on" if enabled() else "off",
                "kind": result.kind,
                "reason": result.reason,
                "window": result.window,
                "reopens_at": result.reopens_at,
                "credits_left": result.credits_left,
            })
        )
    else:
        print(result.human())
    return result.exit_code


def _auto(provider: str, args) -> int:
    from .codex_auto import Decision, tick

    families = tuple(dict.fromkeys(getattr(args, "family", None) or ())) or None
    while True:
        try:
            decision = tick(
                threshold=args.threshold,
                weekly_threshold=args.weekly_threshold,
                dry_run=args.dry_run,
                cooldown=args.cooldown,
                provider=provider,
                families=families,
            )
        except (ProviderError, LockError, OSError, ValueError) as exc:
            message = str(exc) if isinstance(exc, ProviderError) else "Could not access the local login store"
            decision = Decision("error", message)
        if args.json:
            data = {
                "provider": provider,
                "kind": decision.kind,
                "reason": decision.reason,
                "from": decision.source,
                "to": decision.target,
            }
            if args.dry_run:
                data["accounts"] = [asdict(row) for row in decision.assessments]
            print(json.dumps(data), flush=True)
        else:
            stamp = time.strftime("%H:%M:%S")
            arrow = f" -> {decision.target}" if decision.kind == "switch" else ""
            print(f"{stamp}  {decision.kind}{arrow}: {decision.reason}", flush=True)
            if args.dry_run:
                for row in decision.assessments:
                    room = "-" if row.room is None else f"{row.room:.1f}"
                    th = "" if row.threshold is None else f" / th {row.threshold:g}%"
                    print(f"  {row.account}: {row.result} / priority {row.priority}{th} / {room} points before line")
        if args.once:
            return decision.exit_code
        time.sleep(max(60.0, args.interval))


def _policy(provider: str, args, store) -> int:
    root = store.directory.parent
    families = None
    mutated = False
    if provider == "agy":
        requested = getattr(args, "family", None)
        if requested is not None:
            families = set_families(root, None if "all" in requested else tuple(requested), provider)
            mutated = True
        else:
            families = load_families(root, provider)
    policies = load_policies(root, provider)
    if args.account is None:
        accounts, _ = store.roster()
    else:
        account, _ = store._resolve(args.account)
        accounts = [account]
        if (
            args.priority is not None
            or args.held is not None
            or args.threshold is not None
            or args.unset_threshold
        ):
            identity = account.login.identity
            policies[identity] = set_policy(
                root,
                identity,
                priority=args.priority,
                held=args.held,
                threshold=args.threshold,
                clear_threshold=args.unset_threshold,
                provider=provider,
            )
            mutated = True
    if mutated:
        invalidate_quota(provider, root)
    rows = []
    for account in accounts:
        pol = policies.get(account.login.identity, Policy())
        row: dict[str, object] = {
            "account": account.label,
            "number": account.number,
            "active": account.active,
            "priority": pol.priority,
            "held": pol.held,
        }
        if account.alias:
            row["alias"] = account.alias
        if pol.threshold is not None:
            row["threshold"] = pol.threshold
        rows.append(row)
    if args.json:
        payload: dict[str, object] = {"provider": provider, "accounts": rows}
        if provider == "agy":
            payload["families"] = list(families) if families is not None else ["gemini", "claude"]
        print(json.dumps(payload))
        return 0
    for row in rows:
        name = f"{row['alias']} ({row['account']})" if row.get("alias") else row["account"]
        th = f"  threshold {row['threshold']:g}%" if row.get("threshold") is not None else ""
        print(
            f"{row['number']}  {name}  priority {row['priority']}  "
            f"{'held' if row['held'] else 'eligible'}{th}"
        )
    if provider == "agy" and families is not None:
        print(f"auto-switch families: {', '.join(families)}")
    return 0
