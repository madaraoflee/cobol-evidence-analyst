"""Supplemental final-desktop HTTP regression; never formal model acceptance.

Only neutral generated source and a synthetic TLS loopback provider are used.
The frozen 79-sample contract, scoring and timing thresholds are untouched.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler
import json
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import time
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.desktop_acceptance_deduction import run_deduction_check
from tools.desktop_acceptance import digest, extract_package, inspect_package, source_provenance
from tools.desktop_acceptance_runtime import (LoopbackProvider, NativeWorkbench, read_journal,
    require, sha256, supplied_pages, write_profile)


SOURCE = ("IDENTIFICATION DIVISION.\nPROGRAM-ID. TOTAL-RULE.\nDATA DIVISION.\n"
    "WORKING-STORAGE SECTION.\n01 BASE-AMOUNT PIC 9(5) VALUE 10.\n"
    "01 TOTAL-AMOUNT PIC 9(6).\nPROCEDURE DIVISION.\nMAIN.\n"
    "COMPUTE TOTAL-AMOUNT = BASE-AMOUNT * 2.\nGOBACK.\n")
QUESTION = "Explain how TOTAL-RULE computes TOTAL-AMOUNT and where the initial input value comes from."
PROMPT_A = "Write one English paragraph, without headings, tables, lists or local technical appendices."
PROMPT_B = "Keep the earlier supported explanation and finish it in one English paragraph. Explain the initial input and calculation without headings or tables."
BUSINESS_QUESTION = "DECISION 返回什么？"
BUSINESS_PROMPT = ("解释结果码时必须说明业务后果和下游使用者；若仓库已有调用方，"
    "要讲清它收到结果后选择什么分支。不要只回答字段赋值或罗列程序名。格式不限。")
BUSINESS_SOURCE = ("IDENTIFICATION DIVISION.\nPROGRAM-ID. DECISION.\nDATA DIVISION.\n"
    "LINKAGE SECTION.\n01 RESULT-CODE PIC 99.\nPROCEDURE DIVISION USING RESULT-CODE.\n"
    "MAIN.\nMOVE 12 TO RESULT-CODE.\nGOBACK.\n")
BUSINESS_CALLER = ("IDENTIFICATION DIVISION.\nPROGRAM-ID. REQUESTFLOW.\nDATA DIVISION.\n"
    "WORKING-STORAGE SECTION.\n01 RESULT-CODE PIC 99.\n01 ALLOW-PROCESS PIC X.\n"
    "PROCEDURE DIVISION.\nMAIN.\nCALL 'DECISION' USING RESULT-CODE.\n"
    "IF RESULT-CODE = 12\nMOVE 'N' TO ALLOW-PROCESS\nELSE\n"
    "MOVE 'Y' TO ALLOW-PROCESS\nEND-IF.\nGOBACK.\n")
LANGUAGE_QUESTION = "TOTAL-RULE 的 TOTAL-AMOUNT 怎么计算？"
LANGUAGE_PROMPT = "Always answer in English."
CROSS_LANGUAGE_PROMPT = BUSINESS_PROMPT + " Always answer in English."
REVIEW_SOURCE = SOURCE.replace("TOTAL-RULE", "REVIEW-RULE").replace(
    "01 BASE-AMOUNT PIC 9(5) VALUE 10.", "COPY AMOUNT-INPUT.")
REVIEW_COPY = "01 BASE-AMOUNT PIC 9(5) VALUE 10.\n"
REVIEW_QUESTION = "Explain how REVIEW-RULE computes TOTAL-AMOUNT and where the initial BASE-AMOUNT value comes from."
REVIEW_PROMPT = ("Write one English paragraph with source citations. Explain the initial input and the calculation; "
    "identify the declaration that supplies the input. Do not include headings, tables, review notes or JSON in the final answer.")
REVIEW_REVISION = "The initial BASE-AMOUNT declaration is in amount-input.cpy, included by COPY AMOUNT-INPUT in root.cbl."


class CompletionProvider(LoopbackProvider):
    """Reuse the isolated TLS listener while allowing a real length boundary."""
    def __init__(self, root, responder):
        super().__init__(root, responder)
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def do_POST(self):
                try:
                    require(self.path == "/v1/chat/completions", "Unexpected provider route")
                    size = int(self.headers["Content-Length"])
                    require(0 < size <= 4 * 1024 * 1024, "Unexpected request size")
                    body = self.rfile.read(size)
                    envelope = json.loads(body)
                    payload = json.loads(envelope["messages"][-1]["content"])
                    index = len(owner.requests)
                    record = {"index": index, "received_at": time.monotonic(),
                        "request_sha256": hashlib.sha256(body).hexdigest(),
                        "envelope": envelope, "payload": payload, "source_pages": supplied_pages(payload)}
                    owner.requests.append(record)
                    (owner.root / f"request-{index + 1:03d}.json").write_bytes(body)
                    text, reason = owner.responder(envelope, payload, index)
                    require(reason in {"stop", "length"}, "Unsupported scripted finish reason")
                    record.update(response_text=text, finish_reason=reason)
                    response = json.dumps({"choices": [{"message": {"role": "assistant", "content": text},
                        "finish_reason": reason}]}, ensure_ascii=False).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(response)))
                    self.end_headers()
                    self.wfile.write(response)
                    record["response_finished_at"] = time.monotonic()
                except Exception as error:
                    owner.errors.append(type(error).__name__ + ": " + str(error))
                    try:
                        self.send_error(500)
                    except OSError:
                        pass
                finally:
                    self.close_connection = True

        self.server.RequestHandlerClass = Handler


def verify_pages(source, payload, required_text="COMPUTE TOTAL-AMOUNT"):
    pages = supplied_pages(payload)
    require(bool(pages), "No actual source pages supplied")
    for page in pages:
        path = (source / page["relative_path"]).resolve()
        require(path.is_relative_to(source.resolve()), "Source page escaped fixture")
        require(page["source_sha256"] == sha256(path), "Source version mismatch")
        lines = path.read_text(encoding="utf-8").splitlines()
        require(page["source_text"].splitlines() == lines[page["start_line"] - 1:page["end_line"]],
                "Supplied lines do not match the fixture")
    return next(page for page in pages if required_text in page["source_text"])


def continuation_turn(conversation):
    """The public continue route accepts a source-backed unfinished turn."""
    messages = conversation.get("messages", [])
    require(len(messages) == 2 and [row.get("role") for row in messages] == ["user", "assistant"],
            "Continuation fixture must contain one question and its answer")
    user, assistant = messages
    require(user.get("status") == assistant.get("status") == "partial"
        and bool(assistant.get("evidence_refs")) and bool(assistant.get("investigation_run_id")),
        "Continuation fixture must be a genuinely partial source-backed investigation")
    return user, assistant


class IndependentReviewFixture:
    """Four wire responses; checks do not import the application's reviewer."""
    def __init__(self, source):
        self.source = source
        self.pages, self.answers, self.review_inputs = {}, [], []

    def review_response(self, payload, *, changes):
        require(payload.get("schema") == "semantic-answer-review/v1"
            and payload.get("status") == "reviewable", "Independent review protocol missing")
        require("source_context" not in payload and "draft_answer" not in payload,
                "Review was replaced by ordinary answer generation")
        answer = self.answers[-1]
        require("".join(row["text"] for row in payload["units"]) == answer
            and payload["answer_sha256"] == hashlib.sha256(answer.encode()).hexdigest()
            and payload["answer_characters"] == len(answer), "Review does not cover the exact current answer")
        evidence = payload["evidence"]
        require({row["reference_id"] for row in evidence} == set(self.pages)
            and len(evidence) == len(self.pages), "Review dropped or invented supplied source")
        for row in evidence:
            page = self.pages[row["reference_id"]]
            require((row["kind"], row["path"], row["sha256"], row["start_line"], row["end_line"], row["text"])
                == ("source_page", page["relative_path"], page["source_sha256"], page["start_line"],
                    page["end_line"], page["source_text"]), "Review changed the supplied source version or original lines")
            require(row["text_sha256"] == hashlib.sha256(row["text"].encode()).hexdigest()
                and row["text_truncated"] is False and row["text_offset_chars"] == 0,
                "Review contains a truncated or unbound original")
            require(row["source_context"] == {key: page[key] for key in
                ("include_chain", "replacement_trace", "copy_instance") if key in page},
                "Review lost COPY instance context")
        canonical = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        require(payload["evidence_sha256"] == hashlib.sha256(canonical.encode()).hexdigest(),
                "Review evidence digest does not bind its original material")
        self.review_inputs.append(payload)
        quotes = [{"reference_id": row["reference_id"], "quote": quote}
            for row in evidence for quote in ("COMPUTE TOTAL-AMOUNT = BASE-AMOUNT * 2.", REVIEW_COPY.strip())
            if quote in row["text"] and (row["path"] == "root.cbl" or row["source_context"].get("copy_instance"))]
        require(len(quotes) == 2, "Review lacks calculation or COPY input declaration")
        value = {"answer_sha256": payload["answer_sha256"], "evidence_sha256": payload["evidence_sha256"],
            "reviews": [{"unit_id": row["unit_id"], "verdict": "supported",
                "reason": "The supplied declaration and calculation support this explanation.", "evidence": quotes}
                for row in payload["units"]], "omissions": []}
        if changes:
            value["reviews"][0].update(verdict="insufficient", evidence=[],
                reason="Identify the physical COPY declaration that supplies the initial amount.")
        return json.dumps(value, ensure_ascii=False)

    def respond(self, envelope, payload, index):
        require(index < 4, "Independent review exceeded its four-request contract")
        require(payload.get("question") == REVIEW_QUESTION, "Independent review changed the question")
        system = envelope["messages"][0]["content"]
        require(REVIEW_PROMPT in system and PROMPT_A not in system,
                "Independent review used stale saved instructions")
        if index in {1, 3}:
            require(len(envelope["messages"]) == 2 and "JSON" in system,
                    "Independent review protocol or history isolation missing")
            require(len(self.answers) == (1 if index == 1 else 2), "Review ran before its draft")
            return self.review_response(payload, changes=index == 1), "stop"
        require(payload.get("schema") != "semantic-answer-review/v1"
            and payload.get("answer_detail") == "detailed", "Expected a detailed answer or revision request")
        main = verify_pages(self.source, payload)
        verify_pages(self.source, payload, REVIEW_COPY.strip())
        declaration = next((row for row in supplied_pages(payload)
            if row["relative_path"] == "amount-input.cpy" and row.get("copy_instance")), {})
        require(declaration.get("relative_path") == "amount-input.cpy"
            and declaration.get("include_chain") and declaration.get("copy_instance"),
                "COPY declaration lacks its actual inclusion identity")
        require(declaration["include_chain"] == [{"relative_path": "root.cbl", "line": 5,
                "source_hash": sha256(self.source / "root.cbl"), "copy_name": "AMOUNT-INPUT"}]
            and re.fullmatch(r"[0-9a-f]{24}", declaration["copy_instance"])
            and declaration.get("replacement_trace") == [], "COPY inclusion does not match the original caller")
        pages = {row["evidence_id"]: row for row in supplied_pages(payload)}
        if index == 0:
            self.pages = pages
        else:
            require(pages == self.pages and payload.get("draft_answer") == self.answers[0],
                    "Revision lost the reviewed draft or original material")
            review = payload.get("answer_review", {})
            require(review.get("status") == "changes_requested" and review.get("findings")
                and review.get("answer_sha256") == self.review_inputs[0]["answer_sha256"]
                and payload.get("answer_instructions") == REVIEW_PROMPT,
                "Independent finding or current instructions did not reach revision")
        answer = ("BASE-AMOUNT starts with VALUE 10, and REVIEW-RULE multiplies that amount by two to produce "
            "a TOTAL-AMOUNT of 20. The declaration supplies an initial field value; the arithmetic statement reads "
            "the field and writes the result to the separate total field. These are distinct source locations, "
            "so the initial input and the calculation can each be checked against their own original lines. "
            "The multiplication uses BASE-AMOUNT as its operand and the literal 2 as its multiplier. "
            "TOTAL-AMOUNT is the receiving field of that expression. In the supplied procedure the calculation "
            "is followed by GOBACK, which ends this execution path. The explanation concerns that visible path "
            "and its declared initial value; it does not infer additional input changes or downstream behavior "
            "from names alone. The computed value 20 follows from the declared 10 and the explicit multiplier 2. ")
        if index == 2:
            answer += REVIEW_REVISION + " "
        answer += f"[{main['evidence_id']}][{declaration['evidence_id']}]"
        self.answers.append(answer)
        return answer, "stop"


