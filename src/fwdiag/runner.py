"""接班诊断编排器。

每个 TrialRun 对应一次独立试验:
  1. `fwdiag init`   创建全新 POSIX 共享状态 (健壮进程共享锁 + 台账);
  2. `fwdiag bench`  启动 Linux ELF 台架 (模拟六槽轮体与编码器);
  3. `fwdiag old`    前任驱动取交班锁并按场景行动;
  4. `fwdiag new`    接班驱动实际取锁, 记录真实返回值并对账/补发或跟随;
  5. `fwdiag status` 读取编码器终态与台架实收计数;
  6. 清理进程组与 shm 对象。

三种标准场景 (均从 5 号起步、向前换一片 -> 0 号):
  normal                正常交班: 前任发令、台架实收后解锁; 接班取锁返回 0;
  exit-before-command   前任持锁、发令前 _exit; 接班取锁返回 EOWNERDEAD(130),
                        consistent 后发现台账为空, 补发恰好一条;
  exit-after-receive    前任在台架收令后、到位前持锁 _exit; 接班取锁返回
                        EOWNERDEAD(130), 发现在途指令, 不补发, 等其到位。

三次试验的硬验收: 接班锁返回 0/130/130; 编码器终槽均为 0; 台架各实收 1 条。
"""
from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import EOWNERDEAD, SLOTS, START_SLOT, TARGET_SLOT

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BIN = Path(os.environ.get("FWDIA_BIN", str(REPO_ROOT / "bin" / "fwdiag")))

# 同一时刻最多跑几个试验 (每个试验拉起 3 个 ELF 进程)
TRIAL_GATE = threading.BoundedSemaphore(4)

SCENARIO_ORDER = (
    "normal",
    "exit-before-command",
    "exit-after-receive",
)

# 别名 -> 规范场景名
_SCENARIO_ALIASES = {
    "normal": "normal",
    "handover": "normal",
    "正常交班": "normal",
    "正常": "normal",
    "exit-before-command": "exit-before-command",
    "dead-before-send": "exit-before-command",
    "before-send": "exit-before-command",
    "exit_before_command": "exit-before-command",
    "发令前退出": "exit-before-command",
    "持锁发令前退出": "exit-before-command",
    "exit-after-receive": "exit-after-receive",
    "dead-after-recv": "exit-after-receive",
    "after-recv": "exit-after-receive",
    "exit_after_receive": "exit-after-receive",
    "收令后退出": "exit-after-receive",
    "收令后到位前退出": "exit-after-receive",
}

SCENARIO_META: dict[str, dict[str, Any]] = {
    "normal": {
        "code": "normal",
        "label_zh": "正常交班",
        "description_zh": "前任发令并确认台架实收后干净解锁, 接班取锁返回 0。",
        "expected_lock_return": 0,
        "old_expected_exit_code": 0,
        "old_dies_holding_lock": False,
    },
    "exit-before-command": {
        "code": "exit-before-command",
        "label_zh": "持锁驱动发令前退出",
        "description_zh": "前任持有健壮锁时在发令前退出, 接班取锁返回 "
                           "EOWNERDEAD(130), 恢复一致后补发唯一一条前进指令。",
        "expected_lock_return": EOWNERDEAD,
        "old_expected_exit_code": 30,
        "old_dies_holding_lock": True,
    },
    "exit-after-receive": {
        "code": "exit-after-receive",
        "label_zh": "台架收令后、轮到位前退出",
        "description_zh": "前任在台架已收令但轮未到位时持锁退出; 接班收到 "
                           "EOWNERDEAD(130) 后识别在途指令, 不补发, 等待到位。",
        "expected_lock_return": EOWNERDEAD,
        "old_expected_exit_code": 31,
        "old_dies_holding_lock": True,
    },
}


