# 科研试剂批次索引增量发布与召回撤单回滚引擎 — 深度设计文档

- 项目包名：`reagent_index_ops`
- 领域：AI/ML - 搜索与推荐
- 规模：精简
- 运行形态：CLI/API（纯 Python 3.11 标准库 + SQLite WAL）
- 核心业务主对象：试剂批次倒排增量包 -> 生效索引世代快照与紧急撤单回滚单

## 功能模块

| 编号 | 模块名称 | 核心职责 | 核心文件 | 对应测试 |
| --- | --- | --- | --- | --- |
| M1 | 试剂批次准入解析 (`batch_ingestor`) | CAS 号校验和解析、纯度规格标准化、半开有效期裁剪与脏数据隔离 | `src/reagent_index_ops/batch_ingestor/contracts.py` `src/reagent_index_ops/batch_ingestor/lot_parser.py` `src/reagent_index_ops/batch_ingestor/service.py` | `tests/test_batch_ingestor.py` |
| M2 | 增量倒排段构建 (`inverted_delta`) | 多域分词归一化、增量倒排与 BM25F 词频统计、8 维轻量属性向量编码 | `src/reagent_index_ops/inverted_delta/contracts.py` `src/reagent_index_ops/inverted_delta/delta_builder.py` `src/reagent_index_ops/inverted_delta/service.py` | `tests/test_inverted_delta.py` |
| M3 | 世代原子提交器 (`segment_committer`) | 索引世代原子落盘、生效时间窗重叠检出与乐观锁版本号并发防覆盖 | `src/reagent_index_ops/segment_committer/contracts.py` `src/reagent_index_ops/segment_committer/commit_engine.py` `src/reagent_index_ops/segment_committer/service.py` | `tests/test_segment_committer.py` |
| M4 | 紧急撤单规划器 (`recall_revoker`) | 问题批次墓碑写入、影响世代与批次扫描、安全回滚目标世代计算 | `src/reagent_index_ops/recall_revoker/contracts.py` `src/reagent_index_ops/recall_revoker/revocation_planner.py` `src/reagent_index_ops/recall_revoker/service.py` | `tests/test_recall_revoker.py` |
| M5 | 线上世代切换器 (`epoch_switcher`) | 激活世代指针原子切换、回滚恢复与陈旧查询缓存指纹作废 | `src/reagent_index_ops/epoch_switcher/contracts.py` `src/reagent_index_ops/epoch_switcher/switch_controller.py` `src/reagent_index_ops/epoch_switcher/service.py` | `tests/test_epoch_switcher.py` |
| M6 | 混合多路检索器 (`search_executor`) | 绑定激活世代与墓碑的多路召回、分位数/RRF 融合、LogSumExp 稳定化、批不变性与空态安全指标 | `src/reagent_index_ops/search_executor/contracts.py` `src/reagent_index_ops/search_executor/hybrid_ranker.py` `src/reagent_index_ops/search_executor/service.py` | `tests/test_search_executor.py` |
| M7 | 快照台账核验器 (`snapshot_journal`) | 发布/撤单/回滚不可变链式哈希台账与世代五维一致性核对证明 | `src/reagent_index_ops/snapshot_journal/contracts.py` `src/reagent_index_ops/snapshot_journal/ledger_verifier.py` `src/reagent_index_ops/snapshot_journal/service.py` | `tests/test_snapshot_journal.py` |

## 陷阱登记

