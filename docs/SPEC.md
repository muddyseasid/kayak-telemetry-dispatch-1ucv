# 数据契约与接口规范 (`kayak_river_rank`)

## 1. 领域数据契约

### 1.1 划手调度请求 (`PreparedPaddlerRequest`)

| 字段 | 类型 | 说明 |
|---|---|---|
| `request_id` | `str` | 请求唯一编号，保留原始字符串格式 |
| `paddler_id` | `str` | 划手编号，严格保留前导零（如 `"00712"`） |
| `canonical_skill_grade` | `str` | 归一化急流认证等级（`Class II` / `Class III` / `Class IV` / `Class V`） |
| `skill_level` | `int` | 对应数值等级 `2..5` |
| `launch_time_raw` | `str` | 带时区偏移的计划下水时间（ISO-8601） |
| `top_k` | `int` | 期望返回河段数，限制在 `[1, 25]` |
| `preferred_discharge_cms` | `float` | 期望流量（立方米/秒），缺测哨兵回退至 `60.0` |

### 1.2 峡谷河段候选 (`PreparedReachCandidate`)

| 字段 | 类型 | 说明 |
|---|---|---|
| `reach_id` | `str` | 河段编号，保留前导零（如 `"0011"`） |
| `gauge_id` | `str` | 水文站编号，保留前导零（如 `"0101"`） |
| `canonical_grade` | `str` | 归一化急流难度等级 |
| `drop_m_per_km` | `float` | 河道比降（米/公里），区间 `[0.5, 300.0]` |
| `flow_velocity_mps` | `float` | 主流流速（米/秒），区间 `[0.2, 30.0]` |
| `discharge_cms` | `float` | 当前实测流量（立方米/秒），区间 `[1.0, 5000.0]` |
| `water_temp_c` | `float` | 水温（摄氏度），区间 `[-2.0, 40.0]` |
| `eddy_density` | `float` | 回水潭密度（处/公里），区间 `[0.0, 20.0]` |
| `gauge_observed_at` | `str` | 水文站观测时间（UTC 或带偏移 ISO-8601） |
| `travel_lag_minutes` | `int` | 上游水库泄洪波到达本河段的传播滞后分钟数 |
| `spillway_windows` | `tuple[dict, ...]` | 上游泄洪时段列表，含 `window_id`、`release_start`、`release_end`、`peak_discharge_cms` |
| `missing_fields` | `tuple[str, ...]` | 缺测字段名列表：原始值为缺失/哨兵并被固定回退值填充的字段（缺测不等于实测，下游判定必须感知） |

### 1.3 缺测数据规则（`missing_data_rules`，随策略版本生效）

策略负载中的 `missing_data_rules` 段决定缺测河段如何参与异常判定与推荐，随 `policy_editions` 版本化，发布/回滚后新批次立即采用当时生效的版本：

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `drop_missing_mode` | `str` | `"penalize"` | 缺落差处理模式：`penalize`（保留但罚分+可疑度膨胀）/ `exclude`（剔除）/ `score_as_is`（旧行为，按实测打分） |
| `drop_missing_score_penalty` | `float` | `12.0` | 缺落差安全分罚分，区间 `[0, 200]` |
| `velocity_missing_mode` | `str` | `"penalize"` | 缺流速处理模式，取值同上 |
| `velocity_missing_score_penalty` | `float` | `18.0` | 缺流速安全分罚分，区间 `[0, 200]` |
| `missing_zscore_inflation` | `float` | `0.6` | 每个缺测关键字段对 OOD 判定用 z 范数的膨胀量，区间 `[0, 5]` |
| `velocity_missing_never_first` | `bool` | `true` | 硬性约束：缺流速河段不得排在首位（末位交换护栏） |

### 1.4 排单批次重放（同批重试一致性）

`POST /api/rank/dispatch` 以 `(request_id, 请求+河段+ flags 的 SHA-256 指纹)` 标识一个批次。首次排单结果持久化于 `dispatch_batch_results` 表；指纹完全相同的重试（即使中途策略换版/回滚/服务重启）原样返回首次排单并标记 `replayed: true`，不重复写台账。`request_id` 或请求内容有任何变化即视为新批次，按当时生效的策略版本重新判定。响应新增字段：`missing_data_rules`（生效规则快照）、`missing_excluded_ids`、`missing_exclusions`、`first_rank_guard`、`batch_fingerprint`、`replayed`，且 `selected[*].credibility` 写明河段可信度：

