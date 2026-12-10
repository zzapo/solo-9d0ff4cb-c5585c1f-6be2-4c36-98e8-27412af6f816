"""FW 接班诊断的集成测试: 真实拉起 bin/fwdiag ELF 进程。

运行: make test  或  PYTHONPATH=src python3 -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fwdiag import EOWNERDEAD  # noqa: E402
from fwdiag.jobs import JobManager  # noqa: E402
from fwdiag.runner import (  # noqa: E402
    SCENARIO_ORDER,
    run_matrix,
    run_single_trial,
)

MOVE_MS = 120


class CanonicalMatrixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.report = run_matrix(move_ms=MOVE_MS, answer_modes=("wait",))

    def test_three_canonical_cases_pass(self) -> None:
        self.assertTrue(self.report["acceptance"]["all_passed"])
        self.assertEqual(
            self.report["summary"]["canonical_lock_returns"],
            {"normal": 0,
             "exit-before-command": EOWNERDEAD,
             "exit-after-receive": EOWNERDEAD},
        )
        self.assertEqual(
            self.report["summary"]["canonical_final_slots"],
            {sc: 0 for sc in SCENARIO_ORDER},
        )
        self.assertEqual(
            self.report["summary"]["canonical_bench_received"],
            {sc: 1 for sc in SCENARIO_ORDER},
        )

    def test_each_trial_has_complete_evidence(self) -> None:
        for trial in self.report["trials"]:
            self.assertTrue(trial["passed"], msg=f"{trial['scenario']}: {trial['checks']}")
            self.assertEqual(trial["bench_commands_received"], 1)
            self.assertEqual(trial["encoder_final_slot"], 0)
            self.assertEqual(len(trial["command_log"]), 1)
            cmd = trial["command_log"][0]
            self.assertEqual((cmd["from_slot"], cmd["to_slot"], cmd["state"]),
                             (5, 0, "done"))
            self.assertIsNotNone(trial["old_driver"]["pid"])
            self.assertIsNotNone(trial["successor_pid"])


class PollModeTests(unittest.TestCase):
    def test_poll_reports_rotating_then_settles(self) -> None:
        trial = run_single_trial(
            "exit-after-receive", move_ms=MOVE_MS, answer_mode="poll"
        )
        self.assertTrue(trial["passed"], trial["checks"])
        self.assertEqual(trial["successor_lock_return"], EOWNERDEAD)
        self.assertEqual(trial["successor_first_response_phase"], "rotating")
        self.assertEqual(trial["encoder_final_slot"], 0)
        self.assertEqual(trial["bench_commands_received"], 1)
        trace = trial["poll_sequence"]["trace"]
        self.assertGreaterEqual(len(trace), 2)
        self.assertEqual(trace[0]["phase"], "moving")
        self.assertEqual(trace[-1]["phase"], "settled")


class AsyncJobTests(unittest.TestCase):
    def test_job_lifecycle(self) -> None:
        manager = JobManager()
        job = manager.create(
            scenario="exit-before-command", start_slot=5, move_ms=MOVE_MS
        )
        self.assertTrue(job.wait_done(timeout=15))
        snap = manager.get(job.id).public()  # type: ignore[union-attr]
        self.assertEqual(snap["status"], "settled")
        self.assertIsNotNone(snap["initial"])
        self.assertEqual(snap["initial"]["lock_return"], EOWNERDEAD)
        self.assertTrue(snap["result"]["passed"])
        self.assertEqual(snap["result"]["encoder_final_slot"], 0)
        self.assertEqual(snap["result"]["bench_commands_received"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