def run_independent_review_check(command, root, checks=None, observations=None):
    """Supplemental same-command HTTP case, outside the frozen 79 samples."""
    checks = checks if checks is not None else {}
    observations = observations if observations is not None else []
    source, output, profile = root / "source", root / "workspace", root / "profile"
    source.mkdir(parents=True)
    for name, body in (("root.cbl", REVIEW_SOURCE), ("amount-input.cpy", REVIEW_COPY)):
        (source / name).write_text(body, encoding="utf-8")
    fixture = IndependentReviewFixture(source)
    with CompletionProvider(root / "provider", fixture.respond) as provider:
        environment = write_profile(profile, provider, {"max_model_requests": 4, "max_answer_revisions": 1})
        with NativeWorkbench(command, profile, environment, root) as workbench:
            indexed = workbench.analyze(source, output)
            require(indexed["job"]["status"] == "COMPLETED" and not provider.requests, "Independent fixture index failed")
            workbench.request("POST", "/api/answer-instructions", {"answer_instructions": PROMPT_A})
            workbench.request("POST", "/api/answer-instructions", {"answer_instructions": REVIEW_PROMPT})
            workbench.stop()
            require(workbench.start()["answer_instructions"] == REVIEW_PROMPT, "Review instructions did not survive restart")
            result = workbench.analyze(source, output, REVIEW_QUESTION, locale="en", answer_detail="detailed")
            require(result["job"]["status"] == "COMPLETED" and result["result"], "Independent review question failed")
            agent = result["result"]["agent_result"]
            trace = json.loads((output / "quality-traces" / (agent["run_id"] + ".json")).read_text(encoding="utf-8"))
            stages = [row["stage"] for row in trace["rounds"]]
            journal = read_journal(output)["requests"]
            checks["independent_review_runs_revision_and_fresh_review_over_http"] = (
                len(provider.requests) == len(journal) == agent["metrics"]["model_requests"] == 4
                and stages[0] in {"answer", "investigate"}
                and stages[1:] == ["semantic_review", "semantic_revise", "semantic_review"]
                and not provider.errors and all(row["state"] == "completed" for row in journal)
                and {row["request_hash"] for row in journal} == {row["request_sha256"] for row in provider.requests})
            review = agent.get("answer_completion", {}).get("semantic_review", {})
            final_digest = hashlib.sha256(agent["answer"].encode()).hexdigest()
            initial_trace_review = next(iter(trace.get("semantic_reviews", [])), {})
            initial_trace_finding = next(iter(initial_trace_review.get("findings", [])), {})
            initial_review_reason = json.loads(provider.requests[1]["response_text"])["reviews"][0]["reason"]
            initial_review_quote = fixture.review_inputs[0]["units"][0]["text"]
            checks["independent_review_binds_final_diagnostics_to_revised_answer"] = (
                agent["status"] == "ANALYZED" and len(fixture.answers) == len(fixture.review_inputs) == 2
                and agent["answer"] == fixture.answers[-1] and REVIEW_REVISION in agent["answer"]
                and review.get("status") == "model_reviewed" and review.get("validation") == "strict_payload_bound"
                and review.get("coverage", {}).get("complete") is True
                and review.get("answer_sha256") == review.get("final_answer_sha256") == final_digest
                and agent.get("claims_semantically_verified") is False and review.get("semantic_verification") is False
                and trace.get("semantic_review") == review
                and [row["status"] for row in trace.get("semantic_reviews", [])] == ["changes_requested", "model_reviewed"]
                and "quote" not in initial_trace_finding and "reason" not in initial_trace_finding
                and initial_trace_finding.get("quote_sha256") == hashlib.sha256(initial_review_quote.encode()).hexdigest()
                and initial_trace_finding.get("quote_characters") == len(initial_review_quote)
                and initial_trace_finding.get("reason_sha256") == hashlib.sha256(initial_review_reason.encode()).hexdigest())
            checks["independent_review_preserves_source_copy_identity_and_current_requirements"] = (
                len(fixture.review_inputs) == 2 and fixture.review_inputs[0]["evidence"] == fixture.review_inputs[1]["evidence"]
                and fixture.review_inputs[0]["answer_sha256"] != fixture.review_inputs[1]["answer_sha256"])
            conversation = result["state"]["conversation"]
            assistant = conversation["messages"][-1]
            previews = [sample["progress"].get("answer_preview", {}).get("text", "")
                for sample in result["progress_samples"]]
            review_json = [row["response_text"] for row in provider.requests if row["payload"].get("schema") == "semantic-answer-review/v1"]
            workbench.stop()
            workbench.start()
            reopened = workbench.request("GET", "/api/conversations/" + conversation["id"])["conversation"]
            visible = [agent["answer"], assistant["content"], reopened["messages"][-1]["content"], *previews]
            checks["independent_review_json_never_becomes_visible_answer"] = (
                assistant["status"] == "completed" and assistant["content"] == reopened["messages"][-1]["content"] == agent["answer"]
                and len(review_json) == 2 and all(not any(body in text for body in review_json)
                    and '"answer_sha256"' not in text and '"reviews"' not in text for text in visible))
            observations.append({"phase": "independent_review", "run_id": agent["run_id"],
                "model_requests": len(provider.requests), "stages": stages, "answer_sha256": final_digest,
                "reviewed_answer_sha256": [row["answer_sha256"] for row in fixture.review_inputs],
                "evidence_sha256": review.get("evidence_sha256"), "elapsed_seconds": result["elapsed_seconds"]})
    return {"checks": checks, "observations": observations, "synthetic_model_requests": len(provider.requests),
        "fixture_sha256": {"independent_review/" + name: sha256(source / name) for name in ("root.cbl", "amount-input.cpy")}}


