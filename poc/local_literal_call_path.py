"""Verify the conditional source path of a by-reference deduction across named dynamic calls."""

from dataclasses import dataclass, replace
from decimal import Decimal, localcontext
import re

from call_bindings import parse_call, parse_signature
from local_deduction_review import DeductionEvidence, _physical_page_lines, deduction_review_requested
from online_grounded_findings import (
    Program, Step, _ADDITIONAL, _COMPARISON, _COMPILER_RECORD, _NAME, _comparison, _describe,
    _matches_scope, _step,
)
from response_language import localized_text
from statement_facts import CobolLexError, lex_cobol, program_identifiers
from statement_parser import parse_statements
from syntax_evidence import _bodies


@dataclass(frozen=True)
class CallSite:
    target: str
    variable: str
    argument: str
    line: int
    guard: tuple


def _assigned_call(nodes):
    if len(nodes) != 2 or [n.kind for n in nodes] != ["MOVE", "CALL"]:
        return None
    move, invoke = nodes
    if any(n.children or n.exception_children or n.normal_children for n in nodes):
        return None
    literal = re.fullmatch(rf"""MOVE\s+(["'])({_NAME})\1\s+TO\s+({_NAME})""", move.text, re.I)
    if not literal or move.guards != invoke.guards:
        return None
    call = parse_call(invoke.text)
    if (not call.dynamic or call.target != literal[3].upper() or len(call.parameters) != 1
            or call.parameters[0].mode != "REFERENCE" or call.target == call.parameters[0].name):
        return None
    guard = ()
    if invoke.guards:
        comparison = _COMPARISON.fullmatch(invoke.guards[0].condition)
        if len(invoke.guards) != 1 or not invoke.guards[0].outcome or not comparison:
            return None
        guard = comparison.groups()
    return CallSite(literal[2].upper(), call.target, call.parameters[0].name, invoke.span.start_line, guard)


def _procedure(text, source_format):
    bodies, _ = _bodies(text, 1)
    if len(bodies) != 1 or bodies[0][0] != "PROCEDURE":
        return None
    _, body, start, fmt = bodies[0]
    if source_format in {"free", "fixed"} and fmt != source_format:
        return None
    if ">>" in text or any(_COMPILER_RECORD.match(line) for line in text.splitlines()):
        return None
    words = [t.value for t in lex_cobol(text, source_format=fmt, max_tokens=6000)]
    names = program_identifiers(text, source_format=fmt)
    if len(names) != 1 or not re.fullmatch(_NAME, names[0][0]):
        return None
    if (words.count("PROGRAM-ID") != 1 or words.count("PROCEDURE") != 1
            or words[words.index("PROGRAM-ID"):][:4] != ["PROGRAM-ID", ".", names[0][0], "."]
            or {"COPY", "REPLACE", "EXEC", "DECLARATIVES", "REDEFINES", "RENAMES", "BASED", "ENTRY",
                "EXTERNAL", "GLOBAL", "OCCURS", "POINTER", "SYNCHRONIZED"} & set(words)):
        return None
    header = words.index("PROCEDURE")
    parameters = parse_signature(" ".join(words[header:words.index(".", header) + 1]))
    parsed = parse_statements(body, start_line=start, source_format=fmt, max_tokens=6000)
    if not parsed.complete or not parsed.nodes or parsed.nodes[-1].text.upper().strip() != "GOBACK":
        return None
    return names[0][0], parameters, list(parsed.nodes[:-1]), words


def _parse(text, path, evidence_id, source_format):
    procedure = _procedure(text, source_format)
    if not procedure:
        return None
    name, parameters, nodes, _ = procedure
    # An entry can guard both the target assignment and the call. A forwarding
    # program can consist solely of the same two adjacent, unconditional statements.
    call = None
    if nodes and nodes[-1].kind == "IF" and not nodes[-1].else_children:
        call = _assigned_call(nodes[-1].children)
        if call:
            nodes.pop()
    elif len(nodes) >= 2:
        call = _assigned_call(nodes[-2:])
        if call:
            nodes = nodes[:-2]
    steps = tuple(_step(n) for n in nodes)
    if any(n.else_children for n in nodes) or any(not s or s.kind != "subtract" for s in steps):
        return None
    program = Program(name, path, (), evidence_id, parameters, steps, True)
    return program, call


