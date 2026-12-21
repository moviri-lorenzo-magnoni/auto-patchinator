"""Command line: `auto-patchinator run | check-connectivity | health-check | gui`.

A thin layer: it parses options, asks the console questions that come before a run
(missing .env fields, the PAS login, which wave Excel) and hands over to the shared
services in app/ with a TerminalOperator. `gui` serves the browser front end
(ui/web/server.py), which drives the very same services.
"""
from __future__ import annotations

import argparse
from datetime import datetime

from auto_patchinator.app.checks import HEALTHCHECK_CHOICES, IDENTITY_CHOICES, run_connectivity_check, run_health_check
from auto_patchinator.app.session import DEFAULT_DRY_RUN_SECONDS, MAX_DRY_RUN_SECONDS, RunOptions, RunSession
from auto_patchinator.app.wave import DEFAULT_TEAM_FILTERS, describe_plan, prepare_wave
from auto_patchinator.config.inventory import Inventory, load_inventory
from auto_patchinator.config.paths import DEFAULT_INVENTORY_PATH, PLANS_DIR, resolve_inventory_path
from auto_patchinator.errors import UserFacingError
from auto_patchinator.executor.credentials import load_splunk_api_credentials, load_streamsets_api_credentials
from auto_patchinator.logging_setup import setup_run_logging
from auto_patchinator.term import green, red, yellow
from auto_patchinator.ui.terminal import (
    TerminalOperator,
    ask_healthcheck_group,
    choose_excel,
    print_plan_summary,
    prompt_credentials,
    prompt_missing_env_fields,
)


def _dry_run_seconds(value: str) -> float:
    seconds = float(value)
    if not 0 <= seconds <= MAX_DRY_RUN_SECONDS:
        raise argparse.ArgumentTypeError(f"must be 0 to {MAX_DRY_RUN_SECONDS} seconds")
    return seconds


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {number}")
    return number


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="auto-patchinator",
        epilog="For a subcommand's full option list, run: auto-patchinator <command> --help "
               "(e.g. auto-patchinator run --help)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    inventory_help = f"Path to hosts.yaml (default: '{DEFAULT_INVENTORY_PATH}')"
    parallel_help = ("Work on this many hosts at once within a step (and in the checks); "
                     "default: %(default)s, 1 = one host at a time.")

    run_parser = subparsers.add_parser(
        "run",
        help="Run the wave's Splunk steps (full-auto; pauses only for manual steps and failures)",
    )
    run_parser.add_argument(
        "--excel",
        default=None,
        help=f"Path to the wave Vulnerability_Plan .xlsx. If omitted, looks for .xlsx files "
             f"in '{PLANS_DIR}/' (then the current directory) and asks you to pick one.",
    )
    run_parser.add_argument(
        "--team-filter",
        nargs="+",
        default=DEFAULT_TEAM_FILTERS,
        metavar="FILTER",
        help=f"One or more Gruppo_referente values to match (case-insensitive). Default: {DEFAULT_TEAM_FILTERS}",
    )
    run_parser.add_argument("--inventory", default=None, help=inventory_help)
    run_parser.add_argument("--state-dir", default="state")
    run_parser.add_argument("--reports-dir", default="reports")
    run_parser.add_argument("--logs-dir", default="logs")
    run_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Only simulate every action (no SSH) - for testing the plan. Default is LIVE execution.",
    )
    run_parser.add_argument("--max-parallel-hosts", type=_positive_int, default=3, metavar="N", help=parallel_help)
    run_parser.add_argument(
        "--dry-run-seconds", type=_dry_run_seconds, default=DEFAULT_DRY_RUN_SECONDS, metavar="S",
        help=f"With --dry-run: how long each simulated action takes, so it looks like a real run "
             f"(default {DEFAULT_DRY_RUN_SECONDS}, 0 = at once, at most {MAX_DRY_RUN_SECONDS}).",
    )

    conn_parser = subparsers.add_parser(
        "check-connectivity",
        help="SSH into every host in the inventory and verify the su step works (read-only)",
    )
    conn_parser.add_argument("--inventory", default=None, help=inventory_help)
    conn_parser.add_argument("--logs-dir", default="logs")
    conn_parser.add_argument("--identity", choices=IDENTITY_CHOICES, default="splunk",
                             help="Which identity to test (default: splunk)")
    conn_parser.add_argument("--hosts", nargs="+", metavar="HOSTNAME", default=None,
                             help="Test only these hosts (default: all hosts in the inventory)")
    conn_parser.add_argument("--max-parallel-hosts", type=_positive_int, default=1, metavar="N", help=parallel_help)

    hc_parser = subparsers.add_parser(
        "health-check",
        help="Run read-only health checks (cluster membership, captain/election, "
             "scheduling, KV store sync, connectivity) and write a markdown report",
    )
    hc_parser.add_argument("--group", choices=HEALTHCHECK_CHOICES, default=None,
                           help="Which group to check. If omitted, asks interactively.")
    hc_parser.add_argument("--inventory", default=None, help=inventory_help)
    hc_parser.add_argument("--logs-dir", default="logs")
    hc_parser.add_argument("--reports-dir", default="reports")
    hc_parser.add_argument("--max-parallel-hosts", type=_positive_int, default=3, metavar="N", help=parallel_help)

    gui_parser = subparsers.add_parser(
        "gui",
        help="Open the browser GUI: run a wave, the checks and the settings from a page "
             "(served on 127.0.0.1 only)",
    )
    gui_parser.add_argument("--port", type=_positive_int, default=8765,
                            help="Port on 127.0.0.1 (default: %(default)s; a free one if it is taken)")
    gui_parser.add_argument("--no-browser", action="store_true", help="Only print the link, do not open a browser")
    gui_parser.add_argument("--inventory", default=None, help=inventory_help)
    gui_parser.add_argument("--state-dir", default="state")
    gui_parser.add_argument("--reports-dir", default="reports")
    gui_parser.add_argument("--logs-dir", default="logs")

    return parser


