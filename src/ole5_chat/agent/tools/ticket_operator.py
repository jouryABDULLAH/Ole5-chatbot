"""Six model-facing operations; all workflow decisions live in TicketWorkflow."""

from typing import Literal

from langchain_core.tools import tool

from ole5_chat.agent.ticket_workflow import TicketWorkflow


def build_ticket_operator_tools(workflow: TicketWorkflow):
    @tool
    def register_request(description: str) -> str:
        """Register a distinct support request after comparing the supplied existing-ticket and issue candidates.
        Description is self-contained, retaining the request's relevant facts in the customer's language.
        Code chooses active versus queued and uses
        Router's urgency decision. Registration does not authorize preparation or submit a ticket.
        """
        return workflow.register_request(description).feedback()

    @tool
    def save_details(values: dict[str, str | None] | None = None,
                     unavailable: dict[str, Literal["unknown", "declined"]] | None = None,
                     summary: str | None = None, priority: str | None = None) -> str:
        """Prepare the active issue after consent, or update its draft. Use configured detail keys in values.
        Omitted keys stay unchanged; null explicitly clears a detail. unavailable marks a detail unknown or
        declined. A field cannot appear in both maps. Empty arguments initialize/classify an authorized draft.
        summary and priority are optional explicit customer edits, never invented classification values.
        Check returned applicable requirements against this issue's conversation before asking for missing details.
        """
        edits = {key: value for key, value in {"summary": summary, "priority": priority}.items() if value is not None}
        return workflow.save_details(values or {}, unavailable or {}, edits).feedback()

    @tool
    def cancel_preparation() -> str:
        """Stop the active issue's preparation after a clear cancellation or offer decline. Never cancel a
        submitted ticket. A negative answer to a pending detail skips that detail instead. Queue advancement is
        automatic; never register the activated issue again. Continue handling any distinct request in the latest message.
        """
        return workflow.cancel_preparation().feedback()

    @tool(return_direct=not workflow.may_prepare_next)
    def confirm_submission() -> str:
        """Submit only after unambiguous approval of the current delivered summary. An approval conditional
        on edits requires save_details instead. Code checks issue and version. Never retry submission here; follow returned instructions for the next issue.
        """
        return workflow.confirm_submission().feedback()

    @tool
    def match_existing_request(target_type: Literal["submitted_ticket", "active_issue", "queued_issue"],
                               target_id: str) -> str:
        """Record that the request matches a supplied candidate. Use a returned ticket number or issue ID.
        Match the specific problem or requested action, not just the screen or title. No new issue is registered.
        A matching active issue may still need save_details when preparation is explicitly authorized.
        """
        return workflow.match_existing_request(target_type, target_id).feedback()

    @tool(return_direct=True)
    def request_clarification(question: str) -> str:
        """Record one focused question when the customer's intended operation or target is ambiguous.
        Preserve the pending workflow. Do not use for internal failures or missing ticket details. Ends this turn.
        """
        return workflow.request_clarification(question).feedback()

    return [register_request, save_details, cancel_preparation, confirm_submission,
            match_existing_request, request_clarification]
