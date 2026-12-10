# 六槽滤光轮换片 · 接班诊断 API（含 Linux ELF 台架样例）

本仓库包含两组彼此独立的诊断：

1. **接班诊断（原有，接口照旧）**：两任驱动交班时的健壮互斥锁返回值、终槽与实收数。
2. **采光换片争用（新增）**：多路探头同槽采光与换片驱动的 POSIX 读写锁争用。

---

# 一、接班诊断（原有）

六槽滤光轮（槽号 0–5）在“从 5 号向前换一片”时驱动中断，编码器仍指原槽 5。
标定员担心：**若补发进位指令，会不会跳过目标滤片 0？**

本项目用真实的多进程 POSIX 同步原语复现“两任驱动交班”，并提供一个 JSON
诊断服务，把每次接班的**实际取锁返回值、编码器最终槽号、台架实收指令数**
作为可核验结果返回。

## 验收结论（从 5 号起步，向前换一片 → 0 号）

| 场景 | 前任行为 | 接班 `pthread_mutex_lock` 返回 | 编码器终槽 | 台架实收指令 |
|---|---|---:|---:|---:|
| `normal` 正常交班 | 发令→台架实收→干净解锁 | **0 (OK)** | **0** | **1** |
| `exit-before-command` 持锁发令前退出 | 持锁 `_exit(30)`，未发令 | **130 (EOWNERDEAD)** | **0** | **1** |
| `exit-after-receive` 收令后、到位前退出 | 台架已收令，持锁 `_exit(31)` | **130 (EOWNERDEAD)** | **0** | **1** |

三次试验各自使用全新共享状态，互不污染；全部停在 **0 号**，台架**各只收到
一条指令**，没有任何一次发生“补发导致跳过目标”。

> `EOWNERDEAD = 130`（Linux x86-64 / glibc 2.36 实测值，C 程序启动时也会打印）。

## 为什么异常场景也不会多走一片

交班锁是放在 `shm_open + mmap` 共享页里的
`PTHREAD_PROCESS_SHARED | PTHREAD_MUTEX_ROBUST` 互斥锁。前任持锁死亡后，
接班的 `pthread_mutex_lock` 如实返回 `EOWNERDEAD`（锁已由接班线程持有），
接班调用 `pthread_mutex_consistent()` 恢复一致性，然后**对账指令台账**：

- 台账中存在 `queued/received` 的在途指令（场景 `exit-after-receive`）：
  说明指令已经在台架流水线里，台架会走完它（5→0）。接班**绝不补发**，
  只等待 `done_cv` / 轮询 `status` 直到编码器变为 0。
- 台账为空（场景 `exit-before-command`）：前任死于发令之前，台架一条没收到，
  接班才补发**恰好一条**“当前编码器槽 +1 mod 6”的指令。
- 正常交班：前任已发令并等到台架 `received` 后才解锁，接班取锁返回 0，
  直接跟随在途指令。

接班有两种应答风格，API 都支持：

- **wait（等到位再应答）**：`fwdiag new --mode wait` 阻塞到该指令 `done`，
  一次返回终态；
- **poll（先报转动中，稍后查询终态）**：`fwdiag new --mode poll` 取锁对账后
  立即返回 `reported_phase="rotating"`（编码器仍为 5），服务端后台轮询
  `fwdiag status`，客户端通过任务接口查询终态（轨迹可见
  `moving@…/槽5 → settled@…/槽0`）。

## 仓库结构

