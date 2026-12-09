# 电梯维保派单推荐互斥实验分流与返修熔断 设计文档

## 1. 项目定位与核心目标

- 应用领域：AI/ML - 搜索与推荐（A-B 实验分流与流量互斥熔断）
- 工程定位：面向物业电梯维保技师推荐派单场景，构建不依赖外部数据库或第三方算子库的纯 Python 3.11 标准库实验分流与返修护栏引擎，经 SQLite WAL 乐观锁和 `config_hash` 缓存传播保证分流网格、熔断阈值与裁决归档的跨子系统一致性。
- 目标场景：搜推实验平台工程师与维保调度策略负责人验证技师匹配重排策略时，在保障困人急修优先兜底及设备资质安全域前提下，完成确定性分层路由与七日返修率飙升自动回切。

## 2. 系统模块划分与调用入口

| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `lift_req_router` | UTC 时区归一、半开生效窗校验、安全域拒判与 SHA-256 盐值分桶 | `CLI route` / `POST /api/lift/route` | `src/elevator_maint_ab/lift_req_router/` | `tests/test_lift_req_router.py` |
| `maint_layer_grid` | Hamilton 最大余额槽位切分与四级优先级仲裁及冲突报告 | `POST /api/lift/route` | `src/elevator_maint_ab/maint_layer_grid/` | `tests/test_maint_layer_grid.py` |
| `maint_srm_check` | 卡方 SRM 比例偏移检验与 Welford 单趟在线方差监测 | `CLI guard` / `POST /api/lift/guard/eval` | `src/elevator_maint_ab/maint_srm_check/` | `tests/test_maint_srm_check.py` |
| `rework_breaker` | 返修飙升与 SRM 失衡自动熔断状态机及签名回切凭证签发 | `POST /api/lift/guard/eval` | `src/elevator_maint_ab/rework_breaker/` | `tests/test_rework_breaker.py` |
| `rework_stream_guard` | 切分不变流式返修评估、`config_hash` 隔离检疫、梯种作用域熔断与幂等凭证签发 | `POST /api/lift/guard/stream/chunk` / `POST /api/lift/guard/stream/finalize` | `src/elevator_maint_ab/rework_stream_guard/` | `tests/test_rework_stream_guard.py` |
| `maint_uplift_cal` | 平移稳定 LogSumExp / Softmax、Decimal 概率守恒、IPS 裁剪与 Helmholtz OOD 拒判 | `POST /api/lift/route` | `src/elevator_maint_ab/maint_uplift_cal/` | `tests/test_maint_uplift_cal.py` |
| `lift_exp_store` | WAL `BEGIN IMMEDIATE` 乐观锁发版/回切、阶段 DAG 环检测与 `config_hash` 广播失效 | `CLI publish` / `POST /api/lift/exp/publish` | `src/elevator_maint_ab/lift_exp_store/` | `tests/test_lift_exp_store.py` |
| `lift_ab_journal` | 裁决单与回切凭证 WAL 归档及临时文件原子替换导出 | `CLI journal` / `GET /api/lift/journal` | `src/elevator_maint_ab/lift_ab_journal/` | `tests/test_lift_ab_journal.py` |

## 3. 关键边界条件与防错设计

| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 多层多规则同时命中同一派单请求 | 依赖输入列表顺序导致路由结果漂移 | 显式定义 `emergency_safety_hold > exclusive_zone > orthogonal_layer > control` 四级权重排序及字典序平局裁决，并输出被抑制规则列表 | `src/elevator_maint_ab/maint_layer_grid/layer_arbitrator.py` | `tests/test_maint_layer_grid.py::TestMaintLayerGrid::test_order_invariant_four_tier_arbitration` |
| 跨时区请求、边界时刻及版本时间窗重叠 | `Z` 与 `+08:00` 落入不同桶或 `[start, end]` 端点重复计入 | 所有时间戳先归一到 UTC，使用严格半开区间 `[effective_start, effective_end)`，发版阶段显式检查并发时间窗交叉并标记 `OVERLAPPING_EFFECTIVE_WINDOW` | `src/elevator_maint_ab/lift_req_router/salted_bucketer.py` 与 `src/elevator_maint_ab/core/lift_wal_store.py` | `tests/test_lift_req_router.py::TestLiftReqRouter::test_utc_half_open_window_and_timezone_equivalence` |
| 并发发版与熔断回切竞争写入 | 过期版本的配置更新覆盖已生效的新快照或回切状态 | 在 SQLite `BEGIN IMMEDIATE` 事务内核验 `expected_version == current_version`，不匹配直接回滚并返回 `STALE_VERSION_CONFLICT` | `src/elevator_maint_ab/core/lift_wal_store.py` | `tests/test_lift_exp_store.py::TestLiftExpStore::test_optimistic_lock_rejects_stale_version` |
| 极端排序 Logits `±500` 引发数值溢出 | `math.exp` 上溢 `inf` 或下溢 `0/0`，浮点概率求和偏离 `1` | 采用最大值平移 `LogSumExp` 与温度缩放 `Softmax`，并用 `Decimal` 最大余额法量化至 6 位小数保证概率和严格等于 `1.000000` | `src/elevator_maint_ab/maint_uplift_cal/uplift_calibrator.py` | `tests/test_maint_uplift_cal.py::TestMaintUpliftCal::test_extreme_logits_stability_and_decimal_unity` |
| 大常数基线流方差抵消与零方差/空桶除零 | `E[X^2] - E[X]^2` 相消出现负方差，或空桶、零方差与全负样本引发 `ZeroDivisionError` | 单趟 Welford 算法配合 `sqrt(var + eps)`，对 `EMPTY_TRAFFIC`、`ZERO_EXPECTED_BUCKET_TRAFFIC` 与 `EMPTY_POSITIVE_CLASS` 返回显式安全状态码 | `src/elevator_maint_ab/maint_srm_check/chi_welford.py` 与 `src/elevator_maint_ab/maint_uplift_cal/uplift_calibrator.py` | `tests/test_maint_srm_check.py::TestMaintSrmCheck::test_welford_large_offset_and_zero_variance` |
| 分布外设备或平坦未校准 Logits 过自信放行 | 扶梯/锅炉或平坦噪声得分获高置信度进入实验组 | 设备类别/维保资质/额定速度包络校验，结合温度缩放降低 ECE 与 Helmholtz 自由能阈值双重拒判至对照组 | `src/elevator_maint_ab/lift_req_router/salted_bucketer.py` 与 `src/elevator_maint_ab/maint_uplift_cal/uplift_calibrator.py` | `tests/test_maint_uplift_cal.py::TestMaintUpliftCal::test_ece_calibration_and_helmholtz_ood_rejection` |
| 阶段拓扑成环与配置切换后下游缓存陈旧 | 缓存键未随发版/熔断刷新导致旧槽位与旧阈值继续生效 | 非递归迭代 Tarjan 强连通分量检查阻断成环依赖，发版或回切更新 `config_hash` 并同步淘汰下游三模块缓存 | `src/elevator_maint_ab/core/lift_wal_store.py` 与 `src/elevator_maint_ab/lift_exp_store/service.py` | `tests/test_lift_exp_store.py::TestLiftExpStore::test_config_hash_propagation_invalidates_three_modules` |
| 返修评估切分方式变化引发误熔断 | 同一批观测按不同块大小/到达顺序评估得到不同熔断结论 | 每梯种维护可交换可结合的精确整数矩累加器（计数、返修计数、微秒缩放延迟矩 `n/sum/sumsq/min/max`），合批求值是累加器的纯函数，任意切分与乱序到达结论与整批逐位一致 | `src/elevator_maint_ab/rework_stream_guard/moment_aggregator.py` | `tests/test_rework_stream_guard.py::TestSplitInvariance::test_out_of_order_chunked_finalize_matches_whole_batch` |
| 十万条观测流式评估的内存上限 | 全量物化观测导致峰值内存随观测数线性膨胀 | 逐条流式更新累加器即弃，状态量为 O(梯种数 × 臂数)，实测 10 万条新增峰值约 1.2 MB，远低于 32 MB 预算 | `src/elevator_maint_ab/rework_stream_guard/service.py` | `tests/test_rework_stream_guard.py::TestSplitInvariance::test_ingest_100k_observations_peak_memory_under_32mb` |
| 换版时旧批回切刚发布的新策略 | 旧 `config_hash` 批次在新版本生效后完成评估并触发回切 | 批次携带 `config_hash`，终局评估时与注册表活跃哈希比对，过期批次整体检疫（`STALE_CONFIG_BATCH_QUARANTINED`）：只出审计裁定，不改活态作用域、不签发凭证、不触发回切 | `src/elevator_maint_ab/rework_stream_guard/service.py` | `tests/test_rework_stream_guard.py::TestVersionSwitchIsolation::test_stale_config_batch_quarantined_after_publish` |
| 并发换版时旧版评估影响新策略派单 | 旧版熔断状态泄漏到新版本的派单强制回切 | 熔断作用域键为 `(experiment_id, config_hash, equipment_class)`，派单仅查询当前活跃哈希下的作用域；发版/评估各自持锁串行化，任意交错下新策略派单均不受旧版评估影响 | `src/elevator_maint_ab/rework_stream_guard/scoped_breaker.py` 与 `src/elevator_maint_ab/server.py` | `tests/test_rework_stream_guard.py::TestVersionSwitchIsolation::test_concurrent_publish_and_stale_finalize_never_blocks_new_dispatch` |
| 同批评估重试重复签发回切凭证 | 网络重试导致同一批次重复熔断、凭证超发 | `(experiment_id, batch_id)` 终局台账幂等重放（`idempotent_replay=True` 且不再发凭证）；凭证内容寻址签名（不含墙钟），作用域已 OPEN 时再触发为无操作（`ALREADY_OPEN_NO_DUPLICATE_VOUCHER`），归档层按 `voucher_id` 幂等写 | `src/elevator_maint_ab/rework_stream_guard/service.py` 与 `src/elevator_maint_ab/rework_stream_guard/scoped_breaker.py` | `tests/test_rework_stream_guard.py::TestIdempotentVoucherIssuance` |
| 等各梯种报齐拖住异常回切、整片区停用误伤健康梯种 | 等待全量证据延误回切；按片区整体停用让健康梯种退出实验 | 终局评估只基于已到证据按梯种独立裁定： breach 梯种单独回切（`ADJUDICATED_ROLLBACK_SCOPE`），健康梯种留组（`ADJUDICATED_HOLD_HEALTHY`），不等待未报梯种、不触碰同片区其他梯种 | `src/elevator_maint_ab/rework_stream_guard/scoped_breaker.py` | `tests/test_rework_stream_guard.py::TestPartialEvidenceAdjudication::test_partial_evidence_rolls_back_only_breaching_class` |
| 证据未齐时回切范围不确定 | 样本不足的梯种被人工随意处置或阻塞评估 | 系统确定性裁定：梯种样本量低于 `min_class_samples` 一律 `ADJUDICATED_HOLD_INSUFFICIENT_EVIDENCE` 留组观察，同一证据任意重放裁定逐位一致 | `src/elevator_maint_ab/rework_stream_guard/scoped_breaker.py` | `tests/test_rework_stream_guard.py::TestPartialEvidenceAdjudication::test_insufficient_evidence_adjudication_is_deterministic` |

