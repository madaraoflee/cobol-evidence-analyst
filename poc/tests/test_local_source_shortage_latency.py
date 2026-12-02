"""A complete, captured deduction can answer a bare missing-source reply locally."""
import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_conversation_workbench as local
import test_online_automatic_source_search as source_fixture
from company_api import TransportResponse
from local_progressive_acceptance import QUESTION, checked_page


def run_shortage(case, *, cited=False, omit_worker=False, duplicate_worker=False, delay=0):
    case.setUp()
    source = source_fixture.AutomaticSourceSearchTests()
    case.addCleanup(source.doCleanups)
    source.setUp()
    files = {name: source.case.source_bytes[name] for name in ("cash.cbl", "return.cbl")}
    if omit_worker:
        del files["return.cbl"]
    if duplicate_worker:
        files["alternative.cbl"] = files["return.cbl"].replace(b"REFUND-BALANCE < DUE", b"REFUND-BALANCE > DUE")
    (case.source / "quota.cbl").unlink()
    for name, raw in files.items():
        (case.source / name).write_bytes(raw)

    requests = []
    def respond(request):
        context = json.loads(json.loads(request.body)["messages"][-1]["content"])
        pages = [checked_page(page, files) for source in context["source_context"] for page in source["pages"]]
        requests.append(pages)
        if delay:
            time.sleep(delay)
        text = "源码不足以分析。"
        if cited:
            text += "".join("[" + page["evidence_id"] + "]" for page in pages)
        return TransportResponse(200, json.dumps({"choices": [
            {"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}))

    case.transport = respond
    with patch("socket.socket.connect", side_effect=AssertionError("unexpected network call")):
        case.run_job()
        started = time.monotonic()
        result = case.run_job(question=QUESTION, allow_network=True)
        elapsed = time.monotonic() - started
        conversation = result["conversation"]
        message = conversation["messages"][-1]
        for ref in message.get("cited_evidence_ids", []):
            span, = case.app.evidence(ref, conversation["id"], message["id"])["spans"]
            if span["integrity"] != "VALID":
                raise AssertionError("citation could not be reopened")
            checked_page(span, files)
    return requests, message, elapsed


class LocalSourceShortageLatencyTests(unittest.TestCase):
    def run_case(self, **options):
        case = local.ConversationWorkbenchTests()
        self.addCleanup(case.doCleanups)
        return run_shortage(case, **options)

    def test_bare_shortage_does_not_trigger_another_call_after_full_deduction_proof(self):
        for cited in (False, True):
            with self.subTest(cited=cited):
                requests, message, _ = self.run_case(cited=cited)
                self.assertEqual(len(requests), 1)
                self.assertEqual(message["status"], "completed", message.get("stop_reason"))
                self.assertEqual(message["answer_origin"], "verified_source_sequence")
                self.assertEqual({page["relative_path"] for page in requests[0]}, {"cash.cbl", "return.cbl"})
                self.assertEqual(set(message["cited_evidence_ids"]), {p["evidence_id"] for p in requests[0]})
                for rule in ("1-RESERVECREDIT", "CREDIT-AMT", "大于或等于", "跳过", "最终", "REFUND-BALANCE"):
                    self.assertIn(rule, message["content"])

    def test_duplicate_callee_with_the_opposite_guard_keeps_investigating(self):
        requests, message, _ = self.run_case(duplicate_worker=True)
        self.assertGreater(len(requests), 1)
        self.assertEqual(message["status"], "partial")

    def test_missing_implementation_still_needs_more_evidence(self):
        requests, message, _ = self.run_case(omit_worker=True)
        self.assertGreater(len(requests), 1)
        self.assertEqual(message["status"], "partial")
        self.assertNotIn("REFUND-BALANCE", message["content"])


if __name__ == "__main__":
    unittest.main()
