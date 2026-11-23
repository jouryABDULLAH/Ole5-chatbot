"""Ticket Enquiry against the real agent: for each case, a fresh session on the timing script's fixture sheet (two
tickets), the tool calls, whether code or the interpreter chose the tickets, the result, the Ticket Enquiry and turn
times, and the reply. A case whose path or tickets differ from the expected ones is flagged.

Clear any KB_* variables in the terminal first: they override .env.
Usage: venv\\Scripts\\python.exe scripts/enquiry_check.py --runs 3"""

import argparse
import time
from collections import Counter

import timing_sessions as timing  # sets the path, the environment and the per-node timing
from evals.regression_task import _turn
from evals.task import _email
from ole5_chat import sessions
from ole5_chat.agent.nodes import ticket_enquiry

OLDEST, LATEST = timing.TICKETS[0]["ticket_number"], timing.TICKETS[1]["ticket_number"]

# (messages, expected path of the last turn, expected ticket numbers of the last turn; None: not checked)
CASES = [
    ([f"وش حالة تذكرة {LATEST}؟"], "code", [LATEST]),
    (["اخر تذكرة رفعتها ايش"], "code", [LATEST]),
    (["اقدم تذكرة عندي"], "code", [OLDEST]),
    (["عندي تذكرة عن الترجمة، وش صار عليها؟"], "code", [OLDEST]),
    (["وش حالة تذكرة T-MOCK-99999999؟"], "code", []),
    (["ايش هي حالة تذاكري الموجودة"], "interpreter", [OLDEST, LATEST]),
    (["اخر تذكرة رفعتها ايش", "ايش حالتها"], "interpreter", [LATEST]),
    (["وش معنى حالة جديدة؟"], "interpreter", None),
]

seen = {}


def _recorded_tools(run):
    def wrapper(state, sink):
        try:
            return run(state, sink)
        finally:
            seen["calls"] = [(c["name"], c["args"], "error" in c) for c in sink]
    return wrapper


def _recorded_selection(select):
    def wrapper(state, sink):
        seen["selection"] = select(state, sink)
        return seen["selection"]
    return wrapper


def _recorded_node(node):
    def wrapper(state):
        result = node(state)
        seen["result"] = result["ticket_enquiry_result"]
        return result
    return wrapper


ticket_enquiry.run_ticket_tool_agent = _recorded_tools(ticket_enquiry.run_ticket_tool_agent)
ticket_enquiry._selection_from_tools = _recorded_selection(ticket_enquiry._selection_from_tools)
ticket_enquiry._ticket_enquiry_node = _recorded_node(ticket_enquiry._ticket_enquiry_node)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=1)
    runs = parser.parse_args().runs
    timing.fresh_sheets()
    flagged, code_ms, interpreter_ms = Counter(), [], []
    for run in range(1, runs + 1):
        for number, (messages, path, numbers) in enumerate(CASES, 1):
            sid, _ = sessions.start(_email())
            print(f"\n=== run {run} case {number}", flush=True)
            for text in messages:
                time.sleep(timing.PAUSE)
                seen.clear()
                timing.turn_nodes.clear()
                timing.turn_calls.clear()
                started = time.perf_counter()
                state = sessions.send(sid, text)
                seconds = time.perf_counter() - started
                turn = _turn(sid, state)
                enquiry = timing.turn_nodes.get("ticket_enquiry")
                result = seen.get("result") or {}
                went = None
                if "result" in seen:
                    went = "code" if seen.get("selection") is not None else "interpreter"
                got = [t["ticket_number"] for t in result.get("tickets") or []]
                calls = "; ".join(f"{name}({args}){' ERROR' if error else ''}"
                                  for name, args, error in seen.get("calls", [])) or "no tool"
                print(f"{seconds:5.1f}s | enquiry {enquiry or 0:4.1f}s | {turn['stage']:<18} | {text}", flush=True)
                if went:
                    print(f"        tools: {calls}", flush=True)
                    print(f"        path={went} action={result.get('action')} outcome={result.get('outcome')} "
                          f"tickets={got} failed={result.get('failed_lookups')}", flush=True)
                    calls_here = ", ".join(f"{k} {s:.1f}" for n, k, s in timing.turn_calls if n == "ticket_enquiry")
                    print(f"        enquiry model calls: {calls_here}", flush=True)
                print(f"        {turn['answer']}".replace("\n", " / "), flush=True)
            problems = []
            if went != path:
                problems.append(f"path {went}, expected {path}")
            if numbers is not None and got != numbers:
                problems.append(f"tickets {got}, expected {numbers}")
            if problems:
                flagged[number] += 1
                print(f"        FLAG: {'; '.join(problems)}", flush=True)
            if enquiry and went:
                (code_ms if went == "code" else interpreter_ms).append(enquiry)
    print("\n=== summary", flush=True)
    for number in range(1, len(CASES) + 1):
        print(f"  case {number}: {'flagged ' + str(flagged[number]) + '/' + str(runs) if flagged[number] else 'ok'}",
              flush=True)
    if code_ms:
        print(f"  ticket_enquiry median, code path:        {sorted(code_ms)[len(code_ms) // 2]:4.1f}s n={len(code_ms)}")
    if interpreter_ms:
        print(f"  ticket_enquiry median, interpreter path: "
              f"{sorted(interpreter_ms)[len(interpreter_ms) // 2]:4.1f}s n={len(interpreter_ms)}")


if __name__ == "__main__":
    main()