```
.
├── Dockerfile              # 多阶段: gcc 编译 ELF -> python:3.11-slim 运行 API
├── docker-compose.yml      # docker compose up --build (宿主 8000/8080)
├── Makefile                # make build / check / check-sampling / test / verify / run
├── run_server.py           # API 入口 (把 src/ 加入 path)
├── c/
│   └── fwdiag.c            # ELF 台架样例源码 (单文件多子命令, -pthread)
├── bin/
│   └── fwdiag              # 编译产物: 真实 Linux ELF x86-64 (make build 生成)
├── src/fwdiag/
│   ├── runner.py           # 交班试验编排: 拉起 init/bench/old/new/status 进程
│   ├── sampling.py         # 采光换片争用编排: 拉起 sample-* 进程
│   ├── jobs.py             # 异步 poll 任务管理器
│   ├── server.py           # 标准库 http.server JSON API + 多端口监听
│   └── static/index.html   # 中文可视化仪表盘
├── scripts/
│   ├── check_matrix.py     # 命令行三场景矩阵 (退出码即验收结果)
│   ├── check_sampling.py   # 采光换片争用规范三连
│   └── verify.sh           # 编译+矩阵+采光争用+测试+HTTP 端到端自检
├── tests/test_matrix.py    # 接班诊断集成测试 (真实拉起 ELF)
├── tests/test_sampling.py  # 采光换片争用集成测试 (真实拉起 ELF)
└── examples/curl.sh        # 全部 API 的 curl 示例
```

`fwdiag` 子命令：

| 子命令 | 角色 |
|---|---|
| `init --shm /fwdiag-<id> --start-slot 5 --slots 6` | 创建共享状态，初始化健壮锁与条件变量 |
| `bench --shm … --move-ms 700` | 滤片轮台架：收令→运动→到位更新编码器，走完所有已收指令 |
| `old --shm … --scenario normal\|exit-before-command\|exit-after-receive` | 前任驱动：取交班锁、发令、按场景干净交班或持锁退出 |
| `new --shm … --mode wait\|poll` | 接班驱动：实际取锁并记录返回值、EOWNERDEAD 恢复、对账决策 |
| `status --shm …` | 台架/锁/台账快照（单行 JSON） |
| `unlink --shm …` | 删除共享内存对象 |

采光换片争用 (独立 shm 布局, 原接口不受影响):

| 子命令 | 角色 |
|---|---|
| `sample-init --shm … --start-slot 5 --slots 6 --step-ms 200 --mode read-priority\|sealed --swap-at-ms 60 --limit-ms 400 --probe 0:320 --probe 120:300 …` | 创建采光争用共享页 (进程共享读写锁 + 条件变量) |
| `sample-bench --shm …` | 轮体: 收到换片令后按 `step-ms` 走一步并更新到位槽 |
| `sample-probe --shm … --probe-id N` | 探头: `arrive_ms` 到达, 整段曝光持读锁 |
| `sample-swap --shm …` | 换片驱动: `swap-at-ms` 请求, 写锁独占, `limit-ms` 时限 |
| `sample-start --shm …` | 全部进程 ready 后统一起跑并设置 t0 |
| `sample-status --shm …` | 争用快照 (逐路 PID/起止/槽号 + 换片结果) |

## 方式一：Docker Compose 启动诊断服务（推荐）

```bash
docker compose up --build
# 服务在容器内监听 8000 与 8080, 宿主映射同名端口
```

另一个终端执行一键验收：

```bash
curl -s http://localhost:8080/api/v1/acceptance | python3 -m json.tool
```

期望顶层 `"verdict": "PASS"`，`results` 三行分别为
`0 / 0 / 1`、`130 / 0 / 1`、`130 / 0 / 1`（取锁返回 / 终槽 / 实收）。

浏览器打开 <http://localhost:8080/> 可使用中文仪表盘：一键验收、创建异步任务、
轮询终态、查看原始 JSON。

宿主端口被占用时可覆盖：

```bash
FWDIA_HOST_PORT_8080=18080 FWDIA_HOST_PORT_8000=18000 docker compose up --build
curl -s http://localhost:18080/api/v1/acceptance
```

> 镜像内不依赖 pip：API 仅使用 Python 标准库；ELF 在 builder 阶段由 gcc 编译。
> 运行镜像为 `python:3.11-slim-bookworm`，与编译镜像同为 bookworm/glibc 2.36。

## 方式二：本地直接运行（需要 gcc + python3）

```bash
make build                 # 生成 bin/fwdiag (Linux ELF)
make check                 # 命令行跑规范三场景矩阵 (move_ms=250)
make test                  # 集成测试
make verify                # 以上全部 + 起 API 并做 HTTP 断言 (端口 18090)
make run                   # 启动 API, 默认监听 0.0.0.0:8000 和 8080
```

