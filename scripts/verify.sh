#!/usr/bin/env bash
# 一键端到端自检: 编译 ELF -> 三场景矩阵 -> 集成测试 -> 启动 API -> HTTP 验收
# 用法: bash scripts/verify.sh [端口]   (默认 18090)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PORT="${1:-${FWDIA_VERIFY_PORT:-18090}}"

echo "== [1/4] 编译 Linux ELF 台架 =="
make build

echo "== [2/4] 规范三场景矩阵 (5 号起步, move_ms=200) =="
python3 scripts/check_matrix.py --start-slot 5 --move-ms 200 \
  --json-out /tmp/fw_verify_matrix.json

echo "== [3/4] Python 集成测试 (真实拉起 ELF 进程) =="
PYTHONPATH="$ROOT/src" python3 -m unittest discover -s tests

echo "== [4/4] 启动诊断 API 并做 HTTP 验收 (127.0.0.1:$PORT) =="
PYTHONPATH="$ROOT/src" python3 run_server.py --host 127.0.0.1 --port "$PORT" \
  >/tmp/fw_verify_server.log 2>&1 &
SRV_PID=$!
cleanup() {
  kill "$SRV_PID" 2>/dev/null || true
  wait "$SRV_PID" 2>/dev/null || true
}
trap cleanup EXIT

for _ in $(seq 1 50); do
  if curl -sf "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then break; fi
  sleep 0.1
done

python3 - "$PORT" <<'PY'
import json
import sys
import urllib.request

port = sys.argv[1]
base = f"http://127.0.0.1:{port}"

def get(path, timeout=60):
    with urllib.request.urlopen(base + path, timeout=timeout) as r:
        return json.load(r)

def post(path, payload, timeout=20):
    req = urllib.request.Request(
        base + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)

# 1) 规范验收端点
acc = get("/api/v1/acceptance?move_ms=200")
assert acc["verdict"] == "PASS", acc
expect = {
    "normal": (0, 0, 1),
    "exit-before-command": (130, 0, 1),
    "exit-after-receive": (130, 0, 1),
}
for row in acc["results"]:
    got = (row["successor_lock_return"],
           row["encoder_final_slot"],
           row["bench_commands_received"])
    assert got == expect[row["case"]], (row["case"], got, expect[row["case"]])
print("[verify] /api/v1/acceptance 三场景断言通过:")
for row in acc["results"]:
    print(f"           {row['case']:<24} lock={row['successor_lock_return']:>3} "
          f"final={row['encoder_final_slot']} recv={row['bench_commands_received']}")

# 2) 异步 poll 任务: 创建即 rotating 首报, wait 到终态
created = post("/api/v1/jobs",
               {"scenario": "exit-after-receive", "start_slot": 5, "move_ms": 200})
job = created["job"]
assert job["status"] == "rotating", job["status"]
assert job["initial"]["lock_return"] == 130
assert job["initial"]["reported_phase"] == "rotating"
jid = job["job_id"]

waited = post(f"/api/v1/jobs/{jid}/wait", {"timeout_ms": 8000})
j = waited["job"]
r = j["result"]
assert j["status"] == "settled", j["status"]
assert (r["successor_lock_return"], r["encoder_final_slot"],
        r["bench_commands_received"]) == (130, 0, 1), r
print("[verify] 异步任务 poll -> wait 终态断言通过: "
      f"lock=130 final=0 recv=1 traces={len(j['poll_trace'])}")

# 3) 单试验 poll 模式 (发令前退出 -> 接班补发)
trial = post("/api/v1/trials",
             {"scenario": "exit-before-command", "move_ms": 120,
              "answer_mode": "poll"})["trial"]
assert trial["passed"] and trial["successor_lock_return"] == 130
assert trial["encoder_final_slot"] == 0 and trial["bench_commands_received"] == 1
assert trial["successor_decision"] == "recover_and_issue_single_advance"
print("[verify] /api/v1/trials poll 补发路径断言通过")

print("\nVERIFY OK: 编译 / 矩阵 / 测试 / HTTP API 全部通过")
PY

echo "== verify.sh 完成 =="
