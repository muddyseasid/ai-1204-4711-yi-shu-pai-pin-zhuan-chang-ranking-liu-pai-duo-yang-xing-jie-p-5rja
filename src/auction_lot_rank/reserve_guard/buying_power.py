"""Point-in-Time remaining buying-power accounting for the reserve guardrail.

Fund rules (all derived strictly from PIT bid events, never future records):

* Hammered (won) lots lock their full standing bid amount — the collector must settle them,
  so they are deducted from effective buying power at 100%.
* In-flight (outstanding, not-yet-won) bids provisionally reserve only
  ``in_flight_commitment_ratio`` of their standing amount. Full deduction (ratio=1.0) is the
  conservative default; a lower ratio avoids prematurely blocking lots the collector could
  switch funds into.
* When evaluating the affordability of lot X itself, X's own in-flight reservation is
  released — re-bidding on the same lot must not be blocked by its own provisional hold,
  and funds parked on it can be redeployed (re-bid linkage / 复投联动).
"""

from __future__ import annotations

from auction_lot_rank.collector_signal.commitment_ledger import CommitmentLedger
from auction_lot_rank.reserve_guard.contracts import BuyingPowerAccounting, ReserveGuardConfig


def compute_buying_power_accounting(
    ledger: CommitmentLedger,
    effective_buying_power_cny: float,
    config: ReserveGuardConfig,
    *,
    rebid_lot_ids: tuple[str, ...] = (),
) -> BuyingPowerAccounting:
    """Aggregate the PIT fund ledger into a remaining buying-power reconciliation."""
    base_power = max(0.0, float(effective_buying_power_cny))
    hammered = max(0.0, float(ledger.hammered_commitment_cny))
    in_flight = max(0.0, float(ledger.in_flight_commitment_cny))
    ratio = min(1.0, max(0.0, float(config.in_flight_commitment_ratio)))
    reserved_in_flight = in_flight * ratio
    gross_remaining = base_power - hammered - reserved_in_flight
    if gross_remaining < 0.0:
        # Commitments can legitimately exceed nominal buying power (historical wins settled
        # against deposit headroom). Record the excess explicitly instead of silently dropping
        # it, so the ledger identity stays exactly balanced and the proof can reconcile.
        over_commitment = -gross_remaining
        remaining = 0.0
    else:
        over_commitment = 0.0
        remaining = gross_remaining
    return BuyingPowerAccounting(
        effective_buying_power_cny=base_power,
        hammered_commitment_cny=hammered,
        in_flight_commitment_cny=in_flight,
        in_flight_commitment_ratio=ratio,
        reserved_in_flight_cny=reserved_in_flight,
        remaining_buying_power_cny=remaining,
        hammered_lot_count=ledger.hammered_lot_count,
        in_flight_lot_count=ledger.in_flight_lot_count,
        over_commitment_cny=over_commitment,
        rebid_lot_ids=tuple(sorted(rebid_lot_ids)),
    )


def affordable_reserve_limit(
    accounting: BuyingPowerAccounting,
    ledger: CommitmentLedger,
    lot_id: str,
    config: ReserveGuardConfig,
) -> float:
    """Max reserve price affordable for ``lot_id`` under the remaining-power guardrail.

    If the collector already holds an in-flight bid on this exact lot, that lot's provisional
    reservation is released back before applying the credit ratio, so an existing bid can be
    topped up and funds can be redeployed onto it.
    """
    released = 0.0
    if ledger.has_in_flight_bid(lot_id):
        released = ledger.standing_amount_for(lot_id) * accounting.in_flight_commitment_ratio
    effective_remaining = accounting.remaining_buying_power_cny + released
    return effective_remaining * config.max_reserve_to_credit_ratio