## 4. 核心一致性与工程不变式

- **版本单调与传播一致性**：`lift_exp_snapshots.version` 仅在 `BEGIN IMMEDIATE` 事务中严格递增，每次发版或熔断回切都会生成新的 16 位十六进制 `config_hash` 并同步清理 `maint_layer_grid`、`rework_breaker`、`lift_ab_journal` 的缓存条目。
- **切分不变性与有界内存**：流式返修评估的全部状态为可合并精确整数矩累加器（O(梯种数 × 臂数)），同一批观测的任意切分、任意到达顺序、任意重试产生的熔断结论、回切集合与凭证签名均与整批一次性评估逐位一致；10 万条观测的新增峰值内存约 1.2 MB（预算 32 MB）。
- **版本隔离与幂等签发**：熔断作用域以 `(experiment_id, config_hash, equipment_class)` 为键；过期 `config_hash` 批次整体检疫不影响新策略派单；同批重试经终局台账幂等重放，凭证内容寻址，重复评估不重复签发。
- **幂等与批不变性**：同一请求在相同 `config_hash` 下，单条调用与混入退化样本的批量调用产生完全一致的分桶槽位、Helmholtz 能量与优先级裁决；1000 槽位网格采用 Hamilton 最大余额法分配，总槽位数严格守恒。
- **持久化容错**：当 WAL 数据库路径或 JSON 导出目标不可写（如父路径为普通文件或只读目录）时，系统自动切换至临时目录兜底并记录诊断字段，保证进程与测试在任意权限环境下稳定运行。

## 5. 当前范围与运行边界

- 纯 Python 3.11 标准库单机引擎，不依赖 Redis/ZooKeeper 等外部协调服务或深度学习训练框架。
- 已知非目标范围：不包含物业物联网电梯实时传感器协议解析及第三方工单短信通知通道。
