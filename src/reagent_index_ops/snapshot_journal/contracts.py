"""M7 索引发布与撤单回滚全链路台账及一致性证明数据契约。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class JournalEventType(str, Enum):
    """台账事件类型枚举。"""

    COMMIT = "COMMIT"
    COMMIT_REJECTED = "COMMIT_REJECTED"
    REVOKE = "REVOKE"
    SWITCH = "SWITCH"
    ROLLBACK = "ROLLBACK"
    VERIFY = "VERIFY"


@dataclass(frozen=True)
class JournalEntry:
    """单条链式哈希不可变台账记录。"""

    seq_no: int
    event_type: JournalEventType
    generation_id: str | None
    lock_version: int
    prev_hash: str
    entry_hash: str
    payload: dict[str, Any]
    recorded_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq_no": self.seq_no,
            "event_type": self.event_type.value,
            "generation_id": self.generation_id,
            "lock_version": self.lock_version,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "payload": dict(self.payload),
            "recorded_at": self.recorded_at,
        }


@dataclass(frozen=True)
class ConsistencyCheckItem:
    """单维度一致性核对结果项。"""

    dimension: str
    passed: bool
    expected: str
    actual: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "dimension": self.dimension,
            "passed": self.passed,
            "expected": self.expected,
            "actual": self.actual,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ConsistencyProof:
    """索引世代、墓碑、缓存、锁版本与链式台账五维一致性核对证明。"""

    consistent: bool
    active_generation_id: str | None
    lock_version: int
    epoch_revision: int
    journal_length: int
    tail_hash: str
    proof_digest: str
    checks: tuple[ConsistencyCheckItem, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "consistent": self.consistent,
            "active_generation_id": self.active_generation_id,
            "lock_version": self.lock_version,
            "epoch_revision": self.epoch_revision,
            "journal_length": self.journal_length,
            "tail_hash": self.tail_hash,
            "proof_digest": self.proof_digest,
            "checks": [item.to_dict() for item in self.checks],
        }
