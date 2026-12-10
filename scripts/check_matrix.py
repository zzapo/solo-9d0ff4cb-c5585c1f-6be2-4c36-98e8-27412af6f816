#!/usr/bin/env python3
"""不启动 HTTP 服务, 直接跑规范三场景验收矩阵并打印结果表。

用法:
    python3 scripts/check_matrix.py [--start-slot 5] [--move-ms 250]
                                    [--modes wait,poll] [--json-out report.json]
退出码 0 = 全部验收通过; 否则 1。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fwdiag.runner import SCENARIO_ORDER, run_matrix  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="FW 接班诊断三场景矩阵自检")
    ap.add_argument("--start-slot", type=int, default=5)
    ap.add_argument("--slots", type=int, default=6)
    ap.add_argument("--move-ms", type=int, default=250)
    ap.add_argument("--scenarios", default=",".join(SCENARIO_ORDER))
    ap.add_argument("--modes", default="wait",
                    help="逗号分隔的回答模式: wait / poll")
    ap.add_argument("--json-out", default=None, help="把完整报告写入该 JSON 文件")
    args = ap.parse_args()

    scenarios = [s.strip() for s in args.scenarios.split(",") if s.strip()]
    modes = [m.strip() for m in args.modes.split(",") if m.strip()]

    print(f"== FW 接班诊断矩阵: start={args.start_slot} slots={args.slots} "
          f"move_ms={args.move_ms} modes={modes} ==")
    report = run_matrix(
        scenarios=tuple(scenarios),
        start_slot=args.start_slot,
        slots=args.slots,
        move_ms=args.move_ms,
        answer_modes=tuple(modes),
    )

    rows = report["acceptance"]["rows"]
    print()
    print(f"{'场景':<26}{'取锁返回':>10}{'期望':>8}{'终槽':>6}{'实收':>6}  判定")
    print("-" * 78)
    for row in rows:
        lock = f"{row['successor_lock_return']}({row['successor_lock_return_name']})"
        expected = str(row["expected_lock_return"])
        print(f"{row['title_zh']:<24}{lock:>12}{expected:>8}"
              f"{row['encoder_final_slot']:>6}{row['bench_commands_received']:>6}"
              f"  {'PASS' if row['passed'] else 'FAIL'}")
    print("-" * 78)
    s = report["summary"]
    print(f"lock_returns      = {s['canonical_lock_returns']}")
    print(f"final_slots       = {s['canonical_final_slots']}")
    print(f"bench_received    = {s['canonical_bench_received']}")
    print(f"all_passed        = {s['all_passed']} "
          f"({s['passed_trials']}/{s['total_trials']} 试验通过)")

    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                      encoding="utf-8")
        print(f"完整报告已写入 {out}")

    return 0 if report["acceptance"]["all_passed"] and s["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
