#!/usr/bin/env bash
# 诊断 API curl 示例。默认地址 http://localhost:8080 (compose 同时映射 8000)。
set -euo pipefail
BASE="${BASE:-http://localhost:8080}"

echo "### 健康检查"
curl -s "$BASE/healthz" | python3 -m json.tool

echo "### 服务说明 / 场景清单"
curl -s "$BASE/api/v1/info" | python3 -m json.tool

echo "### 一键规范三场景验收 (5 号起步 -> 0 号)"
curl -s "$BASE/api/v1/acceptance?move_ms=500" | python3 -m json.tool

echo "### 完整矩阵 (wait + poll 两种回答风格, 6 个试验)"
curl -s -X POST "$BASE/api/v1/matrix" -H 'Content-Type: application/json' \
  -d '{"start_slot":5,"move_ms":500,"answer_modes":["wait","poll"]}' \
  | python3 -c 'import json,sys; r=json.load(sys.stdin); print(json.dumps(r["summary"], ensure_ascii=False, indent=2))'

echo "### 单个试验: 收令后到位前退出 (wait 等到位)"
curl -s -X POST "$BASE/api/v1/trials" -H 'Content-Type: application/json' \
  -d '{"scenario":"exit-after-receive","start_slot":5,"move_ms":600,"answer_mode":"wait"}' \
  | python3 -m json.tool

echo "### 异步任务: 先报转动中"
JOB=$(curl -s -X POST "$BASE/api/v1/jobs" -H 'Content-Type: application/json' \
  -d '{"scenario":"exit-before-command","start_slot":5,"move_ms":600}')
echo "$JOB" | python3 -m json.tool
JID=$(echo "$JOB" | python3 -c 'import json,sys; print(json.load(sys.stdin)["job_id"])')

echo "### 稍后查询终态"
curl -s "$BASE/api/v1/jobs/$JID" | python3 -m json.tool

echo "### 或长等终态"
curl -s -X POST "$BASE/api/v1/jobs/$JID/wait" -H 'Content-Type: application/json' \
  -d '{"timeout_ms":10000}' | python3 -m json.tool

echo "### 采光/换片争用规范三连 (读优先 400 / 封口 400 / 封口 120)"
curl -s "$BASE/api/v1/sampling/acceptance" \
  | python3 -c 'import json,sys; r=json.load(sys.stdin); print(json.dumps({"verdict":r["verdict"],"results":r["results"],"summary":r["summary"]}, ensure_ascii=False, indent=2))'

echo "### 单次采光试验: 封口 + 400 ms 时限 (应换到 0 号, 实收 1)"
curl -s -X POST "$BASE/api/v1/sampling" -H 'Content-Type: application/json' \
  -d '{"mode":"sealed","start_slot":5,"step_ms":200,"swap_at_ms":60,"limit_ms":400}' \
  | python3 -c 'import json,sys; t=json.load(sys.stdin)["trial"]; print(json.dumps({"mode":t["mode"],"swap":t["swap"],"final_slot":t["final_slot"],"bench_received":t["bench_received"],"probes":t["probes"],"parallel_exposures":t["parallel_exposures"]}, ensure_ascii=False, indent=2))'

echo "### 读优先争用: 400 ms 时限 (应 ETIMEDOUT, 停 5 号, 实收 0)"
curl -s "$BASE/api/v1/sampling/contention?mode=read-priority&limit_ms=400" \
  | python3 -c 'import json,sys; r=json.load(sys.stdin); print(json.dumps({k:r[k] for k in ("mode","limit_ms","swap_result","swap_honored","final_slot","bench_received","passed")}, ensure_ascii=False, indent=2))'
