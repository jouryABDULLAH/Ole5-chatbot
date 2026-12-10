"""Ticket workflow operations and authoritative turn facts, independent of model tools."""

import logging
from copy import deepcopy
from typing import Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field

from ole5_chat import products, values as ticket_values
from ole5_chat.agent.contracts import PendingCustomerResponse
from ole5_chat.agent.state import AgentState
from ole5_chat.support_core import classify as ticket_classifier
from ole5_chat.support_core.contracts import PendingIssue
from ole5_chat.support_core.detail_display import align_details
from ole5_chat.support_core.state import ChatState, TicketDraft
from ole5_chat.tickets import client as ticket_api
from ole5_chat.tickets import submit as ticket_submit
from ole5_chat.tickets.records import customer_tickets, ticket_summary

log = logging.getLogger(__name__)

SKIPPED = ("unknown", "declined")

OperatorAction = Literal["offer", "request_detail", "show_summary", "declined", "cancelled", "queued",
                         "submitted", "submission_failed", "clarify", "already_submitted", "workflow_failed"]


class OperatorOutcome(TypedDict, total=False):
    """Turn facts consumed by Router, TurnSheet, and the ticket-action guard."""

    action: OperatorAction
    reason: str
    issue_id: str | None
    issue: str | None
    requested_detail: str | None
    existing_ticket: str | None
    existing_ticket_title: str | None
    clarification_question: str | None
    confirmed_changes: list[dict]
    skipped: list[dict]
    queued_issue: str | None
    cancelled_issue: str | None
    next_issue: str | None
    next_action: OperatorAction | None
    next_requested_detail: str | None
    ticket_result: dict


class OperationResult(BaseModel):
    """Stored directly by the workflow; never reconstructed from model prose."""

    model_config = ConfigDict(extra="forbid")
    operation: str
    success: bool
    issue_id: str | None = None
    facts: dict = Field(default_factory=dict)
    error: str | None = None

    def feedback(self) -> str:
        # Detailed drafts and API payloads stay in state, outside the tool transcript.
        return self.model_dump_json(exclude_none=True)

def _confirmed_changes(before: TicketDraft, after: TicketDraft) -> list[dict]:
    """Customer-visible saved values, not requested tool arguments or classification metadata."""
    def visible(draft):
        return {
            "title": draft.title_customer or draft.title,
            "summary": draft.summary_customer or draft.summary,
            **{f"required.{key}": (draft.required_customer.get(key) or value)
               if value is not None and value not in SKIPPED else value
               for key, value in draft.required.items()},
        }
    old, new = visible(before), visible(after)
    return [{"field": key, "before": old.get(key), "after": new.get(key)}
            for key in sorted(old.keys() | new.keys()) if old.get(key) != new.get(key)]


def _current_message(state: AgentState) -> int:
    """Index of this turn's customer message; on a Submit-button turn, the index after the last message."""
    messages = state.get("messages", [])
    return len(messages) - 1 if messages and messages[-1].type == "human" else len(messages)


def _next_issue_id(state: AgentState) -> str:
    state["issues_registered"] = state.get("issues_registered", 0) + 1
    return f"issue-{state['issues_registered']}"


def _draft(state: AgentState) -> TicketDraft:
    current = state.get("ticket_draft")
    if current:
        return TicketDraft.model_validate(current)
    return TicketDraft(product=ticket_values.catalog(state["identity"].product).service)


def _pending_issue(state: AgentState) -> PendingIssue:
    """Translate the active workflow issue to the support-core contract."""
    issue = state.get("active_issue") or {
        "id": "issue-1",
        "description": "",
        "source": "no_answer",
    }
    return PendingIssue(
        text=issue.get("description", ""),
        urgent=bool(issue.get("urgent")),
        source="always_ticket" if issue.get("source") in {"always_ticket", "urgent"} else "no_answer",
    )


