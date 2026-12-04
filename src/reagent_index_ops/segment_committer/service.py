"""M3 索引世代原子提交服务门面。"""

from __future__ import annotations

from reagent_index_ops.core.index_catalog import IndexCatalog, OptimisticLockError
from reagent_index_ops.inverted_delta.contracts import InvertedDeltaSegment

from .commit_engine import detect_validity_window_overlaps, merge_generation_snapshot
from .contracts import (
    CommitReceipt,
    GenerationManifest,
    WindowOverlapConflictError,
    WindowOverlapFinding,
)


class SegmentCommitterService:
    """管理索引世代合并、生效窗重叠校验（TRAP-25）与乐观锁原子提交（TRAP-26）。"""

    def __init__(self, catalog: IndexCatalog) -> None:
        self.catalog = catalog

    def commit_delta(
        self,
        delta: InvertedDeltaSegment,
        expected_lock_version: int,
        base_generation_id: str | None = None,
        auto_activate: bool = True,
        allow_window_overlap: bool | None = None,
    ) -> CommitReceipt:
        """以乐观锁原子提交增量倒排段，生成新的不可变索引世代。"""
        state = self.catalog.get_state()
        parent_id = base_generation_id if base_generation_id is not None else state.active_generation_id
        parent_record = self.catalog.get_generation(parent_id) if parent_id else None
        parent_snapshot = parent_record["snapshot"] if parent_record else None

        merged_snapshot = merge_generation_snapshot(parent_snapshot, delta)
        overlaps = detect_validity_window_overlaps(merged_snapshot["documents"])

        policy_allow = bool(
            self.catalog.policy.get("commit_guard", {}).get("allow_window_overlap_with_flag", True)
        )
        effective_allow = policy_allow if allow_window_overlap is None else allow_window_overlap
        if overlaps and not effective_allow:
            raise WindowOverlapConflictError(overlaps)

        generation_id, new_lock_version, new_epoch = self.catalog.commit_generation_atomic(
            expected_lock_version=expected_lock_version,
            parent_generation_id=parent_id,
            segment_id=delta.segment_id,
            segment_payload=delta.to_dict(),
            snapshot_payload=merged_snapshot,
            overlaps=[item.to_dict() for item in overlaps],
            auto_activate=auto_activate,
        )

        return CommitReceipt(
            committed=True,
            generation_id=generation_id,
            parent_generation_id=parent_id,
            segment_id=delta.segment_id,
            lock_version=new_lock_version,
            epoch_revision=new_epoch,
            doc_count=int(merged_snapshot["doc_count"]),
            activated=auto_activate,
            overlaps=overlaps,
        )

    def try_commit_delta(
        self,
        delta: InvertedDeltaSegment,
        expected_lock_version: int,
        base_generation_id: str | None = None,
        auto_activate: bool = True,
        allow_window_overlap: bool | None = None,
    ) -> CommitReceipt:
        """非抛错形式尝试提交，发生乐观锁冲突或时间窗拦截时返回结构化拒绝回执。"""
        state = self.catalog.get_state()
        try:
            return self.commit_delta(
                delta=delta,
                expected_lock_version=expected_lock_version,
                base_generation_id=base_generation_id,
                auto_activate=auto_activate,
                allow_window_overlap=allow_window_overlap,
            )
        except OptimisticLockError as exc:
            return CommitReceipt(
                committed=False,
                generation_id=None,
                parent_generation_id=state.active_generation_id,
                segment_id=delta.segment_id,
                lock_version=exc.actual_version,
                epoch_revision=state.epoch_revision,
                doc_count=0,
                activated=False,
                overlaps=(),
                rejection_code="OPTIMISTIC_LOCK_CONFLICT",
                rejection_reason=str(exc),
            )
        except WindowOverlapConflictError as exc:
            return CommitReceipt(
                committed=False,
                generation_id=None,
                parent_generation_id=state.active_generation_id,
                segment_id=delta.segment_id,
                lock_version=state.lock_version,
                epoch_revision=state.epoch_revision,
                doc_count=0,
                activated=False,
                overlaps=exc.findings,
                rejection_code="WINDOW_OVERLAP_REJECTED",
                rejection_reason=str(exc),
            )

    def list_manifests(self) -> list[GenerationManifest]:
        """列出所有已提交世代的清单与时间窗重叠告警。"""
        items = self.catalog.list_generations()
        manifests: list[GenerationManifest] = []
        for row in items:
            overlaps = tuple(WindowOverlapFinding.from_dict(ov) for ov in row["overlaps"])
            manifests.append(
                GenerationManifest(
                    generation_id=row["generation_id"],
                    seq_num=row["seq_num"],
                    parent_generation_id=row["parent_generation_id"],
                    segment_id=row["segment_id"],
                    doc_count=row["doc_count"],
                    manifest_digest=row["manifest_digest"],
                    overlaps=overlaps,
                    created_at=row["created_at"],
                )
            )
        return manifests
