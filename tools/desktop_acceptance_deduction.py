"""Exercise the ordinary local question and its equality boundary through a running desktop HTTP service."""
import hashlib
import json
from pathlib import Path
import re
import sys
import time
from urllib.parse import urlencode

from tools.desktop_acceptance_runtime import LoopbackProvider, NativeWorkbench, require, supplied_pages, write_profile

# Reuse the original question, source members and scripted navigation from the earlier local benchmark.
# Only the responder runs in this process. The selected application handles all source investigation and rendering.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "poc" / "tests"))
from local_grep_acceptance import QUESTION, choose_reply, originals
from local_progressive_acceptance import checked_page


ENTRY = "start.cbl"
FINAL = "archive/settlement.cbl"
STRICT_GUARD = "IF POOL-AMOUNT < REMAINING-DUE"
INCLUSIVE_GUARD = "IF POOL-AMOUNT <= REMAINING-DUE"


def fixture(variant):
    files = originals("explicit_grep")
    if variant == "direct":
        # Keep the arithmetic unchanged but call the refund member directly.
        entry = files[ENTRY].replace(b' MOVE "ADJ731" TO REFUND-ROUTINE\n CALL REFUND-ROUTINE',
                                     b' CALL "APPLYREFUND"')
        rule = files[FINAL].replace(b"CUT526", b"APPLYREFUND").replace(b"POOL-AMOUNT", b"REFUND-BALANCE")
        return {"cash.cbl": entry, "return.cbl": rule.replace(b"REMAINING-DUE", b"DUE")}
    if variant == "inclusive":
        require(files[FINAL].count(STRICT_GUARD.encode()) == 1, "Expected one refund guard in the original")
        files[FINAL] = files[FINAL].replace(STRICT_GUARD.encode(), INCLUSIVE_GUARD.encode())
    return files


def verify_answer(answer, inclusive):
    body = re.sub(r"\[ev_page_[a-f0-9]+\]|[\s`]", "", answer)
    for pattern in (r"1-RESERVECREDIT.{1,100}跳过.{1,150}(?:大于[0零]|为正|>0)",
                    r"(?:否则|小于(?:或)?等于[0零]).{0,75}(?:跳过|保留)",
                    r"最终.{0,16}应收.{0,50}(?:减去|扣除)", r"100.{1,80}20.{1,80}30.{1,60}(?<!\d)50(?!\d)"):
        require(re.search(pattern, body), "Deduction order, skip branches, final balance or 100-20-30 example missing")
    comparison = r"(?:小于或等于|小于等于|<=)" if inclusive else r"(?:严格小于|小于(?!或?等于)|<(?!\=))"
    require(re.search(r"POOL-AMOUNT" + comparison + r"(?:当前)?REMAINING-DUE", body), "Refund comparison changed")
    last = r"(?<!\d)0(?!\d)" if inclusive else r"(?<!\d)80(?!\d)"
    require(re.search(r"(?:恰好为|恰好|若为|如果为)80[^。]{1,65}" + last, body), "Wrong final receivable at equality")
    require("CREDIT-AMT" in body and "NET-DUE" in body, "Reserve amount or receivable missing")
    if inclusive:
        require(not re.search(r"(?:相等或更大|大于或等于REMAINING-DUE)[^。]{0,24}跳过|仍剩80", body),
                "The saved answer also retained the incorrect equality branch")