def _submission_state(state: AgentState, draft: TicketDraft) -> ChatState:
    issue = _pending_issue(state)
    return ChatState(
        messages=list(state.get("messages", [])),
        identity=state["identity"],
        ticket_draft=draft,
        corrections=list(state.get("corrections", [])),
        attachments=list(state.get("attachments", [])),
        phase="confirm",
        pending=[issue],
    )


def _classification_state(state: AgentState, draft: TicketDraft) -> ChatState:
    """Build classifier input without changing the graph's live state."""
    issue = _pending_issue(state)
    messages_from = (state.get("active_issue") or {}).get("messages_from", 0)
    return ChatState(
        messages=list(state.get("messages", []))[messages_from:],
        identity=state["identity"],
        ticket_draft=draft,
        corrections=list(state.get("corrections", [])),
        attachments=list(state.get("attachments", [])),
        phase="collect",
        pending=[issue],
        language=state.get("language") or state["identity"].language,
    )




WORKFLOW_FIELDS = (
    "active_issue", "pending_issues", "issues_registered", "issues_closed_at", "ticket_draft",
    "created_tickets", "attachments", "pending_customer_response", "summary_shown",
    "submission_requested", "draft_version", "summary_delivered_version", "summary_confirmed_version",
)


class TicketWorkflow:
    """One invocation. Operations run sequentially against an isolated working copy.

    Persistent state describes what waits now; outcome describes what happened this turn.
    All successful facts survive a later model failure.
    """

    def __init__(self, state: AgentState):
        self.state = dict(state)
        for key in WORKFLOW_FIELDS:
            if key in state:
                self.state[key] = deepcopy(state[key])
        self.initial_issue_id = (state.get("active_issue") or {}).get("id")
        self.delivered_version = state.get("summary_delivered_version")
        self.initial_pending = state.get("pending_customer_response")
        self.preparation_target = self.initial_issue_id if state.get("intent") == "pending_response" else None
        self.requires_preparation = False
        self.results: list[OperationResult] = []
        self.candidates: list[dict] = []
        self.lookup_error: str | None = None
        self.lookup_done = False
        self.closed = False
        self.submission_attempted = False
        self.changed = False
        self.reread = False
        self.submitted_issue: dict | None = None
        self.outcome: OperatorOutcome = {"confirmed_changes": [], "skipped": [], "ticket_result": {}}

    @property
    def explicit_preparation(self) -> bool:
        """An answered Search leads to an offer, even when a ticket was explicitly requested."""
        return bool(self.state.get("explicit_ticket_request") and self.state.get("search_outcome") != "answered")

    @property
    def may_prepare_next(self) -> bool:
        """Whether a closing operation may activate an issue with preparation already authorized."""
        queue = self.state.get("pending_issues", [])
        return bool(queue[0].get("preparation_authorized")) if queue else self.explicit_preparation

    def lookup(self) -> dict:
        if not self.lookup_done:
            self.lookup_done = True
            try:
                self.candidates = [{**ticket_summary(row), "summary": str(row.get("summary") or "")}
                                   for row in customer_tickets(self.state["identity"].email)]
            except Exception as exc:
                self.lookup_error = str(exc)
        return {"success": self.lookup_error is None, "tickets": self.candidates,
                "error": self.lookup_error}

    def record(self, operation: str, success: bool, *, error=None, **facts) -> OperationResult:
        result = OperationResult(operation=operation, success=success,
                                 issue_id=(self.state.get("active_issue") or {}).get("id"),
                                 facts=facts, error=error)
        self.results.append(result)
        log.info("ticket_operator operation=%s result=%s", operation, result.feedback())
        # A rejected call is feedback, not a reversal of an outcome already reached this turn.
        if not success and not self.outcome.get("action"):
            self.outcome.update(action="workflow_failed", reason=error)
        return result

    def fail(self, operation: str, error: str) -> OperationResult:
        return self.record(operation, False, error=error)

    def set_action(self, action: OperatorAction, issue: dict | None = None):
        issue = issue if issue is not None else self.state.get("active_issue") or {}
        self.outcome.update(action=action, issue_id=issue.get("id"), issue=issue.get("description"),
                            requested_detail=None, existing_ticket=None, clarification_question=None,
                            reason=f"Workflow completed {action}.")

    def next_interaction(self):
        issue = self.state.get("active_issue")
        if not issue:
            self.state["pending_customer_response"] = None
            return None
        draft = self.state.get("ticket_draft")
        if not draft:
            kind, item, action = "offer", None, "offer"
        else:
            missing = [key for key, value in draft.get("required", {}).items() if value is None]
            mandatory = [key for key in ticket_submit.REQUIRED if not draft.get(key)]
            if not draft.get("classified") or mandatory:
                self.set_action("workflow_failed")
                self.outcome["reason"] = "Draft classification or mandatory fields incomplete."
                return "workflow_failed"
            if missing and not issue.get("urgent"):
                kind, item, action = "detail", missing[0], "request_detail"
            else:
                kind, item, action = "summary", None, "show_summary"
        self.state["pending_customer_response"] = PendingCustomerResponse(kind=kind, issue_id=issue["id"], item=item)
        self.state["summary_shown"] = kind == "summary"
        self.state["submission_requested"] = kind == "summary"
        if self.submitted_issue:
            self.set_action("submitted", self.submitted_issue)
            self.outcome.update(next_issue=issue["description"], next_action=action, next_requested_detail=item)
        else:
            self.set_action(action)
            self.outcome["requested_detail"] = item
        return action

    def register_request(self, description: str) -> OperationResult:
        if self.closed:
            return self.fail("register_request", "This turn has already finished a preparation.")
        if not description.strip():
            return self.fail("register_request", "A request description is required.")
        if not self.lookup_done:
            return self.fail("register_request", "Submitted-ticket candidates must be loaded first.")
        active = self.state.get("active_issue")
        description = description.strip()
        normalized = " ".join(description.casefold().split())
        existing = [*([active] if active else []), *self.state.get("pending_issues", [])]
        duplicate = next((issue for issue in existing
                          if " ".join(issue["description"].casefold().split()) == normalized), None)
        if duplicate:
            return self.fail("register_request", f"Request already registered as {duplicate['id']}; use match_existing_request.")
        issue = {"id": _next_issue_id(self.state), "description": description.strip(),
                 "preparation_authorized": self.explicit_preparation,
                 "urgent": bool(self.state.get("urgent_request")),
                 "urgent_reason": self.state.get("urgent_reason") if self.state.get("urgent_request") else None,
                 "source": "urgent" if self.state.get("urgent_request") else "no_answer",
                 "messages_from": _current_message(self.state) if active else self.state.get("issues_closed_at", 0)}
        if active:
            self.state["pending_issues"] = [*self.state.get("pending_issues", []), issue]
            self.outcome["queued_issue"] = issue["description"]
            if self.outcome.get("action") not in {"request_detail", "show_summary", "offer", "workflow_failed"}:
                self.set_action("queued", issue)
        else:
            self.state["active_issue"] = issue
            self.preparation_target = issue["id"]
            self.requires_preparation = issue["preparation_authorized"]
            self.next_interaction()
        return self.record("register_request", True, registered_issue_id=issue["id"], queued=bool(active),
                           next_step=("preserve active interaction" if active else
                                      "call save_details to prepare this request" if self.requires_preparation else
                                      "offer is recorded; stop unless the latest message contains another operation"))

    def save_details(self, values: dict[str, str | None], unavailable: dict[str, str],
                     edits: dict[str, str | None] | None = None) -> OperationResult:
        operation = "save_details"
        # Conditional approval cannot send the old summary if the requested edit fails validation/classification.
        if values or unavailable or edits:
            self.changed = True
        active = self.state.get("active_issue")
        if self.closed or not active:
            return self.fail(operation, "No active preparation can be changed this turn.")
        if self.preparation_target != active["id"]:
            return self.fail(operation, "Identify the active request before changing its draft; queued requests cannot change it.")
        if not self.state.get("ticket_draft") and not (
            active.get("preparation_authorized") or
            (self.state.get("intent") == "pending_response" and
             getattr(self.initial_pending, "kind", None) == "offer" and
             self.initial_pending.issue_id == active["id"])
        ):
            if self.state.get("search_outcome") == "answered":
                return self.fail(operation, "Search answered this request. The recorded offer must be shown first; stop this turn.")
            return self.fail(operation, "Preparation requires acceptance of this issue's offer or an explicit ticket request.")
        current = _draft(self.state)
        configured = {key for keys in products.load(self.state["identity"].product).required.values() for key in keys}
        allowed = configured | set(current.required)
        if set(values) & set(unavailable):
            return self.fail(operation, "A detail cannot have both a value and an unavailable reason.")
        if (set(values) | set(unavailable)) - allowed:
            return self.fail(operation, f"Use configured detail keys: {sorted(allowed)}")
        if any(reason not in SKIPPED for reason in unavailable.values()):
            return self.fail(operation, "Unavailable reason must be unknown or declined.")
        edits = edits or {}
        if set(edits) - {"summary", "priority"}:
            return self.fail(operation, "Only summary and priority are editable ticket properties.")
        if "priority" in edits and edits["priority"] not in {
            item.value for item in ticket_values.catalog(self.state["identity"].product).priorities
        }:
            return self.fail(operation, "Choose a priority from the configured catalog.")
        details = {**values, **unavailable}
        had_draft = bool(self.state.get("ticket_draft"))
        # An empty save re-reads the conversation once per turn, so new facts reach the summary.
        unchanged = had_draft and (bool(details or edits) or self.reread) and all(
            current.required.get(k) == v for k, v in details.items()) and all(
            getattr(current, k) == v for k, v in edits.items())
        if unchanged and current.classified:
            self.next_interaction()
            return self.record(operation, True, unchanged=True, required=current.required,
                               next_interaction=self.outcome["action"])
        draft = current.model_copy(update={**edits, "required": {**current.required, **details}})
        try:
            classified_result = ({"ticket_draft": draft} if current.classified and unavailable and not values and not edits
                                 else ticket_classifier.classify(_classification_state(self.state, draft)))
            classified = classified_result.get("ticket_draft")
            self.reread = True
        except Exception as exc:
            return self.fail(operation, f"Classification failed: {exc}")
        if not isinstance(classified, TicketDraft) or not classified.classified:
            return self.fail(operation, classified_result.get("note") or "Classification failed.")
        required = dict(classified.required)
        if set(details) - set(required):
            return self.fail(operation, f"Details do not apply to the classified request. Applicable keys: {list(required)}")
        for key in required:
            if key in details:
                required[key] = details[key]
            elif current.required.get(key) is not None:
                required[key] = current.required[key]
        urgent = bool(active.get("urgent"))
        classified = classified.model_copy(update={
            "required": required, "missing": [k for k, v in required.items() if v is None],
            "unknown": [k for k, v in required.items() if v in SKIPPED],
            "urgent": urgent,
            "urgent_reason": (classified.urgent_reason or active.get("urgent_reason")) if urgent else None,
            **({"priority": edits["priority"]} if "priority" in edits else {}),
        })
        mandatory = [key for key in ticket_submit.REQUIRED if not getattr(classified, key, None)]
        if mandatory:
            return self.fail(operation, f"Mandatory ticket fields missing: {mandatory}")
        classified = align_details(classified, current, details,
                                   products.load(self.state["identity"].product).required_labels)
        self.state["ticket_draft"] = classified.model_dump()
        active["preparation_authorized"] = True
        self.state["draft_version"] = int(self.state.get("draft_version") or 0) + 1
        self.state["summary_delivered_version"] = None
        self.state["summary_confirmed_version"] = None
        self.changed = True
        changes = {c["field"]: c for c in self.outcome["confirmed_changes"]}
        for change in _confirmed_changes(current, classified) if had_draft else []:
            change["before"] = changes.get(change["field"], change)["before"]
            changes[change["field"]] = change
        for key in unavailable:
            changes.pop(f"required.{key}", None)
        self.outcome["confirmed_changes"] = [c for c in changes.values() if c["before"] != c["after"]]
        skipped = {item["item"]: item for item in self.outcome["skipped"]}
        for key in values:
            skipped.pop(key, None)
        skipped.update({key: {"item": key, "value": reason} for key, reason in unavailable.items()})
        self.outcome["skipped"] = list(skipped.values())
        self.next_interaction()
        return self.record(operation, True, required=classified.required,
                           next_interaction=self.outcome["action"],
                           instruction=("Summary ready. Stop; the customer must see it before approving submission."
                                        if self.outcome.get("action") == "show_summary" else
                                        "Save missing configured details already supplied for this issue. Otherwise stop; Respond asks the recorded detail."))

    def _advance(self):
        self.state.update(ticket_draft=None, pending_customer_response=None, summary_shown=False,
                          submission_requested=False, summary_delivered_version=None)
        self.state["issues_closed_at"] = _current_message(self.state)
        queue = list(self.state.get("pending_issues", []))
        self.state["active_issue"] = queue.pop(0) if queue else None
        self.state["pending_issues"] = queue
        active = self.state["active_issue"]
        if active and self.outcome.get("queued_issue") == active["description"]:
            self.outcome.pop("queued_issue", None)  # It is active now, not waiting behind itself.
        self.preparation_target = (active or {}).get("id")
        self.requires_preparation = bool(active and active.get("preparation_authorized"))
        self.next_interaction()
        self.closed = not self.requires_preparation

    def cancel_preparation(self) -> OperationResult:
        issue = self.state.get("active_issue")
        if self.closed or not issue or self.submission_attempted or self.outcome.get("cancelled_issue"):
            return self.fail("cancel_preparation", "No preparation can be cancelled this turn.")
        declined = getattr(self.state.get("pending_customer_response"), "kind", None) == "offer"
        self._advance()
        # Cancelling an issue does not finish interpreting the customer's entire message.
        self.closed = False
        self.outcome["cancelled_issue"] = issue["description"]
        if not self.state.get("active_issue"):
            self.set_action("declined" if declined else "cancelled", issue)
        self.state["summary_confirmed_version"] = None
        return self.record("cancel_preparation", True, cancelled_issue=issue,
                           next_interaction=self.outcome["action"],
                           next_step="call save_details for the authorized active issue" if self.requires_preparation else
                           "Cancellation and queue advancement are complete. Register or match any distinct request in the latest message; otherwise stop.")

    def confirm_submission(self) -> OperationResult:
        operation = "confirm_submission"
        issue = self.state.get("active_issue") or {}
        pending = self.state.get("pending_customer_response")
        if self.closed or self.submission_attempted:
            return self.fail(operation, "Submission has already been attempted this turn.")
        if (self.changed or not self.state.get("summary_shown") or not self.state.get("submission_requested")
                or getattr(pending, "kind", None) != "summary"
                or getattr(pending, "issue_id", None) != issue.get("id")
                or issue.get("id") != self.initial_issue_id or self.delivered_version is None
                or self.state.get("draft_version") != self.delivered_version):
            return self.fail(operation, "Submission requires approval of the unchanged, delivered current summary.")
        self.submission_attempted = True
        self.closed = True
        try:
            draft = _draft(self.state)
            created, corrections = ticket_submit.submit(_submission_state(self.state, draft), ticket_api.ticket_client())
            if not created.get("ticket_number"):
                raise ValueError("Submission returned no ticket number; do not retry automatically.")
        except Exception as exc:
            self.set_action("submission_failed", issue)
            self.outcome["ticket_result"] = {"submission_requested": True, "submission_succeeded": False,
                                             "error": str(exc)}
            return self.fail(operation, str(exc))
        record = {**created, **draft.model_dump(include={"title", "summary", "title_customer", "summary_customer",
                  "queue", "type", "subtype", "priority", "required", "required_customer", "collected", "unknown",
                  "collected_customer", "unknown_customer"}),
                  "attachments": [f["file_name"] for f in self.state.get("attachments", [])],
                  "message_index": len(self.state.get("messages", []))}
        self.state["created_tickets"] = [*self.state.get("created_tickets", []), record]
        self.state["attachments"] = []
        self.state["summary_confirmed_version"] = self.delivered_version
        self.submitted_issue = issue
        self._advance()
        self.set_action("submitted", issue)
        self.outcome["next_issue"] = (self.state.get("active_issue") or {}).get("description")
        self.outcome["ticket_result"] = {"submission_requested": True, "submission_succeeded": True,
                                         "ticket": created, "corrections": corrections}
        return self.record(operation, True, ticket_number=created["ticket_number"],
                           next_issue=self.outcome["next_issue"],
                           next_step="call save_details for the authorized active issue" if self.requires_preparation else "stop")

    def match_existing_request(self, target_type: str, target_id: str) -> OperationResult:
        operation = "match_existing_request"
        if self.closed:
            return self.fail(operation, "This turn has already finished a preparation.")
        if target_type == "submitted_ticket":
            ticket = next((t for t in self.candidates if str(t.get("ticket_number")) == target_id), None)
            if self.lookup_error or not ticket:
                return self.fail(operation, "Choose a ticket from the successful lookup candidates.")
            if not self.outcome.get("action"):
                self.set_action("already_submitted", {})
            self.outcome.update(existing_ticket=target_id,
                                existing_ticket_title=ticket.get("title_customer") or ticket.get("title"))
        elif target_type == "active_issue":
            if target_id != (self.state.get("active_issue") or {}).get("id"):
                return self.fail(operation, "That issue is not active.")
            self.preparation_target = target_id
            if self.explicit_preparation:
                self.state["active_issue"]["preparation_authorized"] = True
            self.requires_preparation = bool(self.state["active_issue"].get("preparation_authorized"))
            self.next_interaction()
        elif target_type == "queued_issue":
            issue = next((i for i in self.state.get("pending_issues", []) if i["id"] == target_id), None)
            if not issue:
                return self.fail(operation, "Choose an issue from the queue.")
            if self.explicit_preparation:
                issue["preparation_authorized"] = True
            if not self.outcome.get("action"):
                self.set_action("queued", issue)
        else:
            return self.fail(operation, "Unknown match target type.")
        return self.record(operation, True, target_type=target_type, target_id=target_id,
                           next_interaction=self.outcome["action"])

    def request_clarification(self, question: str) -> OperationResult:
        if self.outcome.get("action") in {"offer", "request_detail", "show_summary", "submitted"}:
            return self.fail("request_clarification", "A customer interaction is already recorded; do not replace it with clarification.")
        if self.closed or not question.strip():
            return self.fail("request_clarification", "A focused question is required before the turn finishes.")
        self.set_action("clarify")
        self.outcome["clarification_question"] = question.strip()
        self.closed = True
        return self.record("request_clarification", True, question=question.strip())

    def finish(self) -> dict:
        if self.requires_preparation and not self.closed and not self.state.get("ticket_draft"):
            self.fail("operator", "Explicit preparation was requested but the active draft was not prepared.")
        if not self.outcome.get("action"):
            self.fail("operator", "The operator completed no workflow operation or valid match.")
        update = {key: self.state[key] for key in WORKFLOW_FIELDS if key in self.state}
        update.update(last_worker="ticket_operator", ticket_operator_result=self.outcome,
                      ticket_result=self.outcome["ticket_result"])
        return update