def run_source_identity_check(command, root, checks=None, observations=None):
    """Exercise adjacent Chinese path text through the shipped HTTP entry point."""
    checks = checks if checks is not None else {}
    observations = observations if observations is not None else []
    source, output, profile = root / "source", root / "workspace", root / "profile"
    member = "source-dir/root.cbl"
    (source / "source-dir").mkdir(parents=True)
    (source / member).write_text(SOURCE, encoding="utf-8")
    (source / "root.cbl").write_text(SOURCE.replace("TOTAL-RULE", "OTHER-RULE").replace("* 2", "* 9"), encoding="utf-8")
    questions = ("请解释source-dir/root.cbl中的TOTAL-AMOUNT如何计算？",
                 "請解釋source-dir/root.cbl中的TOTAL-AMOUNT如何計算？")

    def respond(envelope, payload, index):
        require(index < len(questions) and payload.get("question") == questions[index],
                "Adjacent-path question was changed or repeated")
        page = verify_pages(source, payload)
        require(page["relative_path"] == member
            and all(row["relative_path"] == member for row in supplied_pages(payload)),
            "Exact source path was lost or replaced by a same-name member")
        return "BASE-AMOUNT starts at 10; TOTAL-AMOUNT is BASE-AMOUNT multiplied by 2, giving 20 on this path. " + f"[{page['evidence_id']}]", "stop"

    with CompletionProvider(root / "provider", respond) as provider:
        environment = write_profile(profile, provider)
        with NativeWorkbench(command, profile, environment, root) as workbench:
            indexed = workbench.analyze(source, output)
            require(indexed["job"]["status"] == "COMPLETED" and not provider.requests,
                    "Adjacent-path fixture index failed")
            snapshot = indexed["state"]["project"]["snapshot_id"]
            for index, question in enumerate(questions):
                if index:
                    workbench.stop()
                    started = time.monotonic()
                    restored = workbench.start()
                    restart_seconds = time.monotonic() - started
                    checks["saved_profile_reopens_same_index_without_reimport"] = (
                        restored["active_job_id"] is None
                        and restored["project"]["snapshot_id"] == snapshot
                        and Path(restored["project"]["source"]) == source.resolve())
                result = workbench.analyze(source, output, question, locale="en", answer_detail="brief")
                require(result["job"]["status"] == "COMPLETED" and result["result"],
                        "Adjacent-path source question failed")
                agent = result["result"]["agent_result"]
                checks["adjacent_chinese_path_supplies_exact_source_" + str(index + 1)] = (
                    len(provider.requests) == index + 1 and agent["metrics"]["model_requests"] == 1
                    and agent["answer"] == provider.requests[-1]["response_text"]
                    and agent["snapshot_id"] == snapshot and bool(agent.get("evidence_refs")))
                observations.append({"phase": "adjacent_chinese_path", "question": question,
                    "run_id": agent["run_id"], "snapshot_id": snapshot,
                    "elapsed_seconds": result["elapsed_seconds"],
                    "startup": workbench.startup_samples[-1],
                    **({"restart_seconds": restart_seconds} if index else {})})
            journal = read_journal(output)["requests"]
            checks["adjacent_path_requests_recorded_once_without_provider_errors"] = (
                not provider.errors and len(provider.requests) == len(journal) == len(questions)
                and all(row["state"] == "completed" for row in journal)
                and {row["request_hash"] for row in journal} == {row["request_sha256"] for row in provider.requests})
    return {"checks": checks, "observations": observations, "synthetic_model_requests": len(provider.requests),
        "fixture_sha256": {"source_identity/" + name: sha256(source / name) for name in (member, "root.cbl")}}


def run_followup_context_check(command, root, checks=None, observations=None):
    """Follow a confirmed downstream subject across a real workbench restart."""
    checks = checks if checks is not None else {}
    observations = observations if observations is not None else []
    source, output, profile = root / "source", root / "workspace", root / "profile"
    source.mkdir(parents=True)
    files = ("entry.cbl", "detail.cbl")
    for name, program, factor, call in (
            (files[0], "ENTRYPOINT", 2, 'CALL "DETAILPOINT".\n'),
            (files[1], "DETAILPOINT", 3, "")):
        (source / name).write_text(
            f"IDENTIFICATION DIVISION.\nPROGRAM-ID. {program}.\nDATA DIVISION.\n"
            "WORKING-STORAGE SECTION.\n01 IN-AMOUNT PIC 9(5) VALUE 4.\n01 OUT-AMOUNT PIC 9(5).\n"
            f"PROCEDURE DIVISION.\nMAIN.\nCOMPUTE OUT-AMOUNT = IN-AMOUNT * {factor}.\n{call}GOBACK.\n",
            encoding="utf-8")
    questions = ("ENTRYPOINT 的 OUT-AMOUNT 怎么计算？", "刚才你说的这个结果，怎么算出来的？",
                 "沿用刚才的格式，说明 DETAILPOINT 的 OUT-AMOUNT。")
    request_questions = (questions[0], questions[0], *questions[1:])
    answers = []

    def respond(envelope, payload, index):
        require(index < len(request_questions) and payload.get("question") == request_questions[index],
                "Follow-up changed its question or sent an extra request")
        direct_paths = payload.get("business_map", {}).get("direct_paths")
        if index == 0:
            require(direct_paths == [files[0]] and verify_pages(source, payload, "IN-AMOUNT * 2")["relative_path"] == files[0],
                    "First question did not start in the entry program")
            return json.dumps({"focus": [files[1]]}), "stop"
        require(direct_paths == [files[1]], "Follow-up lost the validated downstream subject")
        page = verify_pages(source, payload, "IN-AMOUNT * 3")
        require(page["relative_path"] == files[1], "Follow-up supplied the wrong formula")
        if index >= 2:
            prior_answers = [message["content"] for message in envelope["messages"][1:-1]
                             if message.get("role") == "assistant"]
            require(prior_answers and prior_answers[-1] == answers[-1],
                    "Follow-up referring to the earlier answer lost its text")
        answer = f"计算式：OUT-AMOUNT = IN-AMOUNT * 3。输入 4 时结果为 12。[{page['evidence_id']}]"
        answers.append(answer)
        return answer, "stop"

    with CompletionProvider(root / "provider", respond) as provider:
        environment = write_profile(profile, provider, {"max_model_requests": 3})
        with NativeWorkbench(command, profile, environment, root) as workbench:
            indexed = workbench.analyze(source, output)
            require(indexed["job"]["status"] == "COMPLETED" and not provider.requests, "Follow-up fixture index failed")
            snapshot = indexed["state"]["project"]["snapshot_id"]
            conversation_id = None
            for index, question in enumerate(questions):
                if index == 1:
                    workbench.stop()
                    restored = workbench.start()
                    restored_conversation = restored.get("conversation") or {}
                    checks["reopened_conversation_keeps_answer_and_same_snapshot"] = (
                        restored["project"]["snapshot_id"] == snapshot
                        and restored_conversation.get("id") == conversation_id
                        and [row["content"] for row in restored_conversation.get("messages", [])] == [questions[0], answers[0]])
                submission = {"submission_id": secrets.token_hex(16)} if index == 0 else {}
                result = workbench.analyze(source, output, question, conversation_id=conversation_id, **submission)
                if submission:
                    repeated = workbench.submit(source, output, question, conversation_id=conversation_id, **submission)
                    checks["repeated_submission_recovers_original_job_without_another_request"] = (
                        repeated == result["job"]["job_id"] and len(provider.requests) == 2)
                require(not provider.errors, "Follow-up fixture provider rejected the request: " + "; ".join(provider.errors))
                require(result["job"]["status"] == "COMPLETED" and result["result"], "Follow-up fixture question failed")
                agent = result["result"]["agent_result"]
                conversation = result["state"]["conversation"]
                conversation_id = conversation["id"]
                require(len(answers) == index + 1 and agent["answer"] == answers[index],
                        "Follow-up did not save the source-backed answer")
                require(len(conversation["messages"]) == 2 * (index + 1), "Conversation gained or lost a turn")
                checks[("confirmed_downstream_subject_saved", "reopened_followup_supplies_downstream_formula",
                        "named_followup_supplies_requested_previous_format")[index]] = (
                    agent["snapshot_id"] == snapshot and agent["investigation_state"]["session_subject"]["root_paths"] == [files[1]]
                    and agent["metrics"]["model_requests"] == (2 if index == 0 else 1)
                    and any(ref["relative_path"] == files[1] for ref in agent["evidence_refs"]))
                observations.append({"phase": "followup_context", "turn": index + 1, "run_id": agent["run_id"],
                    "snapshot_id": snapshot, "elapsed_seconds": result["elapsed_seconds"]})
            journal = read_journal(output)["requests"]
            checks["followup_context_requests_recorded_once"] = (
                not provider.errors and len(provider.requests) == len(journal) == len(request_questions)
                and all(row["state"] == "completed" for row in journal)
                and {row["request_hash"] for row in journal} == {row["request_sha256"] for row in provider.requests})
    return {"checks": checks, "observations": observations, "synthetic_model_requests": len(provider.requests),
        "fixture_sha256": {"followup_context/" + name: sha256(source / name) for name in files}}


