"""M7 全链路快照台账与世代一致性证明服务门面。"""

from __future__ import annotations

from typing import Any

from reagent_index_ops.core.index_catalog import IndexCatalog
from reagent_index_ops.epoch_switcher.contracts import EpochSwitchReceipt
from reagent_index_ops.recall_revoker.contracts import RevocationExecutionResult
from reagent_index_ops.search_executor.contracts import SearchResponse
from reagent_index_ops.segment_committer.contracts import CommitReceipt

from .contracts import ConsistencyProof, JournalEntry, JournalEventType
from .ledger_verifier import build_consistency_proof


class SnapshotJournalService:
    """维护发布、撤单、切换、回滚全链路链式哈希台账并出具一致性证明。"""

    def __init__(self, catalog: IndexCatalog) -> None:
        self.catalog = catalog

    def _to_entry(self, raw: dict[str, Any]) -> JournalEntry:
        return JournalEntry(
            seq_no=int(raw["seq_no"]),
            event_type=JournalEventType(str(raw["event_type"])),
            generation_id=raw["generation_id"],
            lock_version=int(raw["lock_version"]),
            prev_hash=str(raw["prev_hash"]),
            entry_hash=str(raw["entry_hash"]),
            payload=dict(raw["payload"]),
            recorded_at=str(raw["recorded_at"]),
        )

    def record_commit(self, receipt: CommitReceipt) -> JournalEntry:
        """记录世代提交成功或被乐观锁/时间窗拦截的事件。"""
        event_type = JournalEventType.COMMIT if receipt.committed else JournalEventType.COMMIT_REJECTED
        raw = self.catalog.append_journal_entry(
            event_type=event_type.value,
            generation_id=receipt.generation_id,
            lock_version=receipt.lock_version,
            payload={
                "committed": receipt.committed,
                "parent_generation_id": receipt.parent_generation_id,
                "segment_id": receipt.segment_id,
                "doc_count": receipt.doc_count,
                "activated": receipt.activated,
                "overlap_count": len(receipt.overlaps),
                "rejection_code": receipt.rejection_code,
            },
        )
        return self._to_entry(raw)

    def record_revocation(self, result: RevocationExecutionResult) -> JournalEntry:
        """记录紧急召回撤单墓碑与影响扫描结果。"""
        state = self.catalog.get_state()
        raw = self.catalog.append_journal_entry(
            event_type=JournalEventType.REVOKE.value,
            generation_id=state.active_generation_id,
            lock_version=state.lock_version,
            payload={
                "recalled_lot_ids": list(result.impact.recalled_lot_ids),
                "affected_generations": list(result.impact.affected_generations),
                "depleted_reagent_codes": list(result.impact.depleted_reagent_codes),
                "purged_cache_entries": result.purged_cache_entries,
                "new_tombstone_digest": result.new_tombstone_digest[:16],
                "recommended_strategy": result.rollback_plan.strategy.value,
                "recommended_generation_id": result.rollback_plan.recommended_generation_id,
            },
        )
        return self._to_entry(raw)

    def record_epoch_switch(self, receipt: EpochSwitchReceipt) -> JournalEntry:
        """记录线上世代切换或紧急回滚恢复回执。"""
        event_type = (
            JournalEventType.ROLLBACK
            if receipt.mode.upper() == "ROLLBACK"
            else JournalEventType.SWITCH
        )
        raw = self.catalog.append_journal_entry(
            event_type=event_type.value,
            generation_id=receipt.active_generation_id,
            lock_version=receipt.lock_version,
            payload={
                "mode": receipt.mode,
                "switched": receipt.switched,
                "previous_generation_id": receipt.previous_generation_id,
                "active_generation_id": receipt.active_generation_id,
                "invalidated_cache_entries": receipt.invalidated_cache_entries,
                "previous_cache_fingerprint": receipt.previous_cache_fingerprint,
                "new_cache_fingerprint": receipt.new_cache_fingerprint,
                "reason": receipt.reason,
            },
        )
        return self._to_entry(raw)

    def record_search_verification(self, response: SearchResponse, note: str = "") -> JournalEntry:
        """记录关键检索验收探针结果（用于发布后或回滚后留痕）。"""
        state = self.catalog.get_state()
        raw = self.catalog.append_journal_entry(
            event_type=JournalEventType.VERIFY.value,
            generation_id=response.generation_id,
            lock_version=state.lock_version,
            payload={
                "query": response.query,
                "empty_state_code": response.empty_state_code.value,
                "hit_count": len(response.hits),
                "top_lot_ids": [hit.lot_id for hit in response.hits[:5]],
                "suppressed_by_tombstone": response.suppressed_by_tombstone,
                "cache_hit": response.cache_hit,
                "note": note,
            },
        )
        return self._to_entry(raw)

    def list_entries(self, limit: int = 200) -> tuple[JournalEntry, ...]:
        """按序号正序返回历史台账条目。"""
        rows = self.catalog.list_journal_entries(limit=limit)
        return tuple(self._to_entry(row) for row in rows)

    def verify_consistency(self) -> ConsistencyProof:
        """执行五维一致性核对并出具可审计证明。"""
        state = self.catalog.get_state()
        active_gen = self.catalog.get_active_generation()
        tombstones = self.catalog.list_active_tombstones()
        cache_counts = self.catalog.count_cache_entries()
        entries = self.catalog.list_journal_entries(limit=10000)
        return build_consistency_proof(
            state=state,
            active_generation=active_gen,
            active_tombstones=tombstones,
            cache_counts=cache_counts,
            journal_entries=entries,
        )
