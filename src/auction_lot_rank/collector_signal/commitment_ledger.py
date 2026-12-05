"""Point-in-Time per-lot outstanding commitment accounting (in-flight bids vs hammered lots)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Iterable

if TYPE_CHECKING:
    from auction_lot_rank.collector_signal.contracts import CollectorBidEvent


# event_type labels that represent an actual monetary bid (views never commit funds)
BID_EVENT_TYPES: frozenset[str] = frozenset({"bid"})


@dataclass(frozen=True)
class LotCommitment:
    """Per-lot fund commitment strictly as of the request timestamp.

    status:
      - "HAMMERED": the collector has won the lot (hammer fell); full amount is locked.
      - "IN_FLIGHT": an outstanding bid on a still-open lot; funds are provisionally reserved.
    Only bid events with event_ts <= request_ts can ever reach this structure, so future
    bid records are structurally excluded from the fund accounting (TRAP-42).
    """

    lot_id: str
    status: str
    standing_amount_cny: float
    latest_event_ts: int
    event_count: int

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "LotCommitment":
        return cls(
            lot_id=str(raw["lot_id"]),
            status=str(raw["status"]),
            standing_amount_cny=float(raw["standing_amount_cny"]),
            latest_event_ts=int(raw["latest_event_ts"]),
            event_count=int(raw["event_count"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_id": self.lot_id,
            "status": self.status,
            "standing_amount_cny": round(self.standing_amount_cny, 2),
            "latest_event_ts": self.latest_event_ts,
            "event_count": self.event_count,
        }


@dataclass(frozen=True)
class CommitmentLedger:
    """Aggregated Point-in-Time fund ledger derived from per-lot commitments."""

    request_ts: int
    hammered_lot_count: int
    in_flight_lot_count: int
    hammered_commitment_cny: float
    in_flight_commitment_cny: float
    lot_commitments: tuple[LotCommitment, ...] = ()

    @property
    def total_committed_cny(self) -> float:
        return self.hammered_commitment_cny + self.in_flight_commitment_cny

    @classmethod
    def empty(cls, request_ts: int) -> "CommitmentLedger":
        return cls(
            request_ts=int(request_ts),
            hammered_lot_count=0,
            in_flight_lot_count=0,
            hammered_commitment_cny=0.0,
            in_flight_commitment_cny=0.0,
            lot_commitments=(),
        )

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "CommitmentLedger":
        if not raw:
            return cls.empty(0)
        return cls(
            request_ts=int(raw.get("request_ts", 0)),
            hammered_lot_count=int(raw.get("hammered_lot_count", 0)),
            in_flight_lot_count=int(raw.get("in_flight_lot_count", 0)),
            hammered_commitment_cny=float(raw.get("hammered_commitment_cny", 0.0)),
            in_flight_commitment_cny=float(raw.get("in_flight_commitment_cny", 0.0)),
            lot_commitments=tuple(
                LotCommitment.from_dict(item) for item in raw.get("lot_commitments", [])
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_ts": self.request_ts,
            "hammered_lot_count": self.hammered_lot_count,
            "in_flight_lot_count": self.in_flight_lot_count,
            "hammered_commitment_cny": round(self.hammered_commitment_cny, 2),
            "in_flight_commitment_cny": round(self.in_flight_commitment_cny, 2),
            "total_committed_cny": round(self.total_committed_cny, 2),
            "lot_commitments": [item.to_dict() for item in self.lot_commitments],
        }

    def standing_amount_for(self, lot_id: str) -> float:
        for item in self.lot_commitments:
            if item.lot_id == lot_id:
                return item.standing_amount_cny
        return 0.0

    def is_hammered(self, lot_id: str) -> bool:
        for item in self.lot_commitments:
            if item.lot_id == lot_id and item.status == "HAMMERED":
                return True
        return False

    def has_in_flight_bid(self, lot_id: str) -> bool:
        for item in self.lot_commitments:
            if item.lot_id == lot_id and item.status == "IN_FLIGHT":
                return True
        return False


def build_commitment_ledger(
    pit_events: Iterable[CollectorBidEvent],
    request_ts: int,
) -> CommitmentLedger:
    """Collapse strictly-PIT bid events into per-lot commitments.

    Callers must supply events already filtered by event_ts <= request_ts; a defensive
    cutoff is still applied here so future timestamps can never enter fund accounting.
    Per lot, only the standing (highest) bid amount reserves funds — repeated bids on the
    same lot raise the standing amount instead of double-counting.
    """
    cutoff = int(request_ts)
    # lot_id -> aggregated raw state
    aggregated: dict[str, dict[str, Any]] = {}
    for evt in pit_events:
        if evt.event_ts > cutoff or evt.event_type not in BID_EVENT_TYPES:
            continue
        record = aggregated.get(evt.lot_id)
        if record is None:
            aggregated[evt.lot_id] = {
                "won": bool(evt.won),
                "standing": float(evt.amount_cny),
                "latest_ts": int(evt.event_ts),
                "count": 1,
            }
            continue
        record["count"] += 1
        record["latest_ts"] = max(record["latest_ts"], int(evt.event_ts))
        # Once the hammer has fallen on a lot, its status never reverts within the PIT window.
        record["won"] = record["won"] or bool(evt.won)
        record["standing"] = max(record["standing"], float(evt.amount_cny))

    commitments: list[LotCommitment] = []
    hammered_total = 0.0
    in_flight_total = 0.0
    hammered_count = 0
    in_flight_count = 0
    for lot_id in sorted(aggregated):
        record = aggregated[lot_id]
        status = "HAMMERED" if record["won"] else "IN_FLIGHT"
        standing = max(0.0, float(record["standing"]))
        commitments.append(
            LotCommitment(
                lot_id=lot_id,
                status=status,
                standing_amount_cny=standing,
                latest_event_ts=int(record["latest_ts"]),
                event_count=int(record["count"]),
            )
        )
        if status == "HAMMERED":
            hammered_total += standing
            hammered_count += 1
        else:
            in_flight_total += standing
            in_flight_count += 1

    return CommitmentLedger(
        request_ts=cutoff,
        hammered_lot_count=hammered_count,
        in_flight_lot_count=in_flight_count,
        hammered_commitment_cny=hammered_total,
        in_flight_commitment_cny=in_flight_total,
        lot_commitments=tuple(commitments),
    )
