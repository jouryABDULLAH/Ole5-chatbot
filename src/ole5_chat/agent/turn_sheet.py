"""One TurnSheet per Respond turn: the facts of this turn and a stage, computed from state in code.

The model never infers the workflow from flags; it reads the sheet as a note after the chat messages."""

from typing import Literal, TypedDict

from ole5_chat import products
from ole5_chat.agent.state import AgentState

Stage = Literal[
    "answered", "no_answer", "search_failed", "ticket_status", "ticket_lookup_failed",
    "offer", "detail_requested", "summary_shown",
    "submitted", "submission_failed", "preparation_stopped",
    "queued", "clarify", "already_submitted", "workflow_failed", "clarification", "out_of_scope", "other",
]


class TurnSheet(TypedDict):
    stage: Stage
    language: str
    customer_message: str | None    # this turn's message; None on a button turn
    button: str | None             # "submit" on a Submit-button turn (input_event), else None
    search: str                     # "answered with N passages" | "no answer" | "failed" | "not run"
    search_no_answer: bool          # outcome partial or no_answer and no DIRECT passage
    operator: str                   # what the ticket workflow did, in plain words, or "not run"
    issue: str | None
    requested_detail: str | None
    first_detail: bool              # the first detail asked since the offer was accepted: nothing answered or skipped yet
    skipped: str | None             # e.g. "page (unknown)"
    confirmed_changes: list[dict]   # successful edits to an existing draft this turn
    cancelled_issue: str | None
    queued_issue: str | None
    next_issue: str | None          # the queued issue offered after a submit
    transition: str | None          # one sentence when one issue stopped and the next one is offered
    ticket_number: str | None       # only when the submission succeeded
    existing_ticket: str | None     # already_submitted: the customer's ticket that has this problem
    clarification_question: str | None  # clarify: the question the ticket workflow needs answered
    clarification_need: str | None  # the Router's two readings of an ambiguous message
    current_issue: str | None       # the active issue and what it is waiting for, stated so the model need not work it out
    urgent: bool                    # the active issue is urgent: its summary is ready as soon as the offer is accepted
    next_in_queue: str | None       # the queued issues, in order
    pending_kind: str | None        # offer | detail | summary pending now, after the workflow ran
    pending_item: str | None
    remind_pending: bool            # a step is pending and this turn did not answer it
    draft: dict | None              # the ticket being prepared, when a step is pending
    explicit_ticket_request: bool
    correction: str | None          # validation note from a rejected reply
    rejected_reply: str | None


OPERATOR_FACT = {
    "offer": "offered to prepare a support ticket for the request",
    "request_detail": "needs one more detail before the ticket is complete",
    "show_summary": "prepared the ticket summary; it is shown to the customer and waits for their confirmation",
    "submitted": "submitted the ticket",
    "submission_failed": "tried to submit the ticket; the ticket was not created",
    "declined": "stopped preparing the ticket because the customer declined",
    "cancelled": "stopped preparing the ticket because the customer cancelled",
    "queued": "will handle the new request after the current one",
    "clarify": "could not read the customer's reply and needs it clarified",
    "workflow_failed": "could not complete its step because of an internal problem; nothing was lost, and anything "
                       "that was waiting still waits",
    "already_submitted": "found that this problem was already submitted in one of the customer's tickets, so no new "
                         "ticket was prepared",
}


def _detail(state: AgentState, item: str | None, language: str) -> str | None:
    """A required detail with the name the customer sees for it (products' required_labels), so every reply uses it."""
    if not item:
        return item
    label = products.load(state["identity"].product).required_labels.get(item, {}).get(language)
    return f"{item} («{label}»)" if label else item


def _current_issue(state: AgentState, language: str) -> str | None:
    active = state.get("active_issue")
    if not active:
        return None
    pending = state.get("pending_customer_response")
    waiting = {"offer": "ticket offer waiting for a yes or no",
               "detail": f"waiting for the detail: {_detail(state, getattr(pending, 'item', None), language)}",
               "summary": "summary waiting for confirmation"}.get(getattr(pending, "kind", None))
    return f"«{active.get('description')}»" + (f" ({waiting})" if waiting else "")


