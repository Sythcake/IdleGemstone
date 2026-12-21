"""Unit tests for Idle Clans Gemstone Upgrade Profit Analyzer."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import requests

from ic_analyzer.api_client import ApiError, IdleClansClient, OrderBook, OrderLevel, PriceSnapshot
from ic_analyzer.id_manager import IdMapping, load_ids, match_catalogue_items
from ic_analyzer.notifier import load_alert_state, select_alert_candidates, send_discord_alerts
from ic_analyzer.profit import (
    STATUS_BULK_PROFITABLE_UNVERIFIED,
    STATUS_INSUFFICIENT_LIQUIDITY,
    STATUS_MISSING_ID,
    STATUS_MISSING_PRICE,
    STATUS_UNPROFITABLE,
    STATUS_UNVERIFIED_API_ERROR,
    STATUS_VERIFIED_INSUFFICIENT_LIQUIDITY,
    STATUS_VERIFIED_PROFITABLE,
    STATUS_VERIFIED_UNPROFITABLE,
    analyze_all_opportunities,
    calculate_seller_tax,
    evaluate_bulk_opportunity,
    evaluate_comprehensive_order_book,
)


def _make_mapping(overrides: Dict[str, int] | None = None, drop: List[str] | None = None) -> IdMapping:
    """Build a synthetic complete IdMapping (104 tools + 7 gemstones) for testing."""
    from ic_analyzer.id_manager import expected_gemstone_specs, expected_tool_specs

    tools: Dict[str, int] = {}
    gems: Dict[str, int] = {}
    drop_set = set(drop or [])
    next_id = 1000
    for canonical, _ in expected_tool_specs():
        if canonical not in drop_set:
            tools[canonical] = (overrides or {}).get(canonical, next_id)
        next_id += 1
    for canonical, _ in expected_gemstone_specs():
        if canonical not in drop_set:
            gems[canonical] = (overrides or {}).get(canonical, next_id)
        next_id += 1
    missing = list(drop or [])
    return IdMapping(tools=tools, gemstones=gems, missing_items=missing)


class TestProfitAndTax(unittest.TestCase):
    def test_seller_tax_calculation(self) -> None:
        self.assertAlmostEqual(calculate_seller_tax(100_000_000, 1.0), 1_000_000.0)
        self.assertAlmostEqual(calculate_seller_tax(500_000, 2.5), 12_500.0)
        self.assertAlmostEqual(calculate_seller_tax(1000, 0.0), 0.0)

    def test_bulk_profit_single_gemstone_and_volume_bottleneck(self) -> None:
        prices = {
            1: PriceSnapshot(1, lowest_sell_price=1_000_000, lowest_price_volume=5, highest_buy_price=800_000, highest_price_volume=2, source="bulk"),
            2: PriceSnapshot(2, lowest_sell_price=2_000_000, lowest_price_volume=3, highest_buy_price=1_500_000, highest_price_volume=4, source="bulk"),
            3: PriceSnapshot(3, lowest_sell_price=5_000_000, lowest_price_volume=9, highest_buy_price=4_000_000, highest_price_volume=2, source="bulk"),
        }
        opp = evaluate_bulk_opportunity(
            tool_family="Pickaxe",
            input_tier="Outstanding",
            output_tier="Godlike",
            gemstone_tier="Godlike",
            gemstone_quantity=1,
            input_id=1,
            gemstone_id=2,
            output_id=3,
            prices=prices,
            sell_tax_percentage=1.0,
            individual_errors={},
        )
        # Gross = 4M - 1M - 2M = 1M; Tax = 1% of 4M = 40k; Net = 960k; Qty = min(5, 3, 2) = 2
        self.assertEqual(opp.status, STATUS_BULK_PROFITABLE_UNVERIFIED)
        self.assertEqual(opp.gross_profit_per_upgrade, 1_000_000.0)
        self.assertEqual(opp.seller_tax_per_upgrade, 40_000.0)
        self.assertEqual(opp.net_profit_per_upgrade, 960_000.0)
        self.assertEqual(opp.max_executable_quantity, 2)
        self.assertEqual(opp.total_potential_net_profit, 1_920_000.0)

    def test_bulk_profit_three_otherworldly_gemstones_volume(self) -> None:
        prices = {
            1: PriceSnapshot(1, lowest_sell_price=4_000_000, lowest_price_volume=10, highest_buy_price=3_000_000, highest_price_volume=1, source="bulk"),
            2: PriceSnapshot(2, lowest_sell_price=90_000_000, lowest_price_volume=5, highest_buy_price=85_000_000, highest_price_volume=1, source="bulk"),
            3: PriceSnapshot(3, lowest_sell_price=320_000_000, lowest_price_volume=1, highest_buy_price=300_000_000, highest_price_volume=4, source="bulk"),
        }
        opp = evaluate_bulk_opportunity(
            tool_family="Pickaxe",
            input_tier="Godlike",
            output_tier="Otherworldly",
            gemstone_tier="Otherworldly",
            gemstone_quantity=3,
            input_id=1,
            gemstone_id=2,
            output_id=3,
            prices=prices,
            sell_tax_percentage=1.0,
            individual_errors={},
        )
        # Gem cost = 3 * 90M = 270M; Gross = 300M - 4M - 270M = 26M; Tax = 3M; Net = 23M
        # Gem volume 5 // 3 = 1 -> max qty = min(10, 1, 4) = 1
        self.assertEqual(opp.gemstone_total_cost, 270_000_000.0)
        self.assertEqual(opp.gross_profit_per_upgrade, 26_000_000.0)
        self.assertEqual(opp.seller_tax_per_upgrade, 3_000_000.0)
        self.assertEqual(opp.net_profit_per_upgrade, 23_000_000.0)
        self.assertEqual(opp.max_executable_quantity, 1)
        self.assertEqual(opp.total_potential_net_profit, 23_000_000.0)

    def test_insufficient_liquidity_when_only_two_otherworldly_gems(self) -> None:
        prices = {
            1: PriceSnapshot(1, 4_000_000, 5, 3_000_000, 1, "bulk"),
            2: PriceSnapshot(2, 90_000_000, 2, 85_000_000, 1, "bulk"),  # 2 < 3 needed
            3: PriceSnapshot(3, 320_000_000, 1, 300_000_000, 5, "bulk"),
        }
        opp = evaluate_bulk_opportunity(
            "Pickaxe", "Godlike", "Otherworldly", "Otherworldly", 3, 1, 2, 3, prices, 1.0, {}
        )
        self.assertEqual(opp.status, STATUS_INSUFFICIENT_LIQUIDITY)
        self.assertEqual(opp.max_executable_quantity, 0)

    def test_unprofitable_after_tax(self) -> None:
        # Gross = 100000 - 49500 - 50000 = +500, but 1% tax on 100000 = 1000 -> Net = -500
        prices = {
            1: PriceSnapshot(1, 49_500, 5, 40_000, 5, "bulk"),
            2: PriceSnapshot(2, 50_000, 5, 45_000, 5, "bulk"),
            3: PriceSnapshot(3, 110_000, 5, 100_000, 5, "bulk"),
        }
        opp = evaluate_bulk_opportunity(
            "Saw", "Normal", "Refined", "Refined", 1, 1, 2, 3, prices, 1.0, {}
        )
        self.assertEqual(opp.status, STATUS_UNPROFITABLE)
        self.assertEqual(opp.gross_profit_per_upgrade, 500.0)
        self.assertEqual(opp.seller_tax_per_upgrade, 1_000.0)
        self.assertEqual(opp.net_profit_per_upgrade, -500.0)

    def test_missing_id_and_zero_price(self) -> None:
        opp_id = evaluate_bulk_opportunity(
            "Rake", "Normal", "Refined", "Refined", 1, None, 2, 3, {}, 1.0, {}
        )
        self.assertEqual(opp_id.status, STATUS_MISSING_ID)
        self.assertIn("Normal Rake", opp_id.notes)

        prices = {
            1: PriceSnapshot(1, 0, 0, 0, 0, "individual"),
            2: PriceSnapshot(2, 50_000, 5, 40_000, 5, "bulk"),
            3: PriceSnapshot(3, 120_000, 5, 100_000, 5, "bulk"),
        }
        opp_price = evaluate_bulk_opportunity(
            "Rake", "Normal", "Refined", "Refined", 1, 1, 2, 3, prices, 1.0, {}
        )
        self.assertEqual(opp_price.status, STATUS_MISSING_PRICE)


class TestComprehensiveOrderBook(unittest.TestCase):
    def test_multilevel_straddle_fill_and_stop_on_unprofitable(self) -> None:
        # Godlike -> Otherworldly (gem_qty = 3)
        # Unit 1: in=4M, gem=2*90M + 1*95M = 275M, out=300M -> gross=21M, tax=3M, net=18M (profitable)
        # Unit 2: in=5M, gem=3*95M = 285M, out=290M -> gross=0, tax=2.9M, net=-2.9M (STOP)
        in_book = OrderBook(
            1,
            sells=[OrderLevel(4_000_000, 1), OrderLevel(5_000_000, 2)],
            buys=[],
        )
        gem_book = OrderBook(
            2,
            sells=[OrderLevel(90_000_000, 2), OrderLevel(95_000_000, 5)],
            buys=[],
        )
        out_book = OrderBook(
            3,
            sells=[],
            buys=[OrderLevel(300_000_000, 1), OrderLevel(290_000_000, 2)],
        )
        fill = evaluate_comprehensive_order_book(in_book, gem_book, out_book, gem_qty=3, sell_tax_percentage=1.0)
        self.assertEqual(fill.max_book_quantity, 2)
        self.assertEqual(fill.executable_quantity, 1)
        self.assertEqual(fill.total_net_profit, 18_000_000.0)
        self.assertEqual(fill.gemstone_levels_used, 2)
        self.assertAlmostEqual(fill.avg_gemstone_total_cost or 0, 275_000_000.0)

    def test_multilevel_chunk_fill_stops_before_bad_level(self) -> None:
        # 2 profitable units across 2 levels, 3rd unit loses money
        in_book = OrderBook(1, sells=[OrderLevel(100, 5)], buys=[])
        gem_book = OrderBook(2, sells=[OrderLevel(100, 2), OrderLevel(1000, 3)], buys=[])
        out_book = OrderBook(3, sells=[], buys=[OrderLevel(500, 2), OrderLevel(400, 3)])
        fill = evaluate_comprehensive_order_book(in_book, gem_book, out_book, gem_qty=1, sell_tax_percentage=1.0)
        # Per unit: 500 - 100 - 100 - 5 = 295, qty = 2 -> total = 590
        self.assertEqual(fill.executable_quantity, 2)
        self.assertEqual(fill.total_net_profit, 590.0)
        self.assertEqual(fill.net_profit_per_upgrade, 295.0)

    def test_empty_book_reports_zero_book_qty(self) -> None:
        fill = evaluate_comprehensive_order_book(
            OrderBook(1, [], []),
            OrderBook(2, [OrderLevel(100, 5)], []),
            OrderBook(3, [], [OrderLevel(500, 5)]),
            gem_qty=1,
            sell_tax_percentage=1.0,
        )
        self.assertEqual(fill.max_book_quantity, 0)
        self.assertEqual(fill.executable_quantity, 0)


class TestFallbackAndCaching(unittest.TestCase):
    def test_individual_fallback_only_for_missing_ids_and_handles_failure(self) -> None:
        mapping = _make_mapping()
        in_id = mapping.get_tool_id("Normal", "Pickaxe")
        out_id = mapping.get_tool_id("Refined", "Pickaxe")
        gem_id = mapping.get_gemstone_id("Refined")
        fail_id = mapping.get_tool_id("Great", "Rake")
        assert in_id is not None and out_id is not None and gem_id is not None and fail_id is not None

        bulk: Dict[int, PriceSnapshot] = {}
        for iid in mapping.all_valid_ids():
            if iid in (out_id, fail_id):
                continue
            bulk[iid] = PriceSnapshot(iid, 100_000, 5, 50_000, 5, "bulk")
        # Make Normal Pickaxe -> Refined Pickaxe profitable using individual fallback for out_id
        bulk[in_id] = PriceSnapshot(in_id, 1000, 4, 500, 4, "bulk")
        bulk[gem_id] = PriceSnapshot(gem_id, 20_000, 3, 15_000, 3, "bulk")

        mock_client = MagicMock(spec=IdleClansClient)

        def fake_individual(item_id: int) -> PriceSnapshot:
            if item_id == out_id:
                return PriceSnapshot(out_id, 120_000, 2, 100_000, 2, "individual")
            raise ApiError(f"HTTP 500 for {item_id}")

        mock_client.fetch_item_price.side_effect = fake_individual
        mock_client.fetch_comprehensive_price.side_effect = lambda iid: {
            in_id: OrderBook(in_id, [OrderLevel(1000, 4)], []),
            gem_id: OrderBook(gem_id, [OrderLevel(20_000, 3)], []),
            out_id: OrderBook(out_id, [], [OrderLevel(100_000, 2)]),
        }[iid]

        output = analyze_all_opportunities(
            client=mock_client,
            id_mapping=mapping,
            bulk_prices=bulk,
            sell_tax_percentage=1.0,
            enable_comprehensive=True,
            max_verify_opportunities=10,
        )

        # Must request individual prices ONLY for the 2 missing IDs (deduplicated!)
        called_ids = [c.args[0] for c in mock_client.fetch_item_price.call_args_list]
        self.assertCountEqual(called_ids, [out_id, fail_id])
        self.assertEqual(len(output.opportunities), 91)
        self.assertIn(fail_id, output.individual_fetch_errors)

        pick_opp = next(o for o in output.opportunities if o.opportunity_key == "Pickaxe:Normal->Refined")
        self.assertEqual(pick_opp.status, STATUS_VERIFIED_PROFITABLE)
        self.assertEqual(pick_opp.output_price_source, "individual")
        self.assertEqual(pick_opp.max_executable_quantity, 2)

        rake_opp = next(o for o in output.opportunities if o.opportunity_key == "Rake:Refined->Great")
        self.assertEqual(rake_opp.status, STATUS_MISSING_PRICE)

        # Metadata must never be touched
        mock_client.fetch_item_metadata.assert_not_called()

    def test_comprehensive_error_marks_unverified(self) -> None:
        mapping = _make_mapping()
        in_id = mapping.get_tool_id("Normal", "Saw")
        out_id = mapping.get_tool_id("Refined", "Saw")
        gem_id = mapping.get_gemstone_id("Refined")
        assert in_id is not None and out_id is not None and gem_id is not None

        bulk: Dict[int, PriceSnapshot] = {}
        for iid in mapping.all_valid_ids():
            bulk[iid] = PriceSnapshot(iid, 100_000, 5, 50_000, 5, "bulk")
        bulk[in_id] = PriceSnapshot(in_id, 1000, 5, 500, 5, "bulk")
        bulk[gem_id] = PriceSnapshot(gem_id, 10_000, 5, 5_000, 5, "bulk")
        bulk[out_id] = PriceSnapshot(out_id, 200_000, 5, 100_000, 5, "bulk")

        mock_client = MagicMock(spec=IdleClansClient)
        mock_client.fetch_comprehensive_price.side_effect = ApiError("timeout on book")

        output = analyze_all_opportunities(
            client=mock_client,
            id_mapping=mapping,
            bulk_prices=bulk,
            sell_tax_percentage=1.0,
            enable_comprehensive=True,
        )
        saw_opp = next(o for o in output.opportunities if o.opportunity_key == "Saw:Normal->Refined")
        self.assertEqual(saw_opp.status, STATUS_UNVERIFIED_API_ERROR)

    def test_client_caches_comprehensive_per_scan(self) -> None:
        fake_session = MagicMock()
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.headers = {"Date": "Mon, 21 Dec 2026 14:33:15 GMT"}
        fake_resp.json.return_value = {
            "itemId": 787,
            "lowestSellPricesWithVolume": [{"key": 99_000_000, "value": 2.0}],
            "highestBuyPricesWithVolume": [{"key": 95_000_000, "value": 1.0}],
        }
        fake_session.get.return_value = fake_resp

        client = IdleClansClient("https://query.idleclans.com/api", session=fake_session)
        b1 = client.fetch_comprehensive_price(787)
        b2 = client.fetch_comprehensive_price(787)
        self.assertEqual(b1, b2)
        self.assertEqual(fake_session.get.call_count, 1)
        self.assertEqual(client.get_stats()["comprehensive_cache_hits"], 1)


class TestMetadataMatchingAndPersistence(unittest.TestCase):
    def test_strict_matching_avoids_heavy_hammer_and_cooking_pants(self) -> None:
        catalogue = [
            {"id": 151, "name": "Normal heavy hammer", "nameLocKey": "normal_heavy_hammer", "tradeable": True, "discontinued": False},
            {"id": 287, "name": "Normal hammer", "nameLocKey": "normal_hammer", "tradeable": True, "discontinued": False},
            {"id": 898, "name": "cooking_pants", "nameLocKey": "cooking_pants", "tradeable": False, "discontinued": False},
            {"id": 289, "name": "Normal cooking pan", "nameLocKey": "normal_cooking_pan", "tradeable": True, "discontinued": False},
            {"id": 800, "name": "otherworldly_hatchet", "nameLocKey": "otherworldly_hatchet", "tradeable": True, "discontinued": False},
            {"id": 948, "name": "normal_brush", "nameLocKey": "normal_brush", "tradeable": True, "discontinued": False},
            {"id": 787, "name": "otherworldly_gemstone", "nameLocKey": "otherworldly_gemstone", "tradeable": True, "discontinued": False},
        ]
        tools, gems, missing, ambiguous = match_catalogue_items(catalogue)
        self.assertEqual(tools["Normal Hammer"], 287)
        self.assertEqual(tools["Normal Cooking Pan"], 289)
        self.assertEqual(tools["Otherworldly Hatchet"], 800)
        self.assertEqual(tools["Normal Brush"], 948)
        self.assertEqual(gems["Otherworldly Gemstone"], 787)
        self.assertEqual(ambiguous, {})
        self.assertIn("Godlike Hammer", missing)

    def test_load_ids_reports_missing_without_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ids.json"
            path.write_text(json.dumps({"tools": {"Normal Pickaxe": 53}, "gemstones": {}}), encoding="utf-8")
            mapping = load_ids(str(path))
            self.assertEqual(mapping.get_tool_id("Normal", "Pickaxe"), 53)
            self.assertIsNone(mapping.get_tool_id("Refined", "Pickaxe"))
            self.assertIn("Refined Pickaxe", mapping.missing_items)


class TestDiscordCooldown(unittest.TestCase):
    def _sample_opp(
        self,
        family: str,
        net: float,
        status: str = STATUS_VERIFIED_PROFITABLE,
        qty: int = 2,
    ):
        prices = {
            1: PriceSnapshot(1, 1000, qty, 500, qty, "bulk"),
            2: PriceSnapshot(2, 1000, qty, 500, qty, "bulk"),
            3: PriceSnapshot(3, 5000, qty, 4000, qty, "bulk"),
        }
        opp = evaluate_bulk_opportunity(family, "Normal", "Refined", "Refined", 1, 1, 2, 3, prices, 1.0, {})
        opp.status = status
        opp.net_profit_per_upgrade = net
        opp.total_potential_net_profit = net * qty
        opp.max_executable_quantity = qty
        return opp

    def test_cooldown_persistence_and_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = str(Path(tmp) / "alert_state.json")
            t0 = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
            opp_hi = self._sample_opp("Pickaxe", 500_000)
            opp_lo = self._sample_opp("Saw", 200_000)
            opp_unver = self._sample_opp("Rake", 900_000, status=STATUS_BULK_PROFITABLE_UNVERIFIED)

            fake_session = MagicMock()
            ok_resp = MagicMock(status_code=204, text="")
            fake_session.post.return_value = ok_resp

            # First run sends both verified opportunities (sorted highest first), skips unverified
            sent1 = send_discord_alerts(
                webhook_url="https://discord.example/hook",
                opportunities=[opp_lo, opp_unver, opp_hi],
                state_path=state_file,
                min_profit=100_000,
                cooldown_hours=6.0,
                sell_tax_percentage=1.0,
                allow_unverified=False,
                session=fake_session,
                now=t0,
            )
            self.assertEqual(sent1, 2)
            payload = fake_session.post.call_args.kwargs["json"]
            self.assertIn("Pickaxe", payload["embeds"][0]["title"])
            self.assertIn("Saw", payload["embeds"][1]["title"])

            # Within 6 hours -> suppressed
            sent2 = send_discord_alerts(
                webhook_url="https://discord.example/hook",
                opportunities=[opp_hi, opp_lo],
                state_path=state_file,
                min_profit=100_000,
                cooldown_hours=6.0,
                sell_tax_percentage=1.0,
                session=fake_session,
                now=t0 + timedelta(hours=5, minutes=59),
            )
            self.assertEqual(sent2, 0)

            # After 6 hours -> re-alerted
            sent3 = send_discord_alerts(
                webhook_url="https://discord.example/hook",
                opportunities=[opp_hi],
                state_path=state_file,
                min_profit=100_000,
                cooldown_hours=6.0,
                sell_tax_percentage=1.0,
                session=fake_session,
                now=t0 + timedelta(hours=6, minutes=1),
            )
            self.assertEqual(sent3, 1)
            state = load_alert_state(state_file)
            self.assertIn("Pickaxe:Normal->Refined", state["alerts"])

    def test_discord_error_does_not_crash_or_write_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "alert_state.json"
            opp = self._sample_opp("Pickaxe", 500_000)

            fake_session = MagicMock()
            fake_session.post.side_effect = requests.ConnectionError("boom")

            sent = send_discord_alerts(
                webhook_url="https://discord.example/hook",
                opportunities=[opp],
                state_path=str(state_path),
                min_profit=100_000,
                cooldown_hours=6.0,
                sell_tax_percentage=1.0,
                session=fake_session,
            )
            self.assertEqual(sent, 0)
            self.assertFalse(state_path.exists())

    def test_allow_unverified_alerts_flag(self) -> None:
        opp_unver = self._sample_opp("Rake", 900_000, status=STATUS_BULK_PROFITABLE_UNVERIFIED)
        self.assertEqual(
            select_alert_candidates([opp_unver], {"alerts": {}}, 100_000, 6.0, allow_unverified=False),
            [],
        )
        self.assertEqual(
            len(select_alert_candidates([opp_unver], {"alerts": {}}, 100_000, 6.0, allow_unverified=True)),
            1,
        )


if __name__ == "__main__":
    unittest.main()
