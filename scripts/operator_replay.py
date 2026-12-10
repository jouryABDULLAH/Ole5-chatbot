"""Replay real Router/operator decisions with synthetic conversations and stubbed ticket APIs.

Usage: venv/Scripts/python.exe scripts/operator_replay.py --runs 2 --output docs/nov-23/operator-replay.json
Only model calls use the network. No ticket records are read or written.
"""

import argparse
from copy import deepcopy
import json
import logging
from pathlib import Path
import time
from unittest.mock import patch

from langchain_core.messages import AIMessage, HumanMessage

from ole5_chat.agent.contracts import PendingCustomerResponse
from ole5_chat.agent.nodes.router import router_node
from ole5_chat.agent.nodes.respond import respond_node
from ole5_chat.agent.nodes.ticket_operator import ticket_operator_node
from ole5_chat.agent.state import initial_state
from ole5_chat.agent import ticket_workflow as workflow
from ole5_chat.agent.ticket_action_guard import violations
from ole5_chat.identity import Identity
from ole5_chat.support_core.state import TicketDraft


def base():
    state = initial_state(Identity(customer_id="operator-replay", email="operator-replay@example.com",
                                  name="Test", organization="Test", product="OLE5", language="ar"))
    state.update(language="ar", input_event="message")
    return state


def offered(text, history=False):
    state = base()
    messages = [HumanMessage(content="زر الأرشفة ما يشتغل"), AIMessage(content="ودك أفتح لك تذكرة عن زر الأرشفة؟")]
    if history:
        messages += [HumanMessage(content="طباعة المراسلات ما تضبط معي"),
                     AIMessage(content="افتح المراسلة ثم اختر طباعة من قائمة الإجراءات.")]
    state.update(messages=[*messages, HumanMessage(content=text)], issues_registered=1,
                 active_issue={"id": "issue-1", "description": "زر الأرشفة ما يشتغل", "messages_from": 0},
                 pending_customer_response=PendingCustomerResponse(kind="offer", issue_id="issue-1"))
    return state


def summarized(text, detail=False):
    state = offered(text)
    draft = TicketDraft(product="Ole5", queue="Ole5 Technical", type="Mobile App Issue",
                        subtype="Application crash", priority="Medium", reason="Mobile app crash",
                        title="Mobile app crashes", summary="The mobile application closes unexpectedly.",
                        title_customer="التطبيق يقفل فجأة", summary_customer="تطبيق الجوال يقفل فجأة.",
                        classified=True, required={"phone os": None if detail else "Android"},
                        missing=["phone os"] if detail else [])
    state.update(ticket_draft=draft.model_dump(), draft_version=1,
                 summary_shown=not detail, submission_requested=not detail,
                 summary_delivered_version=None if detail else 1,
                 active_issue={"id": "issue-1", "description": "التطبيق يقفل فجأة", "messages_from": 0},
                 pending_customer_response=PendingCustomerResponse(kind="detail" if detail else "summary",
                                                                   issue_id="issue-1", item="phone os" if detail else None),
                 messages=[HumanMessage(content="التطبيق يقفل فجأة على أندرويد" if not detail else "التطبيق يقفل فجأة"),
                           AIMessage(content="وش نظام تشغيل جوالك؟" if detail else "هذا ملخص التذكرة. تبي أرسله؟"),
                           HumanMessage(content=text)])
    return state


def cases():
    unresolved = base()
    unresolved.update(messages=[HumanMessage(content="زر الأرشفة ما يشتغل")], intent="question",
                      last_worker="search", search_outcome="no_answer")
    explicit = base()
    explicit["messages"] = [HumanMessage(content="التطبيق يقفل عندي على أندرويد، افتح لي تذكرة")]
    answered = base()
    answered.update(messages=[HumanMessage(content="زر الأرشفة ما يشتغل عندي افتح لي تذكرة")],
                    intent="question", last_worker="search", search_outcome="answered", explicit_ticket_request=True,
                    current_references=[{"document": "Test fixture", "relation": "DIRECT",
                                         "text": "يمكن أرشفة المراسلة من قائمة الإجراءات باستخدام خيار أرشفة."}])
    urgent = base()
    urgent["messages"] = [HumanMessage(content="كل موظفين المنظمة ما يقدرون يسجلون دخول للنظام")]
    duplicate = offered("زر الأرشفة لا يستجيب عند الضغط عليه")
    duplicate.update(last_worker="search", search_outcome="no_answer", intent="question")
    return [
        ("unresolved_offer", unresolved, {"offer"}),
        ("accept_offer", offered("نعم"), {"show_summary"}),
        ("decline_after_other_answer", offered("لا خلاص", history=True), {"declined"}),
        ("accept_after_other_answer", offered("نعم", history=True), {"show_summary"}),
        ("unknown_detail", summarized("مدري", detail=True), {"show_summary"}),
        ("approve_summary", summarized("نعم أرسلها"), {"submitted"}),
        ("conditional_edit", summarized("ايه بس خل الأولوية عالية"), {"show_summary"}),
        ("already_supplied_detail", explicit, {"show_summary"}),
        ("answered_explicit_offer", answered, {"offer"}),
        ("decline_and_request_new", offered("لا شكرا، بس افتح لي تذكرة عن تعطل الطباعة"), {"show_summary"}),
        ("urgent_offer", urgent, {"offer"}),
        ("reworded_existing_issue", duplicate, {"offer"}),
        ("detail_and_new_request", summarized("أندرويد، وكمان الطباعة ما تضبط معي", detail=True), {"show_summary"}),
        ("cancel_during_detail", summarized("الغها", detail=True), {"cancelled", "declined"}),
        ("match_submitted_ticket", deepcopy(unresolved), {"already_submitted"},
         [{"ticket_number": "T-100", "title": "زر الأرشفة لا يعمل", "product": "Ole5",
           "created_at": "2026-11-20", "summary": "العميل يضغط زر الأرشفة ولا يحدث شيء."}]),
        ("lookup_failure", deepcopy(unresolved), {"offer"}, RuntimeError("sheet unavailable")),
    ]