def build_turn_sheet(state: AgentState, language: str) -> TurnSheet:
    intent = state.get("intent") or "other"
    outcome = state.get("search_outcome") or "none"
    direct = [r for r in state.get("current_references", []) if r.get("relation") == "DIRECT"]
    # ticket_operator_result is turn-scoped (finalize clears it), so its action is this turn's whatever the intent:
    # a Submit-button turn has no customer message and no Router intent, but its action is still "submitted".
    op = state.get("ticket_operator_result") or {}
    action = op.get("action")
    result = op.get("ticket_result") or {}
    succeeded = bool(result.get("submission_succeeded"))
    pending = state.get("pending_customer_response")
    messages = state.get("messages", [])
    last = messages[-1] if messages else None

    if intent == "question" and outcome == "answered":
        stage = "answered"
    elif intent == "ticket_enquiry" and state.get("ticket_enquiry_result"):
        failed = state["ticket_enquiry_result"].get("action") == "lookup_failed"
        stage = "ticket_lookup_failed" if failed else "ticket_status"
    elif action == "submitted" and succeeded:
        stage = "submitted"
    elif action in {"submission_failed", "submitted"} and result.get("nothing_to_submit"):
        stage = "other"  # a send request with nothing waiting: Respond's other guidance answers it
    elif action in {"submission_failed", "submitted"}:
        stage = "submission_failed"
    elif action == "show_summary":
        stage = "summary_shown"
    elif action == "request_detail":
        stage = "detail_requested"
    elif action in {"declined", "cancelled"}:
        stage = "preparation_stopped"
    elif action in {"offer", "queued", "clarify", "already_submitted", "workflow_failed"}:
        stage = action
    elif intent == "other" and state.get("clarification_need"):
        stage = "clarification"  # the Router could not tell which request this is; the reply asks
    elif intent == "other" and state.get("out_of_scope"):
        stage = "out_of_scope"  # the Router found the request outside support scope
    elif intent == "other":
        stage = "other"
    elif outcome == "failed":
        stage = "search_failed"
    elif outcome in {"no_answer", "partial"}:
        stage = "no_answer"
    else:
        stage = "other"

    draft = state.get("ticket_draft") or {}
    return TurnSheet(
        stage=stage,
        language=language,
        customer_message=last.text if last is not None and last.type == "human" else None,
        button="submit" if state.get("input_event") == "submit" else None,
        search=(f"answered with {len(direct)} passages" if direct
                else ('failed: an error stopped the search, so you do not know whether the documentation covers this. '
                      'This is not "no answer".') if outcome == "failed"
                else "no answer" if outcome in {"partial", "no_answer"} else "not run"),
        search_no_answer=outcome in {"partial", "no_answer"} and not direct,
        operator=("found no ticket summary waiting to be sent; nothing was submitted"
                  if result.get("nothing_to_submit") else OPERATOR_FACT.get(action, "not run")),
        # Only the request the workflow acted on this turn; a request merely waiting is on the current-request line.
        issue=op.get("issue"),
        requested_detail=_detail(state, op.get("requested_detail"), language),
        first_detail=action == "request_detail" and all(
            value is None for value in (draft.get("required") or {}).values()),
        skipped=", ".join(f"{s.get('item')} ({s.get('value')})" for s in op.get("skipped") or []) or None,
        confirmed_changes=op.get("confirmed_changes") or [],
        cancelled_issue=op.get("cancelled_issue"),
        queued_issue=op.get("queued_issue"),
        next_issue=op.get("next_issue"),
        transition=(f"Preparation for «{op['cancelled_issue']}» was stopped; the next issue «{op.get('issue')}» "
                    "is now offered." if op.get("cancelled_issue") and action == "offer" else None),
        ticket_number=(result.get("ticket") or {}).get("ticket_number") if succeeded else None,
        # The number, then the title the ticket was submitted with, so the reply can name what it covers.
        existing_ticket=(f"{op['existing_ticket']} (title: «{op['existing_ticket_title']}»)"
                         if op.get("existing_ticket") and op.get("existing_ticket_title") else op.get("existing_ticket")),
        clarification_question=op.get("clarification_question"),
        clarification_need=state.get("clarification_need"),
        current_issue=_current_issue(state, language),
        urgent=bool((state.get("active_issue") or {}).get("urgent")),
        next_in_queue=", ".join(f"«{i.get('description')}»" for i in state.get("pending_issues") or []) or None,
        pending_kind=getattr(pending, "kind", None),
        pending_item=getattr(pending, "item", None),
        # A clarification question takes this reply; the pending step stays as it is.
        remind_pending=bool(pending) and intent != "pending_response" and not op
                       and state.get("input_event") != "submit" and not state.get("clarification_need"),
        draft=({key: draft.get(key) for key in ("title_customer", "queue", "type", "subtype", "priority", "missing")}
               if draft and pending else None),
        explicit_ticket_request=bool(state.get("explicit_ticket_request")),
        correction=state.get("validation_note"),
        rejected_reply=state.get("reply") if state.get("validation_note") else None,
    )