def _print_gateway(inventory: Inventory) -> None:
    gateway_host, gateway_port = inventory.pas_gateway_address()
    if gateway_host:
        print(f"PAS gateway: {gateway_host}:{gateway_port}")
    else:
        print(yellow("WARNING: no PAS gateway configured ('pas_gateway' in the inventory) - "
                     "will SSH directly to each node, which PAS-fronted nodes refuse."))


def cmd_run(args: argparse.Namespace) -> None:
    # .env is meant to be a stable, complete local config - complete it up front rather
    # than letting each feature discover a gap mid-run. Not for a dry run: it needs no
    # credentials at all (and CI's dry-run smoke test has no .env and no terminal).
    if not args.dry_run:
        prompt_missing_env_fields()

    excel = args.excel or choose_excel()
    inventory = load_inventory(resolve_inventory_path(args.inventory))
    prep = prepare_wave(excel, inventory, args.team_filter)
    for warning in prep.warnings:
        print(f"\nWARNING: {warning}")

    splunk_api_credentials = load_splunk_api_credentials()
    streamsets_api_credentials = load_streamsets_api_credentials()
    print_plan_summary(describe_plan(prep.run_plan, inventory, splunk_api_credentials, streamsets_api_credentials))

    if args.dry_run:
        print(green("MODE: DRY-RUN - every action will only be simulated, nothing runs on any host."))
        credentials = None
    else:
        print(red("MODE: LIVE - actions WILL be executed on the target hosts (use --dry-run to simulate)."))
        _print_gateway(inventory)
        credentials = prompt_credentials()

    options = RunOptions(
        dry_run=args.dry_run,
        max_parallel_hosts=args.max_parallel_hosts,
        dry_run_seconds=args.dry_run_seconds,
        state_dir=args.state_dir,
        reports_dir=args.reports_dir,
        logs_dir=args.logs_dir,
    )
    RunSession(
        prep, options, TerminalOperator(), credentials, splunk_api_credentials, streamsets_api_credentials,
    ).run()


def cmd_check_connectivity(args: argparse.Namespace) -> None:
    inventory = load_inventory(resolve_inventory_path(args.inventory))
    log_path = setup_run_logging(args.logs_dir, f"check-connectivity-{datetime.now():%Y%m%dT%H%M%S}")
    print(f"Logging to {log_path}")
    _print_gateway(inventory)
    credentials = prompt_credentials()
    run_connectivity_check(
        inventory, credentials, TerminalOperator().event,
        identity=args.identity, hosts=args.hosts, max_parallel_hosts=args.max_parallel_hosts,
    )


def cmd_health_check(args: argparse.Namespace) -> None:
    inventory = load_inventory(resolve_inventory_path(args.inventory))
    log_path = setup_run_logging(args.logs_dir, f"health-check-{datetime.now():%Y%m%dT%H%M%S}")
    print(f"Logging to {log_path}")
    _print_gateway(inventory)
    credentials = prompt_credentials()
    group = args.group or ask_healthcheck_group()
    run_health_check(
        inventory, credentials, load_splunk_api_credentials(), TerminalOperator().event,
        group=group, reports_dir=args.reports_dir, max_parallel_hosts=args.max_parallel_hosts,
    )


def cmd_gui(args: argparse.Namespace) -> None:
    from auto_patchinator.ui.web.server import serve  # the web stack loads only for the GUI

    serve(
        port=args.port, open_browser=not args.no_browser, inventory_path=args.inventory,
        state_dir=args.state_dir, reports_dir=args.reports_dir, logs_dir=args.logs_dir,
    )


def main(argv: list[str] | None = None) -> None:
    args = _build_arg_parser().parse_args(argv)
    commands = {
        "run": cmd_run,
        "check-connectivity": cmd_check_connectivity,
        "health-check": cmd_health_check,
        "gui": cmd_gui,
    }
    try:
        commands[args.command](args)
    except UserFacingError as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