def run_business_depth_check(command, root, checks=None, observations=None):
    """Require business revision and deep original source through the final EXE."""
    from tools.business_onboarding_fixture import BATCH_QUESTION, scripted_answer, sources

    checks = checks if checks is not None else {}
    observations = observations if observations is not None else []
    source, output, profile = root / "source", root / "workspace", root / "profile"
    source.mkdir(parents=True)
    files = sources()
    files["flow.cbl"] = (
        "IDENTIFICATION DIVISION.\nPROGRAM-ID. ORDERFLOW.\n"
        "ENVIRONMENT DIVISION.\nINPUT-OUTPUT SECTION.\nFILE-CONTROL.\n"
        'SELECT ACTIVE-RECORD ASSIGN TO "ACTIVEVIEW".\n'
        "DATA DIVISION.\nWORKING-STORAGE SECTION.\nCOPY REQUEST-CONTEXT.\n"
        '01 SERVICE-NAME PIC X(8) VALUE "STEP-1".\n'
        'PROCEDURE DIVISION.\nMAIN.\nCALL SERVICE-NAME USING REQUEST-AMOUNT.\nGOBACK.\n')
    for level in range(1, 8):
        body = (f'CALL "STEP-{level + 1}" USING REQUEST-AMOUNT.' if level < 7 else
                'IF REQUEST-AMOUNT > 50000\nDISPLAY "approval required before settlement"\nEND-IF.')
        files[f"step-{level}.cbl"] = (
            f"IDENTIFICATION DIVISION.\nPROGRAM-ID. STEP-{level}.\nDATA DIVISION.\n"
            "LINKAGE SECTION.\n01 REQUEST-AMOUNT PIC 9(6).\n"
            f"PROCEDURE DIVISION USING REQUEST-AMOUNT.\nMAIN.\n{body}\nGOBACK.\n")
    files.update({"REQUEST-CONTEXT.cpy": "01 REQUEST-AMOUNT PIC 9(6).\n",
        "ACTIVEVIEW.lf": "     A          R ACTIVEREC PFILE(ACTIVEBASE)\n",
        "ACTIVEBASE.pf": "     A          R BASEREC\n     A            REQUEST-AMOUNT 6S 0\n"})
    for name, body in files.items():
        (source / name).write_text(body, encoding="utf-8")
    deep_question = "请详细解释 ORDERFLOW 的业务流程、logical view 与 subroutine 调用和最终业务规则。"
    deep_paths = set(files) - set(sources())
    expected = []

    def respond(envelope, payload, index):
        require(index < 3, "Business-depth check repeated a model request")
        if index < 2:
            require(payload["question"] == BATCH_QUESTION, "Business question changed")
            main = verify_pages(source, payload, "WRITE SETTLEMENT-REC")
            verify_pages(source, payload, "CALL PGM(SETTLE)")
            if index == 0:
                return f"程序把 RESULT-CODE 设置为0，然后返回调用方。[{main['evidence_id']}]", "stop"
            require(payload.get("draft_answer") and payload.get("answer_review", {}).get("missing_aspects"),
                    "Assignment-only business answer was not reviewed")
            answer = scripted_answer(payload)
            expected.append(answer)
            return answer, "stop"
        require(payload["question"] == deep_question, "Deep-chain question changed")
        final = verify_pages(source, payload, "approval required before settlement")
        pages = supplied_pages(payload)
        physical = {page["relative_path"]: page for page in pages
                    if "complete_working_set" in page.get("selection_reasons", [])}
        require(set(physical) == deep_paths, "Deep-chain request omitted a source member")
        for path, page in physical.items():
            require(page["source_text"].splitlines() == files[path].splitlines(),
                    "Deep-chain request omitted original source lines")
        working = payload["source_context"][0]["working_set"]
        require(working["physical_complete"] and not working["semantic_execution_verified"]
                and not working["closure_complete"], "File coverage was confused with runtime binding")
        checks["dynamic_literal_supplies_candidate_without_claiming_runtime_binding"] = any(
            row.get("reason") == "runtime_target_unresolved"
            and "step-1.cbl" in row.get("candidate_paths", []) for row in working["frontier"])
        return ("若动态目标采用声明的 STEP-1，ORDERFLOW 的请求金额会沿七层子程序传到 STEP-7；"
            "最后一层在金额大于50000时发出审批提示，"
            "这段代码没有执行审批或结算写入。ACTIVEVIEW 的定义指向 ACTIVEBASE，实际库绑定仍待确认。"
            f"[{final['evidence_id']}] 找不到 step-7.cbl 的源码，无法完整解答。"), "stop"

    with CompletionProvider(root / "provider", respond) as provider:
        environment = write_profile(profile, provider, {"max_model_requests": 2, "max_answer_revisions": 1})
        with NativeWorkbench(command, profile, environment, root) as workbench:
            indexed = workbench.analyze(source, output)
            require(indexed["job"]["status"] == "COMPLETED" and not provider.requests, "Business-depth index failed")
            reviewed = workbench.analyze(source, output, BATCH_QUESTION, answer_detail="detailed")
            require(reviewed["result"] and not provider.errors, "Business-depth answer failed: " + "; ".join(provider.errors))
            agent = reviewed["result"]["agent_result"]
            checks["direct_business_question_revises_assignment_only_summary"] = (
                len(provider.requests) == agent["metrics"]["model_requests"] == 2
                and bool(provider.requests[-1]["payload"].get("answer_review")))
            checks["business_answer_has_no_automatic_technical_appendix"] = (
                bool(expected) and agent["answer"] == expected[-1]
                and reviewed["state"]["conversation"]["messages"][-1]["content"] == expected[-1])
            observations.append({"phase": "direct_business_depth", "run_id": agent["run_id"],
                "model_requests": agent["metrics"]["model_requests"], "elapsed_seconds": reviewed["elapsed_seconds"]})
            (profile / "agent-settings.json").write_text(json.dumps({"version": 1,
                "agent": {"max_model_requests": 1, "max_answer_revisions": 0}}), encoding="utf-8")
            result = workbench.analyze(source, output, deep_question, answer_detail="detailed")
            require(result["result"] and not provider.errors, "Deep-chain answer failed: " + "; ".join(provider.errors))
            agent = result["result"]["agent_result"]
            checks["seven_hops_copy_logical_and_physical_files_supplied"] = (
                len(provider.requests) == 3 and agent["metrics"]["model_requests"] == 1)
            checks["supplied_source_lookup_denial_corrected_in_final_answer"] = (
                "找不到" not in agent["answer"] and "无法完整解答" not in agent["answer"]
                and "完整源码已提供" in agent["answer"] and not agent["claims_semantically_verified"])
            observations.append({"phase": "deep_business_chain", "run_id": agent["run_id"],
                "source_member_count": len(deep_paths), "elapsed_seconds": result["elapsed_seconds"]})
            journal = read_journal(output)["requests"]
            checks["business_depth_requests_recorded_once"] = (not provider.errors
                and len(journal) == len(provider.requests) == 3
                and all(row["state"] == "completed" for row in journal)
                and {row["request_hash"] for row in journal} == {row["request_sha256"] for row in provider.requests})
    return {"checks": checks, "observations": observations, "synthetic_model_requests": len(provider.requests),
        "fixture_sha256": {"business_depth/" + name: sha256(source / name) for name in files}}


def run_round_evidence_check(command, root, checks=None, observations=None):
    """Verify eviction and explicit rereading in nine real desktop requests."""
    checks = checks if checks is not None else {}
    observations = observations if observations is not None else []
    source, output, profile = root / "source", root / "workspace", root / "profile"
    source.mkdir(parents=True)
    files = {"root.cbl": SOURCE}
    marker = "PERFORM APPLY-ADVANCE.\nPERFORM APPLY-RECEIPTS."
    for number in range(1, 8):
        body = [f'DISPLAY "HELPER-{number}-MARKER".',
            marker if number == 1 else "*> configuration source context"]
        body.extend("*> neutral descriptive context " + str(line) + " " + "detail " * 8
                    for line in range(110))
        body.extend([f"MOVE {number} TO HELPER-RESULT.",
            "APPLY-ADVANCE.\nSUBTRACT ADVANCE-AMOUNT FROM DUE-AMOUNT.\nEXIT.",
            "APPLY-RECEIPTS.\nSUBTRACT RECEIPT-AMOUNT FROM DUE-AMOUNT.\nEXIT."])
        files[f"helper-{number}.cbl"] = (
            f"IDENTIFICATION DIVISION.\nPROGRAM-ID. HELPER-{number}.\nDATA DIVISION.\n"
            "WORKING-STORAGE SECTION.\n01 HELPER-RESULT PIC 9.\n01 DUE-AMOUNT PIC 9(6).\n"
            "01 ADVANCE-AMOUNT PIC 9(6).\n01 RECEIPT-AMOUNT PIC 9(6).\nPROCEDURE DIVISION.\nMAIN.\n"
            + "\n".join(body) + "\nGOBACK.\n")
    for name, body in files.items():
        (source / name).write_text(body, encoding="utf-8")
    question = "root.cbl 的金额如何计算？"

    def respond(envelope, payload, index):
        require(index < 9 and payload["question"] == question, "Round-memory request changed or repeated")
        pages = supplied_pages(payload)
        if index == 1:
            verify_pages(source, payload, marker)
        if index == 7:
            checks["earlier_original_is_evicted_under_unchanged_default_source_budget"] = (
                not any(marker in page["source_text"] for page in pages))
            catalog = payload.get("prior_source_memory", {}).get("read_catalog", {})
            checks["earlier_read_location_remains_available_without_model_findings"] = any(
                row.get("relative_path") == "helper-1.cbl"
                and row.get("source_sha256") == sha256(source / "helper-1.cbl")
                for row in catalog.get("entries", []))
        if index < 8:
            number = index + 1 if index < 7 else 1
            path = f"helper-{number}.cbl"
            return json.dumps({"read": [{"relative_path": path, "start_line": 1,
                "end_line": len(files[path].splitlines())}]}), "stop"
        restored = verify_pages(source, payload, marker)
        checks["explicit_reread_restores_exact_evicted_original_before_answer"] = (
            restored["relative_path"] == "helper-1.cbl"
            and restored["source_text"].splitlines() == files["helper-1.cbl"].splitlines())
        main = verify_pages(source, payload)
        return f"基础金额初值为10，金额按基础金额乘以二得到20。[{main['evidence_id']}]", "stop"

    with CompletionProvider(root / "provider", respond) as provider:
        environment = write_profile(profile, provider, {"max_model_requests": 9, "max_answer_revisions": 0,
            "context_compaction_enabled": False})
        with NativeWorkbench(command, profile, environment, root) as workbench:
            indexed = workbench.analyze(source, output)
            require(indexed["job"]["status"] == "COMPLETED" and not provider.requests, "Round-memory index failed")
            result = workbench.analyze(source, output, question, answer_detail="detailed")
            require(result["result"] and not provider.errors, "Round-memory answer failed: " + "; ".join(provider.errors))
            agent = result["result"]["agent_result"]
            journal = read_journal(output)["requests"]
            checks["rereading_keeps_nine_unique_requests_and_default_source_budget"] = (
                len(provider.requests) == len(journal) == agent["metrics"]["model_requests"] == 9
                and agent["metrics"]["policy"]["max_source_characters"] == 36000
                and all(row["state"] == "completed" for row in journal)
                and {row["request_hash"] for row in journal} == {row["request_sha256"] for row in provider.requests})
            observations.append({"phase": "round_evidence_reread", "run_id": agent["run_id"],
                "model_requests": len(provider.requests), "elapsed_seconds": result["elapsed_seconds"]})
    return {"checks": checks, "observations": observations, "synthetic_model_requests": len(provider.requests),
        "fixture_sha256": {"round_evidence/" + name: sha256(source / name) for name in files}}