def _supplied_original(pages, required, capture):
    """Close only a whole original whose lines are all present in this request."""
    with capture.path.open(encoding=capture.encoding) as stream:
        raw = stream.read(32004)
        if stream.read(1):
            return None
    original = raw.lstrip("\ufeff").splitlines()
    windows = []
    for page in pages:
        lines = _physical_page_lines(page)
        if (not lines or page["source_sha256"] != capture.sha256
                or original[page["start_line"] - 1:page["end_line"]] != lines):
            if page["evidence_id"] in required:
                return None
            continue
        windows.append(page)
    # Prefer a longer window at the same starting line. Keep the exact IDs of
    # the windows that supply new lines so readers can reopen them individually.
    covered_through, references = 0, []
    for page in sorted(windows, key=lambda p: (p["start_line"], -p["end_line"])):
        if page["start_line"] > covered_through + 1:
            return None
        if page["end_line"] <= covered_through:
            continue
        covered_through = page["end_line"]
        references.append(page["evidence_id"])
    if not references or covered_through != len(original):
        return None
    text = "\n".join(original)
    if len(text) > 32000:
        return None
    return text, references


_REPORT_COUNTER = re.compile(r"(?:PAGE|LINE)-(?:NO|NUMBER|COUNT)")
_REPORT_TEXT = re.compile(r"(?:MESSAGE|REPORT|DISPLAY|PRINT|NOTE|HEADING|TITLE)-(?:TEXT|LABEL|CAPTION)")
_REPORT_SWITCH = re.compile(r"(?:REPORT|DISPLAY|PRINT|SHOW)-(?:FLAG|ENABLED|SWITCH)")


def _report_storage(words):
    if not words:
        return True
    if words[:6] != ["DATA", "DIVISION", ".", "WORKING-STORAGE", "SECTION", "."]:
        return False
    fields = set()
    start = 6
    while start < len(words):
        try:
            end = words.index(".", start)
        except ValueError:
            return False
        decl = words[start:end]
        if len(decl) not in {4, 7} or decl[0] not in {"01", "77"} or decl[2] != "PIC":
            return False
        name = decl[1]
        picture = "9" if _REPORT_COUNTER.fullmatch(name) else "X"
        if (not any(check.fullmatch(name) for check in (_REPORT_TEXT, _REPORT_SWITCH, _REPORT_COUNTER))
                or name in fields or decl[3] != picture
                or len(decl) == 7 and (decl[4] != "(" or not decl[5].isdecimal() or decl[6] != ")")):
            return False
        fields.add(name)
        start = end + 1
    return True


def _report_counters(text, source_format):
    procedure = _procedure(text, source_format)
    if not procedure:
        return None
    name, parameters, nodes, words = procedure
    header = words.index("PROCEDURE")
    # Standalone programs only. Unmodelled storage, aliased data, additional
    # entry points and external files can make a display statement observable.
    if (parameters or words[:7] != ["IDENTIFICATION", "DIVISION", ".", "PROGRAM-ID", ".", name, "."]
            or not _report_storage(words[7:header])
            or words[-2:] != ["GOBACK", "."] or words.count("GOBACK") != 1):
        return None
    counters, has_text = {}, False
    for node in nodes:
        step = _step(node)
        if not step or node.else_children:
            return None
        field, _, value = step.guard
        if (step.kind == "move" and _REPORT_TEXT.fullmatch(step.receiver) and _REPORT_SWITCH.fullmatch(field)
                and value[:1] in {'"', "'"} and step.operand[:1] in {'"', "'"}):
            has_text = True
        elif (step.kind == "subtract" and _REPORT_COUNTER.fullmatch(field) and field == step.receiver
              and step.operand == "1" and value.isdecimal()):
            counters.setdefault(field, set()).add(step.line)
        else:
            return None
    return counters if has_text else None


def supplied_report_counters(pages, *, source_session, required_ids):
    """Bind a standalone display program to its complete, supplied original."""
    if not pages or not source_session or not required_ids:
        return None
    path = pages[0].get("relative_path")
    if not path or any(p.get("relative_path") != path for p in pages):
        return None
    if not set(required_ids) <= {p.get("evidence_id") for p in pages}:
        return None
    try:
        capture = source_session.capture(path)
        if any(p.get("source_sha256") != capture.sha256 for p in pages):
            return None
        original = _supplied_original(pages, required_ids, capture)
        return _report_counters(original[0], capture.source_format) if original else None
    except (ValueError, OSError, CobolLexError, KeyError):
        return None


