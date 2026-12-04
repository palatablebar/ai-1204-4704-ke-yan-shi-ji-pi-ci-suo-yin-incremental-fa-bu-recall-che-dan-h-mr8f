# 数据契约与接口规范（SPEC）

## 1. 试剂批次输入契约（ReagentLotInput）

每个待入库或增量更新的科研试剂批次记录采用 JSON 对象描述：

| 字段名 | 类型 | 必填 | 约束与语义 |
| --- | --- | --- | --- |
| `lot_id` | string | 是 | 全局唯一批次编号，如 `LOT-ACN-2026A` |
| `reagent_code` | string | 是 | 试剂内部编码，如 `RG-ACN-HPLC` |
| `cas_no` | string | 是 | 标准 CAS 登记号 `NNNN-NN-C`，须通过最后一位校验和验证 |
| `reagent_name` | string | 是 | 中英文化学名称与常见缩写 |
| `grade` | string | 是 | 纯度规格：`HPLC`、`LCMS`、`AR`、`GR`、`CP`、`BIO`、`ANHYDROUS` |
| `purity_pct` | float | 是 | 纯度百分比，范围 `(0.0, 100.0]`，禁止 NaN/Inf |
| `storage_temp_c` | float | 是 | 存储温度（摄氏度），范围 `[-196.0, 45.0]` |
| `hazard_level` | int | 是 | 危化品风险等级 `0..4` |
| `pack_volume_ml` | float | 是 | 单瓶包装规格（毫升或等效克数），须 `> 0` |
| `polarity_index` | float | 否 | 溶剂极性或缓冲体系指数 `[0.0, 10.2]`，默认 `5.0` |
| `supplier` | string | 是 | 生产厂家或质检供应方名称 |
| `supplier_tier` | int | 否 | 供应商质控评级 `1..3`（3 最高），默认 `2` |
| `application_tags` | list[str] | 否 | 实验应用标签，如 `["液相色谱", "流动相", "质谱"]` |
| `valid_from` | string | 是 | 生效起始时间（ISO-8601 UTC，左闭） |
| `valid_until` | string | 是 | 失效截止时间（ISO-8601 UTC，右开），必须严格大于 `valid_from` |
| `operation` | string | 否 | `UPSERT`（默认）或 `DELETE` |

## 2. 持久化表结构（SQLite WAL）

数据库默认位于 `data/reagent_index.sqlite3`，启用 `PRAGMA journal_mode=WAL` 与 `PRAGMA foreign_keys=ON`：

1. `index_state`：单例行（`state_id=1`），维护 `active_generation_id`、`lock_version`、`epoch_revision`、`tombstone_digest`、`policy_digest`、`updated_at`。
2. `index_generations`：不可变世代快照，包含 `generation_id`、`parent_generation_id`、`segment_id`、`doc_count`、`manifest_digest`、`overlaps_json`、`snapshot_json`、`created_at`。
3. `delta_segments`：增量倒排段元数据与统计摘要，包含 `segment_id`、`generation_id`、`lot_count`、`term_count`、`segment_digest`、`payload_json`、`created_at`。
4. `revocation_tombstones`：撤单墓碑表，包含 `tombstone_id`、`lot_id`、`cas_no`、`reagent_code`、`reason`、`severity`、`revoked_at`、`active`。
5. `query_cache`：检索结果缓存，主键 `cache_key` 由 `(generation_id, tombstone_digest, policy_digest, query_signature)` 计算 SHA-256 生成，世代切换或撤单后强制失效清理。
6. `snapshot_journal`：不可变链式哈希审计台账，包含 `seq_no`、`event_type`、`generation_id`、`lock_version`、`prev_hash`、`entry_hash`、`payload_json`、`recorded_at`。

## 3. HTTP API 端点契约

服务端由 `src/reagent_index_ops/server.py` 基于 `http.server.ThreadingHTTPServer` 暴露：

| 方法与路径 | 说明 | 核心请求/响应字段 |
| --- | --- | --- |
| `GET /healthz` | 进程与数据库健康检查 | `status`, `active_generation_id`, `lock_version` |
| `GET /routes` | 列出已注册 API 路由 | `routes` |
| `GET /api/generations` | 查询所有世代与当前激活状态 | `active_generation_id`, `lock_version`, `generations` |
| `POST /api/commit` | 解析批次、构建增量段并提交新世代 | 请求：`records`, `expected_lock_version`, `auto_activate`, `query_time`；响应：`generation_id`, `lock_version`, `overlaps`, `rejected_count` |
| `POST /api/revoke` | 写入紧急撤单墓碑并评估影响与回滚目标 | 请求：`lot_ids`, `reason`, `severity`, `auto_rollback`；响应：`tombstones`, `impact`, `rollback_plan`, `switch_receipt` |
| `POST /api/rollback` | 手动切换或回滚至指定目标世代 | 请求：`target_generation_id`, `reason`；响应：`previous_generation_id`, `active_generation_id`, `invalidated_cache_entries` |
| `POST /api/search` | 在当前激活世代上执行单条多路检索 | 请求：`query`, `top_k`, `query_time`, `preferred_vector`, `min_purity`, `relevant_lot_ids`；响应：`empty_state_code`, `cache_hit`, `hits`, `metrics` |
| `POST /api/search/batch` | 执行批查询不变性多条检索 | 请求：`queries`；响应：`results`, `generation_id` |
| `GET /api/journal` | 查询全链路审计台账与五维一致性证明 | `entries`, `consistency_proof` |

## 4. 检索空态码与指标安全规则

- `OK`：存在至少 1 条通过有效期与墓碑过滤的有效命中。
- `EMPTY_POST_RECALL`：存在词项候选命中，但全部被撤单墓碑屏蔽，返回空列表与安全指标 `0.0`。
- `EMPTY_EXPIRED_WINDOW`：存在词项候选命中，但全部不在半开有效期 `[valid_from, valid_until)` 内。
- `EMPTY_NO_MATCH`：词项与属性条件无任何候选，返回空列表与安全指标 `0.0`。
- 评测指标（`precision_at_k`、`recall_at_k`、`ndcg_at_k`、`mrr`）在分母为 0 时统一返回 `0.0` 并附带 `undefined_reason`，绝不出现 `ZeroDivisionError` 或 `NaN`。