def run_analysis_compaction_check(command, root, checks=None, observations=None):
    """Drive multiple source-bound summary generations through the real HTTP path."""
    checks = checks if checks is not None else {}
    observations = observations if observations is not None else []
    source, output, profile = root / "source", root / "workspace", root / "profile"
    source.mkdir(parents=True)
    files = {"root.cbl": SOURCE}
    marker = "IF DUE-AMOUNT > 0\nPERFORM APPLY-ADVANCE\nEND-IF.\nPERFORM APPLY-RECEIPTS."
    for number in range(1, 15):
        body = [f'DISPLAY "CONTEXT-{number}-MARKER".', marker]
        body.extend("*> neutral descriptive context " + str(line) + " " + "detail " * 8
                    for line in range(110))
        body.extend(["GOBACK.", "APPLY-ADVANCE.\nSUBTRACT ADVANCE-AMOUNT FROM DUE-AMOUNT.\nEXIT.",
            "APPLY-RECEIPTS.\nSUBTRACT RECEIPT-AMOUNT FROM DUE-AMOUNT.\nEXIT."])
        files[f"context-{number}.cbl"] = (
            f"IDENTIFICATION DIVISION.\nPROGRAM-ID. CONTEXT-{number}.\nDATA DIVISION.\n"
            "WORKING-STORAGE SECTION.\n01 DUE-AMOUNT PIC 9(6).\n01 ADVANCE-AMOUNT PIC 9(6).\n"
            "01 RECEIPT-AMOUNT PIC 9(6).\nPROCEDURE DIVISION.\nMAIN.\n" + "\n".join(body) + "\n")
    for name, body in files.items():
        (source / name).write_text(body, encoding="utf-8")
    question = "root.cbl 的金额如何计算？"
    ordinary_turns, compactions, originals = [], [], {}
    early = {}
    followup_question = "刚才这个流程里，预收款的适用条件和后续顺序是什么？"
    followup_phase = {"active": False, "payloads": []}

    def respond(envelope, payload, index):
        if followup_phase["active"]:
            require(payload.get("question") == followup_question,
                    "Ordinary follow-up lost its own question")
            require(payload.get("schema") != "business-analysis-compaction/v1",
                    "Unchanged inherited material was compacted again")
            followup_phase["payloads"].append(payload)
            ledger = payload.get("analysis_ledger", {})
            require(ledger.get("generation") == len(compactions)
                and early["evidence_id"] in ledger.get("historical_source_references", [])
                and all(any(row.get("kind") == kind and early["evidence_id"] in row.get("evidence_ids", [])
                    for row in ledger.get("entries", [])) for kind in ("conditions", "handoffs", "open_questions")),
                "Ordinary follow-up dropped the cumulative business conditions or their original source")
            return ("此前源码中的条件是欠款大于零时才进入预收款扣减，条件分支结束后继续执行收款扣减。"
                f"该辅助流程与主程序的连接仍待查证。[{early['evidence_id']}]"), "stop"
        require(index < 32 and payload.get("question") == question,
                "Cumulative-analysis request changed or exceeded its shared budget")
        pages = supplied_pages(payload)
        for page in pages:
            verify_pages(source, payload, page["source_text"])
            originals[page["evidence_id"]] = page
            if page["relative_path"] == "context-1.cbl" and marker in page["source_text"]:
                early.update(page)
        if payload.get("schema") == "business-analysis-compaction/v1":
            task = payload["analysis_compaction"]
            require(set(task["source_ids"]) == {page["evidence_id"] for page in pages},
                    "Compaction did not supply precisely its declared originals")
            require(task["base_generation"] == len(compactions), "Compaction generation was skipped or replayed")
            entries = [{"kind": row["kind"], "text": row["text"],
                "evidence_ids": list(row["evidence_ids"]), "covers_entry_ids": [row["entry_id"]]}
                for row in task["previous_entries"]]
            represented = {identifier for row in entries for identifier in row["evidence_ids"]}
            for identifier in task["source_ids"]:
                if identifier not in represented:
                    page = originals[identifier]
                    text = ("基础金额初值为10，金额按基础金额乘以二计算。" if page["relative_path"] == "root.cbl"
                            else "该辅助流程先检查欠款为正的条件，符合时扣减预收款，随后进入收款扣减步骤。")
                    entries.append({"kind": "rules", "text": text,
                        "evidence_ids": [identifier], "covers_entry_ids": []})
            if early.get("evidence_id") in task["source_ids"] and not any(
                    row["kind"] == "conditions" for row in entries):
                for kind, text in (("conditions", "仅当前欠款为正时执行预收款扣减。"),
                        ("handoffs", "预收款条件分支结束后继续执行收款扣减。"),
                        ("open_questions", "该辅助流程如何接入主程序仍须查证；不能把独立片段当作完整调用链。")):
                    entries.append({"kind": kind, "text": text,
                        "evidence_ids": [early["evidence_id"]], "covers_entry_ids": []})
            value = {"schema": "analysis-ledger-result/v1", "task_id": task["task_id"],
                "entries": entries, "deferred_source_ids": []}
            require(len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())
                    <= task["max_output_bytes"], "Scripted cumulative analysis exceeded output allowance")
            compactions.append({"task": task, "response": value, "request_index": index})
            # Allow the public job endpoint to observe a real in-flight update.
            time.sleep(0.12)
            return json.dumps(value, ensure_ascii=False), "stop"
        ordinary_turns.append(payload)
        number = len(ordinary_turns)
        if number <= 14:
            path = f"context-{number}.cbl"
            return json.dumps({"read": [{"relative_path": path, "start_line": 1,
                "end_line": len(files[path].splitlines())}]}), "stop"
        require(number == 15 and early and len(compactions) >= 2,
                "Investigation did not reach multiple cumulative generations")
        ledger = payload.get("analysis_ledger", {})
        early_id = early["evidence_id"]
        checks["compaction_carries_early_condition_handoff_and_open_branch_in_actual_late_request"] = (
            ledger.get("generation", 0) >= 2 and ledger.get("semantic_verification") is False
            and ledger.get("summary_is_original_source") is False
            and ledger.get("citation_permission") is False
            and ledger.get("historical_sources_citation_permission") is True
            and early_id in ledger.get("historical_source_references", [])
            and all(any(row.get("kind") == kind and early_id in row.get("evidence_ids", [])
                for row in ledger.get("entries", [])) for kind in ("conditions", "handoffs", "open_questions")))
        checks["compaction_early_original_leaves_current_window_without_losing_its_citation"] = (
            not any(marker in page["source_text"] and page["relative_path"] == "context-1.cbl" for page in pages)
            and early_id in ledger.get("historical_source_references", []))
        main = verify_pages(source, payload)
        return (f"主程序把初值为10的基础金额乘以二，得到金额20。[{main['evidence_id']}] "
            f"此前读到的辅助流程只在欠款为正时扣减预收款，之后执行收款扣减；"
            f"辅助流程接入主程序的调用关系尚未查证。[{early_id}]"), "stop"

    with CompletionProvider(root / "provider", respond) as provider:
        environment = write_profile(profile, provider, {"max_model_requests": 32, "max_answer_revisions": 0})
        with NativeWorkbench(command, profile, environment, root) as workbench:
            indexed = workbench.analyze(source, output)
            require(indexed["job"]["status"] == "COMPLETED" and not provider.requests,
                    "Cumulative-analysis index failed")
            result = workbench.analyze(source, output, question, answer_detail="detailed")
            require(result["result"] and not provider.errors,
                    "Cumulative-analysis answer failed: " + "; ".join(provider.errors))
            agent = result["result"]["agent_result"]
            journal = read_journal(output)["requests"]
            trace = json.loads(Path(agent["metrics"]["quality_trace_path"]).read_text(encoding="utf-8"))
            policy = agent["metrics"]["policy"]
            checks["compaction_uses_shared_budget_and_exact_unique_wire_requests"] = (
                2 <= len(compactions) and len(ordinary_turns) == 15
                and len(provider.requests) == len(journal) == agent["metrics"]["model_requests"] <= 32
                and len([row for row in trace["rounds"] if row["stage"] == "context_compact"]) == len(compactions)
                and all(row["state"] == "completed" for row in journal)
                and {row["request_hash"] for row in journal} == {row["request_sha256"] for row in provider.requests}
                and policy["max_source_characters"] == 36000 and policy["context_compaction_enabled"] is True
                and all((provider.root / f"request-{row['index'] + 1:03d}.json").stat().st_size
                    <= policy["max_request_bytes"] for row in provider.requests))
            snapshots = [sample["progress"]["analysis_state"] for sample in result["progress_samples"]
                if sample.get("progress", {}).get("analysis_state")]
            checks["compaction_actual_http_progress_exposes_candidates_and_running_and_completed_states"] = (
                any(row.get("compaction", {}).get("status") == "running" for row in snapshots)
                and any(row.get("compaction", {}).get("status") == "completed"
                    and row["compaction"]["cycle"] >= 2 and row["findings"] for row in snapshots)
                and all(row["schema_version"] == "business-investigation-progress/v1" for row in snapshots)
                and [row["revision"] for row in snapshots] == sorted(row["revision"] for row in snapshots)
                and all("analysis-ledger-result/v1" not in json.dumps(sample.get("progress", {}))
                    for sample in result["progress_samples"]))
            checks["compaction_progress_distinguishes_global_pending_work_from_summary_questions"] = (
                any(row["counts"]["open"] > 0 and type(row.get("has_pending_work")) is bool
                    and type(row["counts"].get("global_pending")) is int for row in snapshots)
                and all(not row["counts"].get("global_pending", 0) or row.get("has_pending_work") is True
                    for row in snapshots))
            with sqlite3.connect(output / "investigation-runs.sqlite") as db:
                row = db.execute("SELECT checkpoint_json FROM investigation_runs WHERE run_id=?",
                    (agent["run_id"],)).fetchone()
                checkpoint = json.loads(row[0])
            ledger = checkpoint.get("prior_source_memory", {}).get("analysis_ledger", {})
            generations = ledger.get("generations", [])
            checks["compaction_persists_every_generation_and_unfinished_interpretation"] = (
                len(generations) == len(compactions) >= 2
                and all(row["semantic_verification"] is False and row["structural_preservation_verified"] is True
                    for row in generations)
                and all(any(entry["kind"] == "open_questions" and early["evidence_id"] in entry["evidence_ids"]
                    for entry in row["entries"]) for row in generations)
                and ledger.get("pending_task") is None)
            with sqlite3.connect(output / "versioned-evidence.sqlite") as db:
                archived = db.execute("SELECT relative_path,start_line,end_line,source_sha256,text FROM excerpts "
                    "WHERE evidence_id=?", (early["evidence_id"],)).fetchone()
            checks["compaction_final_historical_citation_is_backed_by_exact_archived_original"] = (
                archived == tuple(early[key] for key in
                    ("relative_path", "start_line", "end_line", "source_sha256", "source_text"))
                and f"[{early['evidence_id']}]" in agent["answer"]
                and any(row.get("evidence_id") == early["evidence_id"]
                    and row.get("source_sha256") == early["source_sha256"] for row in agent["evidence_refs"])
                and agent["metrics"].get("prior_memory_source_pages", 0) > 0)
            observations.append({"phase": "cumulative_analysis_compaction", "run_id": agent["run_id"],
                "model_requests": len(provider.requests), "compaction_generations": len(generations),
                "elapsed_seconds": result["elapsed_seconds"]})
            first_run, first_count = agent["run_id"], len(provider.requests)
            conversation_id = result["state"]["conversation"]["id"]
            workbench.stop()
            restored = workbench.start()
            require(restored.get("conversation", {}).get("id") == conversation_id,
                    "Compacted conversation did not reopen")
            followup_phase["active"] = True
            followup = workbench.analyze(source, output, followup_question,
                conversation_id=conversation_id, answer_detail="brief")
            require(followup["result"] and not provider.errors,
                    "Ordinary cumulative-analysis follow-up failed: " + "; ".join(provider.errors))
            next_agent = followup["result"]["agent_result"]
            checks["ordinary_followup_after_restart_inherits_cumulative_conditions_without_continue_action"] = (
                bool(followup_phase["payloads"]) and next_agent["run_id"] != first_run
                and next_agent["metrics"]["model_requests"] == len(provider.requests) - first_count
                and f"[{early['evidence_id']}]" in next_agent["answer"]
                and any(ref.get("evidence_id") == early["evidence_id"]
                    and ref.get("source_sha256") == early["source_sha256"] for ref in next_agent["evidence_refs"])
                and [row["content"] for row in followup["state"]["conversation"]["messages"]
                    if row["role"] == "user"] == [question, followup_question])
            with sqlite3.connect(output / "investigation-runs.sqlite") as db:
                followup_checkpoint = json.loads(db.execute(
                    "SELECT checkpoint_json FROM investigation_runs WHERE run_id=?", (next_agent["run_id"],)).fetchone()[0])
            inherited = followup_checkpoint.get("prior_source_memory", {}).get("analysis_ledger", {})
            checks["ordinary_followup_preserves_original_generations_and_uses_a_new_question_budget"] = (
                inherited.get("generations") == generations
                and followup_checkpoint.get("conversation_analysis_handoff", {}).get("from_run_id") == first_run
                and next_agent["metrics"]["model_requests"] < first_count)
            journal = read_journal(output)["requests"]
            checks["ordinary_followup_and_compaction_have_no_duplicate_remote_requests"] = (
                len(provider.requests) == len(journal) and all(row["state"] == "completed" for row in journal)
                and {row["request_hash"] for row in journal} == {row["request_sha256"] for row in provider.requests})
            observations.append({"phase": "ordinary_cumulative_analysis_followup", "run_id": next_agent["run_id"],
                "previous_run_id": first_run, "model_requests": next_agent["metrics"]["model_requests"],
                "compaction_generations": len(inherited.get("generations", [])),
                "elapsed_seconds": followup["elapsed_seconds"]})
    return {"checks": checks, "observations": observations, "synthetic_model_requests": len(provider.requests),
        "injected_wait_seconds": len(compactions) * 0.12,
        "fixture_sha256": {"analysis_compaction/" + name: sha256(source / name) for name in files}}


