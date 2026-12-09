# `elevator_maint_ab` 数据契约与算法规格 (`SPEC`)

## 1. 核心数据契约

### 1.1 物业电梯维保派单请求 (`DispatchRequest`)
- `request_id: str`：派单请求唯一标识（非空）
- `property_id: str`：物业小区/楼宇标识
- `elevator_id: str`：特种设备资产编号（合法电梯域以 `ELEV-` 开头）
- `district: str`：所属行政/调度区（归一化小写）
- `equipment_class: str`：设备品类，允许集合 `{traction_passenger, machine_roomless_passenger, freight_traction, hydraulic_villa, hospital_bed_lift}`
- `cert_required: str`：所需技师资质，允许集合 `{T1_ELECTRICAL, T2_TRACTION, T3_HYDRAULIC, T4_RESCUE}`
- `rated_speed_mps: float`：额定运行速度（m/s），合法包络 `[0.25, 10.0]`
- `urgency: str`：紧急程度，允许集合 `{EMERGENCY_TRAPPED, MAJOR_FAULT, ROUTINE_PM, ANNUAL_INSPECTION}`
- `timestamp: str`：含显式时区偏移或 `Z` 的 ISO-8601 时间戳
- `candidate_logits: list[float]`：技师候选重排模型原始打分向量

### 1.2 时间窗与哈希语义
- 所有时间戳均归一化至 UTC 时区 (`datetime(..., tzinfo=timezone.utc)`)。
- 生效窗口采用严格半开区间 `[effective_start, effective_end)`，满足 `effective_start <= ts_utc < effective_end` 视为窗内生效。
- 确定性分桶输入键为 `{property_id}:{elevator_id}:{YYYY-MM-DD(UTC)}` 与 `global_salt`、`layer_salt` 拼接后经 SHA-256 取前 16 位十六进制整数对 `total_slots`（默认 `1000`）取模。

## 2. 优先级仲裁与槽位守恒

- 四级仲裁权重：`emergency_safety_hold (400) > exclusive_zone (300) > orthogonal_layer (200) > control (100)`。
- 排序键：按 `(-tier_priority, -weight, rule_id)` 升序选取第一名，确保任意打乱规则配置顺序均产生相同胜出规则与完整的 `conflict_report`。
- Hamilton 最大余额法将权重切分为整数槽位，满足 $\sum_{r} \text{slots}(r) = \text{total\_slots}$。

## 3. 数值算法与精度容限

### 3.1 平移稳定 LogSumExp / Softmax 与 Decimal 守恒
- 对输入向量 $z$ 与温度 $T > 0$，令 $s_i = z_i / T$，$m = \max_j s_j$：
  $$\text{LogSumExp}(s) = m + \ln \sum_j \exp(s_j - m), \quad p_i = \frac{\exp(s_i - m)}{\sum_j \exp(s_j - m)}$$
- 相对 50 位精度 `Decimal.exp()` 参考基线，最大绝对误差需满足 $\max_i |p_i - p_i^{(\text{dec})}| < 10^{-6}$。
- 量化概率经 `Decimal("0.000001")` 最大余额法调整后，严格满足 $\sum_i \tilde{p}_i = \text{Decimal}("1.000000")$。

### 3.2 Helmholtz 自由能 OOD 拒判与 IPS 裁剪
- Helmholtz 自由能定义：$E(z; T) = -T \cdot \text{LogSumExp}(z / T)$。当 $E(z; T) > E_{\text{thresh}}$（默认 `-3.0`）时，返回 `OOD_HELMHOLTZ_ENERGY` 并强制路由回对照组。
- 逆倾向加权（IPS）对观测倾向 $e_i$ 执行下界裁剪 $\tilde{e}_i = \max(e_i, e_{\min})$（默认 `0.05`），防止罕见指派放大方差。

### 3.3 卡方 SRM 与 Welford 在线方差
- 卡方统计量：$\chi^2 = \sum_{k: E_k > 0} \frac{(O_k - E_k)^2}{E_k}$，总观测量为 0 返回 `EMPTY_TRAFFIC`；预期配额为 0 的桶记录在 `zero_expected_buckets` 并返回 `ZERO_EXPECTED_BUCKET_TRAFFIC`。
- Welford 单趟更新：$\delta_1 = x_n - \mu_{n-1}$，$\mu_n = \mu_{n-1} + \delta_1 / n$，$M_{2,n} = M_{2,n-1} + \delta_1 (x_n - \mu_n)$，标准差 $\sigma = \sqrt{\max(0, M_{2,n}/(n-1)) + \epsilon}$，在 $10^5$ 量级大偏移与全常数输入下均保持非负且不除零。