自定义监听：

```bash
python3 run_server.py --host 127.0.0.1 --port 18080
# 或 FWDIA_PORTS=18000,18080 python3 run_server.py
```

## API 一览

基址 `http://<host>:8080`（同时也监听 8000）。所有响应为 JSON。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/healthz` | 健康检查 |
| GET | `/api/v1/info` | 场景、锁常量、端点说明 |
| GET | `/api/v1/acceptance?start_slot=5&move_ms=600` | **一键规范三场景验收**，返回精简结论 + 完整 trials；全部通过 HTTP 200，否则 500 |
| GET/POST | `/api/v1/matrix` | 完整矩阵；参数 `start_slot, slots, move_ms, scenarios, answer_modes` |
| POST | `/api/v1/trials` | 单个试验：`{"scenario":"exit-after-receive","start_slot":5,"move_ms":600,"answer_mode":"wait"}` |
| POST | `/api/v1/jobs` | 创建异步 poll 任务（202，响应即含 rotating 首报） |
| GET | `/api/v1/jobs` | 最近任务列表 |
| GET | `/api/v1/jobs/<job_id>` | 查询任务（rotating/settled/failed + 轨迹） |
| POST | `/api/v1/jobs/<job_id>/wait` | 长等终态：`{"timeout_ms":10000}` |
| GET | `/` | 中文仪表盘 |

场景名同时接受别名与中文：`normal`/`正常交班`、
`exit-before-command`（别名 `dead-before-send`、`发令前退出`）、
`exit-after-receive`（别名 `dead-after-recv`、`收令后到位前退出`）。

### 验收响应关键字段（每个 trial）

```json
{
  "scenario": "exit-after-receive",
  "successor_lock_return": 130,
  "lock_return_name": "EOWNERDEAD",
  "eownerdead": true,
  "consistent_called": true,
  "successor_decision": "follow_existing_in_flight_command",
  "encoder_final_slot": 0,
  "bench_commands_received": 1,
  "command_log": [{"seq": 1, "from_slot": 5, "to_slot": 0, "state": "done"}],
  "checks": { "successor_lock_return_expected": true,
              "encoder_final_equals_target": true,
              "bench_received_exactly_one_command": true, ... },
  "passed": true
}
```

`/api/v1/acceptance` 的 `summary` 直接给出：

```json
{
  "canonical_lock_returns": {"normal": 0, "exit-before-command": 130, "exit-after-receive": 130},
  "canonical_final_slots":  {"normal": 0, "exit-before-command": 0, "exit-after-receive": 0},
  "canonical_bench_received": {"normal": 1, "exit-before-command": 1, "exit-after-receive": 1},
  "all_passed": true
}
```

### 异步 poll 示例

```bash
JID=$(curl -s -X POST localhost:8080/api/v1/jobs \
  -H 'Content-Type: application/json' \
  -d '{"scenario":"exit-after-receive","move_ms":600}' \
  | python3 -c 'import json,sys;print(json.load(sys.stdin)["job_id"])')

curl -s localhost:8080/api/v1/jobs/$JID          # 稍后查询
curl -s -X POST localhost:8080/api/v1/jobs/$JID/wait \
  -H 'Content-Type: application/json' -d '{"timeout_ms":10000}'
