"""Measure browser delivery when both required source programs can be read up front."""
import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

PREVIOUS = Path(__file__).resolve().parents[1] / "2026-11-21-local-scale-deduction"
sys.path.insert(0, str(PREVIOUS))
import browser_timing
import replay


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--product-root", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--index", action="store_true")
    parser.add_argument("--browser-executable")
    parser.add_argument("--runs", type=int, default=3)
    args = parser.parse_args()
    product = args.product_root.resolve() / "poc"
    sys.path[:0] = [str(product), str(product / "tests")]
    from agent_policy import AgentPolicy
    from analyze_source import analyze_source
    from company_api import CompanyAPIConfig, TransportResponse
    from local_progressive_acceptance import QUESTION, checked_page
    from web_app import WorkbenchState, create_server
    root = args.workspace.resolve()
    saved = root / "settings.json"
    config = CompanyAPIConfig("https://sample.example.invalid/v1", "sample", api_key="test-only")

    if args.index:
        from test_online_automatic_source_search import AutomaticSourceSearchTests
        if root.exists():
            parser.error("Select a fresh synthetic workspace for indexing.")
        root.mkdir(parents=True)
        fixture = AutomaticSourceSearchTests()
        try:
            fixture.setUp()
            extra = {"start.cbl": fixture.case.source_bytes["cash.cbl"], "return.cbl": fixture.case.source_bytes["return.cbl"]}
            corpus = replay.prepare(root, extra)
        finally:
            fixture.doCleanups()
        app = WorkbenchState(state_path=saved, policy_provider=AgentPolicy, config_provider=lambda: config)
        with patch("socket.socket.connect", side_effect=AssertionError("Offline index")):
            row = replay.run(app, {"source": str(root / "source"), "output": str(root / "output")}, {}, "index")
        assert row["status"] == "COMPLETED"
        replay.save({"corpus": corpus, "index": row}, args.result)
        return

    if not args.browser_executable or not saved.is_file():
        parser.error("Index the synthetic workspace first and select a browser.")
    fingerprint = browser_timing.product_fingerprint(product)
    result = {"product_sha256_including_web": fingerprint, "question": QUESTION, "model_delay_seconds": 2, "runs": []}
    for _ in range(args.runs):
        requests = []

        def respond(req):
            payload = json.loads(json.loads(req.body)["messages"][-1]["content"])
            pages = [p for bundle in payload.get("source_context", []) for p in bundle["pages"]]
            for p in pages:
                name = p["relative_path"]
                checked_page(p, {name: (root / "source" / name).read_bytes()})
            requests.append(sorted({p["relative_path"] for p in pages}))
            time.sleep(2)
            content = "源码不足以分析。" + "".join("[" + p["evidence_id"] + "]" for p in pages)
            return TransportResponse(200, json.dumps({"choices": [
                {"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}]}))

        def analyze(source, output, **kwargs):
            return analyze_source(source, output, transport=respond, **kwargs)

        with tempfile.TemporaryDirectory() as temp, patch("socket.socket.connect",
                side_effect=AssertionError("Unexpected model connection")):
            state = Path(temp) / "settings.json"
            shutil.copyfile(saved, state)
            app = WorkbenchState(state_path=state, analyzer=analyze, policy_provider=AgentPolicy,
                                 config_provider=lambda: config)
            frames = Path(temp) / "frames.json"
            with create_server(0, app=app, web_root=product / "web") as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    subprocess.run(["node", str(PREVIOUS / "browser_timing.cjs"), server.origin, QUESTION,
                                    str(frames), args.browser_executable], check=True, timeout=220)
                finally:
                    server.shutdown()
                    thread.join()
            observed = json.loads(frames.read_text())
            chat = app.state()["conversation"]
            message = chat["messages"][-1]
            refs = []
            for identifier in message.get("cited_evidence_ids", []):
                span, = app.evidence(identifier, chat["id"], message["id"])["spans"]
                name = span["relative_path"]
                assert span["integrity"] == "VALID"
                refs.append(checked_page(span, {name: (root / "source" / name).read_bytes()}))
        text = re.sub(r"\s+", "", observed["final"]["text"])
        required = ("1-RESERVECREDIT", "CREDIT-AMT", "NET-DUE", "REFUND-BALANCE", "跳过", "最终")
        first = observed.get("first_deduction") or {}
        observed.update(requests=requests, status=message["status"], stop_reason=message.get("stop_reason"), citations=refs,
                        passed=message["status"] == "completed" and all(t in text for t in required)
                        and bool(re.search(r"大于(?:或)?等于|相等或更大", text))
                        and first.get("in_viewport") is True and observed["final"]["in_viewport"]
                        and {r["relative_path"] for r in refs} == {"start.cbl", "return.cbl"})
        result["runs"].append(observed)
        assert fingerprint == browser_timing.product_fingerprint(product)
        replay.save(result, args.result)


if __name__ == "__main__":
    main()
