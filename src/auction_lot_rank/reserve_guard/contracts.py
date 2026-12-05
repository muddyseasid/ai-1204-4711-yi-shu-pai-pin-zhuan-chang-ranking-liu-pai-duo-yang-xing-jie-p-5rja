"""Contracts for reserve price guardrails, largest-remainder quotas, and versioned cache."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ReserveGuardConfig:
    max_reserve_to_credit_ratio: float = 1.25
    cache_ttl_seconds: int = 900
    enforce_consignor_quotas: bool = True
    # Fraction of an in-flight (not yet hammered) bid that provisionally reserves buying power.
    # 1.0 reproduces the strict full-deduction behavior; lower values leave room for re-bidding
    # on new lots while the in-flight lot remains open (hammered lots are always deducted in full).
    in_flight_commitment_ratio: float = 1.0
    # Urgency bands (remaining-seconds window names) within which a previously bid, still-open
    # lot receives the re-bid linkage lift in the displayed sequence.
    rebid_urgency_bands: tuple[str, ...] = ("final_hammer", "closing_sprint")

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "ReserveGuardConfig":
        if not raw:
            return cls()
        bands_raw = raw.get("rebid_urgency_bands", ("final_hammer", "closing_sprint"))
        if isinstance(bands_raw, str):
            bands_raw = [bands_raw]
        return cls(
            max_reserve_to_credit_ratio=max(0.1, float(raw.get("max_reserve_to_credit_ratio", 1.25))),
            cache_ttl_seconds=max(0, int(raw.get("cache_ttl_seconds", 900))),
            enforce_consignor_quotas=bool(raw.get("enforce_consignor_quotas", True)),
            in_flight_commitment_ratio=min(
                1.0, max(0.0, float(raw.get("in_flight_commitment_ratio", 1.0)))
            ),
            rebid_urgency_bands=tuple(str(name) for name in bands_raw),
        )


@dataclass(frozen=True)
class SessionQuotaPlan:
    session_id: str
    consignor_group: str
    valuation_weight: float
    exact_quota: float
    allocated_slots: int
    filled_slots: int
    spillover_slots: int

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SessionQuotaPlan":
        return cls(
            session_id=str(raw["session_id"]),
            consignor_group=str(raw["consignor_group"]),
            valuation_weight=float(raw["valuation_weight"]),
            exact_quota=float(raw["exact_quota"]),
            allocated_slots=int(raw["allocated_slots"]),
            filled_slots=int(raw["filled_slots"]),
            spillover_slots=int(raw["spillover_slots"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "consignor_group": self.consignor_group,
            "valuation_weight": round(self.valuation_weight, 6),
            "exact_quota": round(self.exact_quota, 6),
            "allocated_slots": self.allocated_slots,
            "filled_slots": self.filled_slots,
            "spillover_slots": self.spillover_slots,
        }


@dataclass(frozen=True)
class GuardFilteredLot:
    lot_id: str
    session_id: str
    reserve_price_cny: float
    collector_max_reserve_cny: float
    filter_reason: str

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "GuardFilteredLot":
        return cls(
            lot_id=str(raw["lot_id"]),
            session_id=str(raw["session_id"]),
            reserve_price_cny=float(raw["reserve_price_cny"]),
            collector_max_reserve_cny=float(raw["collector_max_reserve_cny"]),
            filter_reason=str(raw["filter_reason"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_id": self.lot_id,
            "session_id": self.session_id,
            "reserve_price_cny": self.reserve_price_cny,
            "collector_max_reserve_cny": round(self.collector_max_reserve_cny, 2),
            "filter_reason": self.filter_reason,
        }


@dataclass(frozen=True)
class BuyingPowerAccounting:
    """Point-in-Time remaining buying-power reconciliation embedded in the guard result."""

    effective_buying_power_cny: float
    hammered_commitment_cny: float
    in_flight_commitment_cny: float
    in_flight_commitment_ratio: float
    reserved_in_flight_cny: float
    remaining_buying_power_cny: float
    hammered_lot_count: int
    in_flight_lot_count: int
    # Amount by which gross commitments exceed effective buying power; keeps the ledger identity
    # hammered + reserved_in_flight + remaining == effective + over_commitment exactly balanced.
    over_commitment_cny: float = 0.0
    rebid_lot_ids: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "BuyingPowerAccounting":
        return cls(
            effective_buying_power_cny=float(raw["effective_buying_power_cny"]),
            hammered_commitment_cny=float(raw["hammered_commitment_cny"]),
            in_flight_commitment_cny=float(raw["in_flight_commitment_cny"]),
            in_flight_commitment_ratio=float(raw["in_flight_commitment_ratio"]),
            reserved_in_flight_cny=float(raw["reserved_in_flight_cny"]),
            remaining_buying_power_cny=float(raw["remaining_buying_power_cny"]),
            hammered_lot_count=int(raw["hammered_lot_count"]),
            in_flight_lot_count=int(raw["in_flight_lot_count"]),
            over_commitment_cny=float(raw.get("over_commitment_cny", 0.0)),
            rebid_lot_ids=tuple(str(x) for x in raw.get("rebid_lot_ids", ())),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "effective_buying_power_cny": round(self.effective_buying_power_cny, 2),
            "hammered_commitment_cny": round(self.hammered_commitment_cny, 2),
            "in_flight_commitment_cny": round(self.in_flight_commitment_cny, 2),
            "in_flight_commitment_ratio": round(self.in_flight_commitment_ratio, 6),
            "reserved_in_flight_cny": round(self.reserved_in_flight_cny, 2),
            "remaining_buying_power_cny": round(self.remaining_buying_power_cny, 2),
            "over_commitment_cny": round(self.over_commitment_cny, 2),
            "hammered_lot_count": self.hammered_lot_count,
            "in_flight_lot_count": self.in_flight_lot_count,
            "rebid_lot_ids": list(self.rebid_lot_ids),
        }


@dataclass(frozen=True)
class GuardedCatalogResult:
    collector_id: str
    request_ts: int
    state_digest: str
    requested_slots: int
    effective_slots: int
    quota_conserved: bool
    cache_status: str
    stale_cache_rejected: bool
    previous_cached_digest: str | None
    quota_plans: list[SessionQuotaPlan] = field(default_factory=list)
    filtered_lots: list[GuardFilteredLot] = field(default_factory=list)
    displayed_lots: list[dict[str, Any]] = field(default_factory=list)
    buying_power_accounting: BuyingPowerAccounting | None = None

    @classmethod
    def from_cached_payload(
        cls,
        payload: dict[str, Any],
        *,
        cache_status: str,
        stale_cache_rejected: bool,
        previous_cached_digest: str | None = None,
    ) -> "GuardedCatalogResult":
        accounting_raw = payload.get("buying_power_accounting")
        return cls(
            collector_id=str(payload["collector_id"]),
            request_ts=int(payload["request_ts"]),
            state_digest=str(payload["state_digest"]),
            requested_slots=int(payload["requested_slots"]),
            effective_slots=int(payload["effective_slots"]),
            quota_conserved=bool(payload["quota_conserved"]),
            cache_status=cache_status,
            stale_cache_rejected=stale_cache_rejected,
            previous_cached_digest=previous_cached_digest,
            quota_plans=[SessionQuotaPlan.from_dict(p) for p in payload.get("quota_plans", [])],
            filtered_lots=[GuardFilteredLot.from_dict(f) for f in payload.get("filtered_lots", [])],
            displayed_lots=list(payload.get("displayed_lots", [])),
            buying_power_accounting=(
                BuyingPowerAccounting.from_dict(accounting_raw) if accounting_raw else None
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "collector_id": self.collector_id,
            "request_ts": self.request_ts,
            "state_digest": self.state_digest,
            "requested_slots": self.requested_slots,
            "effective_slots": self.effective_slots,
            "quota_conserved": self.quota_conserved,
            "cache_status": self.cache_status,
            "stale_cache_rejected": self.stale_cache_rejected,
            "previous_cached_digest": self.previous_cached_digest,
            "quota_plans": [p.to_dict() for p in self.quota_plans],
            "filtered_lots": [f.to_dict() for f in self.filtered_lots],
            "displayed_lots": list(self.displayed_lots),
            "buying_power_accounting": (
                self.buying_power_accounting.to_dict()
                if self.buying_power_accounting is not None
                else None
            ),
        }
