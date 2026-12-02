"""Run the same neutral HTTP contract that CI applies to the compiled Windows executable."""
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tools.desktop_acceptance_deduction import run_deduction_check, verify_answer


class DesktopDeductionBoundarySmokeTests(unittest.TestCase):
    def test_compiled_smoke_contract_rejects_stale_equal_balance_and_repeated_deferral(self):
        with tempfile.TemporaryDirectory() as temp:
            rows = run_deduction_check([sys.executable, str(ROOT / "poc/desktop_app.py")], Path(temp))
        results = {row["variant"]: row for row in rows}
        self.assertEqual(set(results), {"strict", "inclusive", "direct"})
        strict, inclusive, direct = (results[key] for key in ("strict", "inclusive", "direct"))
        self.assertNotEqual(strict["refund_source_sha256"], inclusive["refund_source_sha256"])
        for row in rows:
            self.assertEqual(row["answer_status"], "completed")
            self.assertLess(row["first_checked_observed_seconds"], row["elapsed_seconds"])
            self.assertGreaterEqual(len(row["citations"]), 2)
        self.assertEqual(direct["model_requests"], 1)
        with self.assertRaisesRegex(AssertionError, "comparison"):
            verify_answer(strict["final_answer"], inclusive=True)
        with self.assertRaisesRegex(AssertionError, "equality"):
            verify_answer(inclusive["final_answer"].replace("最终应收为 0", "最终应收为 80"), inclusive=True)