def _example(chain, programs, language):
    # Illustrate the equality boundary only for this precise pair of amount transformations.
    first, last = chain[0], chain[-1]
    if (len(first.steps) != 1 or len(last.steps) != 1
            or any(p.steps or programs[p.name][1].guard for p in chain[1:-1])):
        return ""
    debit, refund = first.steps[0], last.steps[0]
    if (debit.guard[1] != "=" or debit.guard[2][:1] not in {"'", '"'}
            or debit.guard[0] in {debit.operand, debit.receiver} or debit.operand == debit.receiver
            or programs[first.name][1].guard != (debit.receiver, ">", "0")
            or refund.operand in {refund.receiver, debit.operand}
            or (refund.guard[0], refund.guard[2]) != (refund.operand, refund.receiver)
            or refund.guard[1] not in {"<", "<="}):
        return ""
    # Choose the first input only when it is a field. A source literal has a fixed value.
    fixed = bool(re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", debit.operand))
    amount = Decimal(debit.operand) if fixed else Decimal(20)
    with localcontext() as context:
        context.prec = max(context.prec, len(debit.operand) + 5)
        initial = max(Decimal(100), amount + 80)
        remaining = initial - amount
        final = remaining - 30
    first_debit = localized_text(language,
        f"按源码扣去 {amount}" if fixed else f"`{debit.operand}` 为 {amount}",
        f"deducting the fixed {amount}" if fixed else f"`{debit.operand}` of {amount}",
        f"按源碼扣去 {amount}" if fixed else f"`{debit.operand}` 為 {amount}")
    if refund.guard[1] == "<":
        equality = localized_text(language, f"两者相等，跳过这笔扣减，仍剩 {remaining}",
            f"equality skips the deduction and leaves {remaining}", f"兩者相等，跳過這筆扣減，仍剩 {remaining}")
    else:
        equality = localized_text(language, "两者相等，仍扣这笔退款，最终应收为 0",
            "equality applies the deduction and the final receivable is 0", "兩者相等，仍扣這筆退款，最終應收為 0")
    return localized_text(language,
        f"例如，首项条件成立，初始应收为 {initial}，{first_debit}，剩余应收就是 {remaining}。"
        f"若 `{refund.operand}` 为 30，最终应收为 {final}，若恰好为 {remaining}，{equality}。",
        f"For example, with the first condition met and an initial receivable of {initial}, "
        f"{first_debit} leaves {remaining}. If `{refund.operand}` is 30, the final receivable is {final}. "
        f"If it is {remaining}, {equality}.",
        f"例如，首項條件成立，初始應收為 {initial}，{first_debit}，剩餘應收就是 {remaining}。"
        f"若 `{refund.operand}` 為 30，最終應收為 {final}，若恰好為 {remaining}，{equality}。")


def _path_answer(chain, programs, balance, language, references):
    lead = localized_text(language,
        "按调用变量绑定到下列程序、参数布局相容、金额可准确表示且正常返回的路径，扣减顺序如下。",
        "With the call variables bound to the programs below, compatible parameter layouts, exactly representable amounts and normal return, the deductions proceed in this order.",
        "按呼叫變數繫結至下列程式、參數佈局相容、金額可準確表示且正常返回的路徑，扣減順序如下。")
    steps = []
    for program in chain:
        extra_refs = references[program.path][1:]
        extra = "".join(f" [{identifier}]" for identifier in extra_refs)
        steps.extend(_describe(program, step, language) + extra for step in program.steps)
        call = programs[program.name][1]
        if not call:
            continue
        action = localized_text(language,
            f"`{program.name}` 将 `{call.target}` 赋给 `{call.variable}`，随后通过该变量调用，并按引用传递 `{call.argument}`。",
            f"`{program.name}` assigns `{call.target}` to `{call.variable}`, calls through it and passes `{call.argument}` by reference.",
            f"`{program.name}` 將 `{call.target}` 賦給 `{call.variable}`，隨後透過該變數呼叫，並按參照傳遞 `{call.argument}`。")
        if call.guard:
            condition = _comparison(call.guard, language)
            skip = _comparison(call.guard, language, inverse=True)
            action = localized_text(language, f"接着单独判断，若{condition}，{action}若{skip}，跳过此次调用，保留当前金额。",
                f"Next, check the remaining amount independently. If {condition}, {action} If {skip}, skip the call and retain the current amount.",
                f"接著單獨判斷，若{condition}，{action}若{skip}，跳過此次呼叫，保留目前金額。")
        steps.append(f"{action} [{program.evidence}]{extra}")
    result = localized_text(language,
        f"最终应收 `{balance}` 等于进入时的应收减去各步实际扣减的金额。全部跳过时，应收保持原额。",
        f"The final receivable `{balance}` is the entry amount less each deduction that actually applied. If all are skipped, the entry amount remains.",
        f"最終應收 `{balance}` 等於進入時的應收減去各步實際扣減的金額。全部跳過時，應收保持原額。")
    illustration = _example(chain, programs, language)
    citations = " ".join(f"[{identifier}]" for program in chain for identifier in references[program.path])
    numbered = "\n".join(f"{i}. {step}" for i, step in enumerate(steps, 1))
    return f"{lead}\n\n{numbered}\n\n{result} {illustration} {citations}"


def prove_literal_call_path(question, pages, *, source_session, answer, answer_language="zh-CN",
                            correct_draft_boundary=False):
    """Return only the concrete input fields and callsites explained by this answer.

    The caller checks these names against the complete index and matches individual
    pending obligations. Runtime binding to the shown implementations is conditional.
    """
    if (not source_session or not deduction_review_requested(question) or _ADDITIONAL.search(question)
            or not re.search(r"正常返回|normal return|returns? normally", answer, re.I)
            or not re.search(r"相容|相同布局|相同佈局|兼容|compatible", answer, re.I)):
        return None
    refs = set(re.findall(r"\[(ev_page_[a-f0-9]{24})\]", answer))
    if not 2 <= len(refs) <= 8:
        return None
    captured = {row["relative_path"]: row["sha256"] for row in source_session.source_manifest()}
    programs, references, definitions = {}, {}, {}
    cited_paths = {p["relative_path"] for p in pages if p.get("evidence_id") in refs}
    if not cited_paths <= captured.keys() or not refs <= {p.get("evidence_id") for p in pages}:
        return None
    by_path = {path: [] for path in cited_paths}
    for page in pages:
        path, source = page["relative_path"], page.get("source_text", "")
        if page.get("start_line") == 1 and source and len(source) <= 32000:
            fmt = page.get("format_hint")
            for name, _, _ in program_identifiers(source, source_format=fmt if fmt in {"free", "fixed"} else "auto"):
                definitions.setdefault(name, set()).add(path)
        if path in by_path:
            by_path[path].append(page)
    for path, windows in by_path.items():
        try:
            capture = source_session.capture(path)
            if capture.sha256 != captured[path]:
                return None
            supplied = _supplied_original(windows, refs, capture)
            if not supplied:
                return None
            text, references[path] = supplied
            result = _parse(text, path, references[path][0], capture.source_format)
        except (ValueError, OSError, CobolLexError):
            return None
        if not result:
            return None
        program, call = result
        if program.name in programs or definitions.get(program.name, set()) - {path}:
            return None
        programs[program.name] = (program, call)
    incoming = {c.target for _, c in programs.values() if c}
    entries = [p for p, _ in programs.values() if p.name not in incoming]
    if len(entries) != 1:
        return None
    entry = entries[0]
    if entry.parameters or not entry.steps:
        return None
    balance = entry.steps[0].receiver
    program, call = programs[entry.name]
    chain, decisions, calls, inputs = [], [], [], set()
    path_inputs = {}
    vocabulary = []
    while True:
        if program in chain:
            return None
        chain.append(program)
        amount = balance
        if program != entry:
            if len(program.parameters) != 1 or program.parameters[0].mode != "REFERENCE":
                return None
            amount = program.parameters[0].name
        if any(s.receiver != amount for s in program.steps):
            return None
        if program.steps:
            vocabulary.append(replace(program, name=" ".join([program.name, *(c["variable"] for c in calls)])))
        decisions.extend((program, step) for step in program.steps)
        fields = path_inputs[program.path] = set()
        for step in program.steps:
            fields.update(v for v in (*step.guard, step.operand, amount) if re.fullmatch(_NAME, v))
        inputs.update(fields)
        if not call:
            if not program.steps or not calls:
                return None
            break
        if call.target not in programs or call.argument != amount:
            return None
        if program == entry and not call.guard:
            return None
        if call.guard:
            decisions.append((program, Step("call", call.guard, call.variable, amount, call.line)))
            fields.update(v for v in call.guard if re.fullmatch(_NAME, v))
            inputs.update(fields)
        callee, next_call = programs[call.target]
        calls.append({"path": program.path, "line": call.line, "variable": call.variable,
                      "target": call.target, "callee_path": callee.path})
        program, call = callee, next_call
    if len(chain) != len(programs) or not _matches_scope(
            question.replace("最终应收", "最终金额").replace("最終應收", "最終金額"), vocabulary):
        return None
    # The ordinary review also checks the ordering, inverse branches and net effect.
    assessment = DeductionEvidence([], None, True, tuple(decisions), explicit_result=True)
    draft = answer.replace("于零", "于0").replace("於零", "於0")
    if correct_draft_boundary:
        if not assessment.covered_for_source_replacement(draft):
            return None
    elif assessment.missing_aspects(draft):
        return None
    reports = {}
    report_pages = {}
    for page in pages:
        path = page["relative_path"]
        if path not in by_path and captured.get(path) == page.get("source_sha256"):
            report_pages.setdefault(path, []).append(page)
    for path, windows in report_pages.items():
        if any(_REPORT_COUNTER.search(str(p.get("source_text", "")).upper()) for p in windows):
            counters = supplied_report_counters(windows, source_session=source_session,
                required_ids=[p["evidence_id"] for p in windows])
            if counters:
                reports[path] = {"sha256": captured[path], "counters": counters}
    return {"paths": [p.path for p in chain], "calls": calls, "inputs": sorted(inputs), "result": balance,
            "path_inputs": path_inputs, "report_counters": reports,
            "answer": _path_answer(chain, programs, balance, answer_language, references)}
