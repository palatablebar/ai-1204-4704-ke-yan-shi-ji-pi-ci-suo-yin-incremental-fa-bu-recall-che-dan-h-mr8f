"""多路混合检索、LogSumExp 数值稳定打分（TRAP-31）、分位数/RRF 异构融合（TRAP-50）与安全空态指标引擎（TRAP-43）。"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

from reagent_index_ops.inverted_delta.contracts import INDEX_FIELDS

from .contracts import EmptyStateCode, EvaluationMetrics, SearchHit


DEFAULT_PREFERENCE_VECTOR: tuple[float, ...] = (
    0.421637,
    0.337310,
    0.295146,
    0.337310,
    0.337310,
    0.337310,
    0.421637,
    0.337310,
)


def parse_query_epoch_sec(query_time: str) -> int:
    """解析检索时刻 ISO-8601 UTC 字符串为整数时间戳。"""
    cleaned = query_time.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return int(dt.timestamp())


def stable_logsumexp(values: list[float], temperature: float = 1.0) -> float:
    """平移不变 LogSumExp 计算，防止极端大值上溢与极端负值下溢（TRAP-31）。"""
    if not values:
        return float("-inf")
    tau = max(float(temperature), 1e-9)
    scaled = [float(v) / tau for v in values]
    max_val = max(scaled)
    acc = sum(math.exp(v - max_val) for v in scaled)
    return max_val + math.log(acc)


def stable_softmax(values: list[float], temperature: float = 1.0) -> list[float]:
    """基于平移不变 LogSumExp 的数值稳定 Softmax 归一化（TRAP-31）。"""
    if not values:
        return []
    tau = max(float(temperature), 1e-9)
    lse = stable_logsumexp(values, temperature=tau)
    probs = [math.exp((float(v) / tau) - lse) for v in values]
    total = sum(probs)
    if total <= 0.0 or not math.isfinite(total):
        uniform = 1.0 / len(values)
        return [round(uniform, 8) for _ in values]
    return [round(p / total, 8) for p in probs]


def cosine_similarity(vec_a: tuple[float, ...] | list[float], vec_b: tuple[float, ...] | list[float]) -> float:
    """计算两个等长属性向量的余弦相似度，零向量安全返回 0.0。"""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(float(a) * float(b) for a, b in zip(vec_a, vec_b))
    na = math.sqrt(sum(float(a) * float(a) for a in vec_a))
    nb = math.sqrt(sum(float(b) * float(b) for b in vec_b))
    if na <= 1e-12 or nb <= 1e-12:
        return 0.0
    return max(-1.0, min(1.0, dot / (na * nb)))


def build_live_search_view(
    snapshot: dict[str, Any],
    query_epoch_sec: int,
    active_tombstone_lots: set[str],
) -> dict[str, Any]:
    """在查询时构建「未撤单且仍在半开有效期内」批次的活集统计视图（TRAP-55）。

    集中撤单或过期采用墓碑原地屏蔽 + 延迟物理净化策略时，已死批次仍残留在不可变世代
    快照中。若直接沿用全量快照的文档频率（DF）、文档总数与字段平均长度，稀有词的 IDF
    与 BM25F 长度归一化会被死批次稀释/抬高，进而颠倒健康批次的排位。

    本函数仅做一次 O(文档数 + 倒排项数) 的确定性只读扫描，重建仅由活集批次贡献的：
      - ``live_doc_ids``：活集批次号集合；
      - ``total_docs``：活集文档总数；
      - ``doc_freq``：每个词项在活集内的文档频率；
      - ``field_length_sums`` / ``avg_field_lengths``：活集字段长度总和与均值。

    扫描不触碰写入路径，也不修改世代快照，因此在线查询在大批量撤单/过期下仍保持有界、
    稳定的响应时间，且统计口径与最终参与排位的健康批次严格一致。
    """
    documents: dict[str, dict[str, Any]] = snapshot.get("documents", {})
    postings: dict[str, list[dict[str, Any]]] = snapshot.get("postings", {})

    live_doc_ids: set[str] = set()
    field_length_sums: dict[str, int] = {field: 0 for field in INDEX_FIELDS}
    for lot_id, doc in documents.items():
        if lot_id in active_tombstone_lots:
            continue
        start_sec = int(doc["start_epoch_sec"])
        end_sec = int(doc["end_epoch_sec"])
        if not (start_sec <= query_epoch_sec < end_sec):
            continue
        live_doc_ids.add(lot_id)
        doc_field_lengths = doc.get("field_lengths", {})
        for field in INDEX_FIELDS:
            field_length_sums[field] += int(doc_field_lengths.get(field, 0))

    total_live = len(live_doc_ids)
    live_doc_freq: dict[str, int] = {}
    for term, entries in postings.items():
        df = 0
        for entry in entries:
            if str(entry["lot_id"]) in live_doc_ids:
                df += 1
        if df > 0:
            live_doc_freq[term] = df

    avg_field_lengths: dict[str, float] = {
        field: round(field_length_sums[field] / total_live, 6) if total_live > 0 else 0.0
        for field in INDEX_FIELDS
    }

    return {
        "live_doc_ids": live_doc_ids,
        "total_docs": total_live,
        "doc_freq": live_doc_freq,
        "field_length_sums": field_length_sums,
        "avg_field_lengths": avg_field_lengths,
    }


def compute_bm25f_scores(
    snapshot: dict[str, Any],
    query_tokens: list[str],
    bm25f_cfg: dict[str, Any],
    live_view: dict[str, Any] | None = None,
) -> dict[str, float]:
    """在索引世代快照上计算多域加权 BM25F 相关性分。

    当提供 ``live_view`` 时，IDF 的文档总数/文档频率以及字段长度归一化均值全部取自查询
    时刻的活集（未撤单且在有效期内）视图，避免延迟净化的死批次扭曲稀有词排位（TRAP-55）。
    词项级字段词频（TF）仍来自各文档自身倒排项，不随活集变化。
    """
    documents: dict[str, dict[str, Any]] = snapshot.get("documents", {})
    postings: dict[str, list[dict[str, Any]]] = snapshot.get("postings", {})
    if not documents or not query_tokens:
        return {}

    if live_view is not None and int(live_view.get("total_docs", 0)) > 0:
        total_docs = int(live_view["total_docs"])
        doc_freq: dict[str, int] = live_view.get("doc_freq", {})
        avg_fl: dict[str, float] = live_view.get("avg_field_lengths", {})
        # 统计量（N/DF/平均长度）只由活集贡献，但候选发现仍覆盖快照内全部命中文档，
        # 确保被撤单/过期文档能进入后续抑制计数与空态码判定，而不是在打分阶段被静默丢弃；
        # 它们随后会在 rank_candidates_for_query 的墓碑/有效期过滤中被剔除。
    else:
        # 无活集（例如查询时刻全部被撤单/过期）时回退全量快照统计，保证候选发现与空态
        # 判定路径不被破坏；这些候选随后仍会被墓碑/有效期过滤剔除。
        total_docs = len(documents)
        doc_freq = snapshot.get("doc_freq", {})
        avg_fl = snapshot.get("avg_field_lengths", {})

    k1 = float(bm25f_cfg.get("k1", 1.35))
    field_weights: dict[str, float] = bm25f_cfg.get("field_weights", {})
    field_b: dict[str, float] = bm25f_cfg.get("field_b", {})

    unique_terms = list(dict.fromkeys(query_tokens))
    scores: dict[str, float] = {}

    for term in unique_terms:
        entries = postings.get(term)
        if not entries:
            continue
        df = int(doc_freq.get(term, len(entries)))
        idf = math.log(1.0 + (total_docs - df + 0.5) / (df + 0.5))
        for entry in entries:
            lot_id = str(entry["lot_id"])
            doc = documents.get(lot_id)
            if doc is None:
                continue
            doc_fl = doc.get("field_lengths", {})
            pseudo_tf = 0.0
            for field_name, tf in entry["field_tf"].items():
                weight = float(field_weights.get(field_name, 1.0))
                b_val = float(field_b.get(field_name, 0.5))
                avg_len = max(float(avg_fl.get(field_name, 1.0)), 1e-6)
                cur_len = float(doc_fl.get(field_name, 0))
                denom = (1.0 - b_val) + b_val * (cur_len / avg_len)
                pseudo_tf += weight * (float(tf) / max(denom, 1e-6))
            term_score = idf * (pseudo_tf * (k1 + 1.0)) / (pseudo_tf + k1)
            scores[lot_id] = scores.get(lot_id, 0.0) + term_score

    return {lot_id: round(val, 8) for lot_id, val in scores.items()}


def _rank_positions(score_map: dict[str, float]) -> dict[str, int]:
    """按严格单调降序分配 1-based 名次，平分按 lot_id 字典序确定性打破。"""
    ordered = sorted(score_map.items(), key=lambda kv: (-kv[1], kv[0]))
    ranks: dict[str, int] = {}
    prev_val: float | None = None
    cur_rank = 0
    for idx, (lot_id, val) in enumerate(ordered, start=1):
        if prev_val is None or abs(val - prev_val) > 1e-12:
            cur_rank = idx
            prev_val = val
        ranks[lot_id] = cur_rank
    return ranks


def _quantile_scores_from_ranks(ranks: dict[str, int]) -> dict[str, float]:
    """将名次映射至尺度无关的 [0, 1] 分位数得分（缩放正系数不改变名次与分位）。"""
    n = len(ranks)
    if n == 0:
        return {}
    if n == 1:
        only_key = next(iter(ranks))
        return {only_key: 1.0}
    return {lot_id: (n - rank) / float(n - 1) for lot_id, rank in ranks.items()}


def fuse_heterogeneous_scores(
    bm25_scores: dict[str, float],
    vector_scores: dict[str, float],
    bm25_weight: float = 0.62,
    vector_weight: float = 0.38,
    rrf_k: int = 30,
) -> dict[str, float]:
    """对异构尺度的 BM25F 分与属性余弦分执行尺度不变的分位数 + RRF 融合（TRAP-50）。

    只要缩放因子为正数，无论将哪一路分数整体放大 1000 倍还是缩小 1000 倍，
    各候选在每路内的相对名次和分位数完全不变，从而保证最终融合排序严格不变。
    """
    candidates = sorted(set(bm25_scores.keys()) | set(vector_scores.keys()))
    if not candidates:
        return {}

    complete_bm25 = {lid: float(bm25_scores.get(lid, 0.0)) for lid in candidates}
    complete_vec = {lid: float(vector_scores.get(lid, 0.0)) for lid in candidates}

    bm25_ranks = _rank_positions(complete_bm25)
    vec_ranks = _rank_positions(complete_vec)

    bm25_quant = _quantile_scores_from_ranks(bm25_ranks)
    vec_quant = _quantile_scores_from_ranks(vec_ranks)

    k_const = max(1, int(rrf_k))
    w_sum = max(bm25_weight + vector_weight, 1e-9)
    wb = bm25_weight / w_sum
    wv = vector_weight / w_sum

    fused: dict[str, float] = {}
    for lid in candidates:
        rrf_component = wb * (1.0 / (k_const + bm25_ranks[lid])) + wv * (1.0 / (k_const + vec_ranks[lid]))
        quant_component = wb * bm25_quant[lid] + wv * vec_quant[lid]
        fused[lid] = round(0.5 * quant_component + 0.5 * (rrf_component * (k_const + 1.0)), 8)
    return fused


def compute_safe_ir_metrics(
    ranked_lot_ids: list[str],
    relevant_lot_ids: set[str],
    top_k: int,
) -> EvaluationMetrics:
    """计算 Precision@K / Recall@K / NDCG@K / MRR，空命中或空相关集防 0/0 崩溃（TRAP-43）。"""
    k = max(0, int(top_k))
    rel_count = len(relevant_lot_ids)
    if k == 0 or not ranked_lot_ids or rel_count == 0:
        if not ranked_lot_ids and rel_count == 0:
            reason = "EMPTY_HITS_AND_EMPTY_RELEVANT_SET"
        elif not ranked_lot_ids:
            reason = "EMPTY_RESULT_SET"
        elif rel_count == 0:
            reason = "EMPTY_RELEVANT_SET"
        else:
            reason = "ZERO_TOP_K"
        return EvaluationMetrics(
            precision_at_k=0.0,
            recall_at_k=0.0,
            ndcg_at_k=0.0,
            mrr=0.0,
            evaluated_k=k,
            relevant_count=rel_count,
            undefined_reason=reason,
        )

    window = ranked_lot_ids[:k]
    hits = [1 if lid in relevant_lot_ids else 0 for lid in window]
    hit_sum = sum(hits)
    precision = hit_sum / float(len(window))
    recall = hit_sum / float(rel_count)

    dcg = sum(rel / math.log2(idx + 1) for idx, rel in enumerate(hits, start=1) if rel > 0)
    ideal_hits = min(rel_count, len(window))
    idcg = sum(1.0 / math.log2(idx + 1) for idx in range(1, ideal_hits + 1))
    ndcg = (dcg / idcg) if idcg > 0.0 else 0.0

    mrr = 0.0
    for idx, rel in enumerate(hits, start=1):
        if rel > 0:
            mrr = 1.0 / float(idx)
            break

    return EvaluationMetrics(
        precision_at_k=round(precision, 6),
        recall_at_k=round(recall, 6),
        ndcg_at_k=round(ndcg, 6),
        mrr=round(mrr, 6),
        evaluated_k=len(window),
        relevant_count=rel_count,
        undefined_reason=None,
    )


def rank_candidates_for_query(
    snapshot: dict[str, Any],
    query_tokens: list[str],
    query_vector: tuple[float, ...] | None,
    query_epoch_sec: int,
    active_tombstone_lots: set[str],
    policy: dict[str, Any],
    top_k: int,
    min_purity_pct: float | None = None,
    required_grade: str | None = None,
    bm25_scale: float = 1.0,
    vector_scale: float = 1.0,
) -> tuple[EmptyStateCode, tuple[SearchHit, ...], int, int]:
    """在指定世代快照上执行单条确定性混合检索（无跨查询状态，保障 TRAP-53 批不变性）。"""
    documents: dict[str, dict[str, Any]] = snapshot.get("documents", {})
    if not documents:
        return EmptyStateCode.EMPTY_NO_MATCH, (), 0, 0

    # 查询时刻活集视图：统计仅由未撤单且落在半开有效期内的批次贡献（TRAP-55）。
    live_view = build_live_search_view(
        snapshot=snapshot,
        query_epoch_sec=query_epoch_sec,
        active_tombstone_lots=active_tombstone_lots,
    )
    raw_bm25 = compute_bm25f_scores(
        snapshot,
        query_tokens,
        policy.get("bm25f", {}),
        live_view=live_view,
    )
    candidate_ids = sorted(raw_bm25.keys()) if query_tokens else sorted(documents.keys())
    if not candidate_ids:
        return EmptyStateCode.EMPTY_NO_MATCH, (), 0, 0

    suppressed_tombstone = 0
    suppressed_expiry = 0
    eligible_ids: list[str] = []

    for lot_id in candidate_ids:
        if lot_id in active_tombstone_lots:
            suppressed_tombstone += 1
            continue
        doc = documents[lot_id]
        start_sec = int(doc["start_epoch_sec"])
        end_sec = int(doc["end_epoch_sec"])
        if not (start_sec <= query_epoch_sec < end_sec):
            suppressed_expiry += 1
            continue
        if min_purity_pct is not None and float(doc["purity_pct"]) < float(min_purity_pct):
            continue
        if required_grade is not None and str(doc["grade"]).upper() != required_grade.strip().upper():
            continue
        eligible_ids.append(lot_id)

    if not eligible_ids:
        if suppressed_tombstone > 0 and suppressed_expiry == 0:
            return EmptyStateCode.EMPTY_POST_RECALL, (), suppressed_tombstone, suppressed_expiry
        if suppressed_expiry > 0 and suppressed_tombstone == 0:
            return EmptyStateCode.EMPTY_EXPIRED_WINDOW, (), suppressed_tombstone, suppressed_expiry
        if suppressed_tombstone > 0:
            return EmptyStateCode.EMPTY_POST_RECALL, (), suppressed_tombstone, suppressed_expiry
        return EmptyStateCode.EMPTY_NO_MATCH, (), suppressed_tombstone, suppressed_expiry

    anchor_vec = query_vector if query_vector is not None else DEFAULT_PREFERENCE_VECTOR
    scale_b = float(bm25_scale) if float(bm25_scale) > 0 else 1.0
    scale_v = float(vector_scale) if float(vector_scale) > 0 else 1.0

    bm25_map: dict[str, float] = {}
    vec_map: dict[str, float] = {}
    raw_cos_map: dict[str, float] = {}

    for lot_id in eligible_ids:
        doc = documents[lot_id]
        b_score = float(raw_bm25.get(lot_id, 0.0))
        cos_val = cosine_similarity(doc.get("attribute_vector", ()), anchor_vec)
        bm25_map[lot_id] = b_score * scale_b
        vec_map[lot_id] = cos_val * scale_v
        raw_cos_map[lot_id] = round(cos_val, 6)

    fusion_cfg = policy.get("fusion", {})
    fused_map = fuse_heterogeneous_scores(
        bm25_scores=bm25_map,
        vector_scores=vec_map,
        bm25_weight=float(fusion_cfg.get("bm25_weight", 0.62)),
        vector_weight=float(fusion_cfg.get("vector_weight", 0.38)),
        rrf_k=int(fusion_cfg.get("rrf_k", 30)),
    )

    ordered_ids = sorted(eligible_ids, key=lambda lid: (-fused_map[lid], lid))
    limited_ids = ordered_ids[: max(1, int(top_k))]
    tau = float(fusion_cfg.get("softmax_temperature", 0.12))
    probs = stable_softmax([fused_map[lid] for lid in limited_ids], temperature=tau)

    hits: list[SearchHit] = []
    for idx, (lot_id, prob) in enumerate(zip(limited_ids, probs), start=1):
        doc = documents[lot_id]
        hits.append(
            SearchHit(
                rank=idx,
                lot_id=lot_id,
                reagent_code=str(doc["reagent_code"]),
                cas_no=str(doc["cas_no"]),
                reagent_name=str(doc["reagent_name"]),
                grade=str(doc["grade"]),
                purity_pct=float(doc["purity_pct"]),
                supplier=str(doc["supplier"]),
                valid_from=str(doc["valid_from"]),
                valid_until=str(doc["valid_until"]),
                bm25_score=round(float(raw_bm25.get(lot_id, 0.0)), 6),
                vector_cosine=raw_cos_map[lot_id],
                fused_score=fused_map[lot_id],
                softmax_prob=prob,
            )
        )

    return EmptyStateCode.OK, tuple(hits), suppressed_tombstone, suppressed_expiry
