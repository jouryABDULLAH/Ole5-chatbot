"""Shared state for the owner-routing graph."""

from typing import Literal, TypedDict

from langgraph.graph import MessagesState

from ole5_chat.agent.contracts import PendingCustomerResponse, ResponsePacket
from ole5_chat.identity import Identity


class AgentState(MessagesState, total=False):
    input_event: Literal["message", "submit"] | None
    # Persistent conversation/workflow state.
    identity: Identity
    language: str | None

    active_issue: dict | None
    pending_issues: list[dict]
    issues_registered: int  # issue ids are numbered from this count, so a finished issue's id is never reused
    issues_closed_at: int  # message index where the last ticket was submitted or cancelled; the next one starts there
    ticket_draft: dict | None
    pending_customer_response: PendingCustomerResponse | None
    
    summary_shown: bool
    submission_requested: bool
    draft_version: int | None
    summary_delivered_version: int | None
    summary_confirmed_version: int | None
    attachments: list[dict]
    created_tickets: list[dict]
    
    last_answer_evidence: dict | None
    last_lookup: dict | None  # the tickets the latest ticket lookup showed, kept until the next lookup
    sources: list[str]
    source_details: list[dict]

    # Current-turn routing and workflow state.
    intent: Literal["question", "pending_response", "ticket_enquiry", "needs_ticket", "other"] | None
    next_target: Literal["search", "ticket_operator", "ticket_enquiry", "respond"] | None
    last_worker: Literal["search", "ticket_operator", "ticket_enquiry"] | None
    response_packet: ResponsePacket | None
    route_reason: str | None
    explicit_ticket_request: bool
    clarification_need: str | None  # the Router's two readings of an ambiguous message; Respond asks which one
    out_of_scope: bool  # the Router found the request outside support scope; Respond explains the boundary

    current_request: str | None
    
    search_scope: Literal["product", "outside_scope"] | None
    search_result: dict | None
    current_references: list[dict]
    search_queries: list[str]  # every wording searched this turn: the Search agent's, then find()'s own rephrasings
    pending_before_worker: PendingCustomerResponse | None  # the step the customer's message answered, before any worker ran
    search_outcome: Literal["answered", "partial", "no_answer", "failed"] | None
    unresolved_information: dict | None
    
    ticket_result: dict | None
    ticket_operator_result: dict | None
    ticket_enquiry_result: dict | None
    
    manager_action: str | None
    manager_reason: str | None
    
    answered_detail: PendingCustomerResponse | None
    reply: str | None

    validation_outcome: Literal["pass", "repair", "fallback"] | None
    validation_reason: str | None
    validation_note: str | None
    validation_retries: int


def initial_state(identity: Identity) -> AgentState:
    """Create a clean state for the graph without old-agent fields."""

    return AgentState(
        messages=[],
        input_event=None,
        identity=identity,
        language=None,
        active_issue=None,
        pending_issues=[],
        issues_registered=0,
        issues_closed_at=0,
        ticket_draft=None,
        pending_customer_response=None,
        summary_shown=False,
        submission_requested=False,
        draft_version=None,
        summary_delivered_version=None,
        summary_confirmed_version=None,
        attachments=[],
        created_tickets=[],
        last_answer_evidence=None,
        last_lookup=None,
        sources=[],
        source_details=[],
        intent=None,
        next_target=None,
        last_worker=None,
        response_packet=None,
        route_reason=None,
        explicit_ticket_request=False,
        clarification_need=None,
        out_of_scope=False,
        current_request=None,
        search_scope=None,
        search_result=None,
        current_references=[],
        search_queries=[],
        pending_before_worker=None,
        search_outcome=None,
        unresolved_information=None,
        ticket_result=None,
        ticket_operator_result=None,
        ticket_enquiry_result=None,
        manager_action=None,
        manager_reason=None,
        answered_detail=None,
        reply=None,
        validation_outcome=None,
        validation_reason=None,
        validation_note=None,
        validation_retries=0,
    )



