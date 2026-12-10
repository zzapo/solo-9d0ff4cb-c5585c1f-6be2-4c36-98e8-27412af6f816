"""采光 / 换片争用诊断的集成测试: 真实拉起 sample-* ELF 进程。

运行: make test  或  PYTHONPATH=src python3 -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fwdiag.sampling import (  # noqa: E402
    CANONICAL_PROBES,
    run_sampling_acceptance,
    run_sampling_trial,
)


class CanonicalSamplingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.report = run_sampling_acceptance()

    def test_three_canonical_cases_pass(self) -> None:
        self.assertTrue(self.report["summary"]["all_passed"])
        self.assertEqual(
            [(row["mode"], row["limit_ms"], row["swap_result_name"])
             for row in self.report["results"]],
            [("read-priority", 400, "ETIMEDOUT"),
             ("sealed", 400, "OK"),
             ("sealed", 120, "ETIMEDOUT")],
        )

    def test_read_priority_is_starved_to_timeout(self) -> None:
        rp = self.report["trials"][0]
        self.assertTrue(rp["swap_timed_out"])
        self.assertFalse(rp["swap_honored"])
        self.assertEqual(rp["swap_result"], 110)
        self.assertEqual(rp["final_slot"], 5)
        self.assertEqual(rp["bench_received"], 0)
        self.assertEqual(rp["bench_completed"], 0)
        # 三路都开了拍, 且每路首尾都在 5 号
        for probe in rp["probes"]:
            self.assertIsNotNone(probe["start_ms"])
            self.assertEqual(probe["first_slot"], 5)
            self.assertEqual(probe["last_slot"], 5)
            self.assertTrue(probe["same_slot"])
            self.assertIsNotNone(probe["pid"])
        # 同槽并行采光: 至少一对曝光真正重叠
        self.assertGreaterEqual(len(rp["parallel_exposures"]), 1)

    def test_sealed_swaps_and_parallel_resumes(self) -> None:
        sealed = self.report["trials"][1]
        self.assertEqual(sealed["swap_result_name"], "OK")
        self.assertTrue(sealed["swap_honored"])
        self.assertEqual(sealed["final_slot"], 0)
        self.assertEqual(sealed["bench_received"], 1)
        self.assertEqual(sealed["bench_completed"], 1)
        # 三路均开收拍且首尾同槽
        for probe in sealed["probes"]:
            self.assertIsNotNone(probe["start_ms"])
            self.assertIsNotNone(probe["end_ms"])
            self.assertTrue(probe["same_slot"])
        # 首路在 5 号; 后两路在 0 号重叠开拍
        self.assertEqual(sealed["probes"][0]["first_slot"], 5)
        self.assertEqual(sealed["probes"][1]["first_slot"], 0)
        self.assertEqual(sealed["probes"][2]["first_slot"], 0)
        self.assertEqual(sealed["probes"][1]["start_ms"],
                         sealed["probes"][2]["start_ms"])
        self.assertTrue(sealed["checks"]["sealed_post_swap_probes_overlap"])
        # 转动中禁拍: 换片区间 [320, 522] 内没有任何曝光
        move_start = sealed["bench"]["started_ms"]
        move_end = sealed["bench"]["done_ms"]
        for probe in sealed["probes"]:
            if probe["start_ms"] is None:
                continue
            self.assertFalse(
                probe["start_ms"] < move_end and probe["end_ms"] > move_start,
                msg=f"probe {probe['probe_id']} overlaps rotation",
            )

    def test_sealed_short_limit_times_out_and_resumes_on_original_slot(
            self) -> None:
        short = self.report["trials"][2]
        self.assertTrue(short["swap_timed_out"])
        self.assertEqual(short["final_slot"], 5)
        self.assertEqual(short["bench_received"], 0)
        # 次路 (probe 1) 在首路 (probe 0) 收拍前已在 5 号开拍
        p0, p1 = short["probes"][0], short["probes"][1]
        self.assertEqual(p1["first_slot"], 5)
        self.assertEqual(p1["last_slot"], 5)
        self.assertLess(p1["start_ms"], p0["end_ms"])
        self.assertGreater(p1["end_ms"], p0["start_ms"])
        # 暂缓探头与仍在途的曝光并行
        pairs = short["parallel_exposures"]
        self.assertTrue(any(
            {p["probe_a"], p["probe_b"]} == {0, 1} for p in pairs
        ), pairs)

    def test_evidence_fields_present(self) -> None:
        for trial in self.report["trials"]:
            self.assertIn("pids", trial)
            self.assertIsNotNone(trial["pids"]["bench"])
            self.assertIsNotNone(trial["pids"]["swap"])
            self.assertEqual(len(trial["pids"]["probes"]), len(CANONICAL_PROBES))
            for probe in trial["probes"]:
                for key in ("probe_id", "pid", "start_ms", "end_ms",
                            "first_slot", "last_slot"):
                    self.assertIn(key, probe)


class SamplingParameterTests(unittest.TestCase):
    def test_custom_probe_plan_and_step(self) -> None:
        trial = run_sampling_trial(
            mode="read-priority",
            start_slot=5,
            step_ms=150,
            probes=[(0, 200), (50, 200)],
            swap_at_ms=30,
            limit_ms=200,
        )
        self.assertEqual(trial["probe_count"], 2)
        self.assertEqual(trial["step_ms"], 150)
        self.assertEqual(trial["start_slot"], 5)
        self.assertEqual(trial["target_slot"], 0)
        # 读优先下换片仍会被两路曝光拖到超时
        self.assertTrue(trial["swap_timed_out"])
        self.assertEqual(trial["bench_received"], 0)
        for probe in trial["probes"]:
            self.assertTrue(probe["same_slot"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
