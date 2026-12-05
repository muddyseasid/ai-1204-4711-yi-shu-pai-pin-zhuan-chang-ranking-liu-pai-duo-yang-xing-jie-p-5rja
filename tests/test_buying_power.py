"""Dedicated unit tests for remaining buying-power guardrail, hammered eviction, and re-bid linkage."""

from __future__ import annotations

import unittest

from auction_lot_rank.closing_urgency import SessionScheduleRecord
from auction_lot_rank.collector_signal import (
    CollectorFeatureVector,
    CollectorQualification,
    CommitmentLedger,
    LotCommitment,
)
from auction_lot_rank.reserve_guard import (
    BuyingPowerAccounting,
    ReserveGuardConfig,
)
from auction_lot_rank.reserve_guard.buying_power import (
    affordable_reserve_limit,
    compute_buying_power_accounting,
)
from auction_lot_rank.reserve_guard.quota_allocator import enforce_reserve_guard_and_quotas
from auction_lot_rank.school_mmr import RerankedLotItem, SchoolMmrBatch


def _ledger(
    *,
    hammered: dict[str, float] | None = None,
    in_flight: dict[str, float] | None = None,
    request_ts: int = 1775030400,
) -> CommitmentLedger:
    commitments: list[LotCommitment] = []
    hammered = hammered or {}
    in_flight = in_flight or {}
    for lot_id, amount in sorted(hammered.items()):
        commitments.append(LotCommitment(lot_id, "HAMMERED", amount, request_ts - 10, 1))
    for lot_id, amount in sorted(in_flight.items()):
        commitments.append(LotCommitment(lot_id, "IN_FLIGHT", amount, request_ts - 10, 1))
    return CommitmentLedger(
        request_ts=request_ts,
        hammered_lot_count=len(hammered),
        in_flight_lot_count=len(in_flight),
        hammered_commitment_cny=sum(hammered.values()),
        in_flight_commitment_cny=sum(in_flight.values()),
        lot_commitments=tuple(commitments),
    )


def _collector(ledger: CommitmentLedger, power: float = 1000000.0) -> CollectorFeatureVector:
    qual = CollectorQualification(
        collector_id="COL-BP",
        verified_tier="B_GOLD",
        tier_multiplier=1.0,
        effective_buying_power_cny=power,
        is_bid_eligible=True,
        account_tenure_days=120.0,
    )
    return CollectorFeatureVector(
        collector_id="COL-BP",
        request_ts=1775030400,
        qualification=qual,
        pit_event_count=0,
        pit_bid_count=0,
        pit_win_rate=0.5,
        pit_bid_to_view_ratio=0.6,
        pit_mean_bid_cny=0.0,
        commitment_ledger=ledger,
    )


def _item(
    rank: int,
    lot_id: str,
    reserve: float,
    *,
    sid: str = "SES-A",
    band: str = "warming_floor",
) -> RerankedLotItem:
    return RerankedLotItem(
        rank_position=rank,
        lot_id=lot_id,
        session_id=sid,
        title=f"拍品-{lot_id}",
        school="书画",
        gallery="画廊A",
        reserve_price_cny=reserve,
        estimate_mid_cny=reserve * 1.2,
        remaining_seconds=500,
        urgency_band=band,
        urgency_score=1.5,
        calibrated_win_prob=0.6,
        adjusted_propensity_score=0.65,
        propensity_rank=rank,
        urgency_rank=rank,
        rrf_score=0.07,
        mmr_diversity_penalty=0.0,
        mmr_objective=0.5,
    )


def _sessions() -> dict[str, SessionScheduleRecord]:
    return {
        "SES-A": SessionScheduleRecord("SES-A", "书画", "HALL_A", "组A", 1.0, 1000, 9000, 1, "ACTIVE"),
    }


