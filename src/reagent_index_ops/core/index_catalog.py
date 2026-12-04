"""SQLite WAL 索引目录持久化与跨模块版本状态协调层。"""

from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


DEFAULT_POLICY: dict[str, Any] = {
    "policy_version": "2026.06.r1",
    "bm25f": {
        "k1": 1.35,
        "field_weights": {
            "cas_no": 4.2,
            "reagent_name": 2.6,
            "grade_spec": 1.8,
            "supplier_lot": 1.4,
            "application_tags": 1.2,
        },
        "field_b": {
            "cas_no": 0.15,
            "reagent_name": 0.65,
            "grade_spec": 0.45,
            "supplier_lot": 0.3,
            "application_tags": 0.55,
        },
    },
    "fusion": {
        "mode": "quantile_rrf",
        "rrf_k": 30,
        "bm25_weight": 0.62,
        "vector_weight": 0.38,
        "softmax_temperature": 0.12,
    },
    "commit_guard": {
        "allow_window_overlap_with_flag": True,
        "max_batch_size": 5000,
        "default_query_time": "2026-06-15T00:00:00Z",
    },
    "cache": {
        "enabled": True,
        "max_entries": 1024,
    },
    "vector_encoding": {
        "dimensions": 8,
        "reference_timestamp": "2026-06-15T00:00:00Z",
    },
}


class OptimisticLockError(RuntimeError):
    """乐观锁版本号不匹配，拒绝陈旧提交覆盖最新索引世代（TRAP-26）。"""

    def __init__(self, expected_version: int, actual_version: int, message: str = "") -> None:
        self.expected_version = expected_version
        self.actual_version = actual_version
        detail = message or (
            f"乐观锁版本冲突：期望 lock_version={expected_version}，当前实际为 {actual_version}"
        )
        super().__init__(detail)


@dataclass(frozen=True)
class IndexStateRecord:
    """单例索引运行态指针与版本摘要。"""

    active_generation_id: str | None
    lock_version: int
    epoch_revision: int
    tombstone_digest: str
    policy_digest: str
    updated_at: str


def utc_now_iso() -> str:
    """返回标准 UTC ISO-8601 秒级时间戳。"""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def canonical_digest(payload: Any) -> str:
    """对任意 JSON 兼容对象生成确定性 SHA-256 摘要。"""
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def compute_tombstone_digest(lot_ids: list[str] | set[str]) -> str:
    """基于激活撤单批次集合计算墓碑指纹，用于驱动缓存隔离与一致性核验。"""
    ordered = sorted({str(item).strip() for item in lot_ids if str(item).strip()})
    return canonical_digest({"active_tombstones": ordered})


def load_index_policy(policy_path: str | Path | None = None) -> dict[str, Any]:
    """加载策略 JSON 并与默认策略安全合并。"""
    merged = copy.deepcopy(DEFAULT_POLICY)
    if policy_path is None:
        return merged
    path = Path(policy_path)
    if not path.is_file():
        return merged
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return merged
    for key, value in raw.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key].update(value)
        else:
            merged[key] = value
    return merged


