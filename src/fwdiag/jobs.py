"""异步接班诊断任务。

POST /api/v1/jobs 会启动一个 answer_mode=poll 的 TrialRun:
接班进程取锁、对账后立即返回 “rotating” 初报; 后台线程随后轮询
`fwdiag status` 直到台架到位, 写入终态。客户端用 GET /api/v1/jobs/<id>
查询, 或用 POST .../wait 长等到终态。
"""
from __future__ import annotations

import threading
import uuid
from typing import Any

from .runner import (
    TRIAL_GATE,
    TrialRun,
    normalize_scenario,
    utc_now_iso,
)

JOB_STATES = ("starting", "rotating", "settled", "failed")


class Job:
    def __init__(self, job_id: str, scenario: str, start_slot: int,
                 slots: int, move_ms: int) -> None:
        self.id = job_id
        self.scenario = scenario
        self.start_slot = start_slot
        self.slots = slots
        self.move_ms = move_ms
        self.created_at = utc_now_iso()
        self.status = "starting"
        self.initial: dict[str, Any] | None = None
        self.result: dict[str, Any] | None = None
        self.trace: list[dict[str, Any]] = []
        self.error: str | None = None
        self.run_id: str | None = None
        self.trial: "TrialRun | None" = None
        self._done = threading.Event()
        self._rotating = threading.Event()
        self._lock = threading.Lock()

    def mark(self, **fields: Any) -> None:
        with self._lock:
            for k, v in fields.items():
                setattr(self, k, v)

    def wait_rotating(self, timeout: float) -> bool:
        return self._rotating.wait(timeout=timeout)

    def public(self) -> dict[str, Any]:
        with self._lock:
            # 轮询进行中时直接读 TrialRun 的实时轨迹
            trace = list(self.trace)
            if not trace and self.trial is not None:
                trace = list(self.trial.poll_trace)
            return {
                "job_id": self.id,
                "status": self.status,
                "scenario": self.scenario,
                "start_slot": self.start_slot,
                "slots": self.slots,
                "move_ms": self.move_ms,
                "created_at": self.created_at,
                "run_id": self.run_id,
                "initial": self.initial,
                "result": self.result,
                "poll_trace": trace,
                "error": self.error,
                "done": self._done.is_set(),
            }

    def wait_done(self, timeout: float) -> bool:
        return self._done.wait(timeout=timeout)

    def set_done(self) -> None:
        self._done.set()


class JobManager:
    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def create(
        self,
        scenario: str = "exit-after-receive",
        start_slot: int = 5,
        slots: int = 6,
        move_ms: int = 700,
    ) -> Job:
        scenario = normalize_scenario(scenario)
        job_id = "job-" + uuid.uuid4().hex[:12]
        job = Job(job_id, scenario, int(start_slot), int(slots), int(move_ms))
        with self._lock:
            self._jobs[job_id] = job
        thread = threading.Thread(
            target=self._worker, args=(job,), name=f"fw-job-{job_id}", daemon=True
        )
        thread.start()
        return job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            jobs = list(self._jobs.values())
        jobs.sort(key=lambda j: j.created_at, reverse=True)
        return [j.public() for j in jobs[:limit]]

    def _worker(self, job: Job) -> None:
        trial = TrialRun(
            scenario=job.scenario,
            start_slot=job.start_slot,
            slots=job.slots,
            move_ms=job.move_ms,
            answer_mode="poll",
        )
        job.mark(run_id=trial.run_id)
        job.trial = trial
        try:
            with TRIAL_GATE:
                trial.setup()
                initial = trial.run_successor()
                job.mark(initial=initial, status="rotating")
                job._rotating.set()
                trace = trial.poll_until_settled()
                job.mark(trace=trace)
                result = trial.finish()
                job.mark(result=result, status="settled")
        except Exception as exc:  # noqa: BLE001 - 任务内任何失败都要可见
            job.mark(status="failed", error=f"{type(exc).__name__}: {exc}")
            job._rotating.set()  # 唤醒等待首报的创建请求, 让其看到 failed
        finally:
            trial.cleanup()
            job.set_done()


# 进程级单例 (server 导入即用)
job_manager = JobManager()
