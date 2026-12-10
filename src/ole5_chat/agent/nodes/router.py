"""Router node: classify the latest customer message and write route state."""

import logging

from ole5_chat import llm
from ole5_chat.agent.contracts import ResponsePacket, router_schema
from ole5_chat.agent.context import router_context
from ole5_chat.agent.prompts.router import router_prompt
from ole5_chat.agent.state import AgentState

log = logging.getLogger(__name__)

def _response_packet(state: AgentState) -> dict:
    """Collect the structured facts Router has gathered without rewriting them."""

    references = state.get("current_references", [])
    sources = list(dict.fromkeys(
        item.get("document") for item in references
        if item.get("relation") == "DIRECT" and item.get("document")
    ))
    created = state.get("created_tickets", [])
    packet = ResponsePacket(
        customer_message=next(
            (str(message.content) for message in reversed(state.get("messages", [])) if message.type == "human"),
            "",
        ),
        language=state.get("language") or state.get("identity").language,
        intent=state.get("intent"),
        search=state.get("search_result") or ({
            "outcome": state.get("search_outcome"),
            "references": references,
            "scope": state.get("search_scope"),
        } if state.get("search_outcome") else None),
        # Only the structured result emitted by the current Ticket Operator
        # worker is an authorization for Respond. Do not resurrect the
        # turn-scoped ticket_result from an earlier turn.
        ticket_operator=state.get("ticket_operator_result"),
        ticket_enquiry=state.get("ticket_enquiry_result"),
        created_ticket=created[-1] if created else None,
        pending_customer_response=state.get("pending_customer_response"),
        sources=sources or list(state.get("sources", [])),
    )
    return packet.model_dump()


def _return_pass(state: AgentState) -> dict:
    """After a worker: route its result from the worker's recorded outcome, without a model call. The message is not
    classified again, so it cannot be sent to a worker a second time as if it were new; the first pass's intent
    stays. Unresolved Search and answered explicit ticket requests go to Ticket Operator."""
    outcome = (state.get("search_result") or {}).get("outcome") or state.get("search_outcome")
    if state["last_worker"] == "search" and (outcome in {"partial", "no_answer"}
            or (outcome == "answered" and state.get("explicit_ticket_request"))):
        target, reason = "ticket_operator", f"Search outcome {outcome}: the Ticket Operator handles the request."
    else:
        target, reason = "respond", f"The {state['last_worker']} result goes to Respond."
    log.info("router  return pass worker=%s next_target=%s reason=%r", state["last_worker"], target, reason)
    update = {"next_target": target, "route_reason": reason}
    if target == "respond":
        update["response_packet"] = _response_packet({**state, **update})
    return update


def router_node(state: AgentState) -> dict:
    if state.get("last_worker"):
        return _return_pass(state)
    pending = state.get("pending_customer_response")

    schema = router_schema(pending is not None)
    context = router_context(state)
    log.info("router  pending=%s latest=%r", pending.kind if pending else "none", context["latest_customer_message"])

    try:
        router_result = llm.structured(router_prompt(state), context["conversation"], schema, node="router")
    except llm.ModelFailed as exc:
        log.error("ERROR router model call failed: %s", exc)
        update = {
            "intent": "other",
            "next_target": "respond",
            "route_reason": "Router could not classify the latest message safely.",
            "explicit_ticket_request": False,
            "urgent_request": False,
            "urgent_reason": None,
        }
        update["response_packet"] = _response_packet({**state, **update})
        return update
    
    log.info("router  intent=%s next_target=%s explicit_ticket=%s reason=%r", router_result.intent,
             router_result.next_target, router_result.explicit_ticket_request, router_result.reason)
    
    update = {
        "intent": router_result.intent,
        "next_target": router_result.next_target,
        "route_reason": router_result.reason,
        "explicit_ticket_request": router_result.explicit_ticket_request,
        "urgent_request": router_result.urgent_request,
        # Kept apart from route_reason, which the return pass overwrites; the ticket's internal note uses it.
        "urgent_reason": router_result.reason if router_result.urgent_request else None,
        # Only an other message can be courtesy alone; it lets Validate skip checks a greeting does not need.
        "courtesy_only": router_result.intent == "other" and router_result.courtesy_only,
    }
    # The step the customer's message answers, kept so the return pass can tell it from a step a worker creates.
    update["pending_before_worker"] = pending
    if update["next_target"] == "respond":
        update["response_packet"] = _response_packet({**state, **update})
    return update