```

完整可运行示例见 [`examples/curl.sh`](examples/curl.sh)。

## 不经过 API，直接操作 ELF 台架

```bash
SHM=/fwdiag-demo
bin/fwdiag unlink --shm "$SHM"
bin/fwdiag init  --shm "$SHM" --start-slot 5 --slots 6
bin/fwdiag bench --shm "$SHM" --move-ms 500 &     # 台架常驻
bin/fwdiag old   --shm "$SHM" --scenario exit-after-receive
bin/fwdiag new   --shm "$SHM" --mode wait
bin/fwdiag status --shm "$SHM"
kill %1; bin/fwdiag unlink --shm "$SHM"
```

把 `--scenario` 换成 `normal` 或 `exit-before-command` 可复现另外两条路径；
把 `new --mode wait` 换成 `--mode poll` 可看到接班进程先输出
`"reported_phase":"rotating"` 并退出，随后用 `status` 轮询终态。

## 实现要点与可靠性

- **真实进程与真实锁**：`init/bench/old/new/status` 是独立 ELF 进程；
  交班锁位于共享内存，属性为 `PTHREAD_PROCESS_SHARED` + `PTHREAD_MUTEX_ROBUST`，
  异常场景前任用 `_exit(30/31)` 模拟驱动崩溃（不解锁），由内核 robust list
  机制让接班的取锁得到 `EOWNERDEAD`。
- **数据面与交班锁分离**：另有一把普通进程共享 `state` 互斥锁 + 三个
  进程共享条件变量（`cmd_cv/recv_cv/done_cv`）保护台账与轮体；锁序恒为
  `handover → state`，台架只取 `state`，无死锁环。
- **确定性时序**：编排器等待前任 `old-locked` 事件后才启动接班，因此接班的
  `pthread_mutex_lock` 会真实阻塞在锁上并在交班/死亡时刻返回；台架收令后
  广播 `recv_cv`，异常前任据此精确地在“收令后、到位前”退出。
- **每条试验独立 shm 名**（`/fwdiag-fw-<uuid>`），结束后回收进程组、
  关闭管道、`shm_unlink`，可并发/重复运行。
- **零第三方 Python 依赖**：仅用标准库 `http.server`、`subprocess`、
  `threading`、`mmap` 之外的 JSON 编排；Docker 构建只需 gcc 与 python 镜像。

## 故障排查

- `找不到 ELF 台架样例: .../bin/fwdiag`：先 `make build`；Docker 部署会在
  镜像构建阶段自动编译。
- 8000/8080 端口被占：用 `FWDIA_PORTS` 或 `--port` 改端口，compose 用
  `FWDIA_HOST_PORT_*` 改宿主映射。
- 容器内 `/dev/shm` 过小：compose 已设 `shm_size: "64m"`（单次试验仅约 1 KB）。
- 想快速跑自检：`make verify`（约数秒，move_ms 已调小）。

---

# 二、采光换片争用（新增，原接口照旧）

多路探头**同槽交错采光**会把换片拖住：若轮体到位槽只用一把读写锁守卫，
读优先 (PREFER_READER) 下不断到达的新探头可以持续插队，换片写者永远等不到锁，
直到时限报 `ETIMEDOUT`。服务新增采光换片争用 API，原有
`/api/v1/acceptance|matrix|trials|jobs` 的路径、参数与响应保持原样。

## 模型（真实进程 + 真实 POSIX 原语）

每路探头与换片各起**独立 Linux ELF 进程**（`bin/fwdiag sample-*`），
统一传起始槽，按毫秒设单步时长、各路到达与曝光、换片时刻与时限：

- **到位槽**由 `PTHREAD_PROCESS_SHARED` 读写锁 `wheel` 守卫：
  - 探头拿到**读锁**才允许开拍，整段曝光持读锁 → 同槽多路**并行曝光**；
  - 换片持**写锁**独占，转动中任何探头都进不来 → **转动中禁拍**；
  - 同一路的首尾两次读数都在同一把读锁内完成 → **首尾必为同一到位槽**。
- **读优先模式**（`--mode read-priority`，`PREFER_READER_NP`）：
  新探头不断插队，换片被拖到 `limit_ms` → **ETIMEDOUT 且不发令**，
  台架实收 0，始终停在原槽。
- **封口换片**（`--mode sealed`，内核 `PREFER_WRITER_NONRECURSIVE_NP` + 用户态闸门）：
  换片请求后到达的新探头**排队**（暂缓）；在途曝光照常收拍；换片到手后走一步，
  **新槽到位后**暂缓探头**并行开拍**。若封口下仍超时，则不发令，暂缓探头
  **立即回原槽**，与仍在途的曝光**并行**。
- 换片等待自请求时刻起算（`wait_ms`），到期即 `ETIMEDOUT`；
  重新检查一次内核写优先属性，仍拿不到锁才算超时。

## 规范验收（`GET /api/v1/sampling/acceptance`）

5 号起步、单步 200 ms、三路 0/120/340 ms 到达、曝光 320/300/240 ms、60 ms 换片：

| 场景 | 换片结果 | 终槽 | 实收 | 开拍时刻 (ms) | 说明 |
|---|---|---:|---:|---|---|
| 读优先，时限 400 | **ETIMEDOUT** | **5** | **0** | 0 / 120 / 340 | 三路全程在 5 号并行，换片饿死、不发令 |
| 封口，时限 400 | **OK** | **0** | **1** | 0 / 520 / 520 | 后两路在 0 号**重叠**开拍 |
| 封口，时限 120 | **ETIMEDOUT** | **5** | **0** | 0 / 180 / 340 | 次路在首路收拍 (320) **之前**于 5 号开拍 |

`make check-sampling` 输出同一张表；完整报告含逐路 `pid / start_ms / end_ms /
first_slot / last_slot`、重叠曝光对 `parallel_exposures` 与换片 `wait_ms`。

## 新增 API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/sampling/info` | 模式、参数与锁语义说明 |
| GET | `/api/v1/sampling/acceptance` | **规范三连验收**，返回结论 + 完整 trials |
| GET/POST | `/api/v1/sampling` | 单次采光换片试验（见下方参数） |
| GET/POST | `/api/v1/sampling/contention` | 按 `mode + limit_ms` 跑一组，返回换片/终槽/实收 |

