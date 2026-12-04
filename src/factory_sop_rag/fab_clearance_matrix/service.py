from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from factory_sop_rag.fab_clearance_matrix.contracts import (
    ClearanceBatchImportReport,
    ClearanceConflictRecord,
    ClearanceDecision,
    ClearanceGrant,
    ClearanceUpdateRequest,
    StaleClearanceVersionError,
    clearance_rank_of,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_stations(stations: Sequence[str]) -> tuple[str, ...]:
    cleaned = {item.strip().upper() for item in stations if str(item).strip()}
    return tuple(sorted(cleaned))


class FabClearanceMatrixService:
    """SQLite WAL clearance registry with duplicate-key conflict attribution and optimistic locking."""

    def __init__(
        self,
        db_path: str | Path,
        conflict_policy: str = "least_privilege_latest_approval",
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conflict_policy = conflict_policy
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS clearance_grants (
                    engineer_id TEXT NOT NULL,
                    fab_line TEXT NOT NULL,
                    engineer_name TEXT NOT NULL,
                    role TEXT NOT NULL,
                    clearance_level TEXT NOT NULL,
                    allowed_stations_json TEXT NOT NULL,
                    approved_by TEXT NOT NULL,
                    approved_at TEXT NOT NULL,
                    version INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (engineer_id, fab_line)
                );

                CREATE TABLE IF NOT EXISTS clearance_conflicts (
                    conflict_id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    engineer_id TEXT NOT NULL,
                    fab_line TEXT NOT NULL,
                    winner_clearance_level TEXT NOT NULL,
                    loser_clearance_level TEXT NOT NULL,
                    winner_stations_json TEXT NOT NULL,
                    loser_stations_json TEXT NOT NULL,
                    resolution_policy TEXT NOT NULL,
                    resolution_reason TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                """
            )

    def _normalize_grant(self, raw: ClearanceGrant | dict[str, Any]) -> ClearanceGrant:
        if isinstance(raw, ClearanceGrant):
            level = raw.clearance_level.strip().upper()
            clearance_rank_of(level)
            return ClearanceGrant(
                engineer_id=raw.engineer_id.strip().upper(),
                engineer_name=raw.engineer_name.strip(),
                role=raw.role.strip(),
                fab_line=raw.fab_line.strip().upper(),
                clearance_level=level,
                allowed_stations=_normalize_stations(raw.allowed_stations),
                approved_by=raw.approved_by.strip(),
                approved_at=raw.approved_at.strip(),
                version=int(raw.version),
            )
        level = str(raw["clearance_level"]).strip().upper()
        clearance_rank_of(level)
        return ClearanceGrant(
            engineer_id=str(raw["engineer_id"]).strip().upper(),
            engineer_name=str(raw.get("engineer_name", "")).strip() or "UNKNOWN",
            role=str(raw.get("role", "shift_engineer")).strip(),
            fab_line=str(raw["fab_line"]).strip().upper(),
            clearance_level=level,
            allowed_stations=_normalize_stations(raw.get("allowed_stations", ())),
            approved_by=str(raw.get("approved_by", "SYSTEM")).strip(),
            approved_at=str(raw.get("approved_at", _utc_now_iso())).strip(),
            version=int(raw.get("version", 1)),
        )

    def _choose_conflict_winner(
        self,
        first: ClearanceGrant,
        second: ClearanceGrant,
    ) -> tuple[ClearanceGrant, ClearanceGrant, str]:
        first_rank = first.clearance_rank
        second_rank = second.clearance_rank
        if first_rank != second_rank:
            if first_rank < second_rank:
                reason = (
                    f"最小权限原则保留较低密级 {first.clearance_level}(rank={first_rank})，"
                    f"隔离未复核提权项 {second.clearance_level}(rank={second_rank})"
                )
                return first, second, reason
            reason = (
                f"最小权限原则保留较低密级 {second.clearance_level}(rank={second_rank})，"
                f"隔离未复核提权项 {first.clearance_level}(rank={first_rank})"
            )
            return second, first, reason

        if len(first.allowed_stations) != len(second.allowed_stations):
            if len(first.allowed_stations) < len(second.allowed_stations):
                reason = (
                    f"同密级下按工段最小暴露面保留 {list(first.allowed_stations)}，"
                    f"记录宽授权冲突项 {list(second.allowed_stations)}"
                )
                return first, second, reason
            reason = (
                f"同密级下按工段最小暴露面保留 {list(second.allowed_stations)}，"
                f"记录宽授权冲突项 {list(first.allowed_stations)}"
            )
            return second, first, reason

        if second.approved_at > first.approved_at:
            reason = (
                f"同密级同工段下保留最新审批时间 {second.approved_at}({second.approved_by})，"
                f"淘汰较旧记录 {first.approved_at}({first.approved_by})"
            )
            return second, first, reason
        reason = (
            f"同密级同工段下保留最新或先到稳定审批 {first.approved_at}({first.approved_by})，"
            f"淘汰冲突记录 {second.approved_at}({second.approved_by})"
        )
        return first, second, reason

    def _values_conflict(self, left: ClearanceGrant, right: ClearanceGrant) -> bool:
        return (
            left.clearance_level != right.clearance_level
            or left.allowed_stations != right.allowed_stations
            or left.role != right.role
        )

    def _make_conflict_record(
        self,
        batch_id: str,
        winner: ClearanceGrant,
        loser: ClearanceGrant,
        reason: str,
    ) -> ClearanceConflictRecord:
        recorded_at = _utc_now_iso()
        seed = "|".join(
            [
                batch_id,
                winner.engineer_id,
                winner.fab_line,
                winner.clearance_level,
                loser.clearance_level,
                ",".join(winner.allowed_stations),
                ",".join(loser.allowed_stations),
                loser.approved_by,
                loser.approved_at,
            ]
        )
        digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
        return ClearanceConflictRecord(
            conflict_id=f"CONF-{digest}",
            batch_id=batch_id,
            engineer_id=winner.engineer_id,
            fab_line=winner.fab_line,
            winner_clearance_level=winner.clearance_level,
            loser_clearance_level=loser.clearance_level,
            winner_stations=winner.allowed_stations,
            loser_stations=loser.allowed_stations,
            resolution_policy=self.conflict_policy,
            resolution_reason=reason,
            recorded_at=recorded_at,
        )

    def import_batch(
        self,
        batch_id: str,
        raw_records: Sequence[ClearanceGrant | dict[str, Any]],
        stale_updates: Sequence[ClearanceUpdateRequest | dict[str, Any]] = (),
    ) -> ClearanceBatchImportReport:
        grouped: dict[tuple[str, str], list[ClearanceGrant]] = {}
        for item in raw_records:
            normalized = self._normalize_grant(item)
            grouped.setdefault(normalized.business_key, []).append(normalized)

        resolved_grants: list[ClearanceGrant] = []
        recorded_conflicts: list[ClearanceConflictRecord] = []

        for business_key, candidates in grouped.items():
            winner = candidates[0]
            for candidate in candidates[1:]:
                if self._values_conflict(winner, candidate):
                    chosen, dropped, reason = self._choose_conflict_winner(winner, candidate)
                    conflict = self._make_conflict_record(batch_id, chosen, dropped, reason)
                    recorded_conflicts.append(conflict)
                    winner = chosen
            existing = self.get_grant(business_key[0], business_key[1])
            if existing is not None and self._values_conflict(existing, winner):
                chosen, dropped, reason = self._choose_conflict_winner(existing, winner)
                conflict = self._make_conflict_record(
                    batch_id,
                    chosen,
                    dropped,
                    f"与台账现有记录冲突；{reason}",
                )
                recorded_conflicts.append(conflict)
                if chosen != existing:
                    winner = ClearanceGrant(
                        engineer_id=chosen.engineer_id,
                        engineer_name=chosen.engineer_name,
                        role=chosen.role,
                        fab_line=chosen.fab_line,
                        clearance_level=chosen.clearance_level,
                        allowed_stations=chosen.allowed_stations,
                        approved_by=chosen.approved_by,
                        approved_at=chosen.approved_at,
                        version=existing.version + 1,
                    )
                else:
                    winner = existing
            elif existing is not None:
                winner = existing
            resolved_grants.append(winner)

        now_iso = _utc_now_iso()
        with self._connect() as conn:
            for grant in resolved_grants:
                conn.execute(
                    """
                    INSERT INTO clearance_grants (
                        engineer_id, fab_line, engineer_name, role, clearance_level,
                        allowed_stations_json, approved_by, approved_at, version, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(engineer_id, fab_line) DO UPDATE SET
                        engineer_name=excluded.engineer_name,
                        role=excluded.role,
                        clearance_level=excluded.clearance_level,
                        allowed_stations_json=excluded.allowed_stations_json,
                        approved_by=excluded.approved_by,
                        approved_at=excluded.approved_at,
                        version=excluded.version,
                        updated_at=excluded.updated_at
                    """,
                    (
                        grant.engineer_id,
                        grant.fab_line,
                        grant.engineer_name,
                        grant.role,
                        grant.clearance_level,
                        json.dumps(list(grant.allowed_stations), ensure_ascii=False),
                        grant.approved_by,
                        grant.approved_at,
                        grant.version,
                        now_iso,
                    ),
                )
            for conflict in recorded_conflicts:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO clearance_conflicts (
                        conflict_id, batch_id, engineer_id, fab_line,
                        winner_clearance_level, loser_clearance_level,
                        winner_stations_json, loser_stations_json,
                        resolution_policy, resolution_reason, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        conflict.conflict_id,
                        conflict.batch_id,
                        conflict.engineer_id,
                        conflict.fab_line,
                        conflict.winner_clearance_level,
                        conflict.loser_clearance_level,
                        json.dumps(list(conflict.winner_stations), ensure_ascii=False),
                        json.dumps(list(conflict.loser_stations), ensure_ascii=False),
                        conflict.resolution_policy,
                        conflict.resolution_reason,
                        conflict.recorded_at,
                    ),
                )

        stale_errors: list[str] = []
        for raw_update in stale_updates:
            request = self._to_update_request(raw_update)
            try:
                self.update_grant_with_lock(request)
            except StaleClearanceVersionError as err:
                stale_errors.append(str(err))

        return ClearanceBatchImportReport(
            batch_id=batch_id,
            applied_count=len(resolved_grants),
            conflict_count=len(recorded_conflicts),
            rejected_stale_count=len(stale_errors),
            conflicts=tuple(recorded_conflicts),
            stale_errors=tuple(stale_errors),
        )

    def _to_update_request(
        self, raw_update: ClearanceUpdateRequest | dict[str, Any]
    ) -> ClearanceUpdateRequest:
        if isinstance(raw_update, ClearanceUpdateRequest):
            return raw_update
        return ClearanceUpdateRequest(
            engineer_id=str(raw_update["engineer_id"]).strip().upper(),
            fab_line=str(raw_update["fab_line"]).strip().upper(),
            clearance_level=str(raw_update["clearance_level"]).strip().upper(),
            allowed_stations=_normalize_stations(raw_update.get("allowed_stations", ())),
            approved_by=str(raw_update.get("approved_by", "SYSTEM")).strip(),
            approved_at=str(raw_update.get("approved_at", _utc_now_iso())).strip(),
            expected_version=int(raw_update["expected_version"]),
            role=raw_update.get("role"),
            engineer_name=raw_update.get("engineer_name"),
        )

    def update_grant_with_lock(self, request: ClearanceUpdateRequest) -> ClearanceGrant:
        engineer_id = request.engineer_id.strip().upper()
        fab_line = request.fab_line.strip().upper()
        level = request.clearance_level.strip().upper()
        clearance_rank_of(level)
        stations = _normalize_stations(request.allowed_stations)
        now_iso = _utc_now_iso()

        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM clearance_grants WHERE engineer_id = ? AND fab_line = ?",
                (engineer_id, fab_line),
            ).fetchone()
            if row is None:
                raise KeyError(f"Clearance grant not found for ({engineer_id}, {fab_line})")
            current_version = int(row["version"])
            if int(request.expected_version) != current_version:
                raise StaleClearanceVersionError(
                    engineer_id=engineer_id,
                    fab_line=fab_line,
                    expected_version=int(request.expected_version),
                    current_version=current_version,
                )
            next_version = current_version + 1
            next_role = request.role.strip() if request.role else str(row["role"])
            next_name = (
                request.engineer_name.strip()
                if request.engineer_name
                else str(row["engineer_name"])
            )
            cursor = conn.execute(
                """
                UPDATE clearance_grants
                SET engineer_name = ?, role = ?, clearance_level = ?,
                    allowed_stations_json = ?, approved_by = ?, approved_at = ?,
                    version = ?, updated_at = ?
                WHERE engineer_id = ? AND fab_line = ? AND version = ?
                """,
                (
                    next_name,
                    next_role,
                    level,
                    json.dumps(list(stations), ensure_ascii=False),
                    request.approved_by.strip(),
                    request.approved_at.strip(),
                    next_version,
                    now_iso,
                    engineer_id,
                    fab_line,
                    current_version,
                ),
            )
            if cursor.rowcount != 1:
                raise StaleClearanceVersionError(
                    engineer_id=engineer_id,
                    fab_line=fab_line,
                    expected_version=int(request.expected_version),
                    current_version=current_version,
                )
        return ClearanceGrant(
            engineer_id=engineer_id,
            engineer_name=next_name,
            role=next_role,
            fab_line=fab_line,
            clearance_level=level,
            allowed_stations=stations,
            approved_by=request.approved_by.strip(),
            approved_at=request.approved_at.strip(),
            version=next_version,
        )

    def get_grant(self, engineer_id: str, fab_line: str) -> ClearanceGrant | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM clearance_grants WHERE engineer_id = ? AND fab_line = ?",
                (engineer_id.strip().upper(), fab_line.strip().upper()),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_grant(row)

    def list_grants(self) -> list[ClearanceGrant]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM clearance_grants ORDER BY engineer_id ASC, fab_line ASC"
            ).fetchall()
        return [self._row_to_grant(row) for row in rows]

    def list_conflicts(self, batch_id: str | None = None) -> list[ClearanceConflictRecord]:
        with self._connect() as conn:
            if batch_id:
                rows = conn.execute(
                    "SELECT * FROM clearance_conflicts WHERE batch_id = ? ORDER BY conflict_id ASC",
                    (batch_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM clearance_conflicts ORDER BY recorded_at ASC, conflict_id ASC"
                ).fetchall()
        return [self._row_to_conflict(row) for row in rows]

    def export_conflicts_atomic(self, output_path: str | Path) -> Path:
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "policy": self.conflict_policy,
            "conflict_count": len(self.list_conflicts()),
            "conflicts": [item.to_dict() for item in self.list_conflicts()],
        }
        tmp_path = target.with_suffix(target.suffix + ".tmp")
        with tmp_path.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        return target

    def evaluate_access(
        self,
        engineer_id: str,
        fab_line: str,
        required_station: str | None = None,
        required_clearance: str = "L1_PUBLIC",
    ) -> ClearanceDecision:
        grant = self.get_grant(engineer_id, fab_line)
        if grant is None:
            return ClearanceDecision(
                authorized=False,
                engineer_id=engineer_id.strip().upper(),
                fab_line=fab_line.strip().upper(),
                clearance_level="NONE",
                clearance_rank=0,
                allowed_stations=(),
                grant_version=0,
                denial_reason="工程师未获得目标产线授权记录",
            )
        req_rank = clearance_rank_of(required_clearance)
        if grant.clearance_rank < req_rank:
            return ClearanceDecision(
                authorized=False,
                engineer_id=grant.engineer_id,
                fab_line=grant.fab_line,
                clearance_level=grant.clearance_level,
                clearance_rank=grant.clearance_rank,
                allowed_stations=grant.allowed_stations,
                grant_version=grant.version,
                denial_reason=(
                    f"密级不足：当前 {grant.clearance_level} 低于所需 {required_clearance}"
                ),
            )
        if required_station:
            norm_station = required_station.strip().upper()
            if norm_station not in grant.allowed_stations:
                return ClearanceDecision(
                    authorized=False,
                    engineer_id=grant.engineer_id,
                    fab_line=grant.fab_line,
                    clearance_level=grant.clearance_level,
                    clearance_rank=grant.clearance_rank,
                    allowed_stations=grant.allowed_stations,
                    grant_version=grant.version,
                    denial_reason=f"工段未授权：未开放 {norm_station} 工段访问",
                )
        return ClearanceDecision(
            authorized=True,
            engineer_id=grant.engineer_id,
            fab_line=grant.fab_line,
            clearance_level=grant.clearance_level,
            clearance_rank=grant.clearance_rank,
            allowed_stations=grant.allowed_stations,
            grant_version=grant.version,
        )

    def compute_clearance_epoch(self) -> str:
        grants = self.list_grants()
        canonical = [
            f"{item.engineer_id}|{item.fab_line}|{item.clearance_level}|"
            f"{','.join(item.allowed_stations)}|v{item.version}"
            for item in grants
        ]
        raw = "\n".join(canonical).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]

    def _row_to_grant(self, row: sqlite3.Row) -> ClearanceGrant:
        return ClearanceGrant(
            engineer_id=str(row["engineer_id"]),
            engineer_name=str(row["engineer_name"]),
            role=str(row["role"]),
            fab_line=str(row["fab_line"]),
            clearance_level=str(row["clearance_level"]),
            allowed_stations=tuple(json.loads(str(row["allowed_stations_json"]))),
            approved_by=str(row["approved_by"]),
            approved_at=str(row["approved_at"]),
            version=int(row["version"]),
        )

    def _row_to_conflict(self, row: sqlite3.Row) -> ClearanceConflictRecord:
        return ClearanceConflictRecord(
            conflict_id=str(row["conflict_id"]),
            batch_id=str(row["batch_id"]),
            engineer_id=str(row["engineer_id"]),
            fab_line=str(row["fab_line"]),
            winner_clearance_level=str(row["winner_clearance_level"]),
            loser_clearance_level=str(row["loser_clearance_level"]),
            winner_stations=tuple(json.loads(str(row["winner_stations_json"]))),
            loser_stations=tuple(json.loads(str(row["loser_stations_json"]))),
            resolution_policy=str(row["resolution_policy"]),
            resolution_reason=str(row["resolution_reason"]),
            recorded_at=str(row["recorded_at"]),
        )