def run_sequence_selection_check(command, root, checks=None, observations=None):
    """Natural business questions must reach execution candidates beyond initializers."""
    checks = checks if checks is not None else {}
    observations = observations if observations is not None else []
    source, output, profile = root / "source", root / "workspace", root / "profile"
    source.mkdir(parents=True)

    def program(name, comment, data, body):
        return (f"*> {comment}\nIDENTIFICATION DIVISION.\nPROGRAM-ID. {name}.\nDATA DIVISION.\n"
                f"WORKING-STORAGE SECTION.\n{data}\nPROCEDURE DIVISION.\nMAIN.\n{body}\nGOBACK.\n")

    files = {f"a-init-{number}.cbl": program(f"INIT-{number}",
        "Payment collection initializes deposit suspense payment refund benefit configuration.",
        "01 CONFIG-FLAG PIC 9.", "MOVE 0 TO CONFIG-FLAG.") for number in range(7)}
    files["z-collect.cbl"] = program("COLLECT-FLOW",
        "Payment collection applies deposit suspense payment refund benefit in business sequence.",
        '01 SERVICE-NAME PIC X(16) VALUE "CREDIT-STEP".\n01 DUE-AMOUNT PIC 9(6).',
        "CALL SERVICE-NAME USING DUE-AMOUNT.")
    marker = "reserve is applied before bank debit"
    files["credit.cbl"] = program("CREDIT-STEP", "Determine eligible reserve before remaining debit.",
        "01 DUE-AMOUNT PIC 9(6).\n01 SAVED-AMOUNT PIC 9(6).",
        "\n".join(["CONTINUE."] * 500) + "\nIF SAVED-AMOUNT > 0\n"
        " SUBTRACT SAVED-AMOUNT FROM DUE-AMOUNT\n" + f' DISPLAY "{marker}"\nEND-IF.')
    for name, body in files.items():
        (source / name).write_text(body, encoding="utf-8")
    question = ("关于 payment collection，他有个收取的顺序，比如 deposit, suspense, payment refund, "
                "benefit 等等诸多因素，他是怎么样的 sequency 来扣减应收款的？怎么定义怎么写的")

    def respond(envelope, payload, index):
        require(index == 0 and payload["question"] == question, "Sequence question changed or repeated")
        page = verify_pages(source, payload, marker)
        checks["natural_sequence_question_supplies_late_execution_body_without_program_name"] = (
            payload["business_map"]["source_identity"]["status"] == "none"
            and page["relative_path"] == "credit.cbl"
            and page["end_line"] == len(files["credit.cbl"].splitlines()))
        contract = payload["response_contract"]["business_explanation"]
        checks["sequence_question_keeps_specific_contract_without_generic_inventory"] = (
            contract.get("focus") == "processing_sequence" and "Batch job" not in json.dumps(contract))
        working = payload["source_context"][0]["working_set"]
        checks["sequence_candidates_preserve_unread_and_dynamic_target_boundaries"] = (
            not working["closure_complete"] and not working["semantic_execution_verified"]
            and any(row.get("reason") == "runtime_target_unresolved" for row in working["frontier"]))
        return ("此分支先判断可用余额是否大于零，成立时从应收金额中扣减该余额；"
                "尚不能据此证明其他项目之间的完整先后。" + f"[{page['evidence_id']}]"), "stop"

    with CompletionProvider(root / "provider", respond) as provider:
        environment = write_profile(profile, provider, {"max_model_requests": 1, "max_answer_revisions": 0})
        with NativeWorkbench(command, profile, environment, root) as workbench:
            indexed = workbench.analyze(source, output)
            require(indexed["job"]["status"] == "COMPLETED" and not provider.requests, "Sequence index failed")
            result = workbench.analyze(source, output, question, answer_detail="detailed")
            require(result["result"] and not provider.errors, "Sequence answer failed: " + "; ".join(provider.errors))
            agent = result["result"]["agent_result"]
            observations.append({"phase": "natural_business_sequence", "run_id": agent["run_id"],
                "model_requests": len(provider.requests), "elapsed_seconds": result["elapsed_seconds"]})
    return {"checks": checks, "observations": observations, "synthetic_model_requests": len(provider.requests),
        "fixture_sha256": {"sequence_selection/" + name: sha256(source / name) for name in files}}