class TestBuyingPowerAccounting(unittest.TestCase):
    def test_hammered_deducted_full_in_flight_deducted_by_ratio(self) -> None:
        ledger = _ledger(hammered={"L-W": 400000.0}, in_flight={"L-I": 500000.0})
        config = ReserveGuardConfig(in_flight_commitment_ratio=0.5)
        accounting = compute_buying_power_accounting(ledger, 1000000.0, config)
        self.assertEqual(accounting.hammered_commitment_cny, 400000.0)
        self.assertEqual(accounting.reserved_in_flight_cny, 250000.0)
        self.assertEqual(accounting.remaining_buying_power_cny, 350000.0)
        self.assertEqual(accounting.over_commitment_cny, 0.0)

    def test_full_deduction_when_ratio_is_one(self) -> None:
        ledger = _ledger(in_flight={"L-I": 500000.0})
        accounting = compute_buying_power_accounting(
            ledger, 1000000.0, ReserveGuardConfig(in_flight_commitment_ratio=1.0)
        )
        self.assertEqual(accounting.reserved_in_flight_cny, 500000.0)
        self.assertEqual(accounting.remaining_buying_power_cny, 500000.0)

    def test_over_commitment_keeps_ledger_balanced(self) -> None:
        # Historical wins alone exceed nominal buying power.
        ledger = _ledger(hammered={"L-W1": 700000.0, "L-W2": 500000.0})
        accounting = compute_buying_power_accounting(
            ledger, 1000000.0, ReserveGuardConfig(in_flight_commitment_ratio=0.5)
        )
        self.assertEqual(accounting.remaining_buying_power_cny, 0.0)
        self.assertEqual(accounting.over_commitment_cny, 200000.0)
        # Identity: hammered + reserved + remaining == effective + over
        self.assertAlmostEqual(
            accounting.hammered_commitment_cny
            + accounting.reserved_in_flight_cny
            + accounting.remaining_buying_power_cny,
            accounting.effective_buying_power_cny + accounting.over_commitment_cny,
            places=6,
        )

    def test_self_in_flight_hold_released_for_same_lot_affordability(self) -> None:
        """Re-bidding on lot X releases X's own provisional hold (fund redeployment)."""
        ledger = _ledger(in_flight={"L-X": 600000.0, "L-Y": 200000.0})
        config = ReserveGuardConfig(
            max_reserve_to_credit_ratio=1.25,
            in_flight_commitment_ratio=0.5,
        )
        accounting = compute_buying_power_accounting(ledger, 1000000.0, config)
        # remaining = 1,000,000 - (800,000 * 0.5) = 600,000
        self.assertEqual(accounting.remaining_buying_power_cny, 600000.0)
        # A fresh lot Z sees the plain remaining-power limit.
        limit_z = affordable_reserve_limit(accounting, ledger, "L-Z", config)
        self.assertAlmostEqual(limit_z, 750000.0, places=6)
        # Lot X gets its own 300,000 hold released back before the credit ratio is applied.
        limit_x = affordable_reserve_limit(accounting, ledger, "L-X", config)
        self.assertAlmostEqual(limit_x, (600000.0 + 300000.0) * 1.25, places=6)