def run_variant(command, root, variant):
    direct = variant == "direct"
    inclusive = variant == "inclusive"
    entry_name = "cash.cbl" if direct else ENTRY
    final_name = "return.cbl" if direct else FINAL
    files = fixture(variant)
    source, output, profile = root / "source", root / "workspace", root / "profile"
    for name, raw in files.items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    observation = {"variant": variant, "source_members": len(files),
                   "refund_source_sha256": hashlib.sha256(files[final_name]).hexdigest()}
    drafts = []

    def respond(_envelope, payload, index):
        require(index < 8 and payload.get("question") == QUESTION, "Unexpected model request")
        pages = supplied_pages(payload)
        verified = {p["evidence_id"]: checked_page(p, files) for p in pages}
        if index == 0:
            # Read the same progress endpoint available to the UI before releasing this first provider response.
            state = workbench.request("GET", "/api/state")
            findings = state["job"]["progress"].get("checked_findings") or []
            require(findings, "No checked result before first model response")
            finding = findings[0]
            require(all(field in finding["text"] for field in ("1-RESERVECREDIT", "CREDIT-AMT", "NET-DUE", "跳过")),
                    "First checked result did not explain the actual reserve rule")
            require(finding["sources"] and all(verified.get(ref["evidence_id"], {}).get("relative_path") == entry_name
                    and ref["relative_path"] == entry_name and ref["start_line"] == verified[ref["evidence_id"]]["start_line"]
                    and ref["end_line"] == verified[ref["evidence_id"]]["end_line"]
                    and ref["start_line"] <= 4 <= 5 <= ref["end_line"] for ref in finding["sources"]),
                    "First deduction lacks the supplied original guard and subtraction")
            observation["first_checked_observed_seconds"] = round(time.monotonic() - started, 4)
        if direct:
            return "源码不足以分析。"
        # The synthetic provider deliberately reads the inclusive guard as strict. All evidence IDs, pages
        # received by the application, and archived originals keep their real content and hashes.
        model_view = [{**p, "source_text": p["source_text"].replace(INCLUSIVE_GUARD, STRICT_GUARD)} for p in pages]
        reply = choose_reply(model_view, payload.get("completed_actions", []), initial_deferral=True)
        if isinstance(reply, str) and "退款恰好 80 则仍剩 80" in reply:
            drafts.append(reply)
        return json.dumps(reply, ensure_ascii=False) if isinstance(reply, dict) else reply

    with LoopbackProvider(root / "provider", respond) as provider:
        environment = write_profile(profile, provider, {"max_model_requests": 8, "max_answer_revisions": 1})
        with NativeWorkbench(command, profile, environment, root / "runtime") as workbench:
            imported = workbench.analyze(source, output)
            require(imported["job"]["status"] == "COMPLETED" and not provider.requests, "Import failed or called model")
            started = time.monotonic()
            delivery = workbench.analyze(source, output, QUESTION, answer_detail="detailed")
            require(not provider.errors, " / ".join(provider.errors))
            require(delivery["job"]["status"] == "COMPLETED", "Question job failed")
            conversation = delivery["state"]["conversation"]
            saved = workbench.request("GET", "/api/conversations/" + conversation["id"])["conversation"]
            message = saved["messages"][-1]
            require(message["role"] == "assistant" and message["status"] == "completed"
                    and message["content"] == conversation["messages"][-1]["content"], "Answer was incomplete or lost")
            if direct:
                require(len(provider.requests) == 1, "Asked the model again after both complete sources were supplied")
                body = re.sub(r'[\s`"]', '', message["content"])
                require(re.search(r"1-RESERVECREDIT.{1,140}跳过.{1,150}大于0.{1,210}REFUND-BALANCE", body)
                        and re.search(r"(?:大于或等于|大于等于|相等或更大).{1,60}跳过", body)
                        and re.search(r"最终.{0,20}(?:应收|金额).{0,70}(?:减去|扣除)", body),
                        "The single-response answer omits the deduction order, skip or final effect")
            else:
                require(len(drafts) == 1 and len(provider.requests) <= 4,
                        "Expected one strict draft after navigation and no redundant model rounds")
                verify_answer(message["content"], inclusive)
            citations = []
            for identifier in message.get("cited_evidence_ids", []):
                require("[" + identifier + "]" in message["content"], "Source not cited in final answer")
                result = workbench.request("GET", "/api/evidence?" + urlencode({
                    "id": identifier, "conversation_id": saved["id"], "message_id": message["id"]}))
                for span in result["spans"]:
                    require(span["integrity"] == "VALID", "Archived citation is invalid")
                    citations.append(checked_page(span, files))
            needed = {entry_name: (4, 8 if direct else 9), final_name: (4, 5)}
            if not direct:
                needed["legacy/route.cbl"] = (4, 5)
            for name, (first, last) in needed.items():
                covered = {line for cite in citations if cite["relative_path"] == name
                           for line in range(cite["start_line"], cite["end_line"] + 1)}
                require(set(range(first, last + 1)) <= covered, "Reopened citations omit " + name)
            observation.update(model_requests=len(provider.requests), elapsed_seconds=round(delivery["elapsed_seconds"], 4),
                               final_answer=message["content"], answer_status=message["status"], citations=citations)
    return observation


def run_deduction_check(command, root):
    return [run_variant(command, root / variant, variant) for variant in ("strict", "inclusive", "direct")]