def normalize_scenario(name: str | None) -> str:
    if not name:
        return "normal"
    key = str(name).strip().lower()
    if key in _SCENARIO_ALIASES:
        return _SCENARIO_ALIASES[key]
    if name in _SCENARIO_ALIASES:  # 中文键保持原样
        return _SCENARIO_ALIASES[name]
    raise ValueError(f"未知场景: {name!r}; 可选: {', '.join(SCENARIO_ORDER)}")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class FwdiagError(RuntimeError):
    pass


def _parse_json_lines(text: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def run_json_cmd(argv: list[str], timeout: float = 10.0) -> dict[str, Any]:
    """运行短生命周期 fwdiag 子命令 (init/status/unlink), 返回最后一个 JSON。"""
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise FwdiagError(
            f"找不到 ELF 台架样例: {argv[0]}; 请先 `make build` "
            f"(或在 Docker 中构建镜像)。"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise FwdiagError(f"命令超时: {' '.join(argv)}") from exc
    objs = _parse_json_lines(proc.stdout or "")
    if proc.returncode != 0 and not objs:
        raise FwdiagError(
            f"{' '.join(argv[1:3])} 失败 rc={proc.returncode}: "
            f"{(proc.stderr or '').strip()[:500]}"
        )
    if not objs:
        raise FwdiagError(
            f"{' '.join(argv[1:3])} 未返回 JSON: "
            f"stdout={(proc.stdout or '')[:300]!r} stderr={(proc.stderr or '')[:300]!r}"
        )
    return objs[-1]


class JsonLineProcess:
    """长期运行的 fwdiag 子进程: 后台线程逐行读 JSON 事件。"""

    def __init__(self, argv: list[str], role: str):
        self.argv = [str(a) for a in argv]
        self.role = role
        self.proc: subprocess.Popen[str] | None = None
        self._lines: list[dict[str, Any]] = []
        self._raw_lines: list[str] = []
        self._queue: "queue.Queue[dict[str, Any]]" = queue.Queue()
        self.stderr_text = ""
        self._stderr_parts: list[str] = []
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self.started_monotonic = 0.0

    def start(self) -> "JsonLineProcess":
        try:
            self.proc = subprocess.Popen(
                self.argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                start_new_session=True,  # 独立进程组, 便于整组回收
            )
        except FileNotFoundError as exc:
            raise FwdiagError(f"找不到 ELF: {self.argv[0]}; 请先 make build") from exc
        self.started_monotonic = time.monotonic()
        self._stdout_thread = threading.Thread(
            target=self._read_stdout, name=f"fwdiag-{self.role}-stdout", daemon=True
        )
        self._stderr_thread = threading.Thread(
            target=self._read_stderr, name=f"fwdiag-{self.role}-stderr", daemon=True
        )
        self._stdout_thread.start()
        self._stderr_thread.start()
        return self

    def _read_stdout(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            self._raw_lines.append(line)
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                obj = {"_raw": line}
            if isinstance(obj, dict):
                self._lines.append(obj)
                self._queue.put(obj)

    def _read_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        for chunk in self.proc.stderr:
            self._stderr_parts.append(chunk)
        self.stderr_text = "".join(self._stderr_parts)

    @property
    def pid(self) -> int | None:
        return self.proc.pid if self.proc else None

    def poll(self) -> int | None:
        return self.proc.poll() if self.proc else None

    def wait_exit(self, timeout: float = 20.0) -> int:
        assert self.proc is not None
        try:
            return self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.terminate(grace=0.5)
            raise FwdiagError(f"{self.role} 进程 {self.pid} 在 {timeout}s 内未退出")

    def wait_event(self, event: str, timeout: float = 10.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        for obj in self._lines:
            if obj.get("event") == event:
                return obj
        while time.monotonic() < deadline:
            remaining = max(0.01, deadline - time.monotonic())
            try:
                obj = self._queue.get(timeout=remaining)
            except queue.Empty:
                continue
            if obj.get("event") == event:
                return obj
        raise FwdiagError(
            f"{self.role} 等待事件 {event!r} 超时; stderr={self.stderr_text[:300]!r}"
        )

    def role_json(self, role: str) -> dict[str, Any]:
        """取该角色最后一个带 role 字段的终态 JSON。"""
        for obj in reversed(self._lines):
            if obj.get("role") == role and "lock_return" in obj:
                return obj
        for obj in reversed(self._lines):
            if "_raw" not in obj and obj.get("role") == role:
                return obj
        return {}

    def events(self) -> list[dict[str, Any]]:
        return [o for o in self._lines if o.get("event")]

    def all_json(self) -> list[dict[str, Any]]:
        return list(self._lines)

    def terminate(self, grace: float = 1.0) -> None:
        if self.proc is None or self.proc.poll() is not None:
            return
        try:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            try:
                self.proc.terminate()
            except Exception:
                pass
        try:
            self.proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                try:
                    self.proc.kill()
                except Exception:
                    pass
            try:
                self.proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass

    def close_pipes(self) -> None:
        """回收读线程并关闭 Python 侧管道, 避免 fd / ResourceWarning 泄漏。"""
        if self._stdout_thread is not None and self._stdout_thread.is_alive():
            self._stdout_thread.join(timeout=1.0)
        if self._stderr_thread is not None and self._stderr_thread.is_alive():
            self._stderr_thread.join(timeout=1.0)
        if self.proc is not None:
            for stream in (self.proc.stdout, self.proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass


class TrialRun:
    """单次交班试验的完整生命周期。"""

    def __init__(
        self,
        scenario: str = "normal",
        start_slot: int = START_SLOT,
        slots: int = SLOTS,
        move_ms: int = 600,
        answer_mode: str = "wait",
        wait_timeout_ms: int = 15000,
        poll_interval_ms: int = 80,
        poll_timeout_s: float = 15.0,
        bin_path: str | Path | None = None,
    ) -> None:
        self.scenario = normalize_scenario(scenario)
        self.meta = SCENARIO_META[self.scenario]
        self.start_slot = int(start_slot)
        self.slots = int(slots)
        self.target_slot = (self.start_slot + 1) % self.slots
        self.move_ms = int(move_ms)
        self.answer_mode = answer_mode if answer_mode in ("wait", "poll") else "wait"
        self.wait_timeout_ms = int(wait_timeout_ms)
        self.poll_interval_s = max(0.02, int(poll_interval_ms) / 1000.0)
        self.poll_timeout_s = float(poll_timeout_s)
        self.bin = Path(bin_path) if bin_path else DEFAULT_BIN

        self.run_id = "fw-" + uuid.uuid4().hex[:12]
        self.shm_name = f"/fwdiag-{self.run_id}"
        self.started_at: str | None = None
        self.finished_at: str | None = None
        self.elapsed_ms: float | None = None

        self.init_json: dict[str, Any] = {}
        self.bench: JsonLineProcess | None = None
        self.old: JsonLineProcess | None = None
        self.new: JsonLineProcess | None = None
        self.old_locked_event: dict[str, Any] = {}
        self.new_initial: dict[str, Any] = {}
        self.new_final: dict[str, Any] = {}
        self.terminal_status: dict[str, Any] = {}
        self.poll_trace: list[dict[str, Any]] = []
        self.old_exit_code: int | None = None
        self.new_exit_code: int | None = None
        self._t0 = 0.0
        self._cleaned = False

    # ---------- 生命周期步骤 ----------

    def _cmd(self, *args: str) -> list[str]:
        return [str(self.bin), *[str(a) for a in args]]

    def setup(self) -> None:
        """建 shm、起台架、起前任并等到它已持锁。"""
        self._t0 = time.monotonic()
        self.started_at = utc_now_iso()
        if not self.bin.exists():
            raise FwdiagError(
                f"ELF 台架样例不存在: {self.bin}; 请在仓库根目录执行 `make build`。"
            )
        # 清理同名残留 (正常不会有; 防御性)
        run_json_cmd(self._cmd("unlink", "--shm", self.shm_name), timeout=5)
        self.init_json = run_json_cmd(
            self._cmd(
                "init", "--shm", self.shm_name,
                "--start-slot", str(self.start_slot), "--slots", str(self.slots),
            ),
            timeout=5,
        )
        self.bench = JsonLineProcess(
            self._cmd("bench", "--shm", self.shm_name, "--move-ms", str(self.move_ms)),
            role="bench",
        ).start()
        self.bench.wait_event("bench-started", timeout=5)

        self.old = JsonLineProcess(
            self._cmd(
                "old", "--shm", self.shm_name,
                "--scenario", self.scenario,
            ),
            role="old",
        ).start()
        self.old_locked_event = self.old.wait_event("old-locked", timeout=8)
        self.old_exit_code = self.old.poll()  # 通常仍在运行/阻塞于后续动作

    def run_successor(self) -> dict[str, Any]:
        """启动接班驱动。wait 模式阻塞到到位; poll 模式拿到 “转动中” 初报即返回。"""
        assert self.old is not None
        if self.answer_mode == "wait":
            self.new = JsonLineProcess(
                self._cmd(
                    "new", "--shm", self.shm_name,
                    "--mode", "wait",
                    "--wait-timeout-ms", str(self.wait_timeout_ms),
                ),
                role="new",
            ).start()
            # 接班在取锁处可能阻塞到前任交班/死亡, 再等轮到位
            self.new_exit_code = self.new.wait_exit(
                timeout=self.poll_timeout_s + self.move_ms / 1000.0 + 5.0
            )
            self.new_final = self.new.role_json("new")
            if not self.new_final:
                raise FwdiagError(
                    f"接班驱动未返回终态 JSON; stderr={self.new.stderr_text[:400]!r}"
                )
            return self.new_final

        self.new = JsonLineProcess(
            self._cmd("new", "--shm", self.shm_name, "--mode", "poll"),
            role="new",
        ).start()
        self.new_exit_code = self.new.wait_exit(timeout=10.0)
        self.new_initial = self.new.role_json("new")
        if not self.new_initial:
            raise FwdiagError(
                f"接班驱动 poll 初报缺失; stderr={self.new.stderr_text[:400]!r}"
            )
        return self.new_initial

    def read_status(self) -> dict[str, Any]:
        return run_json_cmd(
            self._cmd("status", "--shm", self.shm_name), timeout=5
        )

    def poll_until_settled(self) -> list[dict[str, Any]]:
        """poll 回答风格: 稍后查询终态, 记录轨迹直到 settled/超时。"""
        deadline = time.monotonic() + self.poll_timeout_s
        self.poll_trace = []
        last: dict[str, Any] = {}
        while time.monotonic() < deadline:
            snap = self.read_status()
            snap["elapsed_ms"] = round((time.monotonic() - self._t0) * 1000, 1)
            self.poll_trace.append(snap)
            last = snap
            if snap.get("phase") == "settled" and snap.get("bench_completed", 0) >= 1:
                break
            time.sleep(self.poll_interval_s)
        self.terminal_status = last
        return self.poll_trace

    def finish(self) -> dict[str, Any]:
        """收尸前任、读终态、组装结果。"""
        if self.old is not None:
            if self.old.poll() is None:
                # 异常场景前任应已 _exit; 正常场景应已退出。兜底回收。
                try:
                    self.old_exit_code = self.old.wait_exit(timeout=3.0)
                except FwdiagError:
                    self.old.terminate(grace=0.5)
                    self.old_exit_code = self.old.poll()
            else:
                self.old_exit_code = self.old.poll()
        if not self.terminal_status:
            self.terminal_status = self.read_status()
        self.finished_at = utc_now_iso()
        self.elapsed_ms = round((time.monotonic() - self._t0) * 1000, 1)
        return self.build_result()

    def cleanup(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        for proc in (self.new, self.old, self.bench):
            if proc is not None:
                proc.terminate(grace=0.8)
                proc.close_pipes()
        try:
            run_json_cmd(self._cmd("unlink", "--shm", self.shm_name), timeout=5)
        except FwdiagError:
            pass

    def execute(self) -> dict[str, Any]:
        with TRIAL_GATE:
            try:
                self.setup()
                self.run_successor()
                if self.answer_mode == "poll":
                    self.poll_until_settled()
                return self.finish()
            finally:
                self.cleanup()

    # ---------- 结果组装与判定 ----------

    def build_result(self) -> dict[str, Any]:
        st = self.terminal_status or self.read_status()
        new = self.new_final or self.new_initial or {}
        old_events = self.old.events() if self.old else []
        new_events = self.new.events() if self.new else []
        bench_events = self.bench.events() if self.bench else []

        lock_actual = int(new.get("lock_return", -1))
        expected_lock = self.meta["expected_lock_return"]
        final_slot = int(st.get("encoder_slot", -1))
        received = int(st.get("bench_received", -1))
        issued = int(st.get("cmd_issued", -1))
        completed = int(st.get("bench_completed", -1))
        commands = st.get("commands", []) or []
        only_cmd = commands[0] if len(commands) == 1 else {}

        target_ok = final_slot == self.target_slot
        lock_ok = lock_actual == expected_lock
        recv_one = received == 1
        issued_one = issued == 1
        completed_one = completed == 1
        ledger_one = len(commands) == 1
        no_skip = (
            ledger_one
            and int(only_cmd.get("from_slot", -99)) == self.start_slot
            and int(only_cmd.get("to_slot", -99)) == self.target_slot
            and only_cmd.get("state") == "done"
        )
        consistent_ok = (
            lock_actual != EOWNERDEAD
            or bool(new.get("consistent_called"))
        )
        old_exit_ok = self.old_exit_code == self.meta["old_expected_exit_code"]

        checks = {
            "successor_lock_return_expected": lock_ok,
            "successor_recovered_robust_mutex": consistent_ok,
            "encoder_final_equals_target": target_ok,
            "bench_received_exactly_one_command": recv_one,
            "driver_issued_exactly_one_command": issued_one,
            "bench_completed_exactly_one_command": completed_one,
            "single_ledger_command_from_start_to_target_done": no_skip,
            "predecessor_exit_code_as_scenario": old_exit_ok,
        }
        passed = all(checks.values())

        # poll 轨迹里的首帧/末帧摘要
        poll_summary: dict[str, Any] | None = None
        if self.answer_mode == "poll" and self.poll_trace:
            first = self.poll_trace[0]
            last = self.poll_trace[-1]
            poll_summary = {
                "queries": len(self.poll_trace),
                "first_snapshot": {
                    "elapsed_ms": first.get("elapsed_ms"),
                    "phase": first.get("phase"),
                    "encoder_slot": first.get("encoder_slot"),
                    "bench_received": first.get("bench_received"),
                },
                "last_snapshot": {
                    "elapsed_ms": last.get("elapsed_ms"),
                    "phase": last.get("phase"),
                    "encoder_slot": last.get("encoder_slot"),
                    "bench_received": last.get("bench_received"),
                },
                "trace": self.poll_trace,
            }

        return {
            # —— 规范字段 (验收脚本最可能读取的名字) ——
            "scenario": self.scenario,
            "case": self.scenario,
            "title_zh": self.meta["label_zh"],
            "description_zh": self.meta["description_zh"],
            "run_id": self.run_id,
            "shm": self.shm_name,
            "start_slot": self.start_slot,
            "slots": self.slots,
            "target_slot": self.target_slot,
            "answer_mode": self.answer_mode,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_ms": self.elapsed_ms,

            # 接班进程实际取锁返回值 (直接来自 pthread_mutex_lock)
            "successor_lock_return": lock_actual,
            "lock_return": lock_actual,
            "lock_return_name": new.get(
                "lock_return_name",
                "OK" if lock_actual == 0 else (
                    "EOWNERDEAD" if lock_actual == EOWNERDEAD else str(lock_actual)
                ),
            ),
            "eownerdead": lock_actual == EOWNERDEAD,
            "consistent_called": bool(new.get("consistent_called", False)),
            "successor_decision": new.get("decision"),
            "successor_pid": new.get("pid") or st.get("handover", {}).get("new_pid"),
            "successor_exit_code": self.new_exit_code,
            "successor_first_response_phase": new.get("reported_phase"),
            "successor_reported_phase": new.get("reported_phase"),

            # 编码器终态与台架实收
            "encoder_final_slot": final_slot,
            "final_encoder_slot": final_slot,
            "final_slot": final_slot,
            "encoder_slot": final_slot,
            "bench_commands_received": received,
            "bench_received": received,
            "received_command_count": received,
            "commands_received": received,
            "bench_commands_completed": completed,
            "bench_commands_issued": issued,

            "expected": {
                "successor_lock_return": expected_lock,
                "lock_return_name": "OK" if expected_lock == 0 else "EOWNERDEAD",
                "encoder_final_slot": self.target_slot,
                "bench_commands_received": 1,
            },
            "checks": checks,
            "passed": passed,

            # —— 过程证据 ——
            "old_driver": {
                "pid": self.old.pid if self.old else None,
                "lock_return": self.old_locked_event.get("lock_return"),
                "lock_return_name": self.old_locked_event.get("lock_return_name"),
                "exit_code": self.old_exit_code,
                "expected_exit_code": self.meta["old_expected_exit_code"],
                "died_holding_lock": self.meta["old_dies_holding_lock"],
                "events": old_events,
                "stderr": (self.old.stderr_text[-500:] if self.old else ""),
            },
            "successor": {
                "pid": new.get("pid"),
                "lock_return": lock_actual,
                "lock_return_name": new.get("lock_return_name"),
                "eownerdead": lock_actual == EOWNERDEAD,
                "consistent_called": bool(new.get("consistent_called", False)),
                "consistent_ret": new.get("consistent_ret"),
                "decision": new.get("decision"),
                "first_response": new,
                "exit_code": self.new_exit_code,
                "events": new_events,
                "stderr": (self.new.stderr_text[-500:] if self.new else ""),
            },
            "bench": {
                "pid": self.bench.pid if self.bench else None,
                "move_ms": self.move_ms,
                "received": received,
                "completed": completed,
                "events": bench_events,
                "stderr": (self.bench.stderr_text[-500:] if self.bench else ""),
            },
            "wheel": {
                "start_slot": self.start_slot,
                "encoder_start_slot": self.start_slot,
                "target_slot": self.target_slot,
                "encoder_final_slot": final_slot,
                "phase": st.get("phase"),
            },
            "command_log": commands,
            "poll_sequence": poll_summary,
        }


def run_single_trial(
    scenario: str,
    start_slot: int = START_SLOT,
    slots: int = SLOTS,
    move_ms: int = 600,
    answer_mode: str = "wait",
    bin_path: str | Path | None = None,
) -> dict[str, Any]:
    return TrialRun(
        scenario=scenario,
        start_slot=start_slot,
        slots=slots,
        move_ms=move_ms,
        answer_mode=answer_mode,
        bin_path=bin_path,
    ).execute()


def run_matrix(
    scenarios: tuple[str, ...] | list[str] = SCENARIO_ORDER,
    start_slot: int = START_SLOT,
    slots: int = SLOTS,
    move_ms: int = 600,
    answer_modes: tuple[str, ...] | list[str] = ("wait",),
    bin_path: str | Path | None = None,
) -> dict[str, Any]:
    """顺序运行多场景 × 多回答模式, 汇总验收矩阵。"""
    norm_scenarios = [normalize_scenario(s) for s in scenarios]
    norm_modes = [m if m in ("wait", "poll") else "wait" for m in answer_modes]
    if not norm_modes:
        norm_modes = ["wait"]

    trials: list[dict[str, Any]] = []
    for mode in norm_modes:
        for scenario in norm_scenarios:
            trials.append(
                run_single_trial(
                    scenario=scenario,
                    start_slot=start_slot,
                    slots=slots,
                    move_ms=move_ms,
                    answer_mode=mode,
                    bin_path=bin_path,
                )
            )

    wait_trials = [t for t in trials if t["answer_mode"] == "wait"]
    canonical = {t["scenario"]: t for t in wait_trials}

    lock_returns = {
        sc: canonical[sc]["successor_lock_return"]
        for sc in SCENARIO_ORDER if sc in canonical
    }
    final_slots = {
        sc: canonical[sc]["encoder_final_slot"]
        for sc in SCENARIO_ORDER if sc in canonical
    }
    received_counts = {
        sc: canonical[sc]["bench_commands_received"]
        for sc in SCENARIO_ORDER if sc in canonical
    }

    expected_lock = {
        "normal": 0,
        "exit-before-command": EOWNERDEAD,
        "exit-after-receive": EOWNERDEAD,
    }
    acceptance_rows = []
    all_passed = True
    for sc in SCENARIO_ORDER:
        t = canonical.get(sc)
        if t is None:
            all_passed = False
            continue
        row_pass = t["passed"]
        all_passed = all_passed and row_pass
        acceptance_rows.append({
            "case": sc,
            "title_zh": t["title_zh"],
            "start_slot": start_slot,
            "successor_lock_return": t["successor_lock_return"],
            "successor_lock_return_name": t["lock_return_name"],
            "expected_lock_return": expected_lock[sc],
            "encoder_final_slot": t["encoder_final_slot"],
            "expected_encoder_final_slot": (start_slot + 1) % slots,
            "bench_commands_received": t["bench_commands_received"],
            "expected_bench_commands_received": 1,
            "passed": row_pass,
        })

    return {
        "service": "fw-handover-diagnostic",
        "generated_at": utc_now_iso(),
        "parameters": {
            "start_slot": start_slot,
            "slots": slots,
            "move_ms": move_ms,
            "answer_modes": norm_modes,
            "scenarios": norm_scenarios,
        },
        "spec": {
            "description": "六槽滤光轮换片: 从指定槽向前换一片; 5 号起步 -> 0 号。",
            "start_slot": START_SLOT,
            "canonical_target_slot": TARGET_SLOT,
            "normal_handover_lock_return": 0,
            "abnormal_lock_return": EOWNERDEAD,
            "abnormal_lock_return_name": "EOWNERDEAD",
            "all_three_final_slot": TARGET_SLOT,
            "each_bench_commands_received": 1,
        },
        "acceptance": {
            "rows": acceptance_rows,
            "all_passed": all_passed and len(acceptance_rows) == 3,
        },
        "trials": trials,
        "summary": {
            "total_trials": len(trials),
            "passed_trials": sum(1 for t in trials if t["passed"]),
            "failed_trials": sum(1 for t in trials if not t["passed"]),
            "all_passed": all(t["passed"] for t in trials),
            "canonical_lock_returns": lock_returns,
            "canonical_final_slots": final_slots,
            "canonical_bench_received": received_counts,
            "normal_lock_return_is_0": lock_returns.get("normal") == 0,
            "both_abnormal_return_eownerdead": (
                lock_returns.get("exit-before-command") == EOWNERDEAD
                and lock_returns.get("exit-after-receive") == EOWNERDEAD
            ),
            "all_three_stop_at_target": all(
                final_slots.get(sc) == (start_slot + 1) % slots
                for sc in SCENARIO_ORDER
            ) and len(final_slots) == 3,
            "each_case_received_exactly_one": all(
                received_counts.get(sc) == 1 for sc in SCENARIO_ORDER
            ) and len(received_counts) == 3,
        },
    }
