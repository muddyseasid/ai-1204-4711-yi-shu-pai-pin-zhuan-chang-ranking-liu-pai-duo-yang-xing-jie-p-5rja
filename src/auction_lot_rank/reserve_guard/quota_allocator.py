"""Reserve price guardrail and exact-conservation Largest Remainder quota allocation engine."""

from __future__ import annotations

import math
from typing import Mapping

from auction_lot_rank.closing_urgency.contracts import SessionScheduleRecord
from auction_lot_rank.collector_signal.contracts import CollectorFeatureVector
from auction_lot_rank.reserve_guard.buying_power import (
    affordable_reserve_limit,
    compute_buying_power_accounting,
)
from auction_lot_rank.reserve_guard.contracts import (
    BuyingPowerAccounting,
    GuardedCatalogResult,
    GuardFilteredLot,
    ReserveGuardConfig,
    SessionQuotaPlan,
)
from auction_lot_rank.school_mmr.contracts import RerankedLotItem, SchoolMmrBatch


def allocate_largest_remainder_quotas(
    total_slots: int,
    session_weights: Mapping[str, float],
) -> tuple[dict[str, int], dict[str, float]]:
    """Allocate integer booth slots via Hamilton / Largest Remainder Method (TRAP-24).

    Guarantees exact slot conservation: sum(allocated.values()) == total_slots
    whenever total_slots >= 0 and at least one positive weight exists.
    """
    slots = max(0, int(total_slots))
    positive = {
        sid: float(w)
        for sid, w in session_weights.items()
        if float(w) > 0.0 and math.isfinite(float(w))
    }
    if not positive:
        return {}, {}
    if slots == 0:
        return {sid: 0 for sid in sorted(positive)}, {sid: 0.0 for sid in sorted(positive)}

    total_weight = sum(positive.values())
    exact_quotas: dict[str, float] = {}
    base_alloc: dict[str, int] = {}
    remainders: list[tuple[float, float, str]] = []

    for sid in sorted(positive):
        w = positive[sid]
        exact = (slots * w) / total_weight
        floored = int(math.floor(exact))
        exact_quotas[sid] = exact
        base_alloc[sid] = floored
        remainders.append((exact - floored, w, sid))

    leftover = slots - sum(base_alloc.values())
    remainders.sort(key=lambda entry: (-entry[0], -entry[1], entry[2]))
    for idx in range(leftover):
        _, _, sid = remainders[idx]
        base_alloc[sid] += 1

    return base_alloc, exact_quotas


def _is_rebid_linked(item: RerankedLotItem, collector: CollectorFeatureVector, config: ReserveGuardConfig) -> bool:
    """A near-closing lot the collector has already bid on (in-flight) gets re-bid linkage."""
    ledger = collector.commitment_ledger
    if not ledger.has_in_flight_bid(item.lot_id):
        return False
    return item.urgency_band in config.rebid_urgency_bands


def _filter_by_reserve_guardrail(
    collector: CollectorFeatureVector,
    items: list[RerankedLotItem],
    config: ReserveGuardConfig,
    accounting: BuyingPowerAccounting,
) -> tuple[list[RerankedLotItem], list[GuardFilteredLot], list[RerankedLotItem]]:
    ledger = collector.commitment_ledger
    eligible: list[RerankedLotItem] = []
    filtered: list[GuardFilteredLot] = []
    rebid_items: list[RerankedLotItem] = []

    for item in items:
        # Hammered lots leave the recommendation catalog: their funds are fully locked.
        if ledger.is_hammered(item.lot_id):
            filtered.append(
                GuardFilteredLot(
                    lot_id=item.lot_id,
                    session_id=item.session_id,
                    reserve_price_cny=item.reserve_price_cny,
                    collector_max_reserve_cny=accounting.remaining_buying_power_cny
                    * config.max_reserve_to_credit_ratio,
                    filter_reason="LOT_ALREADY_HAMMERED",
                )
            )
            continue
        if not collector.qualification.is_bid_eligible:
            filtered.append(
                GuardFilteredLot(
                    lot_id=item.lot_id,
                    session_id=item.session_id,
                    reserve_price_cny=item.reserve_price_cny,
                    collector_max_reserve_cny=accounting.remaining_buying_power_cny
                    * config.max_reserve_to_credit_ratio,
                    filter_reason="COLLECTOR_NOT_ELIGIBLE",
                )
            )
            continue
        # Remaining-power guardrail. The lot's own in-flight hold is released so an existing
        # bid can be topped up / funds redeployed onto it (re-bid linkage).
        max_reserve = affordable_reserve_limit(accounting, ledger, item.lot_id, config)
        if item.reserve_price_cny > max_reserve + 1e-6:
            filtered.append(
                GuardFilteredLot(
                    lot_id=item.lot_id,
                    session_id=item.session_id,
                    reserve_price_cny=item.reserve_price_cny,
                    collector_max_reserve_cny=max_reserve,
                    filter_reason="RESERVE_EXCEEDS_REMAINING_POWER",
                )
            )
            continue
        eligible.append(item)
        if _is_rebid_linked(item, collector, config):
            rebid_items.append(item)

    return eligible, filtered, rebid_items


def _apply_rebid_linkage(
    eligible: list[RerankedLotItem],
    rebid_items: list[RerankedLotItem],
) -> list[RerankedLotItem]:
    """Stable-partition eligible items so near-closing re-bid lots surface first.

    Relative MMR order is preserved inside both the lifted group and the regular group,
    keeping the rerank deterministic and quota-friendly.
    """
    if not rebid_items:
        return list(eligible)
    rebid_ids = {item.lot_id for item in rebid_items}
    lifted = [item for item in eligible if item.lot_id in rebid_ids]
    regular = [item for item in eligible if item.lot_id not in rebid_ids]
    return lifted + regular


