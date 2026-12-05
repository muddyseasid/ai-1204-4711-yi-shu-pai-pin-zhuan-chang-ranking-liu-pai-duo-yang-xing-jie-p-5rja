"""Dedicated unit tests for Point-in-Time per-lot commitment ledger (in-flight vs hammered)."""

from __future__ import annotations

import unittest

from auction_lot_rank.collector_signal import (
    CollectorBidEvent,
    CollectorProfileRecord,
    CollectorSignalService,
    build_commitment_ledger,
)
from auction_lot_rank.core.auction_store import AuctionStore


class TestCommitmentLedger(unittest.TestCase):
    def _profile(self) -> CollectorProfileRecord:
        return CollectorProfileRecord(
            collector_id="COL-CMT",
            display_name="资金台账测试",
            verified_tier="B_GOLD",
            deposit_balance_cny=1000000.0,
            credit_limit_cny=1500000.0,
            declared_schools=("书画",),
            preferred_galleries=(),
            registration_ts=1700000000,
        )

    def test_hammered_full_amount_and_in_flight_standing_amount(self) -> None:
        ts = 1775030400
        events = [
            CollectorBidEvent("E1", "COL-CMT", "L-WIN", "书画", "G1", "bid", 500000.0, ts - 100, True),
            CollectorBidEvent("E2", "COL-CMT", "L-OPEN", "书画", "G1", "bid", 300000.0, ts - 50, False),
            CollectorBidEvent("E3", "COL-CMT", "L-VIEW", "书画", "G1", "view", 0.0, ts - 10, False),
        ]
        ledger = build_commitment_ledger(events, ts)
        self.assertEqual(ledger.hammered_lot_count, 1)
        self.assertEqual(ledger.in_flight_lot_count, 1)
        self.assertEqual(ledger.hammered_commitment_cny, 500000.0)
        self.assertEqual(ledger.in_flight_commitment_cny, 300000.0)
        self.assertTrue(ledger.is_hammered("L-WIN"))
        self.assertTrue(ledger.has_in_flight_bid("L-OPEN"))
        self.assertFalse(ledger.is_hammered("L-OPEN"))
        # Views never commit funds
        self.assertEqual(ledger.standing_amount_for("L-VIEW"), 0.0)

    def test_repeated_bids_on_same_lot_take_max_not_sum(self) -> None:
        ts = 1775030400
        events = [
            CollectorBidEvent("E1", "COL-CMT", "L1", "书画", "G1", "bid", 480000.0, ts - 300, False),
            CollectorBidEvent("E2", "COL-CMT", "L1", "书画", "G1", "bid", 530000.0, ts - 60, False),
            CollectorBidEvent("E3", "COL-CMT", "L1", "书画", "G1", "bid", 510000.0, ts - 30, False),
        ]
        ledger = build_commitment_ledger(events, ts)
        self.assertEqual(ledger.in_flight_lot_count, 1)
        self.assertEqual(ledger.in_flight_commitment_cny, 530000.0)
        commitment = ledger.lot_commitments[0]
        self.assertEqual(commitment.event_count, 3)
        self.assertEqual(commitment.latest_event_ts, ts - 30)

    def test_winning_event_flips_lot_to_hammered_irreversibly(self) -> None:
        ts = 1775030400
        events = [
            CollectorBidEvent("E1", "COL-CMT", "L1", "书画", "G1", "bid", 400000.0, ts - 200, False),
            CollectorBidEvent("E2", "COL-CMT", "L1", "书画", "G1", "bid", 450000.0, ts - 100, True),
            CollectorBidEvent("E3", "COL-CMT", "L1", "书画", "G1", "bid", 420000.0, ts - 50, False),
        ]
        ledger = build_commitment_ledger(events, ts)
        self.assertEqual(ledger.hammered_lot_count, 1)
        self.assertEqual(ledger.in_flight_lot_count, 0)
        self.assertEqual(ledger.hammered_commitment_cny, 450000.0)

    def test_future_events_never_enter_fund_accounting(self) -> None:
        """TRAP-42 for funds: any bid event at event_ts > request_ts is excluded from the ledger."""
        ts = 1775030400
        events = [
            CollectorBidEvent("PAST", "COL-CMT", "L1", "书画", "G1", "bid", 100000.0, ts, False),
            CollectorBidEvent("FUT1", "COL-CMT", "LF1", "当代艺术", "未来", "bid", 9900000.0, ts + 1, True),
            CollectorBidEvent("FUT2", "COL-CMT", "LF2", "金石", "未来", "bid", 8800000.0, ts + 999, True),
        ]
        ledger = build_commitment_ledger(events, ts)
        self.assertEqual(ledger.hammered_lot_count, 0)
        self.assertEqual(ledger.in_flight_lot_count, 1)
        self.assertEqual(ledger.in_flight_commitment_cny, 100000.0)
        self.assertNotIn("LF1", {c.lot_id for c in ledger.lot_commitments})
        self.assertNotIn("LF2", {c.lot_id for c in ledger.lot_commitments})

    def test_feature_vector_carries_ledger_via_service(self) -> None:
        store = AuctionStore(":memory:")
        self.addCleanup(store.close)
        store.upsert_collector(self._profile().to_dict())
        ts = 1775030400
        store.insert_bid_events(
            [
                {
                    "event_id": "E1",
                    "collector_id": "COL-CMT",
                    "lot_id": "L-WIN",
                    "school": "书画",
                    "gallery": "G1",
                    "event_type": "bid",
                    "amount_cny": 500000.0,
                    "event_ts": ts - 100,
                    "won": 1,
                },
                {
                    "event_id": "E-FUT",
                    "collector_id": "COL-CMT",
                    "lot_id": "L-FUT",
                    "school": "书画",
                    "gallery": "G1",
                    "event_type": "bid",
                    "amount_cny": 7000000.0,
                    "event_ts": ts + 1,
                    "won": 1,
                },
            ]
        )
        svc = CollectorSignalService(store)
        vec = svc.resolve_collector_signals("COL-CMT", ts)
        ledger = vec.commitment_ledger
        self.assertEqual(ledger.request_ts, ts)
        self.assertEqual(ledger.hammered_commitment_cny, 500000.0)
        self.assertEqual(ledger.in_flight_commitment_cny, 0.0)
        self.assertEqual(vec.leaked_future_events_dropped, 1)
        # Round-trip serialization stays balanced
        serialized = vec.to_dict()["commitment_ledger"]
        self.assertEqual(serialized["hammered_commitment_cny"], 500000.0)
        self.assertEqual(serialized["total_committed_cny"], 500000.0)

    def test_empty_ledger_identity(self) -> None:
        ledger = build_commitment_ledger([], 1775030400)
        self.assertEqual(ledger.total_committed_cny, 0.0)
        self.assertEqual(ledger.lot_commitments, ())
        self.assertEqual(ledger.to_dict()["total_committed_cny"], 0.0)


if __name__ == "__main__":
    unittest.main()
