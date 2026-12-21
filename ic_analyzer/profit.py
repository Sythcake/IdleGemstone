"""Profit, seller tax, volume, and comprehensive order-book calculations."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Dict, List, Optional, Tuple

from .api_client import ApiError, IdleClansClient, OrderBook, OrderLevel, PriceSnapshot
from .config import (
    TOOL_FAMILIES,
    UPGRADE_TRANSITIONS,
    gemstone_canonical_name,
    tool_canonical_name,
)
from .id_manager import IdMapping

# Opportunity statuses
STATUS_VERIFIED_PROFITABLE = "verified_profitable"
STATUS_VERIFIED_UNPROFITABLE = "verified_unprofitable"
STATUS_VERIFIED_INSUFFICIENT_LIQUIDITY = "verified_insufficient_liquidity"
STATUS_BULK_PROFITABLE_UNVERIFIED = "bulk_profitable_unverified"
STATUS_UNVERIFIED_API_ERROR = "unverified_api_error"
STATUS_UNPROFITABLE = "unprofitable"
STATUS_INSUFFICIENT_LIQUIDITY = "insufficient_liquidity"
STATUS_MISSING_PRICE = "missing_price"
STATUS_MISSING_ID = "missing_id"

STATUS_LABELS: Dict[str, str] = {
    STATUS_VERIFIED_PROFITABLE: "Verified Profitable",
    STATUS_VERIFIED_UNPROFITABLE: "Verified Unprofitable",
    STATUS_VERIFIED_INSUFFICIENT_LIQUIDITY: "Verified No Liquidity",
    STATUS_BULK_PROFITABLE_UNVERIFIED: "Bulk Screened (Unverified)",
    STATUS_UNVERIFIED_API_ERROR: "Unverified (Book Fetch Failed)",
    STATUS_UNPROFITABLE: "Unprofitable",
    STATUS_INSUFFICIENT_LIQUIDITY: "Insufficient Liquidity",
    STATUS_MISSING_PRICE: "Missing Price",
    STATUS_MISSING_ID: "Missing ID",
}


def calculate_seller_tax(sell_price: float, sell_tax_percentage: float) -> float:
    """Calculate seller-side marketplace tax applied to the selling price."""
    return sell_price * (sell_tax_percentage / 100.0)


@dataclass
class ComprehensiveFill:
    """Exact multi-level execution result across input, gemstone, and output books."""

    max_book_quantity: int  # max units physically fillable before profitability filter
    executable_quantity: int  # units fillable with marginal net profit > 0
    avg_input_price: Optional[float]
    avg_gemstone_unit_price: Optional[float]
    avg_gemstone_total_cost: Optional[float]
    avg_output_price: Optional[float]
    gross_profit_per_upgrade: Optional[float]
    seller_tax_per_upgrade: Optional[float]
    net_profit_per_upgrade: Optional[float]
    total_gross_profit: float
    total_seller_tax: float
    total_net_profit: float
    first_unit_net_profit: Optional[float]
    last_unit_net_profit: Optional[float]
    input_levels_used: int
    gemstone_levels_used: int
    output_levels_used: int


@dataclass
class OpportunityResult:
    """Complete analysis row for a single tool tier upgrade transition."""

    tool_family: str
    input_tier: str
    output_tier: str
    gemstone_tier: str
    gemstone_quantity: int
    input_item_id: Optional[int]
    gemstone_item_id: Optional[int]
    output_item_id: Optional[int]
    input_price_source: Optional[str]
    gemstone_price_source: Optional[str]
    output_price_source: Optional[str]
    # Primary reported values (verified effective averages when verified, else bulk)
    input_purchase_price: Optional[float]
    gemstone_unit_price: Optional[float]
    gemstone_total_cost: Optional[float]
    output_selling_price: Optional[float]
    gross_profit_per_upgrade: Optional[float]
    seller_tax_per_upgrade: Optional[float]
    net_profit_per_upgrade: Optional[float]
    max_executable_quantity: int
    total_potential_net_profit: Optional[float]
    status: str
    verification_status: str
    notes: str = ""
    # Bulk snapshot fields retained for transparency
    bulk_input_price: Optional[int] = None
    bulk_input_volume: Optional[int] = None
    bulk_gemstone_unit_price: Optional[int] = None
    bulk_gemstone_volume: Optional[int] = None
    bulk_output_price: Optional[int] = None
    bulk_output_volume: Optional[int] = None
    bulk_gross_profit_per_upgrade: Optional[float] = None
    bulk_net_profit_per_upgrade: Optional[float] = None
    bulk_max_executable_quantity: int = 0
    # Comprehensive detail fields
    verified_input_levels_used: Optional[int] = None
    verified_gemstone_levels_used: Optional[int] = None
    verified_output_levels_used: Optional[int] = None
    verified_first_unit_net_profit: Optional[float] = None
    verified_last_unit_net_profit: Optional[float] = None

    @property
    def opportunity_key(self) -> str:
        """Stable identifier for cooldown tracking and deduplication."""
        return f"{self.tool_family}:{self.input_tier}->{self.output_tier}"

    @property
    def status_label(self) -> str:
        return STATUS_LABELS.get(self.status, self.status)

    def to_dict(self) -> Dict[str, object]:
        data = asdict(self)
        data["opportunity_key"] = self.opportunity_key
        data["status_label"] = self.status_label
        return data


@dataclass
class AnalysisOutput:
    """Result bundle produced by analyze_all_opportunities."""

    opportunities: List[OpportunityResult]
    missing_from_bulk_ids: List[int]
    individual_fetch_errors: Dict[int, str]
    comprehensive_fetch_errors: Dict[int, str]
    comprehensive_candidates_count: int
    comprehensive_verified_count: int


def _round_money(value: float) -> float:
    return round(value, 2)


def _remaining_levels_copy(levels: List[OrderLevel], descending: bool) -> List[List[int]]:
    sorted_levels = sorted(
        (lv for lv in levels if lv.price > 0 and lv.volume > 0),
        key=lambda lv: lv.price,
        reverse=descending,
    )
    return [[lv.price, lv.volume] for lv in sorted_levels]


def _consume_units(
    book: List[List[int]], idx: int, qty: int
) -> Tuple[Optional[int], int, int]:
    """Preview/consume exact integer units from sorted [price, remaining] levels.

    Does NOT mutate `book` unless full `qty` is available.
    Returns (total_cost_or_None, new_idx, max_level_index_touched).
    """
    needed = qty
    cur = idx
    cost = 0
    touched: List[Tuple[int, int]] = []

    while needed > 0:
        if cur >= len(book):
            return None, idx, -1
        price, rem = book[cur]
        take = min(rem, needed)
        cost += price * take
        touched.append((cur, take))
        needed -= take
        if take == rem:
            cur += 1

    # Commit consumption
    last_touched = idx
    for level_i, take in touched:
        book[level_i][1] -= take
        last_touched = level_i
    return cost, cur, last_touched


def _peek_units_cost(book: List[List[int]], idx: int, qty: int) -> Optional[int]:
    """Compute exact cost to consume `qty` units without mutating `book`."""
    needed = qty
    cur = idx
    cost = 0
    while needed > 0:
        if cur >= len(book):
            return None
        price, rem = book[cur]
        take = min(rem, needed)
        cost += price * take
        needed -= take
        if take == rem:
            cur += 1
    return cost


def evaluate_comprehensive_order_book(
    input_book: OrderBook,
    gem_book: OrderBook,
    output_book: OrderBook,
    gem_qty: int,
    sell_tax_percentage: float,
) -> ComprehensiveFill:
    """Walk order books across price levels to compute exact executable profit.

    Handles both chunk fills (when a single gemstone level covers multiple crafts)
    and straddle fills (when a single craft consuming `gem_qty > 1` spans multiple
    gemstone price levels). Stops immediately when marginal unit net profit <= 0.
    """
    if gem_qty <= 0:
        raise ValueError(f"gem_qty must be >= 1, got {gem_qty}")

    in_levels = _remaining_levels_copy(input_book.sells, descending=False)
    gem_levels = _remaining_levels_copy(gem_book.sells, descending=False)
    out_levels = _remaining_levels_copy(output_book.buys, descending=True)

    total_in_avail = sum(v for _, v in in_levels)
    total_gem_avail = sum(v for _, v in gem_levels)
    total_out_avail = sum(v for _, v in out_levels)
    max_book_qty = min(total_in_avail, total_gem_avail // gem_qty, total_out_avail)

    if max_book_qty <= 0:
        return ComprehensiveFill(
            max_book_quantity=0,
            executable_quantity=0,
            avg_input_price=None,
            avg_gemstone_unit_price=None,
            avg_gemstone_total_cost=None,
            avg_output_price=None,
            gross_profit_per_upgrade=None,
            seller_tax_per_upgrade=None,
            net_profit_per_upgrade=None,
            total_gross_profit=0.0,
            total_seller_tax=0.0,
            total_net_profit=0.0,
            first_unit_net_profit=None,
            last_unit_net_profit=None,
            input_levels_used=0,
            gemstone_levels_used=0,
            output_levels_used=0,
        )

    in_idx = 0
    gem_idx = 0
    out_idx = 0

    exec_qty = 0
    tot_in_cost = 0
    tot_gem_cost = 0
    tot_out_rev = 0
    tot_gross = 0.0
    tot_tax = 0.0
    tot_net = 0.0
    first_net: Optional[float] = None
    last_net: Optional[float] = None
    max_in_touched = -1
    max_gem_touched = -1
    max_out_touched = -1

    while (
        in_idx < len(in_levels)
        and gem_idx < len(gem_levels)
        and out_idx < len(out_levels)
    ):
        in_price, in_rem = in_levels[in_idx]
        gem_price, gem_rem = gem_levels[gem_idx]
        out_price, out_rem = out_levels[out_idx]

        # Fast path: current gemstone level can cover at least 1 full upgrade
        if gem_rem >= gem_qty:
            unit_in_cost = in_price
            unit_gem_cost = gem_price * gem_qty
            unit_out_rev = out_price
            unit_gross = unit_out_rev - unit_in_cost - unit_gem_cost
            unit_tax = calculate_seller_tax(unit_out_rev, sell_tax_percentage)
            unit_net = unit_gross - unit_tax

            if first_net is None:
                first_net = unit_net
            if unit_net <= 0:
                break

            chunk = min(in_rem, gem_rem // gem_qty, out_rem)
            in_levels[in_idx][1] -= chunk
            gem_levels[gem_idx][1] -= chunk * gem_qty
            out_levels[out_idx][1] -= chunk

            max_in_touched = max(max_in_touched, in_idx)
            max_gem_touched = max(max_gem_touched, gem_idx)
            max_out_touched = max(max_out_touched, out_idx)

            if in_levels[in_idx][1] == 0:
                in_idx += 1
            if gem_levels[gem_idx][1] == 0:
                gem_idx += 1
            if out_levels[out_idx][1] == 0:
                out_idx += 1

            exec_qty += chunk
            tot_in_cost += unit_in_cost * chunk
            tot_gem_cost += unit_gem_cost * chunk
            tot_out_rev += unit_out_rev * chunk
            tot_gross += unit_gross * chunk
            tot_tax += unit_tax * chunk
            tot_net += unit_net * chunk
            last_net = unit_net
        else:
            # Straddle path: single upgrade consumes gem_qty across multiple gem levels
            unit_gem_cost = _peek_units_cost(gem_levels, gem_idx, gem_qty)
            if unit_gem_cost is None:
                break
            unit_in_cost = in_price
            unit_out_rev = out_price
            unit_gross = unit_out_rev - unit_in_cost - unit_gem_cost
            unit_tax = calculate_seller_tax(unit_out_rev, sell_tax_percentage)
            unit_net = unit_gross - unit_tax

            if first_net is None:
                first_net = unit_net
            if unit_net <= 0:
                break

            # Commit single unit
            in_levels[in_idx][1] -= 1
            out_levels[out_idx][1] -= 1
            max_in_touched = max(max_in_touched, in_idx)
            max_out_touched = max(max_out_touched, out_idx)
            if in_levels[in_idx][1] == 0:
                in_idx += 1
            if out_levels[out_idx][1] == 0:
                out_idx += 1

            _, new_gem_idx, gem_last = _consume_units(gem_levels, gem_idx, gem_qty)
            gem_idx = new_gem_idx
            max_gem_touched = max(max_gem_touched, gem_last)

            exec_qty += 1
            tot_in_cost += unit_in_cost
            tot_gem_cost += unit_gem_cost
            tot_out_rev += unit_out_rev
            tot_gross += unit_gross
            tot_tax += unit_tax
            tot_net += unit_net
            last_net = unit_net

    if exec_qty == 0:
        # Report top-of-book effective costs for transparency when unprofitable
        first_in = in_levels[0][0]
        first_out = out_levels[0][0]
        first_gem_cost = _peek_units_cost(gem_levels, 0, gem_qty)
        gross_0 = (
            float(first_out - first_in - first_gem_cost)
            if first_gem_cost is not None
            else None
        )
        tax_0 = calculate_seller_tax(first_out, sell_tax_percentage)
        net_0 = gross_0 - tax_0 if gross_0 is not None else None
        return ComprehensiveFill(
            max_book_quantity=max_book_qty,
            executable_quantity=0,
            avg_input_price=float(first_in),
            avg_gemstone_unit_price=(
                _round_money(first_gem_cost / gem_qty)
                if first_gem_cost is not None
                else None
            ),
            avg_gemstone_total_cost=(
                float(first_gem_cost) if first_gem_cost is not None else None
            ),
            avg_output_price=float(first_out),
            gross_profit_per_upgrade=(
                _round_money(gross_0) if gross_0 is not None else None
            ),
            seller_tax_per_upgrade=_round_money(tax_0),
            net_profit_per_upgrade=(
                _round_money(net_0) if net_0 is not None else None
            ),
            total_gross_profit=0.0,
            total_seller_tax=0.0,
            total_net_profit=0.0,
            first_unit_net_profit=(
                _round_money(first_net) if first_net is not None else None
            ),
            last_unit_net_profit=None,
            input_levels_used=1 if in_levels else 0,
            gemstone_levels_used=1 if gem_levels else 0,
            output_levels_used=1 if out_levels else 0,
        )

    return ComprehensiveFill(
        max_book_quantity=max_book_qty,
        executable_quantity=exec_qty,
        avg_input_price=_round_money(tot_in_cost / exec_qty),
        avg_gemstone_unit_price=_round_money(tot_gem_cost / (exec_qty * gem_qty)),
        avg_gemstone_total_cost=_round_money(tot_gem_cost / exec_qty),
        avg_output_price=_round_money(tot_out_rev / exec_qty),
        gross_profit_per_upgrade=_round_money(tot_gross / exec_qty),
        seller_tax_per_upgrade=_round_money(tot_tax / exec_qty),
        net_profit_per_upgrade=_round_money(tot_net / exec_qty),
        total_gross_profit=_round_money(tot_gross),
        total_seller_tax=_round_money(tot_tax),
        total_net_profit=_round_money(tot_net),
        first_unit_net_profit=(
            _round_money(first_net) if first_net is not None else None
        ),
        last_unit_net_profit=(
            _round_money(last_net) if last_net is not None else None
        ),
        input_levels_used=max_in_touched + 1,
        gemstone_levels_used=max_gem_touched + 1,
        output_levels_used=max_out_touched + 1,
    )


def evaluate_bulk_opportunity(
    tool_family: str,
    input_tier: str,
    output_tier: str,
    gemstone_tier: str,
    gemstone_quantity: int,
    input_id: Optional[int],
    gemstone_id: Optional[int],
    output_id: Optional[int],
    prices: Dict[int, PriceSnapshot],
    sell_tax_percentage: float,
    individual_errors: Dict[int, str],
) -> OpportunityResult:
    """Evaluate a single upgrade transition using top-of-book prices."""
    missing_id_names: List[str] = []
    if input_id is None:
        missing_id_names.append(tool_canonical_name(input_tier, tool_family))
    if gemstone_id is None:
        missing_id_names.append(gemstone_canonical_name(gemstone_tier))
    if output_id is None:
        missing_id_names.append(tool_canonical_name(output_tier, tool_family))

    if missing_id_names:
        return OpportunityResult(
            tool_family=tool_family,
            input_tier=input_tier,
            output_tier=output_tier,
            gemstone_tier=gemstone_tier,
            gemstone_quantity=gemstone_quantity,
            input_item_id=input_id,
            gemstone_item_id=gemstone_id,
            output_item_id=output_id,
            input_price_source=None,
            gemstone_price_source=None,
            output_price_source=None,
            input_purchase_price=None,
            gemstone_unit_price=None,
            gemstone_total_cost=None,
            output_selling_price=None,
            gross_profit_per_upgrade=None,
            seller_tax_per_upgrade=None,
            net_profit_per_upgrade=None,
            max_executable_quantity=0,
            total_potential_net_profit=None,
            status=STATUS_MISSING_ID,
            verification_status="skipped_missing_id",
            notes=f"Missing ID(s) in ids.json: {', '.join(missing_id_names)}",
        )

    assert input_id is not None and gemstone_id is not None and output_id is not None
    in_snap = prices.get(input_id)
    gem_snap = prices.get(gemstone_id)
    out_snap = prices.get(output_id)

    missing_price_notes: List[str] = []
    if in_snap is None:
        err = individual_errors.get(input_id)
        label = f"{tool_canonical_name(input_tier, tool_family)} (id={input_id})"
        missing_price_notes.append(f"{label} unavailable" + (f": {err}" if err else ""))
    elif in_snap.lowest_sell_price <= 0:
        missing_price_notes.append(
            f"{tool_canonical_name(input_tier, tool_family)} has no active sell offer"
        )

    if gem_snap is None:
        err = individual_errors.get(gemstone_id)
        label = f"{gemstone_canonical_name(gemstone_tier)} (id={gemstone_id})"
        missing_price_notes.append(f"{label} unavailable" + (f": {err}" if err else ""))
    elif gem_snap.lowest_sell_price <= 0:
        missing_price_notes.append(
            f"{gemstone_canonical_name(gemstone_tier)} has no active sell offer"
        )

    if out_snap is None:
        err = individual_errors.get(output_id)
        label = f"{tool_canonical_name(output_tier, tool_family)} (id={output_id})"
        missing_price_notes.append(f"{label} unavailable" + (f": {err}" if err else ""))
    elif out_snap.highest_buy_price <= 0:
        missing_price_notes.append(
            f"{tool_canonical_name(output_tier, tool_family)} has no active buy offer"
        )

    if missing_price_notes:
        return OpportunityResult(
            tool_family=tool_family,
            input_tier=input_tier,
            output_tier=output_tier,
            gemstone_tier=gemstone_tier,
            gemstone_quantity=gemstone_quantity,
            input_item_id=input_id,
            gemstone_item_id=gemstone_id,
            output_item_id=output_id,
            input_price_source=in_snap.source if in_snap else None,
            gemstone_price_source=gem_snap.source if gem_snap else None,
            output_price_source=out_snap.source if out_snap else None,
            input_purchase_price=(
                float(in_snap.lowest_sell_price)
                if in_snap and in_snap.lowest_sell_price > 0
                else None
            ),
            gemstone_unit_price=(
                float(gem_snap.lowest_sell_price)
                if gem_snap and gem_snap.lowest_sell_price > 0
                else None
            ),
            gemstone_total_cost=(
                float(gem_snap.lowest_sell_price * gemstone_quantity)
                if gem_snap and gem_snap.lowest_sell_price > 0
                else None
            ),
            output_selling_price=(
                float(out_snap.highest_buy_price)
                if out_snap and out_snap.highest_buy_price > 0
                else None
            ),
            gross_profit_per_upgrade=None,
            seller_tax_per_upgrade=None,
            net_profit_per_upgrade=None,
            max_executable_quantity=0,
            total_potential_net_profit=None,
            status=STATUS_MISSING_PRICE,
            verification_status="skipped_missing_price",
            notes="; ".join(missing_price_notes),
            bulk_input_price=in_snap.lowest_sell_price if in_snap else None,
            bulk_input_volume=in_snap.lowest_price_volume if in_snap else None,
            bulk_gemstone_unit_price=gem_snap.lowest_sell_price if gem_snap else None,
            bulk_gemstone_volume=gem_snap.lowest_price_volume if gem_snap else None,
            bulk_output_price=out_snap.highest_buy_price if out_snap else None,
            bulk_output_volume=out_snap.highest_price_volume if out_snap else None,
        )

    assert in_snap is not None and gem_snap is not None and out_snap is not None
    in_price = in_snap.lowest_sell_price
    gem_unit = gem_snap.lowest_sell_price
    gem_cost = gem_unit * gemstone_quantity
    out_price = out_snap.highest_buy_price

    gross = float(out_price - in_price - gem_cost)
    tax = calculate_seller_tax(out_price, sell_tax_percentage)
    net = gross - tax

    max_qty = min(
        in_snap.lowest_price_volume,
        gem_snap.lowest_price_volume // gemstone_quantity,
        out_snap.highest_price_volume,
    )
    total_net = _round_money(net * max_qty) if max_qty > 0 else 0.0

    if net <= 0:
        status = STATUS_UNPROFITABLE
        ver_status = "bulk_only_unprofitable"
        note = ""
    elif max_qty <= 0:
        status = STATUS_INSUFFICIENT_LIQUIDITY
        ver_status = "bulk_only_no_liquidity"
        note = (
            f"Volume bottleneck (in={in_snap.lowest_price_volume}, "
            f"gem={gem_snap.lowest_price_volume}/{gemstone_quantity} req, "
            f"out={out_snap.highest_price_volume})"
        )
    else:
        status = STATUS_BULK_PROFITABLE_UNVERIFIED
        ver_status = "bulk_only"
        note = "Passed bulk screening"

    return OpportunityResult(
        tool_family=tool_family,
        input_tier=input_tier,
        output_tier=output_tier,
        gemstone_tier=gemstone_tier,
        gemstone_quantity=gemstone_quantity,
        input_item_id=input_id,
        gemstone_item_id=gemstone_id,
        output_item_id=output_id,
        input_price_source=in_snap.source,
        gemstone_price_source=gem_snap.source,
        output_price_source=out_snap.source,
        input_purchase_price=float(in_price),
        gemstone_unit_price=float(gem_unit),
        gemstone_total_cost=float(gem_cost),
        output_selling_price=float(out_price),
        gross_profit_per_upgrade=_round_money(gross),
        seller_tax_per_upgrade=_round_money(tax),
        net_profit_per_upgrade=_round_money(net),
        max_executable_quantity=max_qty,
        total_potential_net_profit=total_net,
        status=status,
        verification_status=ver_status,
        notes=note,
        bulk_input_price=in_price,
        bulk_input_volume=in_snap.lowest_price_volume,
        bulk_gemstone_unit_price=gem_unit,
        bulk_gemstone_volume=gem_snap.lowest_price_volume,
        bulk_output_price=out_price,
        bulk_output_volume=out_snap.highest_price_volume,
        bulk_gross_profit_per_upgrade=_round_money(gross),
        bulk_net_profit_per_upgrade=_round_money(net),
        bulk_max_executable_quantity=max_qty,
    )


def _sort_key(opp: OpportunityResult) -> Tuple[int, float, float, str, str]:
    if opp.net_profit_per_upgrade is None:
        return (1, 0.0, 0.0, opp.tool_family, opp.output_tier)
    total = opp.total_potential_net_profit if opp.total_potential_net_profit is not None else 0.0
    return (
        0,
        -opp.net_profit_per_upgrade,
        -total,
        opp.tool_family,
        opp.output_tier,
    )


def analyze_all_opportunities(
    client: IdleClansClient,
    id_mapping: IdMapping,
    bulk_prices: Dict[int, PriceSnapshot],
    sell_tax_percentage: float,
    enable_comprehensive: bool = True,
    max_verify_opportunities: int = 20,
) -> AnalysisOutput:
    """Run full 91-opportunity scan: bulk -> missing individual fallback -> order-book check."""
    prices: Dict[int, PriceSnapshot] = dict(bulk_prices)

    # Identify ONLY required valid IDs missing from the bulk snapshot (deduplicated)
    required_ids = id_mapping.all_valid_ids()
    missing_from_bulk = [iid for iid in required_ids if iid not in prices]

    individual_errors: Dict[int, str] = {}
    if missing_from_bulk:
        print(
            f"Fetching individual prices for {len(missing_from_bulk)} "
            f"item(s) absent from bulk snapshot: {missing_from_bulk}"
        )
        for item_id in missing_from_bulk:
            try:
                prices[item_id] = client.fetch_item_price(item_id)
            except ApiError as exc:
                individual_errors[item_id] = str(exc)
                print(f"  [warn] Individual fetch failed for item {item_id}: {exc}")

    # Screen all 13 x 7 = 91 adjacent tier transitions
    opportunities: List[OpportunityResult] = []
    for family_display, _ in TOOL_FAMILIES:
        for in_tier, out_tier, gem_tier, gem_qty in UPGRADE_TRANSITIONS:
            opp = evaluate_bulk_opportunity(
                tool_family=family_display,
                input_tier=in_tier,
                output_tier=out_tier,
                gemstone_tier=gem_tier,
                gemstone_quantity=gem_qty,
                input_id=id_mapping.get_tool_id(in_tier, family_display),
                gemstone_id=id_mapping.get_gemstone_id(gem_tier),
                output_id=id_mapping.get_tool_id(out_tier, family_display),
                prices=prices,
                sell_tax_percentage=sell_tax_percentage,
                individual_errors=individual_errors,
            )
            opportunities.append(opp)

    # Identify candidates passing bulk screening for comprehensive verification
    candidates = [
        opp
        for opp in opportunities
        if opp.status == STATUS_BULK_PROFITABLE_UNVERIFIED
    ]
    candidates.sort(key=_sort_key)

    comp_errors: Dict[int, str] = {}
    verified_count = 0

    if enable_comprehensive and max_verify_opportunities > 0 and candidates:
        to_verify = candidates[:max_verify_opportunities]
        skipped = candidates[max_verify_opportunities:]
        for opp in skipped:
            opp.notes = (
                f"Passed bulk screening (beyond MAX_VERIFY_OPPORTUNITIES={max_verify_opportunities})"
            )

        print(
            f"Verifying top {len(to_verify)} of {len(candidates)} "
            "bulk-profitable opportunity(ies) via comprehensive order books..."
        )
        for opp in to_verify:
            assert (
                opp.input_item_id is not None
                and opp.gemstone_item_id is not None
                and opp.output_item_id is not None
            )
            try:
                in_book = client.fetch_comprehensive_price(opp.input_item_id)
                gem_book = client.fetch_comprehensive_price(opp.gemstone_item_id)
                out_book = client.fetch_comprehensive_price(opp.output_item_id)
            except ApiError as exc:
                for failed_id in (
                    opp.input_item_id,
                    opp.gemstone_item_id,
                    opp.output_item_id,
                ):
                    if str(failed_id) in str(exc):
                        comp_errors[failed_id] = str(exc)
                opp.status = STATUS_UNVERIFIED_API_ERROR
                opp.verification_status = "comprehensive_fetch_failed"
                opp.notes = f"Comprehensive order-book verification failed: {exc}"
                print(
                    f"  [warn] Verification failed for {opp.opportunity_key}: {exc}"
                )
                continue

            fill = evaluate_comprehensive_order_book(
                input_book=in_book,
                gem_book=gem_book,
                output_book=out_book,
                gem_qty=opp.gemstone_quantity,
                sell_tax_percentage=sell_tax_percentage,
            )
            verified_count += 1

            opp.verified_input_levels_used = fill.input_levels_used
            opp.verified_gemstone_levels_used = fill.gemstone_levels_used
            opp.verified_output_levels_used = fill.output_levels_used
            opp.verified_first_unit_net_profit = fill.first_unit_net_profit
            opp.verified_last_unit_net_profit = fill.last_unit_net_profit

            if fill.max_book_quantity == 0:
                opp.status = STATUS_VERIFIED_INSUFFICIENT_LIQUIDITY
                opp.verification_status = "verified_no_liquidity"
                opp.max_executable_quantity = 0
                opp.total_potential_net_profit = 0.0
                opp.notes = "Comprehensive order book has insufficient depth for 1 upgrade"
            elif fill.executable_quantity == 0:
                opp.status = STATUS_VERIFIED_UNPROFITABLE
                opp.verification_status = "verified_unprofitable"
                opp.input_purchase_price = fill.avg_input_price
                opp.gemstone_unit_price = fill.avg_gemstone_unit_price
                opp.gemstone_total_cost = fill.avg_gemstone_total_cost
                opp.output_selling_price = fill.avg_output_price
                opp.gross_profit_per_upgrade = fill.gross_profit_per_upgrade
                opp.seller_tax_per_upgrade = fill.seller_tax_per_upgrade
                opp.net_profit_per_upgrade = fill.net_profit_per_upgrade
                opp.max_executable_quantity = 0
                opp.total_potential_net_profit = 0.0
                opp.notes = "Comprehensive order book shows no profitable executable unit"
            else:
                opp.status = STATUS_VERIFIED_PROFITABLE
                opp.verification_status = "verified_comprehensive"
                opp.input_purchase_price = fill.avg_input_price
                opp.gemstone_unit_price = fill.avg_gemstone_unit_price
                opp.gemstone_total_cost = fill.avg_gemstone_total_cost
                opp.output_selling_price = fill.avg_output_price
                opp.gross_profit_per_upgrade = fill.gross_profit_per_upgrade
                opp.seller_tax_per_upgrade = fill.seller_tax_per_upgrade
                opp.net_profit_per_upgrade = fill.net_profit_per_upgrade
                opp.max_executable_quantity = fill.executable_quantity
                opp.total_potential_net_profit = fill.total_net_profit
                note_parts = [
                    f"Order-book verified ({fill.executable_quantity} qty across "
                    f"in:{fill.input_levels_used}/gem:{fill.gemstone_levels_used}/out:{fill.output_levels_used} levels)"
                ]
                if fill.executable_quantity < opp.bulk_max_executable_quantity:
                    note_parts.append(
                        f"lower than bulk qty {opp.bulk_max_executable_quantity}"
                    )
                elif fill.executable_quantity > opp.bulk_max_executable_quantity:
                    note_parts.append(
                        f"deeper than bulk qty {opp.bulk_max_executable_quantity}"
                    )
                opp.notes = "; ".join(note_parts)
    elif not enable_comprehensive and candidates:
        for opp in candidates:
            opp.notes = "Comprehensive verification disabled (bulk-only)"

    opportunities.sort(key=_sort_key)

    return AnalysisOutput(
        opportunities=opportunities,
        missing_from_bulk_ids=missing_from_bulk,
        individual_fetch_errors=individual_errors,
        comprehensive_fetch_errors=comp_errors,
        comprehensive_candidates_count=len(candidates),
        comprehensive_verified_count=verified_count,
    )