def _select_quota_balanced_sequence(
    eligible: list[RerankedLotItem],
    target_alloc: dict[str, int],
    effective_slots: int,
    enforce_quotas: bool,
) -> tuple[list[RerankedLotItem], dict[str, int], dict[str, int]]:
    if not eligible or effective_slots <= 0:
        return [], {sid: 0 for sid in target_alloc}, {sid: 0 for sid in target_alloc}

    if not enforce_quotas or not target_alloc:
        chosen = eligible[:effective_slots]
        filled: dict[str, int] = {sid: 0 for sid in target_alloc}
        for item in chosen:
            filled[item.session_id] = filled.get(item.session_id, 0) + 1
        return chosen, filled, {sid: 0 for sid in target_alloc}

    selected: list[RerankedLotItem] = []
    selected_ids: set[str] = set()
    filled_counts: dict[str, int] = {sid: 0 for sid in target_alloc}
    spillover_counts: dict[str, int] = {sid: 0 for sid in target_alloc}

    # First pass: preserve MMR order while filling each session up to its conserved quota
    for item in eligible:
        if len(selected) >= effective_slots:
            break
        sid = item.session_id
        quota = target_alloc.get(sid, 0)
        if filled_counts.get(sid, 0) < quota:
            selected.append(item)
            selected_ids.add(item.lot_id)
            filled_counts[sid] = filled_counts.get(sid, 0) + 1

    # Second pass: deterministic spillover if any session lacked enough eligible lots
    if len(selected) < effective_slots:
        for item in eligible:
            if len(selected) >= effective_slots:
                break
            if item.lot_id in selected_ids:
                continue
            selected.append(item)
            selected_ids.add(item.lot_id)
            sid = item.session_id
            filled_counts[sid] = filled_counts.get(sid, 0) + 1
            spillover_counts[sid] = spillover_counts.get(sid, 0) + 1

    return selected, filled_counts, spillover_counts


def enforce_reserve_guard_and_quotas(
    collector: CollectorFeatureVector,
    sessions: Mapping[str, SessionScheduleRecord],
    mmr_batch: SchoolMmrBatch,
    requested_slots: int,
    config: ReserveGuardConfig,
    *,
    cache_status: str = "MISS_COMPUTED",
    stale_cache_rejected: bool = False,
    previous_cached_digest: str | None = None,
) -> GuardedCatalogResult:
    """Apply remaining-power reserve guardrails, re-bid linkage, and largest-remainder quotas."""
    ledger = collector.commitment_ledger

    # Re-bid linkage candidates are known before filtering: near-closing lots with an
    # outstanding in-flight bid. They are also carried into the proof-level reconciliation.
    pre_rebid_ids = tuple(
        item.lot_id
        for item in mmr_batch.reranked_items
        if _is_rebid_linked(item, collector, config)
    )
    accounting = compute_buying_power_accounting(
        ledger=ledger,
        effective_buying_power_cny=collector.qualification.effective_buying_power_cny,
        config=config,
        rebid_lot_ids=pre_rebid_ids,
    )

    eligible, filtered, rebid_items = _filter_by_reserve_guardrail(
        collector, mmr_batch.reranked_items, config, accounting
    )
    # Surface near-closing re-bid lots first while preserving MMR order within each group.
    eligible = _apply_rebid_linkage(eligible, rebid_items)
    req_slots = max(0, int(requested_slots))
    eff_slots = min(req_slots, len(eligible))

    active_weights = {
        sid: sess.valuation_weight
        for sid, sess in sessions.items()
        if sess.status == "ACTIVE" and sess.valuation_weight > 0.0
    }
    allocated_map, exact_map = allocate_largest_remainder_quotas(eff_slots, active_weights)
    quota_conserved = (sum(allocated_map.values()) == eff_slots) if active_weights else (eff_slots == 0)

    chosen, filled_counts, spillover_counts = _select_quota_balanced_sequence(
        eligible=eligible,
        target_alloc=allocated_map,
        effective_slots=eff_slots,
        enforce_quotas=config.enforce_consignor_quotas,
    )

    plans: list[SessionQuotaPlan] = []
    for sid in sorted(active_weights):
        sess = sessions[sid]
        plans.append(
            SessionQuotaPlan(
                session_id=sid,
                consignor_group=sess.consignor_group,
                valuation_weight=sess.valuation_weight,
                exact_quota=exact_map.get(sid, 0.0),
                allocated_slots=allocated_map.get(sid, 0),
                filled_slots=filled_counts.get(sid, 0),
                spillover_slots=spillover_counts.get(sid, 0),
            )
        )

    rebid_id_set = {item.lot_id for item in rebid_items}
    displayed_dicts: list[dict[str, object]] = []
    for pos, item in enumerate(chosen, start=1):
        row = item.to_dict()
        row["display_slot"] = pos
        row["rebid_linkage"] = item.lot_id in rebid_id_set
        row["in_flight_bid"] = ledger.has_in_flight_bid(item.lot_id)
        displayed_dicts.append(row)

    return GuardedCatalogResult(
        collector_id=collector.collector_id,
        request_ts=mmr_batch.request_ts,
        state_digest=mmr_batch.state_digest,
        requested_slots=req_slots,
        effective_slots=eff_slots,
        quota_conserved=quota_conserved,
        cache_status=cache_status,
        stale_cache_rejected=stale_cache_rejected,
        previous_cached_digest=previous_cached_digest,
        quota_plans=plans,
        filtered_lots=filtered,
        displayed_lots=displayed_dicts,
        buying_power_accounting=accounting,
    )
