#!/usr/bin/env python3
"""不启动 HTTP 服务, 直接跑采光/换片争用规范三连并打印结果表。

用法:
    python3 scripts/check_sampling.py [--json-out report.json]
退出码 0 = 全部验收通过; 否则 1。

规范三连 (5 号起步, 单步 200, 三路 0/120/340 到达、曝光 320/300/240, 60 ms 换片):
  1. 读优先, 时限 400:  换片被新探头不断插队 => ETIMEDOUT, 不发令, 停 5 号, 实收 0;
  2. 封口,   时限 400:  在途收拍、新槽到位后并行开拍 => OK, 终槽 0, 实收 1;
  3. 封口,   时限 120:  换片仍超时 => ETIMEDOUT, 实收 0, 暂缓探头立即回原槽
                        并在首路收拍前并行开拍。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fwdiag.sampling import run_sampling_acceptance  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="采光/换片争用规范三连自检")
    ap.add_argument("--json-out", default=None, help="把完整报告写入该 JSON 文件")
    args = ap.parse_args()

    print("== 采光/换片争用: 5 号起步, 单步 200, 探 0/120/340 拍 320/300/240, "
          "60 ms 换片 ==")
    report = run_sampling_acceptance()

    print()
    print(f"{'场景':<26}{'换片结果':>12}{'终槽':>6}{'实收':>6}"
          f"{'开拍时刻':>22}  判定")
    print("-" * 92)
    results = {(r["mode"], r["limit_ms"]): r for r in report["results"]}
    for row in report["details"]:
        starts = ",".join(
            "—" if v is None else str(v) for v in row["probe_starts_ms"]
        )
        tag = f"{row['mode']}/{row['limit_ms']}ms"
        verdict = results[(row["mode"], row["limit_ms"])]["passed"]
        print(f"{tag:<26}{row['swap_result_name']:>12}"
              f"{row['final_slot']:>6}{row['bench_received']:>6}"
              f"{starts:>22}  {'PASS' if verdict else 'FAIL'}")
    print("-" * 92)
    for row in report["results"]:
        print(f"{row['case']:<32} "
              f"{'PASS' if row['passed'] else 'FAIL'}")
    s = report["summary"]
    print(f"all_passed = {s['all_passed']}")

    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        print(f"完整报告已写入 {out}")

    return 0 if s["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
