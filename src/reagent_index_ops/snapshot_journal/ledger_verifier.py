"""链式哈希台账校验与五维世代一致性核对证明引擎。"""

from __future__ import annotations

from typing import Any

from reagent_index_ops.core.index_catalog import (
    IndexStateRecord,
    canonical_digest,
    compute_tombstone_digest,
)

from .contracts import ConsistencyCheckItem, ConsistencyProof


def verify_journal_hash_chain(entries: list[dict[str, Any]]) -> tuple[bool, str, str]:
    """逐条重算 SHA-256 哈希链，检测任何记录篡改、顺序错乱或前驱断裂。"""
    expected_prev = "GENESIS"
    for entry in entries:
        seq_no = int(entry["seq_no"])
        actual_prev = str(entry["prev_hash"])
        if actual_prev != expected_prev:
            return (
                False,
                expected_prev,
                f"第 {seq_no} 条台账前驱哈希断裂：期望 {expected_prev[:12]}，实际 {actual_prev[:12]}",
            )
        recomputed = canonical_digest(
            {
                "event_type": entry["event_type"],
                "generation_id": entry["generation_id"],
                "lock_version": int(entry["lock_version"]),
                "prev_hash": actual_prev,
                "payload": entry["payload"],
                "recorded_at": entry["recorded_at"],
            }
        )
        stored_hash = str(entry["entry_hash"])
        if recomputed != stored_hash:
            return (
                False,
                stored_hash,
                f"第 {seq_no} 条台账内容摘要被篡改：重算 {recomputed[:12]} != 记录 {stored_hash[:12]}",
            )
        expected_prev = stored_hash
    return True, expected_prev, f"链式哈希台账共 {len(entries)} 条全部校验通过"


def verify_lock_monotonicity(entries: list[dict[str, Any]], current_lock_version: int) -> tuple[bool, str]:
    """核验台账记录的乐观锁版本号单调不减且未超前于当前索引状态。"""
    prev_lock = 0
    for entry in entries:
        lv = int(entry["lock_version"])
        if lv < prev_lock:
            return False, f"第 {entry['seq_no']} 条台账锁版本倒退：{lv} < {prev_lock}"
        if lv > current_lock_version:
            return False, f"第 {entry['seq_no']} 条台账锁版本 {lv} 超前于当前状态 {current_lock_version}"
        prev_lock = lv
    return True, f"锁版本单调演进正常（0 -> {current_lock_version}）"


def build_consistency_proof(
    state: IndexStateRecord,
    active_generation: dict[str, Any] | None,
    active_tombstones: list[dict[str, Any]],
    cache_counts: tuple[int, int],
    journal_entries: list[dict[str, Any]],
) -> ConsistencyProof:
    """对索引运行态执行五维交叉一致性核对并生成确定性证明摘要。"""
    checks: list[ConsistencyCheckItem] = []

    # 1. 激活世代指针与快照摘要核对
    if state.active_generation_id is None:
        checks.append(
            ConsistencyCheckItem(
                dimension="active_generation_digest",
                passed=True,
                expected="NONE",
                actual="NONE",
                detail="尚未发布激活世代（空初始态）",
            )
        )
    elif active_generation is None:
        checks.append(
            ConsistencyCheckItem(
                dimension="active_generation_digest",
                passed=False,
                expected=state.active_generation_id,
                actual="MISSING",
                detail=f"激活世代指针 {state.active_generation_id} 在世代快照表中缺失",
            )
        )
    else:
        recomputed_manifest = canonical_digest(active_generation["snapshot"])
        stored_manifest = str(active_generation["manifest_digest"])
        manifest_ok = recomputed_manifest == stored_manifest
        checks.append(
            ConsistencyCheckItem(
                dimension="active_generation_digest",
                passed=manifest_ok,
                expected=stored_manifest[:16],
                actual=recomputed_manifest[:16],
                detail=(
                    f"世代 {state.active_generation_id} 快照摘要核验通过"
                    if manifest_ok
                    else f"世代 {state.active_generation_id} 快照摘要不一致"
                ),
            )
        )

    # 2. 撤单墓碑摘要核对
    tombstone_lots = [str(item["lot_id"]) for item in active_tombstones]
    recomputed_tomb = compute_tombstone_digest(tombstone_lots)
    tomb_ok = recomputed_tomb == state.tombstone_digest
    checks.append(
        ConsistencyCheckItem(
            dimension="tombstone_digest",
            passed=tomb_ok,
            expected=state.tombstone_digest[:16],
            actual=recomputed_tomb[:16],
            detail=(
                f"激活墓碑 {len(tombstone_lots)} 条摘要与运行态一致"
                if tomb_ok
                else "墓碑表摘要与 index_state.tombstone_digest 不一致"
            ),
        )
    )

    # 3. 查询缓存洁净度核对
    total_cache, valid_cache = cache_counts
    stale_cache = total_cache - valid_cache
    cache_ok = stale_cache == 0
    checks.append(
        ConsistencyCheckItem(
            dimension="cache_hygiene",
            passed=cache_ok,
            expected="stale=0",
            actual=f"stale={stale_cache}, valid={valid_cache}",
            detail=(
                f"查询缓存无陈旧条目（当前有效缓存 {valid_cache} 条）"
                if cache_ok
                else f"发现 {stale_cache} 条未清理的陈旧查询缓存"
            ),
        )
    )

    # 4. 链式哈希台账核对
    chain_ok, tail_hash, chain_detail = verify_journal_hash_chain(journal_entries)
    checks.append(
        ConsistencyCheckItem(
            dimension="journal_hash_chain",
            passed=chain_ok,
            expected="VALID_CHAIN",
            actual="VALID_CHAIN" if chain_ok else "BROKEN_CHAIN",
            detail=chain_detail,
        )
    )

    # 5. 乐观锁版本单调性核对
    lock_ok, lock_detail = verify_lock_monotonicity(journal_entries, state.lock_version)
    checks.append(
        ConsistencyCheckItem(
            dimension="lock_version_monotonicity",
            passed=lock_ok,
            expected=f"<= {state.lock_version}",
            actual=f"state={state.lock_version}",
            detail=lock_detail,
        )
    )

    overall_ok = all(item.passed for item in checks)
    proof_digest = canonical_digest(
        {
            "consistent": overall_ok,
            "active_generation_id": state.active_generation_id,
            "lock_version": state.lock_version,
            "epoch_revision": state.epoch_revision,
            "tail_hash": tail_hash,
            "checks": [c.to_dict() for c in checks],
        }
    )[:24]

    return ConsistencyProof(
        consistent=overall_ok,
        active_generation_id=state.active_generation_id,
        lock_version=state.lock_version,
        epoch_revision=state.epoch_revision,
        journal_length=len(journal_entries),
        tail_hash=tail_hash,
        proof_digest=proof_digest,
        checks=tuple(checks),
    )