def run_checks(command, root, report=None):
    source = root / "source"
    source.mkdir()
    (source / "root.cbl").write_text(SOURCE, encoding="utf-8")
    (source / "decision.cbl").write_text(BUSINESS_SOURCE, encoding="utf-8")
    (source / "caller.cbl").write_text(BUSINESS_CALLER, encoding="utf-8")
    output, profile = root / "workspace", root / "profile"
    checks, observations = {}, []
    if report is not None:
        report.update(checks=checks, observations=observations)
    phase = {"name": "default", "count": 0, "draft": None}
    expected_prompt = [PROMPT_A]
    expected_question = [QUESTION]

    def respond(envelope, payload, index):
        require(index < 11, "Unexpected extra model attempt")
        phase["count"] += 1
        system = envelope["messages"][0]["content"]
        require(expected_prompt[0] in system, "Current saved answer instructions missing from system")
        if expected_prompt[0] == PROMPT_B:
            require(PROMPT_A not in system, "Earlier answer instructions reused")
        require(payload["question"] == expected_question[0], "Original question changed")
        if phase["name"] == "business_content":
            decision = verify_pages(source, payload, "MOVE 12 TO RESULT-CODE")
            caller = verify_pages(source, payload, "MOVE 'N' TO ALLOW-PROCESS")
            require("business_overview" in payload.get("question_investigation", {}).get(
                "analysis_plan", {}).get("intents", []), "Saved business requirements did not affect planning")
            if phase["count"] == 1:
                return "程序把 RESULT-CODE 设置为12并返回调用方。" + f"[{decision['evidence_id']}]", "stop"
            require(phase["count"] == 2 and "program_roles" in payload.get("answer_review", {}).get(
                "missing_aspects", []), "Saved business content omission was not reviewed")
            return ("REQUESTFLOW 把是否准入的判定交给 DECISION；调用正常返回12时，"
                "调用方把 ALLOW-PROCESS 设为N，走不允许后续处理的分支。"
                f"[{caller['evidence_id']}][{decision['evidence_id']}]"), "stop"
        if phase["name"] == "business_partial":
            decision = verify_pages(source, payload, "MOVE 12 TO RESULT-CODE")
            caller = verify_pages(source, payload, "MOVE 'N' TO ALLOW-PROCESS")
            require(phase["count"] == 1, "Business partial fixture ignored its one-request budget")
            return ("REQUESTFLOW 把是否准入的判定交给 DECISION；调用正常返回12时，"
                "调用方把 ALLOW-PROCESS 设为N，走不允许后续处理的分支。"
                f"[{caller['evidence_id']}][{decision['evidence_id']}] 下一步还需"), "length"
        if phase["name"] == "saved_language_repair":
            page = verify_pages(source, payload)
            require(payload.get("answer_language") == "en", "Saved English requirement did not reach local language state")
            require(phase["count"] == 1, "Local language repair unexpectedly needed another model request")
            return "TOTAL-AMOUNT = BASE-AMOUNT * 3. " + f"[{page['evidence_id']}]", "stop"
        if phase["name"] == "continue_business_english":
            decision = verify_pages(source, payload, "MOVE 12 TO RESULT-CODE")
            caller = verify_pages(source, payload, "MOVE 'N' TO ALLOW-PROCESS")
            require(payload.get("answer_language") == "en", "Continuation did not adopt saved English")
            require(phase["count"] == 1 and payload.get("draft_answer") == phase["draft"],
                    "Cross-language continuation lost its previous draft or repeated the request")
            require(payload.get("analysis_memory", {}).get("continuation_requested") is True,
                    "Cross-language continuation restarted the question")
            return ("REQUESTFLOW delegates the eligibility decision to DECISION. When that call returns 12 normally, "
                "REQUESTFLOW sets ALLOW-PROCESS to N and follows the branch that disallows further processing. "
                f"[{caller['evidence_id']}][{decision['evidence_id']}]"), "stop"
        page = verify_pages(source, payload)
        require("VALUE 10" in "\n".join(p["source_text"] for p in supplied_pages(payload)),
                "Initial input declaration was not supplied")
        cite = f"[{page['evidence_id']}]"
        short = "The final amount is twice the base amount." + cite
        full = "The base amount is initialized from VALUE 10; the program multiplies it by two to produce a final amount of 20." + cite
        if phase["name"] == "default":
            if phase["count"] == 1:
                time.sleep(20)
                return short, "stop"
            require(phase["count"] == 2 and payload.get("draft_answer"), "Automatic review missing")
            return full, "stop"
        if phase["name"] == "partial":
            require(phase["count"] == 1, "Explicit one-request fixture budget was ignored")
            return short, "stop"
        if phase["name"] == "truncated":
            require(phase["count"] == 1, "Explicit one-request fixture budget was ignored")
            return "The base amount is initialized from VALUE 10." + cite + " The final amount is", "length"
        require(payload.get("draft_answer") == phase["draft"], "Previous answer was not supplied intact")
        if phase["name"] == "continue_truncated":
            require(payload.get("draft_continuation") is True, "Truncated continuation path not exercised")
            return " twice the base amount, producing 20." + cite, "stop"
        require(payload.get("analysis_memory", {}).get("continuation_requested") is True,
                "Ordinary partial answer was restarted instead of continued")
        return phase["draft"] + " The base amount is initialized from VALUE 10, so the final amount is 20." + cite, "stop"

    with CompletionProvider(root / "provider", respond) as provider:
        environment = write_profile(profile, provider)
        # The shared acceptance helper intentionally installs a one-call policy.
        # This independent check must exercise the application's actual defaults.
        (profile / "agent-settings.json").write_text(json.dumps({"version": 1, "agent": {}}), encoding="utf-8")
        with NativeWorkbench(command, profile, environment, root) as workbench:
            indexed = workbench.analyze(source, output, timeout=120)
            require(indexed["job"]["status"] == "COMPLETED" and not provider.requests, "Offline index failed")
            workbench.request("POST", "/api/answer-instructions", {"answer_instructions": PROMPT_A})
            first = workbench.analyze(source, output, QUESTION, locale="en", answer_detail="detailed")
            agent = first["result"]["agent_result"]
            policy = agent["metrics"]["policy"]
            checks["default_policy_has_no_soft_target"] = (policy["delivery_target_seconds"] is None
                and policy["hard_question_seconds"] is None and policy["max_model_requests"] is None
                and policy["max_investigation_rounds"] is None)
            checks["slow_first_answer_is_automatically_completed"] = (len(provider.requests) == 2
                and agent["metrics"]["model_requests"] == 2 and agent["status"] == "ANALYZED")
            checks["custom_single_paragraph_has_no_local_appendix"] = (agent["answer"] == provider.requests[-1]["response_text"]
                and "\n" not in agent["answer"] and re.search(r"[\u3400-\u9fff]", agent["answer"]) is None)
            observations.append({"phase": "default", "run_id": agent["run_id"], "model_requests": 2,
                "elapsed_seconds": first["elapsed_seconds"], "answer_sha256": hashlib.sha256(agent["answer"].encode()).hexdigest()})
            # These separate fixtures intentionally exhaust one request to create
            # a manual continuation. They do not change the default-policy proof.
            (profile / "agent-settings.json").write_text(json.dumps({"version": 1,
                "agent": {"max_model_requests": 1, "max_answer_revisions": 0}}), encoding="utf-8")
            for name in ("partial", "truncated"):
                phase.update(name=name, count=0, draft=None)
                expected_prompt[0] = PROMPT_A
                workbench.request("POST", "/api/answer-instructions", {"answer_instructions": PROMPT_A})
                # Omitting conversation_id creates a separate question through
                # the normal analyze API, whose accepted status is HTTP 202.
                before = workbench.analyze(source, output, QUESTION, locale="en", answer_detail="detailed")
                original = before["state"]["conversation"]
                user, assistant = original["messages"]
                require(assistant["status"] == "partial" and bool(assistant["evidence_refs"]),
                        "Manual fixture did not produce a source-backed partial answer")
                phase.update(name="continue_" + name, count=0, draft=assistant["content"])
                expected_prompt[0] = PROMPT_B
                workbench.request("POST", "/api/answer-instructions", {"answer_instructions": PROMPT_B})
                workbench.stop()
                restored = workbench.start()
                require(restored["answer_instructions"] == PROMPT_B, "Updated instructions did not survive restart")
                continued = workbench.analyze(source, output, QUESTION, conversation_id=original["id"],
                    continue_message_id=user["id"], locale="en", answer_detail="detailed")
                latest = continued["state"]["conversation"]
                current = latest["messages"][-1]
                revisions = current.get("answer_revisions", [])
                checks[name + "_latest_prompt_and_existing_draft_supplied"] = phase["count"] == 1 and not provider.errors
                checks[name + "_prior_answer_preserved_as_revision"] = (len(latest["messages"]) == 2
                    and [m["id"] for m in latest["messages"]] == [user["id"], assistant["id"]]
                    and len(revisions) == 1 and revisions[0]["content"] == assistant["content"]
                    and revisions[0]["run_id"] == assistant["run_id"] and current["content"] != assistant["content"])
                checks[name + "_continuation_completes_without_discarding_text"] = (
                    current["status"] == "completed" and current["content"].startswith(assistant["content"]))
                require(bool(revisions), "Previous answer revision missing")
                revision = revisions[0]
                workbench.stop()
                workbench.start()
                reopened = workbench.request("GET", "/api/conversations/" + original["id"])["conversation"]
                restored_revision = reopened["messages"][-1]["answer_revisions"][0]
                reference = revision["evidence_refs"][0]["evidence_id"]
                evidence = workbench.request("GET", "/api/evidence?" + urlencode({"id": reference,
                    "conversation_id": original["id"], "message_id": assistant["id"], "revision_id": revision["revision_id"]}))
                checks[name + "_revision_and_citation_survive_restart"] = (restored_revision == revision
                    and evidence.get("run_id") == revision["run_id"] and bool(evidence.get("spans"))
                    and all(span["source_sha256"] == sha256(source / "root.cbl")
                        and span["source_text"].splitlines() == SOURCE.splitlines()[span["start_line"] - 1:span["end_line"]]
                        for span in evidence["spans"]))
                observations.append({"phase": name, "previous_run_id": before["result"]["agent_result"]["run_id"],
                    "run_id": continued["result"]["agent_result"]["run_id"], "revision_id": revision["revision_id"],
                    "answer_sha256": hashlib.sha256(current["content"].encode()).hexdigest()})
            (profile / "agent-settings.json").write_text(json.dumps({"version": 1,
                "agent": {"max_model_requests": 3, "max_answer_revisions": 1}}), encoding="utf-8")
            phase.update(name="business_content", count=0, draft=None)
            expected_prompt[0], expected_question[0] = BUSINESS_PROMPT, BUSINESS_QUESTION
            workbench.request("POST", "/api/answer-instructions", {"answer_instructions": BUSINESS_PROMPT})
            business = workbench.analyze(source, output, BUSINESS_QUESTION, locale="zh-CN", answer_detail="detailed")
            agent = business["result"]["agent_result"]
            checks["saved_business_content_drives_existing_omission_review"] = (
                phase["count"] == agent["metrics"]["model_requests"] == 2
                and "不允许后续处理" in agent["answer"]
                and "program_roles" not in agent.get("answer_completion", {}).get("missing_aspects", [])
                and agent["answer"] == provider.requests[-1]["response_text"]
                and agent.get("claims_semantically_verified") is False)
            observations.append({"phase": phase["name"], "run_id": agent["run_id"], "model_requests": phase["count"],
                "elapsed_seconds": business["elapsed_seconds"], "answer_sha256": hashlib.sha256(agent["answer"].encode()).hexdigest()})
            (profile / "agent-settings.json").write_text(json.dumps({"version": 1,
                "agent": {"max_model_requests": 1, "max_answer_revisions": 0}}), encoding="utf-8")
            # Keep the completed revision proof separate from a new genuine
            # partial turn. A truncated revision must not displace a prior
            # complete draft merely to manufacture a continuation fixture.
            phase.update(name="business_partial", count=0, draft=None)
            partial_business = workbench.analyze(source, output, BUSINESS_QUESTION,
                locale="zh-CN", answer_detail="detailed")
            partial_agent = partial_business["result"]["agent_result"]
            previous_conversation = partial_business["state"]["conversation"]
            previous_user, previous_assistant = continuation_turn(previous_conversation)
            checks["business_fixture_has_real_partial_continuation_boundary"] = (
                phase["count"] == partial_agent["metrics"]["model_requests"] == 1
                and provider.requests[-1]["finish_reason"] == "length"
                and partial_agent.get("answer_truncated") is True
                and previous_assistant["content"] == partial_agent["answer"]
                and "不允许后续处理" in partial_agent["answer"])
            observations.append({"phase": phase["name"], "run_id": partial_agent["run_id"],
                "model_requests": phase["count"], "elapsed_seconds": partial_business["elapsed_seconds"],
                "answer_sha256": hashlib.sha256(partial_agent["answer"].encode()).hexdigest()})
            phase.update(name="continue_business_english", count=0, draft=previous_assistant["content"])
            expected_prompt[0] = CROSS_LANGUAGE_PROMPT
            workbench.request("POST", "/api/answer-instructions", {"answer_instructions": CROSS_LANGUAGE_PROMPT})
            translated = workbench.analyze(source, output, BUSINESS_QUESTION,
                conversation_id=previous_conversation["id"], continue_message_id=previous_user["id"],
                locale="zh-CN", answer_detail="detailed")
            translated_agent = translated["result"]["agent_result"]
            translated_conversation = translated["state"]["conversation"]
            current = translated_conversation["messages"][-1]
            revisions = current.get("answer_revisions", [])
            checks["cross_language_continuation_uses_current_requirements_and_source"] = (
                phase["count"] == translated_agent["metrics"]["model_requests"] == 1
                and translated_agent.get("answer_language") == "en"
                and "disallows further processing" in translated_agent["answer"]
                and previous_assistant["content"] not in translated_agent["answer"]
                and re.search(r"[\u3400-\u9fff]", translated_agent["answer"]) is None)
            checks["cross_language_continuation_preserves_previous_answer_revision"] = (
                len(translated_conversation["messages"]) == 2
                and [row["id"] for row in translated_conversation["messages"]] == [previous_user["id"], previous_assistant["id"]]
                and len(revisions) == 1 and revisions[0]["content"] == previous_assistant["content"]
                and revisions[0]["run_id"] == previous_assistant["run_id"])
            require(bool(revisions), "Cross-language continuation lost the original answer")
            revision = revisions[0]
            reference = revision["evidence_refs"][0]["evidence_id"]
            historical = workbench.request("GET", "/api/evidence?" + urlencode({"id": reference,
                "conversation_id": previous_conversation["id"], "message_id": previous_assistant["id"],
                "revision_id": revision["revision_id"]}))
            checks["cross_language_continuation_keeps_historical_source_evidence"] = (
                historical.get("run_id") == previous_assistant["run_id"] and bool(historical.get("spans"))
                and all(span["source_sha256"] == sha256(source / span["relative_path"])
                    and span["source_text"].splitlines() == (source / span["relative_path"]).read_text(
                        encoding="utf-8").splitlines()[span["start_line"] - 1:span["end_line"]]
                    for span in historical["spans"]))
            observations.append({"phase": phase["name"], "previous_run_id": previous_assistant["run_id"],
                "run_id": translated_agent["run_id"], "revision_id": revision["revision_id"],
                "model_requests": phase["count"], "elapsed_seconds": translated["elapsed_seconds"],
                "answer_sha256": hashlib.sha256(translated_agent["answer"].encode()).hexdigest()})
            (profile / "agent-settings.json").write_text(json.dumps({"version": 1,
                "agent": {"max_model_requests": 1, "max_answer_revisions": 0}}), encoding="utf-8")
            phase.update(name="saved_language_repair", count=0, draft=None)
            expected_prompt[0], expected_question[0] = LANGUAGE_PROMPT, LANGUAGE_QUESTION
            workbench.request("POST", "/api/answer-instructions", {"answer_instructions": LANGUAGE_PROMPT})
            repaired = workbench.analyze(source, output, LANGUAGE_QUESTION, locale="zh-CN", answer_detail="detailed")
            agent = repaired["result"]["agent_result"]
            checks["local_formula_repair_preserves_saved_english"] = (
                phase["count"] == agent["metrics"]["model_requests"] == 1
                and agent.get("answer_language") == "en" and "BASE-AMOUNT * 2" in agent["answer"]
                and "BASE-AMOUNT * 3" not in agent["answer"] and re.search(r"[\u3400-\u9fff]", agent["answer"]) is None
                and "supplied source" in agent["answer"].lower()
                and agent.get("claim_ledger", {}).get("counts", {}).get("contradicted") == 1
                and agent.get("claims_semantically_verified") is False)
            observations.append({"phase": phase["name"], "run_id": agent["run_id"], "model_requests": phase["count"],
                "elapsed_seconds": repaired["elapsed_seconds"], "answer_sha256": hashlib.sha256(agent["answer"].encode()).hexdigest()})
            journal = read_journal(output)["requests"]
            checks["requests_recorded_once_without_provider_errors"] = (not provider.errors
                and len(provider.requests) == len(journal) == 11 and all(row["state"] == "completed" for row in journal)
                and {row["request_hash"] for row in journal} == {row["request_sha256"] for row in provider.requests})
    independent = run_independent_review_check(command, root / "independent-review", checks, observations)
    identity = run_source_identity_check(command, root / "source-identity", checks, observations)
    followup = run_followup_context_check(command, root / "followup-context", checks, observations)
    depth = run_business_depth_check(command, root / "business-depth", checks, observations)
    memory = run_round_evidence_check(command, root / "round-evidence", checks, observations)
    compaction = run_analysis_compaction_check(command, root / "analysis-compaction", checks, observations)
    sequence = run_sequence_selection_check(command, root / "sequence-selection", checks, observations)
    deductions = run_deduction_check(command, root / "local-deductions")
    for variant in deductions:
        checks["local_deduction_" + variant["variant"] + "_answer_and_citations"] = True
    return {"checks": checks, "observations": observations, "local_deduction_cases": deductions,
        "synthetic_model_requests": len(provider.requests) + sum(row["model_requests"] for row in deductions)
            + sum(result["synthetic_model_requests"] for result in (independent, identity, followup, depth, memory, compaction, sequence)),
        "fixture_sha256": {**{name: sha256(source / name) for name in ("root.cbl", "decision.cbl", "caller.cbl")},
            **independent["fixture_sha256"], **identity["fixture_sha256"], **followup["fixture_sha256"], **depth["fixture_sha256"],
            **memory["fixture_sha256"], **compaction["fixture_sha256"], **sequence["fixture_sha256"]},
        "injected_wait_seconds": 20 + compaction["injected_wait_seconds"],
        "timing_interpretation": "Injected loopback wait tests control flow, not real-model speed."}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--archive", type=Path)
    target.add_argument("--source-root", type=Path, help="Source HTTP preview; not final executable verification.")
    parser.add_argument("--source-commit", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    require(re.fullmatch(r"[0-9a-f]{40}", args.source_commit), "Invalid source commit")
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=False)
    report = {"schema_version": "investigation-continuity-check/v1", "report_execution_id": secrets.token_hex(16),
        "created_at_utc": datetime.now(timezone.utc).isoformat(), "transport_kind": "synthetic",
        "external_model_calls": 0, "paid_model_calls": 0, "real_model_accuracy": None,
        "formal_acceptance": False, "checks": {}, "errors": [], "status": "failed"}
    try:
        if args.archive:
            require(sys.platform == "win32", "Native Windows execution required")
            report.update(inspect_package(args.archive, args.source_commit))
            binary = extract_package(args.archive, root / "extracted")
            require(digest(binary) == report["binary_sha256"], "Extracted binary mismatch")
            command = [str(binary)]
        else:
            source_root = args.source_root.resolve(strict=True)
            report.update(source_provenance(source_root, args.source_commit))
            command = [sys.executable, str(source_root / "poc/desktop_app.py")]
        report.update(run_checks(command, root, report))
        if args.archive:
            current = inspect_package(args.archive, args.source_commit)
            require(all(report[key] == value for key, value in current.items()), "Package changed during check")
            require(digest(binary) == report["binary_sha256"], "Binary changed during check")
        else:
            require(source_provenance(source_root, args.source_commit)["application_sha256"]
                == report["application_sha256"], "Source changed during check")
        report["status"] = "passed" if report["checks"] and all(report["checks"].values()) else "failed"
    except Exception as error:
        report["errors"].append({"type": type(error).__name__, "message": str(error)})
    report_path = root / "INVESTIGATION-CONTINUITY.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": report["status"], "report": str(report_path), "errors": report["errors"]}))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
