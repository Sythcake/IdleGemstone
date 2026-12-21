#!/usr/bin/env python3
"""Standalone Idle Clans Gemstone Upgrade Profit Analyzer."""

from __future__ import annotations

import argparse
import sys
from typing import Optional, Sequence

from ic_analyzer.api_client import ApiError, IdleClansClient
from ic_analyzer.config import Config
from ic_analyzer.id_manager import load_ids, refresh_ids
from ic_analyzer.notifier import send_discord_alerts
from ic_analyzer.profit import analyze_all_opportunities
from ic_analyzer.reporting import print_report, write_reports


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Analyze live Idle Clans marketplace prices to identify profitable "
            "adjacent-tier tool upgrades using gemstones."
        )
    )
    parser.add_argument(
        "--refresh-ids",
        action="store_true",
        help=(
            "Explicitly download /api/Items/metadata, save item_catalogue.json, "
            "rematch all required tool and gemstone IDs, update ids.json, and exit."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run the market scan normally without posting to Discord or updating alert_state.json.",
    )
    parser.add_argument(
        "--no-comprehensive",
        action="store_true",
        help="Disable comprehensive order-book verification for this run.",
    )
    parser.add_argument(
        "--ids-file",
        default=None,
        help="Override path to ids.json (default: IDS_FILE env or ids.json).",
    )
    parser.add_argument(
        "--results-dir",
        default=None,
        help="Override output directory for results.csv/results.json (default: RESULTS_DIR env or results).",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        config = Config.from_env()
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    ids_file = args.ids_file or config.ids_file
    results_dir = args.results_dir or config.results_dir
    enable_comp = (
        False if args.no_comprehensive else config.enable_comprehensive_verification
    )

    client = IdleClansClient(
        base_url=config.api_base_url,
        timeout_seconds=config.request_timeout_seconds,
        max_retries=config.max_retries,
    )

    # Explicit metadata refresh mode (never triggered automatically)
    if args.refresh_ids:
        try:
            report = refresh_ids(
                client=client,
                ids_path=ids_file,
                catalogue_path=config.catalogue_file,
            )
        except ApiError as exc:
            print(f"Failed to refresh item IDs: {exc}", file=sys.stderr)
            return 1

        if report.missing:
            print(
                f"ERROR: Missing item IDs ({len(report.missing)}): {report.missing}",
                file=sys.stderr,
            )
        if report.ambiguous:
            print(
                f"ERROR: Ambiguous item matches ({len(report.ambiguous)}):",
                file=sys.stderr,
            )
            for name, matches in report.ambiguous.items():
                print(f"  - {name}: {matches}", file=sys.stderr)
        if not report.is_complete:
            return 1
        print("Item ID verification passed: all required tools and gemstones mapped uniquely.")
        return 0

    # Normal execution: load IDs exclusively from existing ids.json
    try:
        id_mapping = load_ids(ids_file)
    except (FileNotFoundError, ValueError) as exc:
        print(f"ID mapping error: {exc}", file=sys.stderr)
        return 1

    if id_mapping.missing_items:
        print(
            f"[warn] {len(id_mapping.missing_items)} required item(s) missing from {ids_file}; "
            f"affected upgrades will be skipped: {', '.join(id_mapping.missing_items)}"
        )

    print("Fetching live market settings...")
    try:
        sell_tax_pct, settings_meta = client.fetch_market_settings()
    except ApiError as exc:
        print(f"Failed to fetch marketplace settings: {exc}", file=sys.stderr)
        return 1

    print("Fetching bulk latest market price snapshot...")
    try:
        bulk_prices, bulk_meta = client.fetch_bulk_prices()
    except ApiError as exc:
        print(f"Failed to fetch bulk market prices: {exc}", file=sys.stderr)
        return 1
    print(f"Loaded {len(bulk_prices)} item price snapshot(s) from bulk endpoint.")

    analysis = analyze_all_opportunities(
        client=client,
        id_mapping=id_mapping,
        bulk_prices=bulk_prices,
        sell_tax_percentage=sell_tax_pct,
        enable_comprehensive=enable_comp,
        max_verify_opportunities=config.max_verify_opportunities,
    )

    api_stats = client.get_stats()
    report_paths = write_reports(
        results_dir=results_dir,
        analysis=analysis,
        sell_tax_percentage=sell_tax_pct,
        bulk_meta=bulk_meta,
        settings_meta=settings_meta,
        api_stats=api_stats,
        missing_id_items=id_mapping.missing_items,
        ids_generated_at=id_mapping.generated_at,
    )

    print_report(
        analysis=analysis,
        sell_tax_percentage=sell_tax_pct,
        bulk_meta=bulk_meta,
        settings_meta=settings_meta,
        api_stats=api_stats,
        missing_id_items=id_mapping.missing_items,
        report_paths=report_paths,
    )

    send_discord_alerts(
        webhook_url=config.discord_webhook,
        opportunities=analysis.opportunities,
        state_path=config.alert_state_file,
        min_profit=config.min_profit,
        cooldown_hours=config.alert_cooldown_hours,
        sell_tax_percentage=sell_tax_pct,
        allow_unverified=config.allow_unverified_alerts,
        dry_run=args.dry_run,
        timeout_seconds=config.request_timeout_seconds,
    )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
