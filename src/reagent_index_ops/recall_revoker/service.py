"""M4 问题批次紧急撤单服务门面。"""

from __future__ import annotations

from typing import Any

from reagent_index_ops.core.index_catalog import IndexCatalog, utc_now_iso
from reagent_index_ops.segment_committer.contracts import GenerationManifest

from .contracts import (
    RevocationExecutionResult,
    RevocationTombstone,
    RollbackTargetPlan,
)
from .revocation_planner import (
    build_tombstone_records,
    compute_rollback_target,
    scan_recall_impact,
)


class RecallRevokerService:
    """提供问题试剂批次紧急撤单墓碑写入、影响扫描与回滚目标计算能力。"""

    def __init__(self, catalog: IndexCatalog) -> None:
        self.catalog = catalog

    def _load_all_generations_full(self) -> list[dict[str, Any]]:
        summaries = self.catalog.list_generations()
        result: list[dict[str, Any]] = []
        for item in summaries:
            full = self.catalog.get_generation(item["generation_id"])
            if full is not None:
                result.append(full)
        return result

    def _collect_lot_metadata(self, generations: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        metadata: dict[str, dict[str, Any]] = {}
        for gen in generations:
            docs = gen["snapshot"].get("documents", {})
            for lot_id, doc in docs.items():
                metadata[str(lot_id)] = {
                    "cas_no": doc.get("cas_no", "UNKNOWN"),
                    "reagent_code": doc.get("reagent_code", "UNKNOWN"),
                }
        return metadata

    def revoke_lots(
        self,
        lot_ids: list[str] | None = None,
        cas_no: str | None = None,
        reagent_code: str | None = None,
        reason: str = "质检不合格触发紧急召回撤单",
        severity: str = "CRITICAL",
        revoked_at: str | None = None,
    ) -> RevocationExecutionResult:
        """按批次号、CAS 号或试剂编码写入撤单墓碑并生成影响报告与回滚方案。"""
        generations = self._load_all_generations_full()
        lot_metadata = self._collect_lot_metadata(generations)

        resolved_lots: list[str] = [str(item).strip() for item in (lot_ids or []) if str(item).strip()]
        if cas_no or reagent_code:
            for lid, meta in lot_metadata.items():
                if cas_no and meta["cas_no"] == cas_no.strip():
                    resolved_lots.append(lid)
                elif reagent_code and meta["reagent_code"] == reagent_code.strip():
                    resolved_lots.append(lid)

        if not resolved_lots:
            raise ValueError("紧急撤单必须指定至少一个有效批次号、CAS 号或试剂编码")

        ts = revoked_at or utc_now_iso()
        tombstones = build_tombstone_records(
            target_lot_ids=resolved_lots,
            lot_metadata=lot_metadata,
            reason=reason,
            severity=severity,
            revoked_at=ts,
        )
        new_digest, purged_cache = self.catalog.upsert_tombstones(
            [item.to_dict() for item in tombstones]
        )

        active_tombstones = self.catalog.list_active_tombstones()
        all_tombstone_lots = {str(item["lot_id"]) for item in active_tombstones}
        state = self.catalog.get_state()

        impact = scan_recall_impact(
            generations=generations,
            active_generation_id=state.active_generation_id,
            newly_recalled_lots={item.lot_id for item in tombstones},
            all_active_tombstone_lots=all_tombstone_lots,
        )
        plan = compute_rollback_target(
            generations=generations,
            active_generation_id=state.active_generation_id,
            all_active_tombstone_lots=all_tombstone_lots,
        )

        return RevocationExecutionResult(
            tombstones=tombstones,
            new_tombstone_digest=new_digest,
            purged_cache_entries=purged_cache,
            impact=impact,
            rollback_plan=plan,
        )

    def preview_rollback_plan(self, extra_lot_ids: list[str] | None = None) -> RollbackTargetPlan:
        """在不写入墓碑的前提下预演回滚目标世代选择方案。"""
        generations = self._load_all_generations_full()
        active_tombstones = self.catalog.list_active_tombstones()
        tombstone_set = {str(item["lot_id"]) for item in active_tombstones}
        if extra_lot_ids:
            tombstone_set.update(str(x).strip() for x in extra_lot_ids if str(x).strip())
        state = self.catalog.get_state()
        return compute_rollback_target(
            generations=generations,
            active_generation_id=state.active_generation_id,
            all_active_tombstone_lots=tombstone_set,
        )

    def list_tombstones(self) -> tuple[RevocationTombstone, ...]:
        """返回当前所有激活中的撤单墓碑记录。"""
        rows = self.catalog.list_active_tombstones()
        return tuple(
            RevocationTombstone(
                tombstone_id=str(r["tombstone_id"]),
                lot_id=str(r["lot_id"]),
                cas_no=str(r["cas_no"]),
                reagent_code=str(r["reagent_code"]),
                reason=str(r["reason"]),
                severity=str(r["severity"]),
                revoked_at=str(r["revoked_at"]),
            )
            for r in rows
        )

    def filter_clean_manifests(self, manifests: list[GenerationManifest]) -> list[GenerationManifest]:
        """过滤出未被当前撤单墓碑污染的世代清单。"""
        active_tombstones = {str(r["lot_id"]) for r in self.catalog.list_active_tombstones()}
        clean: list[GenerationManifest] = []
        for manifest in manifests:
            gen = self.catalog.get_generation(manifest.generation_id)
            if gen is None:
                continue
            docs = gen["snapshot"].get("documents", {})
            if not any(lid in docs for lid in active_tombstones):
                clean.append(manifest)
        return clean
