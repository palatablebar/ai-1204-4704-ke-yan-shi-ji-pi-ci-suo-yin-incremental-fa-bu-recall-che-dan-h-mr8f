"""M5 线上索引世代切换与缓存指纹作废数据契约。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ActiveEpochDescriptor:
    """当前激活索引世代与缓存隔离指纹快照（TRAP-54）。"""

    active_generation_id: str | None
    lock_version: int
    epoch_revision: int
    tombstone_digest: str
    policy_digest: str
    cache_fingerprint: str
    active_doc_count: int
    active_tombstone_count: int
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_generation_id": self.active_generation_id,
            "lock_version": self.lock_version,
            "epoch_revision": self.epoch_revision,
            "tombstone_digest": self.tombstone_digest,
            "policy_digest": self.policy_digest,
            "cache_fingerprint": self.cache_fingerprint,
            "active_doc_count": self.active_doc_count,
            "active_tombstone_count": self.active_tombstone_count,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class EpochVerificationReport:
    """目标切换世代切换前完整性预检结果。"""

    target_generation_id: str
    exists: bool
    digest_valid: bool
    doc_count: int
    contaminated_lot_ids: tuple[str, ...]
    safe_for_traffic: bool
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_generation_id": self.target_generation_id,
            "exists": self.exists,
            "digest_valid": self.digest_valid,
            "doc_count": self.doc_count,
            "contaminated_lot_ids": list(self.contaminated_lot_ids),
            "safe_for_traffic": self.safe_for_traffic,
            "message": self.message,
        }


@dataclass(frozen=True)
class EpochSwitchReceipt:
    """线上世代原子切换或回滚操作回执（TRAP-54）。"""

    switched: bool
    mode: str
    previous_generation_id: str | None
    active_generation_id: str | None
    lock_version: int
    epoch_revision: int
    previous_cache_fingerprint: str
    new_cache_fingerprint: str
    invalidated_cache_entries: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "switched": self.switched,
            "mode": self.mode,
            "previous_generation_id": self.previous_generation_id,
            "active_generation_id": self.active_generation_id,
            "lock_version": self.lock_version,
            "epoch_revision": self.epoch_revision,
            "previous_cache_fingerprint": self.previous_cache_fingerprint,
            "new_cache_fingerprint": self.new_cache_fingerprint,
            "invalidated_cache_entries": self.invalidated_cache_entries,
            "reason": self.reason,
        }
