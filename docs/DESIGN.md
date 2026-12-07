# 系统设计与工程架构 (`kayak_river_rank`)

## 1. 业务背景与目标

峡谷皮划艇漂流调度需要在开漂前为不同技术等级（`Class II` 至 `Class V`）的划手从候选河段中选出兼具安全性、体验多样性与水文时效性的推荐序列。上游梯级水库泄洪、支流极端暴涨水情、监测站传感器缺测哨兵值以及同难度连续排布，都会直接影响河段放行决策的可靠性。本工程以 Python 3.11 纯标准库构建一套可独立验证的精排、安全门控、难度打散、泄水重排及策略版本审计后端服务。

## 2. 分层结构与模块边界

代码采用 `src/kayak_river_rank` 包布局，顶层包含持久化基础设施（`wal_db.py`）、流水线编排（`rank_pipeline.py`）、HTTP 服务端（`http_server.py`）与 CLI 入口（`cli.py`），内部划分为八个物理独立的业务子包，依赖关系呈严格有向无环图（DAG）：

- `paddler_ctx_prep`：负责划手认证等级、河段急流符号解析、前导零字符串编号保持及脏数据哨兵清洗。
- `rapid_welford_norm`：基于单趟 Welford 算法统计落差、流速、流量、水温与回水潭密度分布，输出冻结参考快照与零方差保护后的标准分。
- `flow_safety_ranker`：计算多维度安全与适航 logits，通过平移 LogSumExp/Softmax、Helmholtz 自由能 OOD 拒识及掩码批不变性推理完成候选打分。
- `spillway_win_rerank`：解析多时区水库泄洪公告与洪水波到达滞后，按严格半开区间 `[start, end)` 拦截危险河段并计算水文站观测时效衰减权重。
- `grade_div_mixer`：结合 `Decimal` 最大余额法与滑动窗口连屏约束，在守恒配额内完成急流等级均衡打散。
- `river_policy_vault`：依托 SQLite WAL 事务维护策略版本号、`config_hash` 与回滚历史，并在变更时向下游三个缓存模块广播失效信号。
- `kayak_rank_journal`：记录带有 `prev_hash` 与 `entry_hash` 的调度流水，并支持 `os.replace` 原子 JSON 导出。
- `rapid_rank_eval`：离线评估 `NDCG@K`、`MRR@K`、急流等级分布熵、危险窗泄漏率与空切片安全指标。

模块间仅通过各自公开的 `contracts.py`、`service.py` 与 `__init__.py` 门面协作，不出现跨子包私有实现引用或循环依赖。

## 3. 关键数值与时空不变式

- **零方差与极端量级数值保护**：`rapid_welford_norm` 在分母计算中引入 `eps` 下界并识别常数序列；`flow_safety_ranker` 对 logits 执行局部最大值平移后再求指数，确保 `±500` 量级输入不溢出且与高精度 `Decimal` 基线误差在 `1e-9` 以内。
- **单条与拼批评分一致性**：`flow_safety_ranker` 在推理期只引用冻结的 Welford 参考统计量，不对请求批次动态求均值方差，并对 `valid_mask=False` 的填充槽位完全隔离，使单条与拼批同一河段的输出差值严格小于 `1e-12`。
- **严格半开泄洪区间与时区归一化**：`spillway_win_rerank` 将 `Z` 与偏移时区统一转换至 UTC，对上游泄洪窗叠加河段传播滞后与安全缓冲后使用 `[start, end)` 判定，确保紧邻释放结束时刻 `t == end` 的放行与相邻时段衔接不误杀、起始时刻 `t == start` 不漏放。
- **配额绝对守恒**：`grade_div_mixer` 全程采用 `Decimal` 运算与带供应上限的迭代余数重分配，保证最终各急流等级分配之和严格等于 `min(top_k, 有效候选总数)`。

## 4. 状态持久化与配置生效机制

系统通过 `wal_db.py` 配置 SQLite `PRAGMA journal_mode=WAL` 与 `busy_timeout=5000`。策略发布与回滚均在 `BEGIN IMMEDIATE` 写锁事务内比对 `expected_version` 与当前激活版本号，若并发客户端提交过期版本则回滚事务并返回冲突错误。提交成功后版本号单调递增并生成新的规范 `config_hash` 与 `cache_epoch`，`river_policy_vault` 随即同步调用 `flow_safety_ranker`、`spillway_win_rerank` 与 `kayak_rank_journal` 的缓存失效方法，记录广播回执并清理旧策略下的缓存条目。

### 4.1 缺测感知与河段可信度

`paddler_ctx_prep` 在保留固定回退值填充（数值连续性）的同时，把每个被哨兵替换的字段名记入 `PreparedReachCandidate.missing_fields`，缺测不再被当作实测。策略负载中的 `missing_data_rules` 段（随策略版本化、参与 `config_hash` 与缓存失效广播）决定缺测如何影响判定：

- **异常判定**：`flow_safety_ranker` 对每个缺测关键字段（落差/流速）按 `missing_zscore_inflation` 膨胀 OOD 判定使用的 z 范数（同时进入 logits 的 `z_penalty` 与自由能门限），并按字段施加 `*_score_penalty` 罚分；缺测河段因此可能被判 OOD 或在排序中下沉，缓存键纳入缺测字段以保持单条/拼批一致。
- **推荐去向**：仅缺落差默认 `penalize`——不全部剔除（保留可选河段），也不照常打分（罚分+膨胀避免掩盖异常），由系统按版本化规则决定哪些仍可推荐；`exclude` 模式则在评分前剔除并记入 `missing_excluded_ids`；`score_as_is` 恢复旧行为。
- **缺流速不居首**：打散完成后若首位河段缺流速，与列表中首个实测河段确定性地交换位次（`first_rank_guard`），并在该河段可信度中追加 `MISSING_VELOCITY_NOT_FIRST`；极端情况下全列表均缺流速时保留原序并标记 `MISSING_VELOCITY_FIRST_UNAVOIDABLE`。
- **可信度透明**：排单 `selected[*].credibility` 写明 `level`（`measured`/`degraded`/`low`）、缺测字段、实际罚分与 z 膨胀量及原因码，台账 `metrics` 同步记录缺测剔除与降级名单。

### 4.2 排单批次重放存储

`dispatch_batch_results` 表以 `(request_id, request_fingerprint)` 为主键持久化首次排单完整响应，指纹覆盖请求体、候选河段与调度 flags 的规范 SHA-256。排单入口先查重放表：命中即原样返回（`replayed: true`），不重新评分、不重复写台账，保证换版/回滚/重启后同批重试与原排单严格一致；未命中才按当时生效的策略版本计算，并以 `INSERT OR IGNORE` 首写者胜出落库，并发下同批请求也只会有一个权威结果。新批次（新 `request_id` 或任何输入变化）不命中重放，自然采用当时生效的缺测规则版本。

## 5. 可观测性与测试验证策略

HTTP 服务暴露 `/healthz`（返回当前激活策略版本、`config_hash`、`cache_epoch` 及各模块缓存命中与失效计数）与 `/routes` 清单。每个业务子包均配备独立 `unittest` 测试文件（单模块不少于 6 条测试），另设端到端集成测试验证正常排单、脏数据退化、并发版本冲突、级联缓存失效、原子导出与离线评测全流程。