class IndexCatalog:
    """基于 SQLite WAL 的科研试剂批次索引持久化存储目录。"""

    def __init__(self, db_path: str | Path, policy: dict[str, Any] | None = None) -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.policy = copy.deepcopy(policy) if policy is not None else copy.deepcopy(DEFAULT_POLICY)
        self.policy_digest = canonical_digest(self.policy)
        self._lock = threading.RLock()
        self._conn = self._open_connection()
        self._init_schema()

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS index_state (
                    state_id INTEGER PRIMARY KEY CHECK (state_id = 1),
                    active_generation_id TEXT,
                    lock_version INTEGER NOT NULL DEFAULT 0,
                    epoch_revision INTEGER NOT NULL DEFAULT 0,
                    tombstone_digest TEXT NOT NULL,
                    policy_digest TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS index_generations (
                    generation_id TEXT PRIMARY KEY,
                    seq_num INTEGER NOT NULL UNIQUE,
                    parent_generation_id TEXT,
                    segment_id TEXT NOT NULL,
                    doc_count INTEGER NOT NULL,
                    manifest_digest TEXT NOT NULL,
                    overlaps_json TEXT NOT NULL,
                    snapshot_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS delta_segments (
                    segment_id TEXT PRIMARY KEY,
                    generation_id TEXT NOT NULL,
                    lot_count INTEGER NOT NULL,
                    term_count INTEGER NOT NULL,
                    segment_digest TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS revocation_tombstones (
                    tombstone_id TEXT PRIMARY KEY,
                    lot_id TEXT NOT NULL,
                    cas_no TEXT NOT NULL,
                    reagent_code TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    revoked_at TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1
                );

                CREATE INDEX IF NOT EXISTS idx_tombstones_lot_active
                    ON revocation_tombstones (lot_id, active);

                CREATE TABLE IF NOT EXISTS query_cache (
                    cache_key TEXT PRIMARY KEY,
                    generation_id TEXT NOT NULL,
                    tombstone_digest TEXT NOT NULL,
                    policy_digest TEXT NOT NULL,
                    query_signature TEXT NOT NULL,
                    response_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_query_cache_gen
                    ON query_cache (generation_id, tombstone_digest);

                CREATE TABLE IF NOT EXISTS snapshot_journal (
                    seq_no INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    generation_id TEXT,
                    lock_version INTEGER NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                """
            )
            row = self._conn.execute(
                "SELECT state_id FROM index_state WHERE state_id = 1"
            ).fetchone()
            if row is None:
                empty_tombstone_digest = compute_tombstone_digest([])
                self._conn.execute(
                    """
                    INSERT INTO index_state (
                        state_id, active_generation_id, lock_version, epoch_revision,
                        tombstone_digest, policy_digest, updated_at
                    ) VALUES (1, NULL, 0, 0, ?, ?, ?)
                    """,
                    (empty_tombstone_digest, self.policy_digest, utc_now_iso()),
                )
            else:
                self._conn.execute(
                    "UPDATE index_state SET policy_digest = ? WHERE state_id = 1",
                    (self.policy_digest,),
                )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_state(self) -> IndexStateRecord:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT active_generation_id, lock_version, epoch_revision,
                       tombstone_digest, policy_digest, updated_at
                FROM index_state WHERE state_id = 1
                """
            ).fetchone()
            return IndexStateRecord(
                active_generation_id=row["active_generation_id"],
                lock_version=int(row["lock_version"]),
                epoch_revision=int(row["epoch_revision"]),
                tombstone_digest=str(row["tombstone_digest"]),
                policy_digest=str(row["policy_digest"]),
                updated_at=str(row["updated_at"]),
            )

    def get_generation(self, generation_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT generation_id, seq_num, parent_generation_id, segment_id,
                       doc_count, manifest_digest, overlaps_json, snapshot_json, created_at
                FROM index_generations WHERE generation_id = ?
                """,
                (generation_id,),
            ).fetchone()
            if row is None:
                return None
            return {
                "generation_id": row["generation_id"],
                "seq_num": int(row["seq_num"]),
                "parent_generation_id": row["parent_generation_id"],
                "segment_id": row["segment_id"],
                "doc_count": int(row["doc_count"]),
                "manifest_digest": row["manifest_digest"],
                "overlaps": json.loads(row["overlaps_json"]),
                "snapshot": json.loads(row["snapshot_json"]),
                "created_at": row["created_at"],
            }

    def list_generations(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT generation_id, seq_num, parent_generation_id, segment_id,
                       doc_count, manifest_digest, overlaps_json, created_at
                FROM index_generations ORDER BY seq_num ASC
                """
            ).fetchall()
            return [
                {
                    "generation_id": r["generation_id"],
                    "seq_num": int(r["seq_num"]),
                    "parent_generation_id": r["parent_generation_id"],
                    "segment_id": r["segment_id"],
                    "doc_count": int(r["doc_count"]),
                    "manifest_digest": r["manifest_digest"],
                    "overlaps": json.loads(r["overlaps_json"]),
                    "created_at": r["created_at"],
                }
                for r in rows
            ]

    def get_active_generation(self) -> dict[str, Any] | None:
        state = self.get_state()
        if not state.active_generation_id:
            return None
        return self.get_generation(state.active_generation_id)

    def commit_generation_atomic(
        self,
        expected_lock_version: int,
        parent_generation_id: str | None,
        segment_id: str,
        segment_payload: dict[str, Any],
        snapshot_payload: dict[str, Any],
        overlaps: list[dict[str, Any]],
        auto_activate: bool = True,
        created_at: str | None = None,
        journal_event: dict[str, Any] | None = None,
    ) -> tuple[str, int, int, int | None]:
        """在单个 SQLite 事务内按乐观锁版本原子提交新世代、增量段、台账留痕与缓存失效。

        ``journal_event`` 形如 ``{"event_type": "COMMIT", "payload": {...}}``。一旦提供，
        发布台账写入与倒排世代落盘、旧查询缓存清理在同一事务内生效（TRAP-57）：台账写入
        失败时整个事务回滚，锁版本、激活世代指针与缓存全部保留旧版，杜绝「世代已发布但
        台账断链」或「缓存未失效」的半成品状态。返回值末位为台账序号（未启用台账时为 None）。
        """
        timestamp = created_at or utc_now_iso()
        manifest_digest = canonical_digest(snapshot_payload)
        segment_digest = canonical_digest(segment_payload)
        doc_count = len(snapshot_payload.get("documents", {}))
        lot_count = len(segment_payload.get("documents", {}))
        term_count = len(segment_payload.get("postings", {}))

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    """
                    SELECT active_generation_id, lock_version, epoch_revision
                    FROM index_state WHERE state_id = 1
                    """
                ).fetchone()
                actual_lock = int(row["lock_version"])
                if actual_lock != expected_lock_version:
                    self._conn.execute("ROLLBACK")
                    raise OptimisticLockError(expected_lock_version, actual_lock)

                seq_row = self._conn.execute(
                    "SELECT COALESCE(MAX(seq_num), 0) AS max_seq FROM index_generations"
                ).fetchone()
                next_seq = int(seq_row["max_seq"]) + 1
                generation_id = f"GEN-{next_seq:04d}"

                next_active = generation_id if auto_activate else row["active_generation_id"]
                next_epoch = int(row["epoch_revision"]) + (1 if auto_activate else 0)
                cursor = self._conn.execute(
                    """
                    UPDATE index_state
                    SET active_generation_id = ?,
                        lock_version = lock_version + 1,
                        epoch_revision = ?,
                        updated_at = ?
                    WHERE state_id = 1 AND lock_version = ?
                    """,
                    (next_active, next_epoch, timestamp, expected_lock_version),
                )
                if cursor.rowcount != 1:
                    self._conn.execute("ROLLBACK")
                    raise OptimisticLockError(expected_lock_version, actual_lock)

                self._conn.execute(
                    """
                    INSERT INTO index_generations (
                        generation_id, seq_num, parent_generation_id, segment_id,
                        doc_count, manifest_digest, overlaps_json, snapshot_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        generation_id,
                        next_seq,
                        parent_generation_id,
                        segment_id,
                        doc_count,
                        manifest_digest,
                        json.dumps(overlaps, ensure_ascii=False, sort_keys=True),
                        json.dumps(snapshot_payload, ensure_ascii=False, sort_keys=True),
                        timestamp,
                    ),
                )
                self._conn.execute(
                    """
                    INSERT INTO delta_segments (
                        segment_id, generation_id, lot_count, term_count,
                        segment_digest, payload_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        segment_id,
                        generation_id,
                        lot_count,
                        term_count,
                        segment_digest,
                        json.dumps(segment_payload, ensure_ascii=False, sort_keys=True),
                        timestamp,
                    ),
                )
                if auto_activate:
                    self._conn.execute(
                        "DELETE FROM query_cache WHERE generation_id != ?",
                        (generation_id,),
                    )

                journal_seq_no: int | None = None
                if journal_event is not None:
                    entry = self._insert_journal_row(
                        event_type=str(journal_event.get("event_type", "COMMIT")),
                        generation_id=generation_id,
                        lock_version=expected_lock_version + 1,
                        payload=dict(journal_event.get("payload", {})),
                        recorded_at=timestamp,
                    )
                    journal_seq_no = int(entry["seq_no"])

                self._conn.execute("COMMIT")
                return generation_id, expected_lock_version + 1, next_epoch, journal_seq_no
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def upsert_tombstones(self, entries: list[dict[str, Any]]) -> tuple[str, int]:
        """写入紧急撤单墓碑并同步刷新墓碑摘要与清理失效查询缓存（TRAP-54）。"""
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                for item in entries:
                    self._conn.execute(
                        """
                        INSERT OR REPLACE INTO revocation_tombstones (
                            tombstone_id, lot_id, cas_no, reagent_code,
                            reason, severity, revoked_at, active
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 1)
                        """,
                        (
                            item["tombstone_id"],
                            item["lot_id"],
                            item["cas_no"],
                            item["reagent_code"],
                            item["reason"],
                            item["severity"],
                            item.get("revoked_at", now),
                        ),
                    )
                rows = self._conn.execute(
                    "SELECT lot_id FROM revocation_tombstones WHERE active = 1"
                ).fetchall()
                new_digest = compute_tombstone_digest([str(r["lot_id"]) for r in rows])
                self._conn.execute(
                    """
                    UPDATE index_state
                    SET tombstone_digest = ?,
                        epoch_revision = epoch_revision + 1,
                        updated_at = ?
                    WHERE state_id = 1
                    """,
                    (new_digest, now),
                )
                purged = self._conn.execute(
                    "DELETE FROM query_cache WHERE tombstone_digest != ?",
                    (new_digest,),
                ).rowcount
                self._conn.execute("COMMIT")
                return new_digest, int(purged)
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def list_active_tombstones(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT tombstone_id, lot_id, cas_no, reagent_code,
                       reason, severity, revoked_at, active
                FROM revocation_tombstones
                WHERE active = 1
                ORDER BY revoked_at ASC, tombstone_id ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def switch_active_generation(
        self,
        target_generation_id: str,
        expected_lock_version: int | None = None,
    ) -> tuple[str | None, int, int, int]:
        """原子切换线上激活世代并清空所有陈旧世代查询缓存（TRAP-54）。"""
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                gen = self._conn.execute(
                    "SELECT generation_id FROM index_generations WHERE generation_id = ?",
                    (target_generation_id,),
                ).fetchone()
                if gen is None:
                    self._conn.execute("ROLLBACK")
                    raise KeyError(f"目标索引世代不存在：{target_generation_id}")

                row = self._conn.execute(
                    """
                    SELECT active_generation_id, lock_version, epoch_revision, tombstone_digest
                    FROM index_state WHERE state_id = 1
                    """
                ).fetchone()
                previous_gen = row["active_generation_id"]
                actual_lock = int(row["lock_version"])
                if expected_lock_version is not None and actual_lock != expected_lock_version:
                    self._conn.execute("ROLLBACK")
                    raise OptimisticLockError(expected_lock_version, actual_lock)

                next_lock = actual_lock + 1
                next_epoch = int(row["epoch_revision"]) + 1
                self._conn.execute(
                    """
                    UPDATE index_state
                    SET active_generation_id = ?,
                        lock_version = ?,
                        epoch_revision = ?,
                        updated_at = ?
                    WHERE state_id = 1
                    """,
                    (target_generation_id, next_lock, next_epoch, now),
                )
                purged = self._conn.execute(
                    """
                    DELETE FROM query_cache
                    WHERE generation_id != ? OR tombstone_digest != ?
                    """,
                    (target_generation_id, row["tombstone_digest"]),
                ).rowcount
                self._conn.execute("COMMIT")
                return previous_gen, next_lock, next_epoch, int(purged)
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def purge_stale_cache(self) -> int:
        """清除所有与当前激活世代、墓碑指纹或策略摘要不匹配的缓存条目。"""
        with self._lock:
            state = self.get_state()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if state.active_generation_id is None:
                    purged = self._conn.execute("DELETE FROM query_cache").rowcount
                else:
                    purged = self._conn.execute(
                        """
                        DELETE FROM query_cache
                        WHERE generation_id != ?
                           OR tombstone_digest != ?
                           OR policy_digest != ?
                        """,
                        (
                            state.active_generation_id,
                            state.tombstone_digest,
                            state.policy_digest,
                        ),
                    ).rowcount
                self._conn.execute("COMMIT")
                return int(purged)
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def get_cached_query(
        self,
        generation_id: str,
        tombstone_digest: str,
        policy_digest: str,
        query_signature: str,
    ) -> dict[str, Any] | None:
        cache_key = canonical_digest(
            {
                "generation_id": generation_id,
                "tombstone_digest": tombstone_digest,
                "policy_digest": policy_digest,
                "query_signature": query_signature,
            }
        )
        with self._lock:
            row = self._conn.execute(
                """
                SELECT response_json FROM query_cache
                WHERE cache_key = ?
                  AND generation_id = ?
                  AND tombstone_digest = ?
                  AND policy_digest = ?
                """,
                (cache_key, generation_id, tombstone_digest, policy_digest),
            ).fetchone()
            if row is None:
                return None
            return json.loads(row["response_json"])

    def put_cached_query(
        self,
        generation_id: str,
        tombstone_digest: str,
        policy_digest: str,
        query_signature: str,
        response_payload: dict[str, Any],
    ) -> str:
        cache_key = canonical_digest(
            {
                "generation_id": generation_id,
                "tombstone_digest": tombstone_digest,
                "policy_digest": policy_digest,
                "query_signature": query_signature,
            }
        )
        max_entries = int(self.policy.get("cache", {}).get("max_entries", 1024))
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO query_cache (
                        cache_key, generation_id, tombstone_digest, policy_digest,
                        query_signature, response_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cache_key,
                        generation_id,
                        tombstone_digest,
                        policy_digest,
                        query_signature,
                        json.dumps(response_payload, ensure_ascii=False, sort_keys=True),
                        utc_now_iso(),
                    ),
                )
                count_row = self._conn.execute("SELECT COUNT(*) AS cnt FROM query_cache").fetchone()
                if int(count_row["cnt"]) > max_entries:
                    overflow = int(count_row["cnt"]) - max_entries
                    self._conn.execute(
                        """
                        DELETE FROM query_cache
                        WHERE cache_key IN (
                            SELECT cache_key FROM query_cache
                            ORDER BY created_at ASC LIMIT ?
                        )
                        """,
                        (overflow,),
                    )
                self._conn.execute("COMMIT")
                return cache_key
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def count_cache_entries(self) -> tuple[int, int]:
        """返回 (总缓存条数, 匹配当前激活状态的缓存条数)。"""
        state = self.get_state()
        with self._lock:
            total = int(
                self._conn.execute("SELECT COUNT(*) AS cnt FROM query_cache").fetchone()["cnt"]
            )
            if state.active_generation_id is None:
                return total, 0
            valid = int(
                self._conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM query_cache
                    WHERE generation_id = ?
                      AND tombstone_digest = ?
                      AND policy_digest = ?
                    """,
                    (state.active_generation_id, state.tombstone_digest, state.policy_digest),
                ).fetchone()["cnt"]
            )
            return total, valid

    def _insert_journal_row(
        self,
        event_type: str,
        generation_id: str | None,
        lock_version: int,
        payload: dict[str, Any],
        recorded_at: str,
    ) -> dict[str, Any]:
        """在已开启的事务内追加一条链式哈希台账记录（调用方负责事务边界）。"""
        last = self._conn.execute(
            "SELECT entry_hash FROM snapshot_journal ORDER BY seq_no DESC LIMIT 1"
        ).fetchone()
        prev_hash = str(last["entry_hash"]) if last is not None else "GENESIS"
        body = {
            "event_type": event_type,
            "generation_id": generation_id,
            "lock_version": lock_version,
            "prev_hash": prev_hash,
            "payload": payload,
            "recorded_at": recorded_at,
        }
        entry_hash = canonical_digest(body)
        payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        cursor = self._conn.execute(
            """
            INSERT INTO snapshot_journal (
                event_type, generation_id, lock_version, prev_hash,
                entry_hash, payload_json, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (event_type, generation_id, lock_version, prev_hash, entry_hash, payload_json, recorded_at),
        )
        return {
            "seq_no": int(cursor.lastrowid),
            "event_type": event_type,
            "generation_id": generation_id,
            "lock_version": lock_version,
            "prev_hash": prev_hash,
            "entry_hash": entry_hash,
            "payload": payload,
            "recorded_at": recorded_at,
        }

    def append_journal_entry(
        self,
        event_type: str,
        generation_id: str | None,
        lock_version: int,
        payload: dict[str, Any],
        recorded_at: str | None = None,
    ) -> dict[str, Any]:
        """向不可变链式哈希审计台账追加一条记录（独立事务）。"""
        ts = recorded_at or utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                entry = self._insert_journal_row(
                    event_type=event_type,
                    generation_id=generation_id,
                    lock_version=lock_version,
                    payload=payload,
                    recorded_at=ts,
                )
                self._conn.execute("COMMIT")
                return entry
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def list_journal_entries(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT seq_no, event_type, generation_id, lock_version,
                       prev_hash, entry_hash, payload_json, recorded_at
                FROM snapshot_journal
                ORDER BY seq_no ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [
                {
                    "seq_no": int(r["seq_no"]),
                    "event_type": r["event_type"],
                    "generation_id": r["generation_id"],
                    "lock_version": int(r["lock_version"]),
                    "prev_hash": r["prev_hash"],
                    "entry_hash": r["entry_hash"],
                    "payload": json.loads(r["payload_json"]),
                    "recorded_at": r["recorded_at"],
                }
                for r in rows
            ]
