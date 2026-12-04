from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

CLEARANCE_RANKS: dict[str, int] = {
    "L1_PUBLIC": 1,
    "L2_LINE": 2,
    "L3_PROCESS_CONFIDENTIAL": 3,
    "L4_CUSTOMER_RESTRICTED": 4,
}


def clearance_rank_of(level: str) -> int:
    normalized = level.strip().upper()
    if normalized not in CLEARANCE_RANKS:
        raise ValueError(f"Unsupported clearance level: {level}")
    return CLEARANCE_RANKS[normalized]


class StaleClearanceVersionError(RuntimeError):
    def __init__(
        self,
        engineer_id: str,
        fab_line: str,
        expected_version: int,
        current_version: int,
    ) -> None:
        self.engineer_id = engineer_id
        self.fab_line = fab_line
        self.expected_version = expected_version
        self.current_version = current_version
        super().__init__(
            f"Stale clearance update rejected for ({engineer_id}, {fab_line}): "
            f"expected_version={expected_version}, current_version={current_version}"
        )


@dataclass(frozen=True)
class ClearanceGrant:
    engineer_id: str
    engineer_name: str
    role: str
    fab_line: str
    clearance_level: str
    allowed_stations: tuple[str, ...]
    approved_by: str
    approved_at: str
    version: int = 1

    @property
    def business_key(self) -> tuple[str, str]:
        return (self.engineer_id.strip().upper(), self.fab_line.strip().upper())

    @property
    def clearance_rank(self) -> int:
        return clearance_rank_of(self.clearance_level)

    def to_dict(self) -> dict[str, Any]:
        return {
            "engineer_id": self.engineer_id,
            "engineer_name": self.engineer_name,
            "role": self.role,
            "fab_line": self.fab_line,
            "clearance_level": self.clearance_level,
            "allowed_stations": list(self.allowed_stations),
            "approved_by": self.approved_by,
            "approved_at": self.approved_at,
            "version": self.version,
        }


@dataclass(frozen=True)
class ClearanceUpdateRequest:
    engineer_id: str
    fab_line: str
    clearance_level: str
    allowed_stations: tuple[str, ...]
    approved_by: str
    approved_at: str
    expected_version: int
    role: str | None = None
    engineer_name: str | None = None


@dataclass(frozen=True)
class ClearanceConflictRecord:
    conflict_id: str
    batch_id: str
    engineer_id: str
    fab_line: str
    winner_clearance_level: str
    loser_clearance_level: str
    winner_stations: tuple[str, ...]
    loser_stations: tuple[str, ...]
    resolution_policy: str
    resolution_reason: str
    recorded_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "conflict_id": self.conflict_id,
            "batch_id": self.batch_id,
            "engineer_id": self.engineer_id,
            "fab_line": self.fab_line,
            "winner_clearance_level": self.winner_clearance_level,
            "loser_clearance_level": self.loser_clearance_level,
            "winner_stations": list(self.winner_stations),
            "loser_stations": list(self.loser_stations),
            "resolution_policy": self.resolution_policy,
            "resolution_reason": self.resolution_reason,
            "recorded_at": self.recorded_at,
        }


@dataclass(frozen=True)
class ClearanceBatchImportReport:
    batch_id: str
    applied_count: int
    conflict_count: int
    rejected_stale_count: int
    conflicts: tuple[ClearanceConflictRecord, ...] = field(default_factory=tuple)
    stale_errors: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "applied_count": self.applied_count,
            "conflict_count": self.conflict_count,
            "rejected_stale_count": self.rejected_stale_count,
            "conflicts": [item.to_dict() for item in self.conflicts],
            "stale_errors": list(self.stale_errors),
        }


@dataclass(frozen=True)
class ClearanceDecision:
    authorized: bool
    engineer_id: str
    fab_line: str
    clearance_level: str
    clearance_rank: int
    allowed_stations: tuple[str, ...]
    grant_version: int
    denial_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "authorized": self.authorized,
            "engineer_id": self.engineer_id,
            "fab_line": self.fab_line,
            "clearance_level": self.clearance_level,
            "clearance_rank": self.clearance_rank,
            "allowed_stations": list(self.allowed_stations),
            "grant_version": self.grant_version,
            "denial_reason": self.denial_reason,
        }
