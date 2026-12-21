"""Console table display and CSV/JSON report writers."""

from __future__ import annotations

import csv
import json
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional

from .api_client import ApiResponseMeta
from .profit import (
    STATUS_BULK_PROFITABLE_UNVERIFIED,
    STATUS_INSUFFICIENT_LIQUIDITY,
    STATUS_MISSING_ID,
    STATUS_MISSING_PRICE,
    STATUS_UNPROFITABLE,
    STATUS_UNVERIFIED_API_ERROR,
    STATUS_VERIFIED_INSUFFICIENT_LIQUIDITY,
    STATUS_VERIFIED_PROFITABLE,
    STATUS_VERIFIED_UNPROFITABLE,
    AnalysisOutput,
    OpportunityResult,
)

CSV_COLUMNS = (
    "tool_family",
    "input_tier",
    "output_tier",
    "gemstone_tier",
    "gemstone_quantity",
    "input_item_id",
    "gemstone_item_id",
    "output_item_id",
    "input_price_source",
    "gemstone_price_source",
    "output_price_source",
    "input_purchase_price",
    "gemstone_unit_price",
    "gemstone_total_cost",
    "output_selling_price",
    "gross_profit_per_upgrade",
    "seller_tax_per_upgrade",
    "net_profit_per_upgrade",
    "max_executable_quantity",
    "total_potential_net_profit",
    "status",
    "status_label",
    "verification_status",
    "bulk_gross_profit_per_upgrade",
    "bulk_net_profit_per_upgrade",
    "bulk_max_executable_quantity",
    "verified_input_levels_used",
    "verified_gemstone_levels_used",
    "verified_output_levels_used",
    "notes",
)


def _fmt_num(val: Optional[float]) -> str:
    if val is None:
        return "-"
    if abs(val) >= 100 or val == int(val):
        return f"{val:,.0f}"
    return f"{val:,.2f}"