请求参数（query 或 JSON body）：

```json
{
  "mode": "sealed",                 // sealed | read-priority (也接受 封口/读优先)
  "start_slot": 5, "slots": 6,
  "step_ms": 200,
  "probes": [[0, 320], [120, 300], [340, 240]],
  "swap_at_ms": 60,
  "limit_ms": 400
}
```

响应关键字段（每个 trial）：

```json
{
  "mode": "sealed", "start_slot": 5, "target_slot": 0,
  "probes": [
    {"probe_id": 0, "pid": 335, "arrive_ms": 0, "exposure_ms": 320,
     "start_ms": 0, "end_ms": 320, "first_slot": 5, "last_slot": 5,
     "same_slot": true, "deferred": false}
  ],
  "pids": {"bench": 333, "swap": 334, "probes": [335, 336, 337]},
  "swap": {"honor": true, "result": 0, "result_name": "OK",
           "req_ms": 60, "locked_ms": 320, "wait_ms": 260,
           "deferred_probes": 2, "aborted_probes": 0},
  "final_slot": 0, "bench_received": 1, "bench_completed": 1,
  "parallel_exposures": [{"probe_a": 2, "probe_b": 1, "overlap_ms": 240}],
  "checks": {"all_probes_first_equals_last_slot": true,
             "no_sampling_while_rotating": true,
             "sealed_post_swap_probes_overlap": true, "...": true},
  "passed": true
}
```

```bash
# 规范三连
curl -s http://localhost:8080/api/v1/sampling/acceptance | python3 -m json.tool
# 单次: 封口 + 400 ms 时限
curl -s -X POST http://localhost:8080/api/v1/sampling \
  -H 'Content-Type: application/json' \
  -d '{"mode":"sealed","start_slot":5,"step_ms":200,"swap_at_ms":60,"limit_ms":400}' \
  | python3 -m json.tool
# 读优先 -> 必然 ETIMEDOUT / 停 5 / 收 0
curl -s 'http://localhost:8080/api/v1/sampling/contention?mode=read-priority&limit_ms=400' \
  | python3 -m json.tool
```

## Docker Compose 启动

```bash
docker compose up --build
curl -s http://localhost:8080/api/v1/sampling/acceptance | python3 -m json.tool
# 期望 "verdict": "PASS"
```

镜像内不依赖 pip；ELF 在 builder 阶段编译。容器内 `/dev/shm` 由 compose 设为 64m，
单次采光试验约 2 KB。
