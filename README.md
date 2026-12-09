> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 电梯维保派单推荐互斥实验分流与返修熔断 (`elevator_maint_ab`)

纯 Python 3.11 标准库实现的物业电梯维保技师推荐正交互斥 A/B 实验分流与七日返修率熔断服务。服务以 SQLite WAL 事务版本锁持久化实验配置，围绕确定性盐值分桶、四级优先级仲裁、卡方 SRM 与 Welford 方差监测、自动熔断回切凭证签发以及平移稳定 LogSumExp / Helmholtz OOD 拒判构建完整命令行与 HTTP JSON 接口。新增 `rework_stream_guard` 子系统提供切分不变的流式返修评估：乱序分批与整批结论一致、按 `config_hash` 隔离换版、按梯种作用域回切、同批重试幂等不重复签发凭证。

## 运行环境

- Python >= 3.11（零第三方依赖，仅使用标准库）
- 环境变量：
  - `EMA_HOST`（默认 `0.0.0.0`）
  - `EMA_PORT`（默认 `8000`，容器映射 `19221:8000`）
  - `EMA_DB_PATH`（默认 `/app/data/elevator_maint_ab.sqlite3`）
  - `EMA_POLICY_DIR`（默认 `configs/`）

## 快速验证

### 1. 运行标准库测试套件

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI 演练

```bash
PYTHONPATH=src python3 -m elevator_maint_ab.cli demo
PYTHONPATH=src python3 -m elevator_maint_ab.cli degraded
PYTHONPATH=src python3 -m elevator_maint_ab.cli streamdemo
```

### 3. 启动标准库 HTTP 服务

```bash
PYTHONPATH=src EMA_PORT=19221 python3 -m elevator_maint_ab.server
curl -s http://127.0.0.1:19221/healthz
curl -s http://127.0.0.1:19221/routes
```

### 4. 容器构建与启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:19221/healthz
docker compose down --remove-orphans
```

## 目录结构

- `configs/`：`dispatch_layer_policy.json` 与 `rework_guard_policy.json`
- `sample_data/`：正常与异常/退化物业维保派单请求、七日返修遥测与实验窗口样例
- `src/elevator_maint_ab/core/`：SQLite WAL 事务引擎、非递归 Tarjan 环检测、`config_hash` 缓存失效注册表与原子导出
- `src/elevator_maint_ab/lift_req_router/`：请求校验、UTC 半开窗 `[start, end)` 与 SHA-256 盐值分桶
- `src/elevator_maint_ab/maint_layer_grid/`：Hamilton 最大余额槽位切分与四级优先级仲裁
- `src/elevator_maint_ab/maint_srm_check/`：卡方 SRM 检验与 Welford 单趟方差监控
- `src/elevator_maint_ab/rework_breaker/`：七日返修熔断状态机与回切凭证签发
- `src/elevator_maint_ab/rework_stream_guard/`：切分不变流式返修评估（精确整数矩累加、`config_hash` 隔离检疫、梯种作用域熔断、幂等凭证）
- `src/elevator_maint_ab/maint_uplift_cal/`：平移稳定 LogSumExp / Softmax 校准、IPS 裁剪与 Helmholtz 能量拒判
- `src/elevator_maint_ab/lift_exp_store/`：乐观锁发版/回切及下游 `config_hash` 广播失效
- `src/elevator_maint_ab/lift_ab_journal/`：配置指纹绑定裁决单/凭证归档与原子 JSON 导出
- `docs/`：`DESIGN.md` 与 `SPEC.md`
- `tests/`：8 个子系统独立单元测试与端到端集成测试
