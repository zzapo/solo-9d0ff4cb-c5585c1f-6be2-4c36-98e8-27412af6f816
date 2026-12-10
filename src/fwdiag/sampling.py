"""采光 / 换片争用诊断编排器。

每个 SamplingRun 拉起一组独立 Linux ELF 进程:
  sample-bench  轮体 (一步一槽, step_ms)
  sample-swap   换片驱动 (swap_at_ms 请求, 写锁, limit_ms 时限)
  sample-probe  探头 x N (各自 arrive_ms 到达, 整段曝光持读锁)

统一起跑: 全部进程登记 ready 后由 sample-start 设置 t0, 保证毫秒级时序。

与原有交班试验 (runner.TrialRun) 完全独立: 使用独立的 shm 布局与子命令,
原有 /api/v1/acceptance|matrix|trials|jobs 的语义与响应不变。
"""
from __future__ import annotations

import json
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Sequence

from . import SLOTS, START_SLOT, SWAP_ETIMEDOUT, SWAP_STEP_MS_DEFAULT
from .runner import DEFAULT_BIN, FwdiagError, JsonLineProcess, utc_now_iso

# 同一时刻最多跑几个采光试验 (每个试验拉起 N+2 个 ELF 进程)
SAMPLE_GATE = threading.BoundedSemaphore(4)

SWAP_MODES = ("read-priority", "sealed")
_MODE_ALIASES = {
    "read-priority": "read-priority",
    "reader-priority": "read-priority",
    "reader": "read-priority",
    "read_priority": "read-priority",
    "读优先": "read-priority",
    "sealed": "sealed",
    "seal": "sealed",
    "封口": "sealed",
    "封口换片": "sealed",
}

# 规范验收参数 (需求中的 5 号起步 / 单步 200 / 三路 0/120/340 / 拍 320/300/240)
CANONICAL_START_SLOT = 5
CANONICAL_STEP_MS = 200
CANONICAL_SWAP_AT_MS = 60
CANONICAL_LIMIT_MS = 400
CANONICAL_SHORT_LIMIT_MS = 120
CANONICAL_PROBES: tuple[tuple[int, int], ...] = ((0, 320), (120, 300), (340, 240))


def normalize_swap_mode(name: str | None) -> str:
    if not name:
        return "read-priority"
    key = str(name).strip().lower()
    if key in _MODE_ALIASES:
        return _MODE_ALIASES[key]
    if name in _MODE_ALIASES:
        return _MODE_ALIASES[name]
    raise ValueError(
        f"未知换片模式: {name!r}; 可选: {', '.join(SWAP_MODES)}"
    )


def normalize_probes(value: Any) -> list[tuple[int, int]]:
    """把 [(arrive, exposure), ...] / [[a,e],...] / "0:320,120:300" 归一。"""
    out: list[tuple[int, int]] = []
    if value is None or value == "":
        return out
    if isinstance(value, str):
        parts: list[Any] = [p.strip() for p in value.split(",") if p.strip()]
    elif isinstance(value, (list, tuple)):
        parts = list(value)
    else:
        raise ValueError("probes 必须是数组或 'arrive:exposure' 逗号串")
    for item in parts:
        if isinstance(item, dict):
            if "arrive_ms" not in item or "exposure_ms" not in item:
                raise ValueError("probe 对象需要 arrive_ms 与 exposure_ms")
            arrive = int(item["arrive_ms"])
            exposure = int(item["exposure_ms"])
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            arrive = int(item[0])
            exposure = int(item[1])
        elif isinstance(item, str) and ":" in item:
            a, _, e = item.partition(":")
            arrive = int(a)
            exposure = int(e)
        else:
            raise ValueError(f"无法解析 probe: {item!r}")
        if arrive < 0:
            raise ValueError(f"probe arrive_ms 必须 >= 0: {arrive}")
        if exposure < 1:
            raise ValueError(f"probe exposure_ms 必须 >= 1: {exposure}")
        out.append((arrive, exposure))
    if len(out) > 16:
        raise ValueError("probes 最多 16 路")
    return out