| `credibility` 字段 | 说明 |
|---|---|
| `level` | `measured`（关键项全实测）/ `degraded`（仅缺落差）/ `low`（缺流速） |
| `missing_fields` | 缺测的关键水文字段 |
| `score_penalty` | 实际施加的安全分罚分 |
| `zscore_inflation` | 实际施加的 OOD z 范数膨胀 |
| `notes` | 决策原因码（见第 2 节缺测类） |

## 2. 状态码与决策原因码

- **数据清洗**：`SENTINEL_REPLACED`、`OUT_OF_RANGE_CLAMPED`、`INVALID_SKILL_TIER`、`SKILL_REJECTED`
- **Welford 标准化**：`OK`、`ZERO_VARIANCE_CLAMPED`、`INSUFFICIENT_SAMPLES`、`EMPTY_SAMPLES`
- **安全评分与 OOD**：`IN_DISTRIBUTION`、`OOD_FREE_ENERGY_EXCEEDED`、`OOD_HYDROLOGY_Z_NORM_EXCEEDED`、`MASKED_PADDING_SLOT`
- **缺测可信度**：`MISSING_DROP_DEGRADED`、`MISSING_VELOCITY_DEGRADED`、`MISSING_DROP_EXCLUDED`、`MISSING_VELOCITY_EXCLUDED`、`MISSING_VELOCITY_NOT_FIRST`、`MISSING_VELOCITY_FIRST_UNAVOIDABLE`
- **泄水窗口**：`NAVIGABLE_CLEAR`、`SPILLWAY_DANGER_WINDOW`、`GAUGE_OBSERVATION_STALE`、`FUTURE_GAUGE_TIMESTAMP`、`MISSING_OR_INVALID_GAUGE_TS`、`INVALID_SPILLWAY_WINDOW`
- **打散选排**：`DIVERSE_QUOTA_PICK`、`STREAK_RELAXED`、`QUOTA_SPILLOVER`
- **离线评测**：`EVAL_OK`、`EMPTY_PREDICTIONS`、`NO_RELEVANT_GT`、`EMPTY_BOTH`

## 3. HTTP JSON API 清单

| 方法 | 路径 | 用途 |
|---|---|---|
| `GET` | `/healthz` | 返回健康状态、激活策略版本、`config_hash`、`cache_epoch` 与三模块缓存指标 |
| `GET` | `/routes` | 返回全部已注册路由元信息 |
| `GET` | `/api/policy` | 查询当前激活策略、历史版本列表及缓存失效广播记录 |
| `POST` | `/api/policy/publish` | 基于 `expected_version` 乐观锁发布新策略，版本冲突返回 `409` |
| `POST` | `/api/policy/rollback` | 回滚至指定历史策略版本并广播缓存失效 |
| `POST` | `/api/prep/clean` | 清洗划手请求与河段水文输入 |
| `POST` | `/api/norm/welford` | 单趟 Welford 拟合与河段特征标准化 |
| `POST` | `/api/rank/safety` | 计算水文安全 logits、自由能 OOD 拒识与校准概率 |
| `POST` | `/api/rerank/spillway` | 执行泄洪半开窗口剔除与观测时效衰减重排 |
| `POST` | `/api/mix/diversity` | 执行 `Decimal` 配额分配与滑动窗口急流打散 |
| `POST` | `/api/rank/dispatch` | 执行完整端到端排单并写入哈希链审计台账 |
| `POST` | `/api/journal/export` | 验证哈希链并以 `os.replace` 原子导出 JSON 台账 |
| `POST` | `/api/eval/run` | 运行批量切片离线评测并返回 `NDCG@K` 与安全统计 |

## 4. CLI 子命令

- `python3 -m kayak_river_rank.cli demo`：端到端标准场景演示。
- `python3 -m kayak_river_rank.cli degraded`：脏数据哨兵、极端水情 OOD、零方差保护、并发版本冲突与空评测切片验证。
- `python3 -m kayak_river_rank.cli serve --host 0.0.0.0 --port 8000`：启动 HTTP JSON 服务。
- `python3 -m kayak_river_rank.cli rank <request.json>`：读取请求文件执行排单。
- `python3 -m kayak_river_rank.cli eval <slices.json>`：执行离线切片评测。
- `python3 -m kayak_river_rank.cli export <output.json>`：原子导出审计台账。