| 陷阱编号 | 工程风险与防退化要求 | 处理位置 | 测试 |
| --- | --- | --- | --- |
| TRAP-23 | 科研试剂批次有效期采用左闭右开 `[valid_from, valid_until)` 精确边界判定，临界点不重不漏且拒绝倒置区间 | `src/reagent_index_ops/batch_ingestor/lot_parser.py` | `tests/test_batch_ingestor.py` |
| TRAP-25 | 同一试剂编码与 CAS 号在同代或跨增量段生效时间窗重叠（`max(a1,a2) < min(b1,b2)`）精准检出与冲突标记，头尾相接不误报 | `src/reagent_index_ops/segment_committer/commit_engine.py` | `tests/test_segment_committer.py` |
| TRAP-26 | 索引世代提交执行 SQLite 条件更新乐观锁，拒绝陈旧 `expected_lock_version` 覆盖已生效的新世代 | `src/reagent_index_ops/segment_committer/commit_engine.py` `src/reagent_index_ops/core/index_catalog.py` | `tests/test_segment_committer.py` |
| TRAP-31 | 多候选打分归一化使用平移不变 LogSumExp/Softmax，极端大值或极小值不溢出、不产生 NaN/Inf 且概率和恒为 1 | `src/reagent_index_ops/search_executor/hybrid_ranker.py` | `tests/test_search_executor.py` |
| TRAP-43 | 撤单后空命中查询与空相关集评测指标计算（Precision/Recall/NDCG/MRR）防 0/0 崩溃并返回显式空态码 | `src/reagent_index_ops/search_executor/hybrid_ranker.py` | `tests/test_search_executor.py` |
| TRAP-50 | BM25F 文本分与属性向量余弦分异构尺度融合采用分位数秩归一化与 RRF，任意放大某路分数倍数不改变排序 | `src/reagent_index_ops/search_executor/hybrid_ranker.py` | `tests/test_search_executor.py` |
| TRAP-53 | 单条检索与批量拼批检索输出严格保持批不变性（Batch Invariance），批内顺序与干扰查询不污染目标排序与分数 | `src/reagent_index_ops/search_executor/hybrid_ranker.py` `src/reagent_index_ops/search_executor/service.py` | `tests/test_search_executor.py` |
| TRAP-54 | 世代切换、紧急撤单或回滚后自动作废旧世代/旧墓碑指纹对应的查询缓存并触发重算，杜绝读到已撤单陈旧命中 | `src/reagent_index_ops/epoch_switcher/switch_controller.py` `src/reagent_index_ops/search_executor/service.py` | `tests/test_epoch_switcher.py` `tests/test_search_executor.py` |
| TRAP-55 | 集中撤单/过期采用墓碑原地屏蔽与延迟物理净化时，BM25F 文档总数、文档频率（DF）与字段平均长度必须在查询时按「未撤单且落在半开有效期内」的活集重算，避免死批次稀释稀有词 IDF、扭曲长度归一化并颠倒健康批次排位；活集视图为只读有界扫描，在线响应时间不随撤单量恶化 | `src/reagent_index_ops/search_executor/hybrid_ranker.py` | `tests/test_live_statistics_purge.py` |
| TRAP-56 | 增量提交命中当前已撤单墓碑覆盖的批次时，在世代合并落盘前物理净化该批次（不进文档集、不写倒排、不进统计），已撤批次不得继续占位、拦下健康批次；原始增量段载荷保持不可变以便审计 | `src/reagent_index_ops/segment_committer/commit_engine.py` `src/reagent_index_ops/segment_committer/service.py` | `tests/test_live_statistics_purge.py` |
| TRAP-57 | 倒排世代更新、发布台账 COMMIT 留痕与旧查询缓存失效必须在同一 SQLite 事务内一同生效；台账写入失败整体回滚，锁版本、激活世代指针与缓存全部保留旧版，杜绝半成品发布 | `src/reagent_index_ops/core/index_catalog.py` `src/reagent_index_ops/segment_committer/service.py` | `tests/test_live_statistics_purge.py` |

## 状态传播与持久化契约

所有核心状态持久化在 `src/reagent_index_ops/core/index_catalog.py` 管理的 SQLite WAL 数据库中，跨模块版本传播路径为：

1. `batch_ingestor` 产出校验后的 `ValidatedLotRecord` 与隔离的 `RejectedLotRecord`；
2. `inverted_delta` 基于校验批次构建 `InvertedDeltaSegment`（倒排词项表、BM25F 字段统计、8 维属性向量），原始增量段一经构建保持不可变；
3. `segment_committer` 读取当前激活撤单墓碑，在合并快照中物理净化已撤批次（TRAP-56），通过乐观锁版本号将增量段合并提交为不可变 `IndexGeneration`，并在同一事务内追加发布台账与清理旧缓存（TRAP-57），同时记录重叠冲突告警；
4. `recall_revoker` 写入 `RevocationTombstone`，扫描受影响世代并推荐 `RollbackTargetPlan`；
5. `epoch_switcher` 原子切换 `active_generation_id`，递增 `epoch_revision`，主动清理失效的 `query_cache`；
6. `search_executor` 读取 `active_generation_id` 与最新 `tombstone_digest`，先按查询时刻构建只含未撤单且在有效期内批次的活集统计视图（TRAP-55），再以活集 N/DF/平均字段长度计算 BM25F，并按 `(generation_id, tombstone_digest, policy_digest, query_signature)` 隔离查询缓存；
7. `snapshot_journal` 追加不可变链式哈希记录，并出具五维一致性的 `ConsistencyProof`。