class TestReserveGuardWithCommitments(unittest.TestCase):
    def test_hammered_lot_evicted_from_recommendations(self) -> None:
        ledger = _ledger(hammered={"L1": 300000.0})
        collector = _collector(ledger)
        items = [_item(1, "L1", 300000.0), _item(2, "L2", 200000.0)]
        batch = SchoolMmrBatch("COL-BP", 1775030400, "dig", 2, 1, 1.0, ("L1", "L2"), items)
        result = enforce_reserve_guard_and_quotas(
            collector, _sessions(), batch, 5, ReserveGuardConfig()
        )
        self.assertEqual([f.lot_id for f in result.filtered_lots if f.filter_reason == "LOT_ALREADY_HAMMERED"], ["L1"])
        self.assertEqual([d["lot_id"] for d in result.displayed_lots], ["L2"])

    def test_remaining_power_blocks_new_lot_but_partial_ratio_frees_capacity(self) -> None:
        # 1,000,000 power; 600,000 hammered -> 400,000 remaining before in-flight.
        ledger = _ledger(hammered={"L-W": 600000.0}, in_flight={"L-I": 400000.0})
        collector = _collector(ledger)
        items = [_item(1, "L-NEW", 450000.0)]
        batch = SchoolMmrBatch("COL-BP", 1775030400, "dig", 1, 1, 1.0, ("L-NEW",), items)

        strict = enforce_reserve_guard_and_quotas(
            collector, _sessions(), batch, 5, ReserveGuardConfig(in_flight_commitment_ratio=1.0)
        )
        # Full in-flight deduction: remaining = 0 -> blocked
        self.assertEqual(strict.displayed_lots, [])
        self.assertEqual(strict.filtered_lots[0].filter_reason, "RESERVE_EXCEEDS_REMAINING_POWER")

        relaxed = enforce_reserve_guard_and_quotas(
            collector, _sessions(), batch, 5, ReserveGuardConfig(in_flight_commitment_ratio=0.25)
        )
        # remaining = 1,000,000 - 600,000 - 100,000 = 300,000; limit 375,000 -> still blocked
        self.assertEqual(relaxed.displayed_lots, [])
        self.assertEqual(relaxed.buying_power_accounting.remaining_buying_power_cny, 300000.0)

        very_relaxed = enforce_reserve_guard_and_quotas(
            collector, _sessions(), batch, 5, ReserveGuardConfig(in_flight_commitment_ratio=0.0)
        )
        # In-flight fully provisional: remaining = 400,000; limit 500,000 -> 450,000 affordable
        self.assertEqual([d["lot_id"] for d in very_relaxed.displayed_lots], ["L-NEW"])

    def test_rebid_linkage_lifts_near_closing_bid_lot_while_preserving_order(self) -> None:
        # In-flight bids: L-R in closing_sprint, L-Q in final_hammer, L-FAR in warming_floor.
        ledger = _ledger(in_flight={"L-R": 100000.0, "L-Q": 100000.0, "L-FAR": 100000.0})
        collector = _collector(ledger)
        items = [
            _item(1, "L-A", 100000.0, band="warming_floor"),
            _item(2, "L-R", 100000.0, band="closing_sprint"),
            _item(3, "L-B", 100000.0, band="warming_floor"),
            _item(4, "L-Q", 100000.0, band="final_hammer"),
            _item(5, "L-FAR", 100000.0, band="warming_floor"),
        ]
        batch = SchoolMmrBatch(
            "COL-BP", 1775030400, "dig", 5, 1, 1.0,
            ("L-A", "L-R", "L-B", "L-Q", "L-FAR"), items,
        )
        result = enforce_reserve_guard_and_quotas(
            collector, _sessions(), batch, 5,
            ReserveGuardConfig(rebid_urgency_bands=("final_hammer", "closing_sprint")),
        )
        displayed = [d["lot_id"] for d in result.displayed_lots]
        # Re-bid lots surface first, MMR order preserved within lifted and regular groups
        self.assertEqual(displayed, ["L-R", "L-Q", "L-A", "L-B", "L-FAR"])
        flags = {d["lot_id"]: d["rebid_linkage"] for d in result.displayed_lots}
        self.assertTrue(flags["L-R"])
        self.assertTrue(flags["L-Q"])
        self.assertFalse(flags["L-FAR"])
        self.assertFalse(flags["L-A"])
        self.assertEqual(
            set(result.buying_power_accounting.rebid_lot_ids), {"L-R", "L-Q"}
        )

    def test_rebid_band_configurable_and_in_flight_flag_propagates(self) -> None:
        ledger = _ledger(in_flight={"L-R": 100000.0})
        collector = _collector(ledger)
        items = [_item(1, "L-A", 100000.0), _item(2, "L-R", 100000.0, band="closing_sprint")]
        batch = SchoolMmrBatch("COL-BP", 1775030400, "dig", 2, 1, 1.0, ("L-A", "L-R"), items)
        result = enforce_reserve_guard_and_quotas(
            collector, _sessions(), batch, 5,
            ReserveGuardConfig(rebid_urgency_bands=("final_hammer",)),
        )
        # closing_sprint not configured as a rebid band -> original MMR order retained
        self.assertEqual([d["lot_id"] for d in result.displayed_lots], ["L-A", "L-R"])
        self.assertTrue(result.displayed_lots[1]["in_flight_bid"])
        self.assertFalse(result.displayed_lots[0]["in_flight_bid"])

    def test_accounting_round_trips_through_result_dict(self) -> None:
        ledger = _ledger(hammered={"L-W": 300000.0}, in_flight={"L-I": 200000.0})
        collector = _collector(ledger)
        items = [_item(1, "L-NEW", 100000.0)]
        batch = SchoolMmrBatch("COL-BP", 1775030400, "dig", 1, 1, 1.0, ("L-NEW",), items)
        result = enforce_reserve_guard_and_quotas(
            collector, _sessions(), batch, 5, ReserveGuardConfig(in_flight_commitment_ratio=0.4)
        )
        payload = result.to_dict()
        restored = BuyingPowerAccounting.from_dict(payload["buying_power_accounting"])
        self.assertEqual(restored, result.buying_power_accounting)
        self.assertEqual(restored.reserved_in_flight_cny, 80000.0)
        self.assertEqual(restored.remaining_buying_power_cny, 620000.0)


if __name__ == "__main__":
    unittest.main()