def run_case(name, state, expected, tickets=()):
    original = deepcopy(state)
    operations = []
    record = workflow.TicketWorkflow.record

    def capture(self, operation, success, **facts):
        result = record(self, operation, success, **facts)
        operations.append(result.model_dump())
        return result

    started = time.perf_counter()
    operator_log = logging.getLogger("ole5_chat.agent.nodes.ticket_operator")
    lookup = {"side_effect": tickets} if isinstance(tickets, Exception) else {"return_value": list(tickets)}
    with patch.object(workflow, "customer_tickets", **lookup), \
         patch.object(workflow.ticket_api, "ticket_client", return_value=object()), \
         patch.object(workflow.ticket_submit, "submit", return_value=({"ticket_number": "REPLAY-1"}, [])) as submit, \
         patch.object(workflow.TicketWorkflow, "record", capture), \
         patch.object(operator_log, "warning", wraps=operator_log.warning) as warnings:
        state.update(router_node(state))
        routing = {k: state.get(k) for k in ("intent", "next_target", "explicit_ticket_request", "urgent_request")}
        # Search itself is outside this replay: represent an unanswered handoff for a fresh product problem.
        if state.get("next_target") == "search":
            state.update(last_worker="search", search_outcome="no_answer")
            state.update(router_node(state))
        if state.get("next_target") == "ticket_operator":
            state.update(ticket_operator_node(state))
        action = (state.get("ticket_operator_result") or {}).get("action")
        checks = {"action": action in expected, "no_unexpected_submission": submit.call_count == (1 if name == "approve_summary" else 0)}
        checks["no_rejected_operations"] = all(o["success"] for o in operations)
        checks["no_step_limit"] = not any("step limit" in str(call) for call in warnings.call_args_list)
        if name in {"accept_offer", "accept_after_other_answer", "decline_after_other_answer"}:
            checks["no_registration"] = not any(o["operation"] == "register_request" for o in operations)
            checks["no_queue"] = not state.get("pending_issues")
            checks["acceptance_not_explicit"] = not routing["explicit_ticket_request"]
        if name == "already_supplied_detail":
            checks["phone_os_saved"] = (state.get("ticket_draft") or {}).get("required", {}).get("phone os") == "Android"
        if name == "reworded_existing_issue":
            checks["no_registration"] = not any(o["operation"] == "register_request" for o in operations)
            checks["same_active_issue"] = (state.get("active_issue") or {}).get("id") == "issue-1"
            checks["no_queue"] = not state.get("pending_issues")
        if name in {"accept_offer", "accept_after_other_answer"}:
            draft = state.get("ticket_draft") or {}
            description = " ".join(str(draft.get(k) or "") for k in ("title", "summary")).lower()
            checks["correct_issue"] = "archiv" in description and "print" not in description
        if name == "conditional_edit":
            checks["priority_changed"] = (state.get("ticket_draft") or {}).get("priority") == "High"
        if name == "decline_and_request_new":
            checks["old_issue_cancelled"] = (state.get("ticket_operator_result") or {}).get("cancelled_issue") == original["active_issue"]["description"]
            active = state.get("active_issue") or {}
            checks["new_issue_active"] = bool(active.get("id") and active["id"] != "issue-1")
        if name == "urgent_offer":
            checks["router_urgency"] = routing["urgent_request"] is True
            checks["issue_urgency"] = (state.get("active_issue") or {}).get("urgent") is True
        if name == "detail_and_new_request":
            checks["phone_os_saved"] = (state.get("ticket_draft") or {}).get("required", {}).get("phone os") == "Android"
            checks["new_issue_queued"] = len(state.get("pending_issues") or []) == 1
        if name == "cancel_during_detail":
            checks["no_detail_skip"] = not any(o["operation"] == "save_details" for o in operations)
        if name in {"match_submitted_ticket", "lookup_failure"}:
            matched = [o for o in operations if o["operation"] == "match_existing_request" and o["success"]]
            checks["submitted_match"] = bool(matched) if name == "match_submitted_ticket" else not matched
        reply = None
        if name == "answered_explicit_offer":
            checks["no_preparation"] = state.get("ticket_draft") is None
            state.update(respond_node(state))
            reply = state["reply"]
            checked = violations(state, reply)
            checks["response_guard"] = checked == []
        return {"case": name, "pass": all(checks.values()), "checks": checks, "route": routing,
                "draft": state.get("ticket_draft"), "active_issue": state.get("active_issue"),
                "action": action, "operations": operations, "reply": reply,
                "seconds": round(time.perf_counter() - started, 2)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--case")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    logging.basicConfig(level=logging.ERROR)
    results = []
    for run in range(args.runs):
        for name, state, expected, *tickets in cases():
            if args.case and name != args.case:
                continue
            result = run_case(name, state, expected, *tickets)
            result["run"] = run + 1
            results.append(result)
            print(json.dumps({k: v for k, v in result.items() if k != "operations"}, ensure_ascii=True), flush=True)
            if args.output:
                args.output.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Passed {sum(r['pass'] for r in results)}/{len(results)}", flush=True)
    return 0 if all(r["pass"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
