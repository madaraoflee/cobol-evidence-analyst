"""Similar-looking deduction paths must preserve the actual amount and equality rule."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import local_grep_acceptance as workbench
from local_literal_call_path import prove_literal_call_path
import test_local_literal_call_path as path_fixture


def replay_changed_rule(path, original, changed):
    files = workbench.originals("explicit_grep")
    files[path] = files[path].replace(original.encode(), changed.encode())
    reply = workbench.choose_reply

    def stale_answer(pages, actions, **options):
        # The controlled model confuses these two rules, but cites the pages it actually got.
        mistaken = [dict(page, source_text=page["source_text"].replace(changed, original))
                    if page["relative_path"] == path else page for page in pages]
        return reply(mistaken, actions, **options)

    with patch.object(workbench, "originals", return_value=files), patch.object(workbench, "choose_reply", stale_answer):
        return workbench.replay("explicit_grep")


class LocalDeductionBoundaryTests(unittest.TestCase):
    def assert_originals(self, result):
        self.assertEqual(result["network_connections"], 0)
        self.assertEqual(result["status"], "completed", result["stop_reason"])
        self.assertEqual({row["relative_path"] for row in result["citations"]
                          if row["evidence_id"] in result["inline_citations"]},
                         {"start.cbl", "legacy/route.cbl", "archive/settlement.cbl"})

    def test_workbench_corrects_fixed_debit_arithmetic_including_decimals(self):
        for literal, remaining, final in [("10", "90", "60"), ("10.25", "89.75", "59.75")]:
            with self.subTest(literal=literal):
                result = replay_changed_rule("start.cbl", "SUBTRACT CREDIT-AMT", "SUBTRACT " + literal)
                self.assertIn("100 先扣 20", result["requests"][-1]["reply"])
                self.assert_originals(result)
                answer = result["answer"]
                self.assertIn("中减去 `" + literal + "`", answer)
                self.assertIn("初始应收为 100，按源码扣去 " + literal, answer)
                self.assertIn("剩余应收就是 " + remaining, answer)
                self.assertIn("最终应收为 " + final, answer)
                self.assertIn("仍剩 " + remaining, answer)
                self.assertNotIn("最终应收为 50", answer)

    def test_workbench_corrects_strict_draft_when_equality_applies(self):
        result = replay_changed_rule("archive/settlement.cbl", "POOL-AMOUNT < REMAINING-DUE",
                                     "POOL-AMOUNT <= REMAINING-DUE")
        self.assertIn("退款恰好 80 则仍剩 80", result["requests"][-1]["reply"])
        self.assert_originals(result)
        self.assertEqual(len(result["requests"]), 3)
        answer = result["answer"]
        self.assertIn("`POOL-AMOUNT` 小于或等于 `REMAINING-DUE`", answer)
        self.assertIn("`POOL-AMOUNT` 大于 `REMAINING-DUE`，跳过", answer)
        self.assertIn("若恰好为 80，两者相等，仍扣这笔退款，最终应收为 0", answer)
        self.assertNotIn("仍剩 80", answer)

    def test_opposite_draft_boundary_is_replaced_only_for_a_complete_linked_path(self):
        case = path_fixture.LocalLiteralCallPathTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        pages, answer = case.case()
        inclusive = answer.replace("严格小于", "小于或等于")
        def corrected(pages, draft):
            return prove_literal_call_path(workbench.QUESTION, pages, answer=draft,
                source_session=case.originals.session, correct_draft_boundary=True)

        self.assertFalse(case.proof(pages, inclusive))
        self.assertIn("跳过这笔扣减，仍剩 80", corrected(pages, inclusive)["answer"])
        self.assertIsNone(corrected(pages[:-1], inclusive))
        self.assertIsNone(corrected(pages, inclusive.replace("POOL-AMOUNT 小于或等于", "ALTERNATE 小于或等于")))
        self.assertIsNone(corrected(pages, inclusive.replace("才扣退款，相等或更大时跳过", "时扣退款")))
        self.assertIsNone(corrected(pages, inclusive.split("最终应收等于进入时")[0]))
        other = case.originals.page("alternate.cbl", workbench.WORKER.replace(" < ", " <= "))
        self.assertIsNone(corrected([*pages, other], inclusive))

    def test_same_named_inputs_in_different_programs_get_no_conflicting_numeric_example(self):
        result = replay_changed_rule("archive/settlement.cbl", "POOL-AMOUNT", "CREDIT-AMT")
        self.assert_originals(result)
        self.assertIn("`CREDIT-AMT` 小于 `REMAINING-DUE`", result["answer"])
        self.assertNotIn("`CREDIT-AMT` 为 30", result["answer"])
