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
