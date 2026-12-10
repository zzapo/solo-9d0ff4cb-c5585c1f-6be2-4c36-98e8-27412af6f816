"""FW 接班诊断 JSON API (Python 标准库, 无第三方依赖)。

启动:
    python3 run_server.py                 # 默认 0.0.0.0:8000 + 8080
    FWDIA_PORTS=18080 python3 run_server.py
    python3 run_server.py --host 127.0.0.1 --port 18080

主要端点:
    GET  /healthz                         健康检查
    GET  /                               人工仪表盘 (单页 HTML)
    GET  /api/v1/info                    场景/锁语义/端点说明
    GET  /api/v1/acceptance              一键跑规范三场景并返回验收结论
    GET/POST /api/v1/matrix              完整矩阵 (可指定 scenarios/answer_modes)
    POST /api/v1/trials                  单个试验 (wait=等到位应答 / poll=查询式)
    POST /api/v1/jobs                    创建异步 poll 任务 (先报转动中)
    GET  /api/v1/jobs                    任务列表
    GET  /api/v1/jobs/<id>               查询任务终态
    POST /api/v1/jobs/<id>/wait          长等到终态
"""
from __future__ import annotations

import json
import os
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import EOWNERDEAD, SLOTS, START_SLOT, __version__
from .jobs import job_manager
from .runner import (
    SCENARIO_META,
    SCENARIO_ORDER,
    FwdiagError,
    normalize_scenario,
    run_matrix,
    run_single_trial,
    utc_now_iso,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
INDEX_HTML = STATIC_DIR / "index.html"

API_PREFIX = "/api/v1"


class ApiHandler(BaseHTTPRequestHandler):
    server_version = f"fw-handover-diag/{__version__}"
    protocol_version = "HTTP/1.1"

    # 静默默认访问日志, 改用简洁单行
    def log_message(self, fmt: str, *args: object) -> None:
        sys.stderr.write(
            f"[{utc_now_iso()}] {self.address_string()} {fmt % args}\n"
        )

    # ---------- 响应工具 ----------

    def _send_bytes(self, status: int, body: bytes, content_type: str,
                     extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, obj: object, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def send_html(self, html: str, status: int = 200) -> None:
        self._send_bytes(status, html.encode("utf-8"), "text/html; charset=utf-8")

    def send_error_json(self, status: int, message: str, **extra: object) -> None:
        payload = {"ok": False, "error": message, "status": status,
                   "timestamp": utc_now_iso()}
        payload.update(extra)
        self.send_json(payload, status=status)

    def read_json_body(self) -> dict[str, Any]:  # noqa: F821
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValueError(f"请求体不是合法 JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return data

    def query(self) -> dict[str, str]:
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        return {k: v[-1] for k, v in qs.items()}

    def merged_params(self) -> dict[str, Any]:
        """合并 query 与 JSON body (body 优先), 并做基础类型归一。"""
        params: dict[str, Any] = {}
        params.update(self.query())
        if self.command == "POST":
            try:
                params.update(self.read_json_body())
            except ValueError:
                raise
        return params

    @staticmethod
    def _as_int(params: dict[str, Any], key: str, default: int,
                lo: int | None = None, hi: int | None = None) -> int:
        if key not in params or params[key] in ("", None):
            return default
        try:
            val = int(params[key])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"参数 {key!r} 必须是整数, 得到 {params[key]!r}") from exc
        if lo is not None:
            val = max(lo, val)
        if hi is not None:
            val = min(hi, val)
        return val

    @staticmethod
    def _as_list(value: Any, default: list[str]) -> list[str]:
        if value is None or value == "":
            return list(default)
        if isinstance(value, list):
            return [str(v) for v in value if str(v).strip()]
        return [part.strip() for part in str(value).split(",") if part.strip()]

    # ---------- 路由 ----------

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._send_bytes(204, b"", "text/plain")

    def do_HEAD(self) -> None:  # noqa: N802
        if urlparse(self.path).path in ("/healthz", "/"):
            self._send_bytes(200, b"", "application/json")
        else:
            self.send_error_json(404, "not found")

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            if path == "/healthz":
                return self.handle_health()
            if path == "/" or path == "/index.html":
                return self.handle_index()
            if path in (f"{API_PREFIX}/info", "/api/info"):
                return self.handle_info()
            if path in (f"{API_PREFIX}/acceptance", "/api/acceptance",
                        "/api/diagnose/acceptance"):
                return self.handle_acceptance()
            if path in (f"{API_PREFIX}/matrix", "/api/matrix",
                        "/api/diagnose/matrix", "/api/diagnose"):
                return self.handle_matrix(method)
            if path in (f"{API_PREFIX}/trials", "/api/trials"):
                if method != "POST":
                    return self.send_error_json(405, "Use POST /api/v1/trials")
                return self.handle_single_trial()
            if path in (f"{API_PREFIX}/jobs", "/api/jobs"):
                return self.handle_jobs_collection(method)
            if path.startswith(f"{API_PREFIX}/jobs/") or path.startswith("/api/jobs/"):
                return self.handle_job_item(path, method)
            return self.send_error_json(404, f"未知路径: {path}")
        except ValueError as exc:
            return self.send_error_json(400, str(exc))
        except FwdiagError as exc:
            return self.send_error_json(500, str(exc))
        except Exception as exc:  # noqa: BLE001 -  API 边界统一兜底
            sys.stderr.write(f"[fwdiag] unhandled: {type(exc).__name__}: {exc}\n")
            return self.send_error_json(500, f"内部错误: {type(exc).__name__}: {exc}")

    # ---------- 端点实现 ----------

    def handle_health(self) -> None:
        self.send_json({
            "ok": True,
            "status": "ok",
            "service": "fw-handover-diagnostic",
            "version": __version__,
            "timestamp": utc_now_iso(),
            "lock_constants": {"EOWNERDEAD": EOWNERDEAD},
        })

    def handle_index(self) -> None:
        try:
            html = INDEX_HTML.read_text(encoding="utf-8")
        except OSError:
            html = "<h1>fw-handover-diagnostic</h1><p>static/index.html missing</p>"
        self.send_html(html)

    def handle_info(self) -> None:
        self.send_json({
            "service": "fw-handover-diagnostic",
            "description_zh": (
                "六槽滤光轮换片接班诊断: 两任驱动通过 POSIX 进程共享健壮互斥锁"
                " (PTHREAD_PROCESS_SHARED + PTHREAD_MUTEX_ROBUST) 交班; "
                "真实拉起 Linux ELF 台架 bin/fwdiag, 记录接班进程 "
                "pthread_mutex_lock 的实际返回值、编码器终槽与台架实收指令数。"
            ),
            "constants": {
                "slots": SLOTS,
                "default_start_slot": START_SLOT,
                "canonical_target_slot": (START_SLOT + 1) % SLOTS,
                "EOWNERDEAD": EOWNERDEAD,
                "robust_mutex": "PTHREAD_PROCESS_SHARED|PTHREAD_MUTEX_ROBUST",
            },
            "scenarios": [
                {
                    "id": sc,
                    "label_zh": SCENARIO_META[sc]["label_zh"],
                    "description_zh": SCENARIO_META[sc]["description_zh"],
                    "expected_successor_lock_return":
                        SCENARIO_META[sc]["expected_lock_return"],
                    "expected_final_slot_from_5": 0,
                    "expected_bench_received": 1,
                }
                for sc in SCENARIO_ORDER
            ],
            "answer_modes": {
                "wait": "接班驱动等轮到位后再应答 (同步终态)。",
                "poll": "接班驱动先报 rotating, 客户端稍后查询终态 (异步任务)。",
            },
            "endpoints": [
                {"method": "GET", "path": "/healthz"},
                {"method": "GET", "path": "/api/v1/info"},
                {"method": "GET", "path": "/api/v1/acceptance",
                 "note": "一键规范三场景验收 (5 号起步)"},
                {"method": "GET|POST", "path": "/api/v1/matrix",
                 "params": "start_slot, slots, move_ms, scenarios(逗号分隔), "
                           "answer_modes(逗号分隔: wait/poll)"},
                {"method": "POST", "path": "/api/v1/trials",
                 "body": '{"scenario":"exit-after-receive","start_slot":5,'
                         '"move_ms":600,"answer_mode":"wait|poll"}'},
                {"method": "POST", "path": "/api/v1/jobs",
                 "body": '{"scenario":"exit-after-receive","start_slot":5,'
                         '"move_ms":700}'},
                {"method": "GET", "path": "/api/v1/jobs"},
                {"method": "GET", "path": "/api/v1/jobs/<job_id>"},
                {"method": "POST", "path": "/api/v1/jobs/<job_id>/wait",
                 "body": '{"timeout_ms":10000}'},
            ],
        })

    def handle_acceptance(self) -> None:
        params = self.query()
        start_slot = self._as_int(params, "start_slot", START_SLOT, 0, 127)
        slots = self._as_int(params, "slots", SLOTS, 2, 128)
        move_ms = self._as_int(params, "move_ms", 600, 20, 60000)
        report = run_matrix(
            scenarios=SCENARIO_ORDER,
            start_slot=start_slot,
            slots=slots,
            move_ms=move_ms,
            answer_modes=("wait",),
        )
        # 精简成验收结论形态, 同时保留完整 trials 供深入查看
        self.send_json({
            "ok": report["acceptance"]["all_passed"],
            "verdict": "PASS" if report["acceptance"]["all_passed"] else "FAIL",
            "generated_at": report["generated_at"],
            "start_slot": start_slot,
            "slots": slots,
            "target_slot": (start_slot + 1) % slots,
            "results": report["acceptance"]["rows"],
            "summary": report["summary"],
            "trials": report["trials"],
        }, status=200 if report["acceptance"]["all_passed"] else 500)

    def handle_matrix(self, method: str) -> None:
        params = self.merged_params()
        start_slot = self._as_int(params, "start_slot", START_SLOT, 0, 127)
        slots = self._as_int(params, "slots", SLOTS, 2, 128)
        move_ms = self._as_int(params, "move_ms", 600, 20, 60000)
        scenarios = self._as_list(
            params.get("scenarios"), list(SCENARIO_ORDER)
        )
        answer_modes = self._as_list(params.get("answer_modes"), ["wait"])
        # 校验场景名 (normalize 会抛 ValueError -> 400)
        scenarios = [normalize_scenario(s) for s in scenarios]
        answer_modes = [m if m in ("wait", "poll") else "wait" for m in answer_modes]
        report = run_matrix(
            scenarios=tuple(scenarios),
            start_slot=start_slot,
            slots=slots,
            move_ms=move_ms,
            answer_modes=tuple(answer_modes),
        )
        self.send_json(report, status=200 if report["summary"]["all_passed"] else 500)

    def handle_single_trial(self) -> None:
        params = self.merged_params()
        scenario = normalize_scenario(
            params.get("scenario") or params.get("case") or "normal"
        )
        start_slot = self._as_int(params, "start_slot", START_SLOT, 0, 127)
        slots = self._as_int(params, "slots", SLOTS, 2, 128)
        move_ms = self._as_int(params, "move_ms", 600, 20, 60000)
        answer_mode = params.get("answer_mode") or params.get("mode") or "wait"
        if answer_mode not in ("wait", "poll"):
            raise ValueError("answer_mode 必须是 wait 或 poll")
        trial = run_single_trial(
            scenario=scenario,
            start_slot=start_slot,
            slots=slots,
            move_ms=move_ms,
            answer_mode=answer_mode,
        )
        self.send_json({"ok": trial["passed"], "trial": trial},
                       status=200 if trial["passed"] else 500)

    def handle_jobs_collection(self, method: str) -> None:
        if method == "GET":
            return self.send_json({
                "ok": True,
                "jobs": job_manager.list_jobs(limit=50),
            })
        # POST 创建
        params = self.merged_params()
        scenario = normalize_scenario(
            params.get("scenario") or params.get("case") or "exit-after-receive"
        )
        start_slot = self._as_int(params, "start_slot", START_SLOT, 0, 127)
        slots = self._as_int(params, "slots", SLOTS, 2, 128)
        move_ms = self._as_int(params, "move_ms", 700, 20, 60000)
        job = job_manager.create(
            scenario=scenario, start_slot=start_slot, slots=slots, move_ms=move_ms
        )
        # 等接班驱动的 “转动中” 首报就绪 (或快速失败), 让创建响应即含初态
        job.wait_rotating(timeout=8.0)
        snap = job.public()
        self.send_json({
            "ok": snap["status"] != "failed",
            "job_id": job.id,
            "status": snap["status"],
            "poll_url": f"{API_PREFIX}/jobs/{job.id}",
            "wait_url": f"{API_PREFIX}/jobs/{job.id}/wait",
            "initial": snap["initial"],
            "job": snap,
        }, status=202)

    def handle_job_item(self, path: str, method: str) -> None:
        # path 形如 /api/v1/jobs/<job_id> 或 /api/v1/jobs/<job_id>/wait
        # (也兼容无版本号别名 /api/jobs/...)
        for prefix in (f"{API_PREFIX}/jobs/", "/api/jobs/"):
            if path.startswith(prefix):
                tail = path[len(prefix):]
                break
        else:
            tail = ""
        segs = [p for p in tail.split("/") if p]
        if not segs:
            return self.send_error_json(404, f"未知任务路径: {path}")
        job_id = segs[0]
        action = segs[1] if len(segs) > 1 else None

        job = job_manager.get(job_id)
        if job is None:
            return self.send_error_json(404, f"任务不存在: {job_id}")

        if action == "wait":
            if len(segs) > 2 or method not in ("GET", "POST"):
                return self.send_error_json(404, f"未知任务路径: {path}")
            params = self.merged_params() if method == "POST" else self.query()
            timeout_ms = self._as_int(params, "timeout_ms", 10000, 0, 60000)
            waited = job.wait_done(timeout=timeout_ms / 1000.0)
            snap = job.public()
            snap["waited_for_terminal"] = waited
            return self.send_json({"ok": True, "job": snap})

        if action is None:
            return self.send_json({"ok": True, "job": job.public()})

        return self.send_error_json(404, f"未知任务路径: {path}")


def parse_port_list(value: str | None) -> list[int]:
    if not value:
        return [8000, 8080]
    ports: list[int] = []
    for part in str(value).split(","):
        part = part.strip()
        if not part:
            continue
        port = int(part)
        if not (1 <= port <= 65535):
            raise ValueError(f"非法端口: {port}")
        if port not in ports:
            ports.append(port)
    return ports or [8000, 8080]


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="FW 六槽滤光轮换片接班诊断 API")
    parser.add_argument("--host", default=None, help="监听地址 (默认取 FWDIA_HOST "
                                                     "或 0.0.0.0)")
    parser.add_argument("--port", type=int, default=None,
                        help="只监听单个端口 (默认监听 FWDIA_PORTS 或 8000,8080)")
    parser.add_argument("--ports", default=None,
                        help="逗号分隔端口列表 (覆盖 --port / FWDIA_PORTS)")
    args = parser.parse_args(argv)

    host = args.host or os.environ.get("FWDIA_HOST", "0.0.0.0")
    if args.port is not None:
        ports = [args.port]
    elif args.ports:
        ports = parse_port_list(args.ports)
    else:
        ports = parse_port_list(os.environ.get("FWDIA_PORTS"))

    httpds: list[ThreadingHTTPServer] = []
    serve_threads: list[threading.Thread] = []
    for port in ports:
        httpd = ThreadingHTTPServer((host, port), ApiHandler)
        httpd.daemon_threads = True
        thread = threading.Thread(
            target=httpd.serve_forever, name=f"fwdiag-http-{port}", daemon=True
        )
        thread.start()
        httpds.append(httpd)
        serve_threads.append(thread)
        print(f"[fwdiag] 诊断 API 监听 http://{host}:{port}  "
              f"(健康检查 /healthz, 验收 /api/v1/acceptance)", flush=True)

    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: object) -> None:
        print(f"[fwdiag] 收到信号 {signum}, 正在停止...", flush=True)
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    try:
        stop_event.wait()
    except KeyboardInterrupt:
        pass
    finally:
        for httpd in httpds:
            threading.Thread(target=httpd.shutdown, daemon=True).start()
        for httpd in httpds:
            httpd.server_close()
    print("[fwdiag] 已停止", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