def write_reports(
    results_dir: str,
    analysis: AnalysisOutput,
    sell_tax_percentage: float,
    bulk_meta: ApiResponseMeta,
    settings_meta: ApiResponseMeta,
    api_stats: Dict[str, int],
    missing_id_items: List[str],
    ids_generated_at: Optional[str],
) -> Dict[str, str]:
    """Write results/results.csv and results/results.json."""
    out_dir = Path(results_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / "results.csv"
    json_path = out_dir / "results.json"

    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for opp in analysis.opportunities:
            row = opp.to_dict()
            writer.writerow({col: row.get(col, "") for col in CSV_COLUMNS})

    status_counts = dict(Counter(opp.status for opp in analysis.opportunities))

    report_payload: Dict[str, Any] = {
        "scan_metadata": {
            "downloaded_at_utc": bulk_meta.downloaded_at_utc,
            "bulk_http_date": bulk_meta.http_date,
            "bulk_cache_headers": bulk_meta.cache_headers,
            "market_settings_http_date": settings_meta.http_date,
            "market_settings_cache_headers": settings_meta.cache_headers,
            "price_update_timestamp_exposed": False,
            "freshness_note": (
                "The Idle Clans API does not expose an actual price-update timestamp. "
                "The HTTP Date header indicates server response time only, not when market prices changed."
            ),
            "seller_tax_percentage": sell_tax_percentage,
            "seller_tax_unit": "percent_of_selling_price",
            "ids_generated_at": ids_generated_at,
            "missing_ids_in_config": missing_id_items,
            "missing_from_bulk_ids": analysis.missing_from_bulk_ids,
            "individual_fetch_errors": analysis.individual_fetch_errors,
            "comprehensive_fetch_errors": analysis.comprehensive_fetch_errors,
            "comprehensive_candidates_count": analysis.comprehensive_candidates_count,
            "comprehensive_verified_count": analysis.comprehensive_verified_count,
            "api_stats": api_stats,
        },
        "summary": {
            "total_opportunities": len(analysis.opportunities),
            "status_counts": status_counts,
        },
        "opportunities": [opp.to_dict() for opp in analysis.opportunities],
    }

    with json_path.open("w", encoding="utf-8") as handle:
        json.dump(report_payload, handle, indent=2, ensure_ascii=False)
        handle.write("\n")

    return {"csv": str(csv_path), "json": str(json_path)}


def print_report(
    analysis: AnalysisOutput,
    sell_tax_percentage: float,
    bulk_meta: ApiResponseMeta,
    settings_meta: ApiResponseMeta,
    api_stats: Dict[str, int],
    missing_id_items: List[str],
    report_paths: Dict[str, str],
) -> None:
    """Print scan metadata, status summary, and all 91 sorted opportunities."""
    counts = Counter(opp.status for opp in analysis.opportunities)

    print("\n" + "=" * 126)
    print("IDLE CLANS GEMSTONE UPGRADE PROFIT ANALYZER")
    print("=" * 126)
    print(f"Local Download (UTC) : {bulk_meta.downloaded_at_utc}")
    print(f"Bulk HTTP Date       : {bulk_meta.http_date or 'not provided'}")
    print(
        f"Bulk Cache Headers   : {bulk_meta.cache_headers or 'none exposed by API'}"
    )
    print(
        f"Market Settings Date : {settings_meta.http_date or 'not provided'} "
        f"| Seller Tax: {sell_tax_percentage:g}%"
    )
    print(
        "Freshness Notice     : API does NOT expose an actual price-update timestamp "
        "(HTTP Date is response time only)."
    )
    print(
        f"API Requests         : bulk={api_stats.get('bulk_price_requests', 0)}, "
        f"settings={api_stats.get('market_settings_requests', 0)}, "
        f"individual={api_stats.get('individual_price_requests', 0)} "
        f"(fail={api_stats.get('individual_price_failures', 0)}), "
        f"comprehensive={api_stats.get('comprehensive_price_requests', 0)} "
        f"(cache_hits={api_stats.get('comprehensive_cache_hits', 0)}, "
        f"fail={api_stats.get('comprehensive_price_failures', 0)}), "
        f"metadata={api_stats.get('metadata_requests', 0)}"
    )
    if missing_id_items:
        print(f"Missing IDs          : {len(missing_id_items)} -> {', '.join(missing_id_items)}")
    if analysis.missing_from_bulk_ids:
        print(
            f"Bulk Fallback IDs    : {len(analysis.missing_from_bulk_ids)} "
            f"(fetched individually): {analysis.missing_from_bulk_ids}"
        )
    if analysis.individual_fetch_errors:
        print(f"Individual Errors    : {analysis.individual_fetch_errors}")

    print("-" * 126)
    print(
        f"Summary ({len(analysis.opportunities)} total) | "
        f"Verified Profitable: {counts.get(STATUS_VERIFIED_PROFITABLE, 0)} | "
        f"Bulk Only: {counts.get(STATUS_BULK_PROFITABLE_UNVERIFIED, 0)} | "
        f"Book Error: {counts.get(STATUS_UNVERIFIED_API_ERROR, 0)} | "
        f"Verified Unprof/NoLiq: {counts.get(STATUS_VERIFIED_UNPROFITABLE, 0) + counts.get(STATUS_VERIFIED_INSUFFICIENT_LIQUIDITY, 0)} | "
        f"Unprofitable: {counts.get(STATUS_UNPROFITABLE, 0)} | "
        f"No Liquidity: {counts.get(STATUS_INSUFFICIENT_LIQUIDITY, 0)} | "
        f"Missing Price: {counts.get(STATUS_MISSING_PRICE, 0)} | "
        f"Missing ID: {counts.get(STATUS_MISSING_ID, 0)}"
    )
    print("-" * 126)

    header = (
        f"{'Tool':<20} {'Transition':<25} {'Gem':<16} "
        f"{'In Price':>12} {'Gem Cost':>12} {'Out Price':>12} "
        f"{'Gross':>12} {'Net/Upg':>12} {'Qty':>5} {'Total Net':>13}  {'Status'}"
    )
    print(header)
    print("-" * 126)
    for opp in analysis.opportunities:
        transition = f"{opp.input_tier}->{opp.output_tier}"
        gem_str = (
            f"{opp.gemstone_quantity}x {opp.gemstone_tier}"
            if opp.gemstone_quantity > 1
            else opp.gemstone_tier
        )
        print(
            f"{opp.tool_family:<20} {transition:<25} {gem_str:<16} "
            f"{_fmt_num(opp.input_purchase_price):>12} "
            f"{_fmt_num(opp.gemstone_total_cost):>12} "
            f"{_fmt_num(opp.output_selling_price):>12} "
            f"{_fmt_num(opp.gross_profit_per_upgrade):>12} "
            f"{_fmt_num(opp.net_profit_per_upgrade):>12} "
            f"{opp.max_executable_quantity:>5} "
            f"{_fmt_num(opp.total_potential_net_profit):>13}  "
            f"{opp.status_label}"
        )

    print("-" * 126)
    print(f"Saved CSV  : {report_paths['csv']}")
    print(f"Saved JSON : {report_paths['json']}")
    print("=" * 126)
