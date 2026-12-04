> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 科研试剂批次索引增量发布与召回撤单回滚引擎

基于 Python 3.11 纯标准库构建的科研试剂批次检索索引运维与发布回滚引擎。系统围绕「试剂批次倒排增量包 -> 生效索引世代快照与紧急撤单回滚单」主流程，提供批次变更解析校验、BM25F 与属性向量增量段构建、乐观锁原子提交、问题批次紧急撤单墓碑、线上世代切换与缓存作废、异构多路检索以及全链路一致性台账证明。

## 系统架构

项目采用 7 个物理隔离的领域子包与统一 SQLite WAL 持久化目录（`core/index_catalog.py`），模块依赖保持严格有向无环图（DAG），跨模块交互仅经由各模块 `contracts.py` 与 `service.py` 公开契约：

| 模块 | 职责说明 |
| --- | --- |
| `batch_ingestor` | 科研试剂批次变更单校验、CAS 号校验和解析、纯度规格标准化、半开有效期裁剪（`[valid_from, valid_until)`）与脏数据隔离 |
| `inverted_delta` | 增量倒排段构建、BM25F 多域词频统计更新与 8 维轻量属性向量编码 |
| `segment_committer` | 索引世代原子提交、分段生效时间窗重叠检测与乐观锁版本号防陈旧覆盖 |
| `recall_revoker` | 问题试剂批次紧急撤单墓碑写入、影响世代与批次范围扫描、安全回滚目标世代计算 |
| `epoch_switcher` | 线上索引世代原子切换、回滚恢复与陈旧查询缓存指纹主动失效 |
| `search_executor` | 绑定激活世代与墓碑过滤的多路检索（BM25F + 属性余弦分位数/RRF 融合）、LogSumExp 稳定打分、批查询不变性执行与空命中安全处理 |
| `snapshot_journal` | 索引世代发布/撤单/回滚链式哈希台账与五维一致性核对证明 |

## 快速启动

本工程零第三方依赖，仅需 Python 3.11 标准库即可直接运行。

### 1. 运行全套单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI 命令行演示与操作

```bash
# 运行基线发布 -> 增量提交 -> 检索 -> 紧急撤单 -> 回滚验证全流程演示
PYTHONPATH=src python3 -m reagent_index_ops.cli demo

# 运行脏数据、无效 CAS、倒置有效期、陈旧乐观锁与撤单空命中降级演示
PYTHONPATH=src python3 -m reagent_index_ops.cli degraded

# 执行单步提交、检索、撤单与回滚命令
PYTHONPATH=src python3 -m reagent_index_ops.cli commit --db data/reagent_index.sqlite3 --input sample_data/baseline_reagent_catalog.json --expected-lock 0
PYTHONPATH=src python3 -m reagent_index_ops.cli search --db data/reagent_index.sqlite3 --query "HPLC 乙腈 75-05-8" --top-k 5
PYTHONPATH=src python3 -m reagent_index_ops.cli revoke --db data/reagent_index.sqlite3 --lot-id LOT-ACN-2026B --reason "水分超标召回"
PYTHONPATH=src python3 -m reagent_index_ops.cli rollback --db data/reagent_index.sqlite3 --target-generation GEN-0001
```

### 3. 启动 HTTP 服务与容器部署

```bash
# 本地直接启动
PYTHONPATH=src python3 -m reagent_index_ops.server --host 0.0.0.0 --port 8000 --db data/reagent_index.sqlite3

# Docker Compose 部署（宿主机映射 18204 -> 容器 8000）
docker compose up --build -d
curl http://127.0.0.1:18204/healthz
curl http://127.0.0.1:18204/routes
```

## 文档索引

- [架构与陷阱登记文档](docs/DEPTH.md)
- [数据契约与接口规范](docs/SPEC.md)
- [默认索引与融合策略配置](configs/index_policy.json)