class SamplingRun:
    """单次采光/换片争用试验。"""

    def __init__(
        self,
        mode: str = "read-priority",
        start_slot: int = CANONICAL_START_SLOT,
        slots: int = SLOTS,
        step_ms: int = CANONICAL_STEP_MS,
        probes: Sequence[tuple[int, int]] = CANONICAL_PROBES,
        swap_at_ms: int = CANONICAL_SWAP_AT_MS,
        limit_ms: int = CANONICAL_LIMIT_MS,
        bin_path: str | Path | None = None,
        drain_slack_s: float = 2.5,
    ) -> None:
        self.mode = normalize_swap_mode(mode)
        self.sealed = self.mode == "sealed"
        self.start_slot = int(start_slot)
        self.slots = int(slots)
        self.step_ms = int(step_ms)
        self.probes = normalize_probes(list(probes))
        if not self.probes:
            raise ValueError("至少需要一路探头")
        self.swap_at_ms = int(swap_at_ms)
        self.limit_ms = int(limit_ms)
        self.target_slot = (self.start_slot + 1) % self.slots
        self.bin = Path(bin_path) if bin_path else DEFAULT_BIN
        self.drain_slack_s = float(drain_slack_s)

        self.run_id = "sw-" + uuid.uuid4().hex[:12]
        self.shm_name = f"/fwdiag-sample-{self.run_id}"
        self.started_at: str | None = None
        self.finished_at: str | None = None
        self.elapsed_ms: float | None = None

        self.init_json: dict[str, Any] = {}
        self.bench: JsonLineProcess | None = None
        self.swap: JsonLineProcess | None = None
        self.probe_procs: list[JsonLineProcess] = []
        self.status: dict[str, Any] = {}
        self.start_json: dict[str, Any] = {}
        self._t0 = 0.0
        self._cleaned = False

    # ---------- 生命周期 ----------

    def _cmd(self, *args: object) -> list[str]:
        return [str(self.bin), *[str(a) for a in args]]

    def _unlink(self) -> None:
        try:
            subprocess.run(
                self._cmd("unlink", "--shm", self.shm_name),
                capture_output=True, text=True, timeout=5, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    def setup(self) -> None:
        self._t0 = time.monotonic()
        self.started_at = utc_now_iso()
        if not self.bin.exists():
            raise FwdiagError(
                f"ELF 台架样例不存在: {self.bin}; 请在仓库根目录执行 `make build`。"
            )
        self._unlink()
        try:
            init = subprocess.run(
                self._cmd(
                    "sample-init", "--shm", self.shm_name,
                    "--start-slot", str(self.start_slot),
                    "--slots", str(self.slots),
                    "--step-ms", str(self.step_ms),
                    "--mode", self.mode,
                    "--swap-at-ms", str(self.swap_at_ms),
                    "--limit-ms", str(self.limit_ms),
                    *[
                        arg
                        for arrive, exposure in self.probes
                        for arg in ("--probe", f"{arrive}:{exposure}")
                    ],
                ),
                capture_output=True, text=True, timeout=5, check=False,
            )
        except FileNotFoundError as exc:
            raise FwdiagError(
                f"找不到 ELF 台架: {self.bin}; 请先 `make build`"
            ) from exc
        lines = [
            json.loads(line)
            for line in (init.stdout or "").splitlines()
            if line.strip().startswith("{")
        ]
        if init.returncode != 0 or not lines:
            raise FwdiagError(
                f"sample-init 失败 rc={init.returncode}: "
                f"{(init.stderr or '').strip()[:400]}"
            )
        self.init_json = lines[-1]

        self.bench = JsonLineProcess(
            self._cmd("sample-bench", "--shm", self.shm_name), role="bench"
        ).start()
        self.swap = JsonLineProcess(
            self._cmd("sample-swap", "--shm", self.shm_name), role="swap"
        ).start()
        self.probe_procs = [
            JsonLineProcess(
                self._cmd(
                    "sample-probe", "--shm", self.shm_name, "--probe-id", str(i)
                ),
                role=f"probe{i}",
            ).start()
            for i in range(len(self.probes))
        ]

        # 统一起跑: 等全部 ready 后设 t0 (t0 同时写回 shm)
        start = subprocess.run(
            self._cmd("sample-start", "--shm", self.shm_name),
            capture_output=True, text=True, timeout=10, check=False,
        )
        start_lines = [
            json.loads(line)
            for line in (start.stdout or "").splitlines()
            if line.strip().startswith("{")
        ]
        if start.returncode != 0 or not start_lines or not start_lines[-1].get("ok"):
            raise FwdiagError(
                f"sample-start 失败 rc={start.returncode}: "
                f"{(start.stdout or '').strip()[:300]} "
                f"{(start.stderr or '').strip()[:300]}"
            )
        self.start_json = start_lines[-1]

    def _max_horizon_ms(self) -> int:
        horizon = self.swap_at_ms + self.limit_ms
        for i, (arrive, exposure) in enumerate(self.probes):
            if self.sealed and arrive <= self.swap_at_ms:
                # 封口: 请求时刻前开拍的探头可能把换片拖到时限,
                # 之后再顺延一整段曝光
                horizon = max(horizon, arrive + exposure * 2 + self.limit_ms)
            else:
                horizon = max(horizon, arrive + exposure)
        return horizon

    def run(self) -> None:
        """等所有参与者退出 (带松弛上限), 再读终态快照。"""
        budget_ms = self._max_horizon_ms() + 2500 + int(self.drain_slack_s * 1000)
        deadline = time.monotonic() + budget_ms / 1000.0
        for proc in [self.bench, self.swap, *self.probe_procs]:
            if proc is None:
                continue
            remaining = max(0.1, deadline - time.monotonic())
            try:
                proc.wait_exit(timeout=remaining)
            except FwdiagError:
                proc.terminate(grace=0.5)
        self.status = self._read_status()

    def _read_status(self) -> dict[str, Any]:
        try:
            proc = subprocess.run(
                self._cmd("sample-status", "--shm", self.shm_name),
                capture_output=True, text=True, timeout=5, check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise FwdiagError(f"sample-status 失败: {exc}") from exc
        for line in reversed((proc.stdout or "").splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
        raise FwdiagError(
            f"sample-status 未返回 JSON: "
            f"{(proc.stdout or '')[:300]!r} {(proc.stderr or '')[:300]!r}"
        )

    def cleanup(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        for proc in [*self.probe_procs, self.swap, self.bench]:
            if proc is not None:
                proc.terminate(grace=0.5)
                proc.close_pipes()
        self._unlink()

    def execute(self) -> dict[str, Any]:
        with SAMPLE_GATE:
            try:
                self.setup()
                self.run()
                self.finished_at = utc_now_iso()
                self.elapsed_ms = round((time.monotonic() - self._t0) * 1000, 1)
                return self.build_result()
            finally:
                self.cleanup()

    # ---------- 结果组装 ----------

    def _probe_events(self, idx: int) -> dict[str, Any]:
        proc = self.probe_procs[idx]
        start: dict[str, Any] = {}
        end: dict[str, Any] = {}
        for obj in proc.all_json():
            event = obj.get("event")
            if event == "probe-start":
                start = obj
            elif event == "probe-final":
                end = obj
        return {"start": start, "final": end}

    def build_result(self) -> dict[str, Any]:
        st = self.status
        swap_st = st.get("swap", {}) or {}
        bench_st = st.get("bench", {}) or {}
        samples = st.get("samples", []) or []

        probe_rows: list[dict[str, Any]] = []
        status_probes = st.get("probes") or []
        for i, (arrive, exposure) in enumerate(self.probes):
            ev = self._probe_events(i)
            start_obj = ev["start"]
            final = ev["final"]
            begin = samples_for(samples, i, kind=0)
            end = samples_for(samples, i, kind=1)
            pst = status_probes[i] if i < len(status_probes) else {}
            start_ms = (
                start_obj.get("start_ms")
                if start_obj.get("start_ms") is not None
                else (begin["t_ms"] if begin else None)
            )
            end_ms = final.get("end_ms")
            if end_ms is None and end:
                end_ms = end["t_ms"]
            first_slot = final.get("first_slot")
            if first_slot is None and begin:
                first_slot = begin["slot"]
            last_slot = final.get("last_slot")
            if last_slot is None and end:
                last_slot = end["slot"]
            same = (
                first_slot is not None
                and last_slot is not None
                and first_slot == last_slot
            )
            probe_rows.append({
                "probe_id": i,
                "pid": final.get("pid") or pst.get("pid") or self.probe_procs[i].pid,
                "arrive_ms": arrive,
                "exposure_ms": exposure,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "actual_exposure_ms": (
                    (end_ms - start_ms)
                    if start_ms is not None and end_ms is not None else None
                ),
                "first_slot": first_slot,
                "last_slot": last_slot,
                "same_slot": same,
                "deferred": bool(final.get("deferred") or pst.get("deferred")),
            })

        received = int(bench_st.get("received", 0) or 0)
        completed = int(bench_st.get("completed", 0) or 0)
        final_slot = int(st.get("encoder_slot", -1))
        honor = bool(swap_st.get("honor"))
        result_code = int(swap_st.get("result", 0) or 0)
        timed_out = result_code == SWAP_ETIMEDOUT
        issued_ms = swap_st.get("issued_ms")
        start_slots = [row["first_slot"] for row in probe_rows
                       if row["start_ms"] is not None]

        overlap = overlapping_pairs(samples)
        opened = sum(1 for row in probe_rows if row["start_ms"] is not None)
        same_slot_count = sum(1 for row in probe_rows if row["same_slot"])

        checks = {
            "swap_result_expected": (
                timed_out if not honor else True
            ),
            "no_command_when_timed_out": (not timed_out) or (
                received == 0 and completed == 0
                and issued_ms in (0, None)
            ),
            "command_issued_when_honored": (not honor) or (
                received == 1 and completed == 1
                and st.get("target_slot") == self.target_slot
                and final_slot == self.target_slot
            ),
            "final_slot_expected": (
                final_slot == self.target_slot if honor
                else final_slot == self.start_slot
            ),
            "all_probes_blew": opened == len(self.probes),
            "all_probes_first_equals_last_slot": same_slot_count == len(self.probes),
            "no_sampling_while_rotating": not rotating_overlap(
                samples, probe_rows, int(bench_st.get("started_ms", 0) or 0),
                int(bench_st.get("done_ms", 0) or 0),
            ),
        }
        # 封口模式的额外检查
        if self.sealed and honor:
            checks["sealed_delayed_probes_start_after_new_slot"] = all(
                (row["start_ms"] is None)
                or (row["deferred"] and row["start_ms"] >= int(swap_st.get(
                    "released_ms", 0) or 0))
                or (not row["deferred"] and row["start_ms"] < self.swap_at_ms)
                for row in probe_rows
            )
            checks["sealed_post_swap_probes_overlap"] = (
                len(overlap) >= 1 if any(r["deferred"] for r in probe_rows) else True
            )
        if self.sealed and not honor:
            checks["sealed_resumed_probes_overlap_with_inflight"] = (
                stream_overlaps(samples)
            )
            checks["sealed_resumed_probes_back_on_original_slot"] = all(
                row["first_slot"] == self.start_slot
                for row in probe_rows if row["start_ms"] is not None
                and row["start_ms"] >= int(swap_st.get("released_ms", 0) or 0)
            )

        passed = all(checks.values())

        probes_summary = [
            {
                "probe_id": row["probe_id"],
                "pid": row["pid"],
                "arrive_ms": row["arrive_ms"],
                "exposure_ms": row["exposure_ms"],
                "start_ms": row["start_ms"],
                "end_ms": row["end_ms"],
                "first_slot": row["first_slot"],
                "last_slot": row["last_slot"],
            }
            for row in probe_rows
        ]

        return {
            "scenario": "sampling-swap-contention",
            "mode": self.mode,
            "sealed": self.sealed,
            "run_id": self.run_id,
            "shm": self.shm_name,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_ms": self.elapsed_ms,

            "start_slot": self.start_slot,
            "slots": self.slots,
            "step_ms": self.step_ms,
            "target_slot": self.target_slot,
            "swap_at_ms": self.swap_at_ms,
            "limit_ms": self.limit_ms,

            # —— 各路探头 PID / 开收拍时刻 / 首尾槽号 ——
            "probes": probe_rows,
            "probe_count": len(probe_rows),
            "pids": {
                "bench": bench_st.get("pid"),
                "swap": swap_st.get("pid"),
                "probes": [row["pid"] for row in probe_rows],
            },
            "probe_summary": probes_summary,
            "sample_stream": [
                {
                    "kind": s.get("kind"),
                    "kind_name": {0: "start", 1: "end", 2: "slot"}.get(
                        s.get("kind")),
                    "probe_id": s.get("probe_id"),
                    "slot": s.get("slot"),
                    "t_ms": s.get("t_ms"),
                }
                for s in samples
            ],
            "parallel_exposures": overlap,
            "start_slots_seen": start_slots,

            # —— 换片结果 / 终槽 / 实收数 ——
            "swap": {
                "mode": self.mode,
                "sealed": self.sealed,
                "honor": honor,
                "issued_command": honor,
                "result": result_code,
                "result_name": "OK" if result_code == 0 else (
                    "ETIMEDOUT" if timed_out else str(result_code)),
                "timed_out": timed_out,
                "req_ms": swap_st.get("req_ms"),
                "locked_ms": swap_st.get("locked_ms"),
                "released_ms": swap_st.get("released_ms"),
                "wait_ms": swap_st.get("wait_ms"),
                "limit_ms": self.limit_ms,
                "from_slot": self.start_slot,
                "to_slot": self.target_slot,
                "deferred_probes": int(swap_st.get("deferred_probes", 0) or 0),
                "aborted_probes": int(swap_st.get("aborted_probes", 0) or 0),
            },
            "swap_honored": honor,
            "swap_result": result_code,
            "swap_result_name": "OK" if result_code == 0 else (
                "ETIMEDOUT" if timed_out else str(result_code)),
            "swap_timed_out": timed_out,
            "final_slot": final_slot,
            "encoder_final_slot": final_slot,
            "bench_received": received,
            "bench_commands_received": received,
            "bench_completed": completed,
            "commands_received": received,
            "issued_command": honor,
            "bench": {
                "pid": bench_st.get("pid"),
                "received": received,
                "completed": completed,
                "started_ms": bench_st.get("started_ms"),
                "done_ms": bench_st.get("done_ms"),
                "step_ms": self.step_ms,
            },
            "checks": checks,
            "passed": passed,
            "status": st,
        }


# ---------- 采样流分析小工具 ----------

def samples_for(samples: list[dict[str, Any]], probe_id: int, kind: int
                ) -> dict[str, Any] | None:
    for s in samples:
        if s.get("probe_id") == probe_id and s.get("kind") == kind:
            return s
    return None


def _intervals(samples: list[dict[str, Any]]) -> list[tuple[int, int, int]]:
    """[(probe_id, start_ms, end_ms), ...], 跳过没有成对起止的。"""
    starts: dict[int, int] = {}
    out: list[tuple[int, int, int]] = []
    for s in samples:
        if s.get("kind") == 0 and s.get("t_ms") is not None:
            starts[s["probe_id"]] = int(s["t_ms"])
        elif s.get("kind") == 1 and s.get("t_ms") is not None:
            pid = s.get("probe_id")
            if pid in starts:
                out.append((pid, starts.pop(pid), int(s["t_ms"])))
    return out


def overlapping_pairs(samples: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """找出时间上真正重叠的曝光对 (同槽并行采光的证据)。"""
    spans = _intervals(samples)
    pairs: list[dict[str, Any]] = []
    for i in range(len(spans)):
        for j in range(i + 1, len(spans)):
            a = spans[i]
            b = spans[j]
            lo = max(a[1], b[1])
            hi = min(a[2], b[2])
            if hi > lo:
                pairs.append({
                    "probe_a": a[0],
                    "probe_b": b[0],
                    "overlap_ms": hi - lo,
                    "window_ms": [lo, hi],
                })
    return pairs


def stream_overlaps(samples: list[dict[str, Any]]) -> bool:
    return bool(overlapping_pairs(samples))


def rotating_overlap(samples: list[dict[str, Any]], probe_rows: list[dict[str, Any]],
                     move_start_ms: int, move_end_ms: int) -> bool:
    """换片转动区间 [move_start, move_end] 内是否有任何探头在曝光。"""
    if move_end_ms <= move_start_ms:
        return False
    for _, start, end in _intervals(samples):
        if start < move_end_ms and end > move_start_ms:
            return True
    return False


def run_sampling_trial(
    mode: str = "read-priority",
    start_slot: int = CANONICAL_START_SLOT,
    slots: int = SLOTS,
    step_ms: int = CANONICAL_STEP_MS,
    probes: Sequence[tuple[int, int]] = CANONICAL_PROBES,
    swap_at_ms: int = CANONICAL_SWAP_AT_MS,
    limit_ms: int = CANONICAL_LIMIT_MS,
    bin_path: str | Path | None = None,
) -> dict[str, Any]:
    return SamplingRun(
        mode=mode,
        start_slot=start_slot,
        slots=slots,
        step_ms=step_ms,
        probes=probes,
        swap_at_ms=swap_at_ms,
        limit_ms=limit_ms,
        bin_path=bin_path,
    ).execute()


def run_sampling_acceptance(
    bin_path: str | Path | None = None,
) -> dict[str, Any]:
    """规范三连: 读优先 400 / 封口 400 / 封口 120。

    期望:
      读优先 400: ETIMEDOUT, 全程停 5 号, 实收 0;
      封口   400: OK, 终槽 0, 实收 1, 后两路在 0 号重叠开拍;
      封口   120: ETIMEDOUT, 实收 0, 次路在首路收拍前已在 5 号开拍。
    """
    runs = [
        run_sampling_trial(
            mode="read-priority", limit_ms=CANONICAL_LIMIT_MS,
            bin_path=bin_path,
        ),
        run_sampling_trial(
            mode="sealed", limit_ms=CANONICAL_LIMIT_MS, bin_path=bin_path,
        ),
        run_sampling_trial(
            mode="sealed", limit_ms=CANONICAL_SHORT_LIMIT_MS,
            bin_path=bin_path,
        ),
    ]
    rp, sealed, short = runs

    case_rows = [
        {
            "case": "read-priority-limit400",
            "mode": "read-priority",
            "limit_ms": CANONICAL_LIMIT_MS,
            "swap_result_name": rp["swap_result_name"],
            "swap_honored": rp["swap_honored"],
            "final_slot": rp["final_slot"],
            "bench_received": rp["bench_received"],
            "passed": (
                rp["swap_timed_out"] and not rp["swap_honored"]
                and rp["final_slot"] == CANONICAL_START_SLOT
                and rp["bench_received"] == 0
                and all(p["same_slot"] for p in rp["probes"])
            ),
        },
        {
            "case": "sealed-limit400",
            "mode": "sealed",
            "limit_ms": CANONICAL_LIMIT_MS,
            "swap_result_name": sealed["swap_result_name"],
            "swap_honored": sealed["swap_honored"],
            "final_slot": sealed["final_slot"],
            "bench_received": sealed["bench_received"],
            "passed": (
                sealed["swap_result_name"] == "OK"
                and sealed["final_slot"] == sealed["target_slot"]
                and sealed["bench_received"] == 1
                and sealed["checks"].get(
                    "sealed_post_swap_probes_overlap", True)
                and all(p["same_slot"] for p in sealed["probes"])
            ),
        },
        {
            "case": "sealed-limit120",
            "mode": "sealed",
            "limit_ms": CANONICAL_SHORT_LIMIT_MS,
            "swap_result_name": short["swap_result_name"],
            "swap_honored": short["swap_honored"],
            "final_slot": short["final_slot"],
            "bench_received": short["bench_received"],
            "passed": (
                short["swap_timed_out"]
                and short["final_slot"] == CANONICAL_START_SLOT
                and short["bench_received"] == 0
                and short["checks"].get(
                    "sealed_resumed_probes_overlap_with_inflight", False)
                and all(p["same_slot"] for p in short["probes"])
            ),
        },
    ]

    details = []
    for run in runs:
        start = next(
            (row["start_ms"] for row in run["probes"] if row["start_ms"] is not None),
            None,
        )
        end = next(
            (row["end_ms"] for row in run["probes"] if row["end_ms"] is not None),
            None,
        )
        details.append({
            "mode": run["mode"],
            "limit_ms": run["limit_ms"],
            "swap_result_name": run["swap_result_name"],
            "swap_honored": run["swap_honored"],
            "final_slot": run["final_slot"],
            "bench_received": run["bench_received"],
            "probe_start_slots": [p["first_slot"] for p in run["probes"]],
            "probe_end_slots": [p["last_slot"] for p in run["probes"]],
            "probe_starts_ms": [p["start_ms"] for p in run["probes"]],
            "probe_ends_ms": [p["end_ms"] for p in run["probes"]],
            "overlap_pairs": run["parallel_exposures"],
            "first_start_ms": start,
            "first_end_ms": end,
        })

    return {
        "service": "fw-sampling-swap-contention",
        "generated_at": utc_now_iso(),
        "spec": {
            "start_slot": CANONICAL_START_SLOT,
            "step_ms": CANONICAL_STEP_MS,
            "swap_at_ms": CANONICAL_SWAP_AT_MS,
            "probes": [
                {"probe_id": i, "arrive_ms": a, "exposure_ms": e}
                for i, (a, e) in enumerate(CANONICAL_PROBES)
            ],
            "read_priority_limit_ms": CANONICAL_LIMIT_MS,
            "sealed_limit_ms": CANONICAL_LIMIT_MS,
            "sealed_short_limit_ms": CANONICAL_SHORT_LIMIT_MS,
        },
        "results": case_rows,
        "summary": {
            "all_passed": all(row["passed"] for row in case_rows),
            "read_priority_times_out": rp["swap_result_name"] == "ETIMEDOUT",
            "read_priority_stops_at_start": rp["final_slot"] == CANONICAL_START_SLOT,
            "read_priority_received_zero": rp["bench_received"] == 0,
            "sealed_ok": sealed["swap_result_name"] == "OK",
            "sealed_final_slot_zero": sealed["final_slot"] == sealed["target_slot"],
            "sealed_received_one": sealed["bench_received"] == 1,
            "sealed_post_swap_probes_overlap": any(
                pair["probe_a"] >= 1 and pair["probe_b"] >= 1
                for pair in sealed["parallel_exposures"]
            ),
            "sealed_short_times_out": short["swap_result_name"] == "ETIMEDOUT",
            "sealed_short_received_zero": short["bench_received"] == 0,
            "sealed_short_probe1_parallel_with_probe0": (
                bool(short["parallel_exposures"])
                and any(0 in (pair["probe_a"], pair["probe_b"])
                        and 1 in (pair["probe_a"], pair["probe_b"])
                        for pair in short["parallel_exposures"])
                and all(
                    (p["start_ms"] is None) or (p["start_ms"] >= 0)
                    for p in short["probes"]
                )
            ),
        },
        "details": details,
        "trials": runs,
    }