## 4. WAL 状态持久化与配置传播

- `lift_exp_snapshots` 与 `lift_flight_windows` 在 `BEGIN IMMEDIATE` 事务中校验 `expected_version == current_version`；陈旧版本返回错误码 `STALE_VERSION_CONFLICT`（HTTP 409）。
- 阶段依赖图经非递归迭代 Tarjan SCC 验证无环，存在环路时拒绝执行并返回 `CYCLIC_STAGE_DEPENDENCY`（HTTP 400）。
- 每次发版或熔断回切生成新 `config_hash` 并调用 `ConfigCacheRegistry.propagate_hash` 同步淘汰 `maint_layer_grid`、`rework_breaker`、`lift_ab_journal` 三个下游缓存命名空间。

## 5. 流式返修守卫 (`rework_stream_guard`) 契约

### 5.1 观测与分块 (`ReworkObservation` / `StreamChunkEnvelope`)
- 观测字段：`equipment_class`（非空）、`arm`（非空）、`reworked_7d: bool`、`latency_ms: float | null`、`observed_at: ISO-8601 | null`。
- 分块字段：`batch_id`、`experiment_id`（均非空）、可选 `chunk_id`（缺省时按观测内容 SHA-256 派生 `chunk-auto-*`，内容相同的重试块自动去重）、可选 `config_hash`、可选 `control_arm`、可选 `expected_ratios`。
- 同批内 `config_hash` / `control_arm` / `expected_ratios` 冲突分别返回 `CONFIG_HASH_MISMATCH_WITHIN_BATCH` / `CONTROL_ARM_MISMATCH_WITHIN_BATCH` / `EXPECTED_RATIOS_MISMATCH_WITHIN_BATCH`；已终局批次再入块返回 `BATCH_ALREADY_FINALIZED`（HTTP 400）。

### 5.2 切分不变聚合
- 每 `(experiment_id, batch_id, equipment_class)` 维护：各臂计数、各臂返修计数、微秒缩放整数延迟矩 `(n, Σx, Σx², min, max)` 与最大观测时刻；全部为整数加法/极值操作，满足交换律与结合律。
- 方差由精确整数分子 `Σx²·n − (Σx)²` 单次浮点除法求得，无灾难性抵消；尖峰判定为极值 z 分数 `max(|min−μ|, |max−μ|)/σ ≥ z_threshold`（`n ≥ welford_min_samples` 且非零方差时生效）。
- 终局评估是累加器的纯函数：任意切分、乱序、重试与整批一次性评估结论逐位一致；状态内存 O(梯种数 × 臂数)。

### 5.3 版本隔离与作用域裁定
- 终局哈希解析顺序：finalize 载荷 `config_hash` → 批次绑定哈希 → 注册表活跃哈希；与活跃哈希不一致的批次整体检疫，裁定码 `STALE_CONFIG_BATCH_QUARANTINED`，不改活态作用域、不签发凭证。
- 熔断作用域键 `(experiment_id, config_hash, equipment_class)`，状态机 `CLOSED → OPEN`；派单仅查询活跃哈希作用域，命中 OPEN 时以 `FORCED_CONTROL_ON_SCOPED_BREAKER` 强制该梯种回对照臂。
- 梯种裁定码：`ADJUDICATED_ROLLBACK_SCOPE`（证据充分且越限，签发凭证）、`ADJUDICATED_HOLD_HEALTHY`（证据充分未越限）、`ADJUDICATED_HOLD_INSUFFICIENT_EVIDENCE`（样本量 < `min_class_samples`，系统裁定留组观察）、`ALREADY_OPEN_NO_DUPLICATE_VOUCHER`（作用域已 OPEN，不重复签发）。

### 5.4 幂等凭证 (`ScopedRollbackVoucher`)
- 签名材料：`batch_id / experiment_id / config_hash / equipment_class / fallback_control_arm / trigger_codes / 双侧返修率 / chi_square_stat / total_observations / evidence_window_end`，不含墙钟；`voucher_id = RBV-SCOPED-<sha256[:12]>` 内容寻址，重试与重切分收敛同一 id。
- `(experiment_id, batch_id)` 终局台账幂等：重放返回 `idempotent_replay=true` 且 `vouchers=[]`；台账容量 `max_retained_batches`（默认 4096）FIFO 淘汰，作用域 OPEN 无操作保证台账淘汰后仍不重复签发。
- 凭证经 `lift_ab_journal` 以 `SCOPED_ROLLBACK_VOUCHER` 类型按 `voucher_id` 幂等归档，并计入摘要 `voucher_count`。
