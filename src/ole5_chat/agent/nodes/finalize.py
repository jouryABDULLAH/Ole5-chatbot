"""Append the validated reply and clean current-turn state."""

import logging

from langchain_core.messages import AIMessage

from ole5_chat.agent.state import AgentState

log = logging.getLogger(__name__)


def finalize_node(state: AgentState) -> dict:
    log.info("finalize  intent=%s validation=%s refs=%d created=%d", state.get("intent"),
             state.get("validation_outcome"), len(state.get("current_references", [])),
             len(state.get("created_tickets", [])))
    result = {
        "messages": [AIMessage(content=state.get("reply") or "", additional_kwargs={
            "sources": state.get("sources", []), "source_details": state.get("source_details", [])})],
        "intent": None,
        "next_target": None,
        "last_worker": None,
        "response_packet": None,
        "input_event": None,
        "route_reason": None,
        "explicit_ticket_request": False,
        "urgent_request": False,
        "courtesy_only": False,
        "current_request": None,
        "current_references": [],
        "search_queries": [],
        "search_result": None,
        "search_outcome": None,
        "search_scope": None,
        "unresolved_information": None,
        "ticket_result": None,
        "ticket_operator_result": None,
        "ticket_enquiry_result": None,
        "answered_detail": None,
        "reply": None,
        "validation_outcome": None,
        "validation_reason": None,
        "validation_note": None,
        "validation_retries": 0,
        "sources": [],
        "source_details": [],
    }
    operator = state.get("ticket_operator_result") or {}
    if ((operator.get("action") == "show_summary" or operator.get("next_action") == "show_summary")
            and state.get("summary_shown") and state.get("draft_version") is not None):
        result["summary_delivered_version"] = state["draft_version"]
    # Kept only behind a real answer: a no-answer or partial turn's passages are not "the latest supported answer".
    if (state.get("search_outcome") == "answered" and state.get("current_references")
            and state.get("validation_outcome") != "fallback"):
        result["last_answer_evidence"] = {"evidence": state["current_references"]}
    # Kept only behind a delivered lookup, so a follow-up about a shown ticket has a record of it.
    lookup = state.get("ticket_enquiry_result") or {}
    if (lookup.get("tickets") or lookup.get("failed_lookups")) and state.get("validation_outcome") != "fallback":
        result["last_lookup"] = {"tickets": lookup.get("tickets") or [],
                                 "failed_lookups": lookup.get("failed_lookups") or [],
                                 "lookup_basis": lookup.get("lookup_basis") or []}
    return result



