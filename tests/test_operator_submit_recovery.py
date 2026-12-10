"""Workflow regressions: no live model or ticket service is used."""

from copy import deepcopy
from unittest.mock import Mock

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from ole5_chat.agent import ticket_workflow as tools
from ole5_chat.agent.contracts import PendingCustomerResponse
from ole5_chat.agent.nodes.ticket_operator import ticket_operator_node
from ole5_chat.agent.state import initial_state
from ole5_chat.agent.ticket_workflow import TicketWorkflow
from ole5_chat.agent.tools.ticket_operator import build_ticket_operator_tools
from ole5_chat.agent.turn_sheet import build_turn_sheet
from ole5_chat.identity import Identity
from ole5_chat.support_core.state import TicketDraft


def ready_state():
    state = initial_state(Identity(customer_id="test", email="ole5@example.com", name="Test",
                                   organization="Test", product="OLE5", language="en"))
    state.update(input_event="message", intent="pending_response",
                 active_issue={"id": "issue-1", "description": "Translation question", "messages_from": 0},
                 issues_registered=1,
                 pending_customer_response=PendingCustomerResponse(kind="summary", issue_id="issue-1"),
                 summary_shown=True, submission_requested=True, draft_version=1, summary_delivered_version=1,
                 ticket_draft=TicketDraft(product="Ole5", title="Translation", summary="Translation inquiry",
                    queue="Ole5 Support", type="Inquiry", subtype="General questions", reason="Feature question",
                    priority="Low", classified=True).model_dump())
    return state


def detail_state():
    state = ready_state()
    state["ticket_draft"]["required"] = {"page": None, "error text or screenshot": "old error"}
    state["ticket_draft"]["missing"] = ["page"]
    state["pending_customer_response"] = PendingCustomerResponse(kind="detail", issue_id="issue-1", item="page")
    state.update(summary_shown=False, submission_requested=False, summary_delivered_version=None)
    return state


def classifier(monkeypatch, required=None):
    def classify(state):
        draft = state["ticket_draft"]
        return {"ticket_draft": draft.model_copy(update={"classified": True,
            "required": dict(draft.required) if required is None else required,
            "queue": "Ole5 Support", "type": "Inquiry", "subtype": "General questions",
            "reason": "Request", "priority": "Low", "title": "Request", "summary": "Customer request"})}
    mock = Mock(side_effect=classify)
    monkeypatch.setattr(tools.ticket_classifier, "classify", mock)
    return mock


def submit_api(monkeypatch, error=None):
    api = Mock(side_effect=error, return_value=({"ticket_number": "TEST-1"}, []))
    monkeypatch.setattr(tools.ticket_submit, "submit", api)
    monkeypatch.setattr(tools.ticket_api, "ticket_client", lambda: object())
    return api


def test_six_fixed_tools_have_no_urgency_or_version_arguments():
    bound = {t.name: t for t in build_ticket_operator_tools(TicketWorkflow(ready_state()))}
    assert set(bound) == {"register_request", "save_details", "cancel_preparation", "confirm_submission",
                          "match_existing_request", "request_clarification"}
    assert set(bound["register_request"].args) == {"description"}
    assert bound["confirm_submission"].args == {}


@pytest.mark.parametrize("urgent", [True, False])
def test_router_urgency_is_stored_on_new_issue_only(urgent):
    state = ready_state()
    state["urgent_request"] = urgent
    workflow = TicketWorkflow(state)
    workflow.lookup()
    result = workflow.register_request("New issue")
    assert result.success and result.facts["queued"]
    assert workflow.state["pending_issues"][0]["urgent"] is urgent
    assert not workflow.state["active_issue"].get("urgent")
    assert workflow.state["pending_customer_response"] == state["pending_customer_response"]
    assert workflow.outcome["action"] == "queued"


def test_two_registrations_offer_first_and_queue_second():
    state = ready_state()
    state.update(active_issue=None, pending_customer_response=None, ticket_draft=None)
    workflow = TicketWorkflow(state)
    workflow.lookup()
    workflow.register_request("First")
    workflow.register_request("Second")
    assert workflow.outcome["action"] == "offer"
    assert workflow.outcome["issue"] == "First"
    assert workflow.outcome["queued_issue"] == "Second"


def test_failed_lookup_does_not_prevent_registration(monkeypatch):
    monkeypatch.setattr(tools, "customer_tickets", Mock(side_effect=RuntimeError("offline")))
    workflow = TicketWorkflow(ready_state())
    assert not workflow.lookup()["success"]
    assert not workflow.match_existing_request("submitted_ticket", "T-1").success
    assert workflow.register_request("Different issue").success


def test_submitted_match_uses_only_lookup_candidates(monkeypatch):
    monkeypatch.setattr(tools, "customer_tickets", lambda _: [{"ticket_number": "OLD-1", "title": "Translation", "summary": "Question"}])
    workflow = TicketWorkflow(ready_state())
    workflow.lookup()
    assert workflow.match_existing_request("submitted_ticket", "OLD-1").success
    assert workflow.outcome["existing_ticket"] == "OLD-1"
    assert workflow.outcome["existing_ticket_title"] == "Translation"
    assert not workflow.state["pending_issues"]


@pytest.mark.parametrize("target_type", ["active_issue", "queued_issue", "submitted_ticket"])
def test_invalid_match_is_a_failure(target_type):
    workflow = TicketWorkflow(ready_state())
    workflow.lookup()
    assert not workflow.match_existing_request(target_type, "invented").success
    assert workflow.finish()["ticket_operator_result"]["action"] == "workflow_failed"


def test_queued_explicit_request_cannot_edit_active_draft(monkeypatch):
    classify = classifier(monkeypatch)
    state = ready_state()
    state.update(intent="needs_ticket", explicit_ticket_request=True)
    workflow = TicketWorkflow(state)
    workflow.lookup()
    workflow.register_request("A different issue")
    assert not workflow.save_details({}, {}).success
    assert classify.call_count == 0
    assert workflow.state["ticket_draft"] == state["ticket_draft"]


@pytest.mark.parametrize("authorized", [True, False])
def test_preparation_requires_consent(monkeypatch, authorized):
    classifier(monkeypatch, {})
    state = ready_state()
    state.update(ticket_draft=None, intent="pending_response" if authorized else "question",
                 pending_customer_response=PendingCustomerResponse(kind="offer", issue_id="issue-1"))
    workflow = TicketWorkflow(state)
    assert workflow.save_details({}, {}).success is authorized
    assert bool(workflow.state["ticket_draft"]) is authorized


def test_missing_explicit_preparation_preserves_registered_offer_and_records_failure():
    state = ready_state()
    state.update(active_issue=None, ticket_draft=None, pending_customer_response=None,
                 explicit_ticket_request=True, intent="needs_ticket")
    workflow = TicketWorkflow(state)
    workflow.lookup()
    workflow.register_request("Explicit request")
    assert workflow.finish()["ticket_operator_result"]["action"] == "offer"
    assert not workflow.results[-1].success
    assert "not prepared" in workflow.results[-1].error
    assert workflow.state["pending_customer_response"].kind == "offer"


@pytest.mark.parametrize("action", ["offer", "show_summary", "clarify", "already_submitted"])
def test_rejected_call_preserves_reached_outcome_and_respond_facts(monkeypatch, action):
    monkeypatch.setattr(tools, "customer_tickets", lambda _: [
        {"ticket_number": "OLD-1", "title": "Translation", "summary": "Question"}])
    state = ready_state()
    if action == "offer":
        state.update(active_issue=None, ticket_draft=None, pending_customer_response=None,
                     intent="needs_ticket", explicit_ticket_request=False)
    workflow = TicketWorkflow(state)
    workflow.lookup()
    if action == "offer":
        assert workflow.register_request("New request").success
    elif action == "show_summary":
        classifier(monkeypatch)  # since 2026-11-24 an empty save re-reads the conversation once per turn
        assert workflow.save_details({}, {}).success
    elif action == "clarify":
        assert workflow.request_clarification("Which request do you mean?").success
    else:
        assert workflow.match_existing_request("submitted_ticket", "OLD-1").success

    before = deepcopy(workflow.outcome)
    pending = deepcopy(workflow.state["pending_customer_response"])
    sheet = build_turn_sheet({**workflow.state, **workflow.finish()}, "en")
    rejected = (workflow.save_details({}, {}) if action == "offer"
                else workflow.match_existing_request("active_issue", "invented"))

    assert not rejected.success and rejected.error
    assert workflow.results[-1] == rejected
    assert workflow.finish()["ticket_operator_result"] == before
    assert workflow.state["pending_customer_response"] == pending
    assert build_turn_sheet({**workflow.state, **workflow.finish()}, "en") == sheet


@pytest.mark.parametrize("lost_error", [None, "invented error"])
def test_page_edit_preserves_saved_error_and_supplied_value(monkeypatch, lost_error):
    classify = classifier(monkeypatch, {"page": "invented page", "error text or screenshot": lost_error})
    workflow = TicketWorkflow(detail_state())
    assert workflow.save_details({"page": "Archive"}, {}).success
    required = workflow.state["ticket_draft"]["required"]
    assert required == {"page": "Archive", "error text or screenshot": "old error"}
    assert classify.call_args.args[0]["ticket_draft"].required["page"] == "Archive"
    sheet = build_turn_sheet({**workflow.state, **workflow.finish()}, "en")
    assert any(c["field"] == "required.page" and c["after"] == "Archive" for c in sheet["confirmed_changes"])


@pytest.mark.parametrize("value", ["new error", None])
def test_explicit_edit_or_clear_is_not_replaced_by_classifier(monkeypatch, value):
    classifier(monkeypatch, {"page": None, "error text or screenshot": "old error"})
    workflow = TicketWorkflow(detail_state())
    assert workflow.save_details({"error text or screenshot": value}, {}).success
    assert workflow.state["ticket_draft"]["required"]["error text or screenshot"] == value


@pytest.mark.parametrize("reason", ["unknown", "declined"])
def test_skip_settles_detail_without_reclassification(monkeypatch, reason):
    classify = classifier(monkeypatch)
    workflow = TicketWorkflow(detail_state())
    assert workflow.save_details({}, {"page": reason}).success
    assert classify.call_count == 0
    assert workflow.state["pending_customer_response"].kind == "summary"
    assert workflow.outcome["skipped"] == [{"item": "page", "value": reason}]
    assert not any(c["field"] == "required.page" for c in workflow.outcome["confirmed_changes"])


def test_values_and_skips_are_applied_together(monkeypatch):
    classifier(monkeypatch)
    workflow = TicketWorkflow(detail_state())
    assert workflow.save_details({"page": "Archive"}, {"error text or screenshot": "unknown"}).success
    assert workflow.state["ticket_draft"]["required"] == {"page": "Archive", "error text or screenshot": "unknown"}
    assert workflow.state["draft_version"] == 2


@pytest.mark.parametrize("values,unavailable", [({"page": "Archive"}, {"page": "unknown"}),
                                               ({"invented": "value"}, {}), ({}, {"page": "invalid"})])
def test_invalid_edits_do_not_mutate_draft(monkeypatch, values, unavailable):
    classify = classifier(monkeypatch)
    state = detail_state()
    workflow = TicketWorkflow(state)
    assert not workflow.save_details(values, unavailable).success
    assert workflow.state["ticket_draft"] == state["ticket_draft"]
    assert classify.call_count == 0


def test_failed_classification_preserves_draft_and_pending(monkeypatch):
    monkeypatch.setattr(tools.ticket_classifier, "classify", lambda _: {"note": "failed"})
    state = detail_state()
    workflow = TicketWorkflow(state)
    assert not workflow.save_details({"page": "Archive"}, {}).success
    assert workflow.state["ticket_draft"] == state["ticket_draft"]
    assert workflow.state["pending_customer_response"] == state["pending_customer_response"]
    assert workflow.outcome["action"] == "workflow_failed"
    assert workflow.outcome["confirmed_changes"] == []


def test_unchanged_save_preserves_delivered_version(monkeypatch):
    classify = classifier(monkeypatch)
    state = ready_state()
    # Since 2026-11-24 an empty save re-reads the conversation, so the unchanged save repeats a saved value.
    state["ticket_draft"]["required"] = {"page": "Inbox"}
    workflow = TicketWorkflow(state)
    assert workflow.save_details({"page": "Inbox"}, {}).facts["unchanged"]
    assert workflow.state["summary_delivered_version"] == 1
    assert workflow.state["draft_version"] == 1
    assert classify.call_count == 0


@pytest.mark.parametrize("urgent", [True, False])
def test_urgent_readiness_comes_from_registered_issue(monkeypatch, urgent):
    classifier(monkeypatch, {"phone os": None})
    state = ready_state()
    state["active_issue"]["urgent"] = urgent
    workflow = TicketWorkflow(state)
    assert workflow.save_details({}, {}, {"summary": "Changed request"}).success
    assert workflow.outcome["action"] == ("show_summary" if urgent else "request_detail")
    assert workflow.state["ticket_draft"]["urgent"] is urgent


def test_classifier_cannot_collect_unsupplied_details_from_other_issues(monkeypatch):
    classify = classifier(monkeypatch, {"phone os": None})
    reads = classify.side_effect
    # The classifier extracts only what its input messages contain.
    classify.side_effect = lambda s: {"ticket_draft": reads(s)["ticket_draft"].model_copy(update={"required": {
        "phone os": "OLD iOS" if "OLD iOS" in str(s["messages"]) else None}})}
    state = ready_state()
    state["messages"] = [HumanMessage(content="Old request uses OLD iOS"), HumanMessage(content="New request")]
    # Since 2026-11-24 the classifier reads this issue's messages, which start at messages_from.
    state["active_issue"]["messages_from"] = 1
    workflow = TicketWorkflow(state)
    assert workflow.save_details({}, {}, {"summary": "New request"}).success
    assert workflow.state["ticket_draft"]["required"] == {"phone os": None}
    assert "OLD iOS" not in str(classify.call_args.args[0]["messages"])


def test_reverted_edits_do_not_reach_respond(monkeypatch):
    classifier(monkeypatch)
    state = detail_state()
    state["ticket_draft"]["required"]["page"] = "Archive"
    workflow = TicketWorkflow(state)
    workflow.save_details({"page": "Inbox"}, {})
    workflow.save_details({"page": "Archive"}, {})
    assert not any(c["field"] == "required.page" for c in workflow.outcome["confirmed_changes"])


def test_detail_update_and_queued_request_preserve_both_facts(monkeypatch):
    classifier(monkeypatch)
    workflow = TicketWorkflow(detail_state())
    workflow.lookup()
    workflow.save_details({"page": "Archive"}, {})
    workflow.register_request("Search is slow")
    sheet = build_turn_sheet({**workflow.state, **workflow.finish()}, "en")
    assert sheet["stage"] == "summary_shown"
    assert sheet["queued_issue"] == "Search is slow"
    assert sheet["confirmed_changes"]


def test_cancel_keeps_stopped_issue_and_offers_next():
    state = ready_state()
    state["pending_issues"] = [{"id": "issue-2", "description": "Search is slow"}]
    workflow = TicketWorkflow(state)
    assert workflow.cancel_preparation().success
    sheet = build_turn_sheet({**workflow.state, **workflow.finish()}, "en")
    assert sheet["stage"] == "offer"
    assert sheet["cancelled_issue"] == "Translation question"
    assert "Search is slow" in sheet["transition"]
    assert not workflow.closed


def test_cancel_without_active_issue_fails():
    state = ready_state()
    state["active_issue"] = None
    assert not TicketWorkflow(state).cancel_preparation().success


def test_submission_receipt_and_next_offer_both_reach_respond(monkeypatch):
    api = submit_api(monkeypatch)
    state = ready_state()
    state["pending_issues"] = [{"id": "issue-2", "description": "Search is slow"}]
    state["attachments"] = [{"file_name": "example.png"}]
    workflow = TicketWorkflow(state)
    assert workflow.confirm_submission().success
    assert not workflow.confirm_submission().success
    sheet = build_turn_sheet({**workflow.state, **workflow.finish()}, "en")
    assert sheet["stage"] == "submitted"
    assert sheet["ticket_number"] == "TEST-1"
    assert sheet["issue"] == "Translation question"
    assert sheet["next_issue"] == "Search is slow"
    assert workflow.state["created_tickets"][0]["attachments"] == ["example.png"]
    assert workflow.state["attachments"] == []
    assert api.call_count == 1
    assert state["created_tickets"] == []  # caller state stays isolated


@pytest.mark.parametrize("version,delivered", [(2, 1), (1, None)])
def test_stale_or_undelivered_summary_never_calls_api(monkeypatch, version, delivered):
    api = submit_api(monkeypatch)
    state = ready_state()
    state.update(draft_version=version, summary_delivered_version=delivered)
    workflow = TicketWorkflow(state)
    assert not workflow.confirm_submission().success
    assert api.call_count == 0
    assert workflow.state["pending_customer_response"].kind == "summary"


def test_edit_then_submit_in_same_turn_is_rejected(monkeypatch):
    classifier(monkeypatch)
    api = submit_api(monkeypatch)
    workflow = TicketWorkflow(ready_state())
    assert workflow.save_details({}, {}, {"summary": "Changed request"}).success
    assert not workflow.confirm_submission().success
    assert api.call_count == 0
    assert workflow.state["summary_delivered_version"] is None


def test_api_failure_preserves_summary_and_does_not_retry(monkeypatch):
    api = submit_api(monkeypatch, RuntimeError("connection lost"))
    workflow = TicketWorkflow(ready_state())
    assert not workflow.confirm_submission().success
    assert not workflow.confirm_submission().success
    assert workflow.outcome["action"] == "submission_failed"
    assert workflow.state["summary_delivered_version"] == 1
    assert api.call_count == 1


def test_clarification_is_a_tool_outcome_and_preserves_pending():
    state = ready_state()
    workflow = TicketWorkflow(state)
    assert workflow.request_clarification("Do you mean this ticket or another request?").success
    sheet = build_turn_sheet({**state, **workflow.finish()}, "en")
    assert sheet["stage"] == "clarify"
    assert sheet["clarification_question"] == "Do you mean this ticket or another request?"
    assert workflow.state["pending_customer_response"] == state["pending_customer_response"]


def test_empty_clarification_is_rejected():
    assert not TicketWorkflow(ready_state()).request_clarification(" ").success


def test_tool_model_failure_after_save_keeps_successful_facts(monkeypatch, operator_model):
    classifier(monkeypatch)
    operator_model.call("save_details", values={"page": "Archive"})
    operator_model.fail(RuntimeError("model disconnected"))
    result = ticket_operator_node(detail_state())
    assert result["ticket_operator_result"]["action"] == "show_summary"
    assert result["ticket_draft"]["required"]["page"] == "Archive"


def test_no_tool_call_is_failure_not_model_invented_success(operator_model):
    result = ticket_operator_node(ready_state())
    assert result["ticket_operator_result"]["action"] == "workflow_failed"
    assert result["pending_customer_response"].kind == "summary"


def test_explicit_request_uses_registration_then_save_without_interpreter(monkeypatch, operator_model, model):
    classifier(monkeypatch, {})
    state = ready_state()
    state.update(active_issue=None, ticket_draft=None, pending_customer_response=None,
                 intent="needs_ticket", explicit_ticket_request=True)
    operator_model.call("register_request", description="New request")
    operator_model.call("save_details")
    result = ticket_operator_node(state)
    assert result["ticket_operator_result"]["action"] == "show_summary"
    assert model.calls == []


# Requirement changed 2026-11-17: Bug asks no details; Mobile App Issue asks only the phone's operating system.
@pytest.mark.parametrize('ticket_type,subtype,asked', [
    ('Mobile App Issue', 'Application crash', {'phone os': 'iOS 17'}),
    ('Bug', 'Software malfunction', {}),
    ('Inquiry', 'General questions', {}),
])
def test_required_details_come_from_the_ticket_type(model, ticket_type, subtype, asked):
    from ole5_chat.support_core.classify import classify
    from ole5_chat.support_core.contracts import Classification
    state = detail_state()
    # The model leaves out the bug's required list and keeps one value it heard; the code restores the list.
    model.add(Classification(
        queue='Ole5 Technical', type=ticket_type, subtype=subtype, reason='Issue - archive button',
        priority='Medium', title='Archive button fails', summary='The archive button fails.',
        title_customer='Archive button fails', summary_customer='The archive button fails.',
        confidence='high', queue_reason='Product behaviour', collected={},
        required={'phone os': 'iOS 17'} if ticket_type != 'Inquiry' else {'colour': None}))
    result = classify(tools._classification_state(state, TicketDraft(product='Ole5')))
    assert result['ticket_draft'].required == asked
    assert result['ticket_draft'].missing == [key for key, value in asked.items() if value is None]


def test_null_customer_wording_for_an_unanswered_detail_is_dropped_not_refused(model):
    from ole5_chat.support_core.classify import classify
    from ole5_chat.support_core.contracts import Classification
    # The model writes null for the detail not given, as it does in required; the classification still stands.
    model.add(Classification.model_validate({
        'queue': 'Ole5 Technical', 'type': 'Bug', 'subtype': 'Software malfunction',
        'reason': 'Issue - archive button', 'priority': 'Medium', 'title': 'Archive button fails',
        'summary': 'The archive button fails.', 'confidence': 'high', 'queue_reason': 'Product behaviour',
        'required': {'page': None, 'error text or screenshot': 'Access denied'},
        'required_customer': {'page': None, 'error text or screenshot': 'Access denied'}}))
    result = classify(tools._classification_state(detail_state(), TicketDraft(product='Ole5')))
    assert result['ticket_draft'].required_customer == {'error text or screenshot': 'Access denied'}


@pytest.mark.parametrize("action,delivered", [("show_summary", True), ("workflow_failed", False), ("clarify", False)])
def test_finalize_records_delivery_only_for_a_summary_response(action, delivered):
    from ole5_chat.agent.nodes.finalize import finalize_node
    state = ready_state()
    state.update(draft_version=2, summary_delivered_version=None,
                 ticket_operator_result={"action": action}, reply="Reply", validation_outcome="pass")
    result = finalize_node(state)
    assert (result.get("summary_delivered_version") == 2) is delivered


def test_router_urgency_survives_worker_return_and_is_cleared_after_reply(model):
    from ole5_chat.agent.contracts import RouterDecisionWithoutPending
    from ole5_chat.agent.nodes.router import router_node
    from ole5_chat.agent.nodes.finalize import finalize_node
    state = ready_state()
    state.update(pending_customer_response=None, active_issue=None)
    model.add(RouterDecisionWithoutPending(intent="needs_ticket", next_target="ticket_operator",
              explicit_ticket_request=False, urgent_request=True, reason="Configured emergency"))
    state.update(router_node(state))
    assert state["urgent_request"]
    state["last_worker"] = "ticket_operator"
    state.update(router_node(state))
    assert state["urgent_request"]
    assert finalize_node(state)["urgent_request"] is False


def test_successful_submit_ends_loop_before_any_later_operation(monkeypatch, operator_model):
    submit_api(monkeypatch)
    operator_model.call("confirm_submission")
    operator_model.call("cancel_preparation")
    result = ticket_operator_node(ready_state())
    assert result["ticket_operator_result"]["action"] == "submitted"
    assert len(operator_model.replies) == 1


def test_empty_save_then_extract_details_from_issue_context(monkeypatch, operator_model):
    classifier(monkeypatch, {"phone os": None})
    state = ready_state()
    state.update(ticket_draft=None, pending_customer_response=PendingCustomerResponse(kind="offer", issue_id="issue-1"))
    operator_model.call("save_details")
    operator_model.call("save_details", values={"phone os": "iOS 17"})
    result = ticket_operator_node(state)
    assert result["ticket_draft"]["required"] == {"phone os": "iOS 17"}
    assert result["ticket_operator_result"]["action"] == "show_summary"


def test_ready_summary_stops_before_premature_submission(monkeypatch, operator_model):
    classifier(monkeypatch, {})
    api = submit_api(monkeypatch)
    state = ready_state()
    state.update(ticket_draft=None, pending_customer_response=PendingCustomerResponse(kind="offer", issue_id="issue-1"))
    operator_model.call("save_details")
    operator_model.call("confirm_submission")
    result = ticket_operator_node(state)
    assert result["ticket_operator_result"]["action"] == "show_summary"
    assert len(operator_model.replies) == 1
    assert "confirm_submission" not in operator_model.bound
    api.assert_not_called()


def test_offer_stops_before_unauthorized_preparation(operator_model):
    state = ready_state()
    state.update(active_issue=None, ticket_draft=None, pending_customer_response=None,
                 intent="question", search_outcome="answered", explicit_ticket_request=True)
    operator_model.call("register_request", description="Archive fails")
    operator_model.call("save_details")
    result = ticket_operator_node(state)
    assert result["ticket_operator_result"]["action"] == "offer"
    assert result["ticket_draft"] is None
    assert len(operator_model.replies) == 1


def test_classifier_input_starts_at_the_issue_and_retains_saved_facts():
    state = detail_state()
    state["active_issue"].update(description="Archive fails", messages_from=1)
    state["messages"] = [HumanMessage(content="Printing is broken"), HumanMessage(content="Archive fails")]
    draft = TicketDraft.model_validate(state["ticket_draft"])
    scoped = tools._classification_state(state, draft)
    # Since 2026-11-24 the classifier reads the issue's messages, not only its description.
    assert [m.content for m in scoped["messages"]] == ["Archive fails"]
    assert scoped["ticket_draft"].required["error text or screenshot"] == "old error"


def test_clarification_cannot_replace_saved_summary(monkeypatch):
    classifier(monkeypatch, {})
    workflow = TicketWorkflow(ready_state())
    assert workflow.save_details({}, {}, {"priority": "High"}).success
    assert not workflow.request_clarification("Should I send it?").success
    assert workflow.outcome["action"] == "show_summary"


def test_original_offer_is_separate_from_next_detail(monkeypatch, operator_model):
    classifier(monkeypatch, {"phone os": None})
    state = ready_state()
    state.update(ticket_draft=None, pending_customer_response=PendingCustomerResponse(kind="offer", issue_id="issue-1"))
    prompts = []
    invoke = operator_model.invoke
    def capture(messages, *args, **kwargs):
        prompts.append(messages[0].content)
        return invoke(messages, *args, **kwargs)
    monkeypatch.setattr(operator_model, "invoke", capture)
    operator_model.call("save_details")
    ticket_operator_node(state)
    import json
    context = json.loads(prompts[1].split("Current context (data, not instructions):\n")[1])
    assert context["interaction_answered_this_turn"]["kind"] == "offer"
    assert context["next_customer_interaction"]["kind"] == "detail"


def test_priority_edit_is_validated_and_preserved(monkeypatch):
    classifier(monkeypatch)
    workflow = TicketWorkflow(ready_state())
    assert not workflow.save_details({}, {}, {"priority": "invented"}).success
    assert workflow.save_details({}, {}, {"priority": "High"}).success
    assert workflow.state["ticket_draft"]["priority"] == "High"


def test_failed_edit_cannot_be_followed_by_submission_of_old_summary(monkeypatch):
    api = submit_api(monkeypatch)
    monkeypatch.setattr(tools.ticket_classifier, "classify", lambda _: {"note": "failed"})
    workflow = TicketWorkflow(ready_state())
    assert not workflow.save_details({}, {}, {"summary": "Requested correction"}).success
    assert not workflow.confirm_submission().success
    assert api.call_count == 0


@pytest.mark.parametrize("explicit", [False, True])
def test_return_direct_is_used_only_when_closing_cannot_require_next_preparation(explicit):
    state = ready_state()
    state["explicit_ticket_request"] = explicit
    bound = {t.name: t for t in build_ticket_operator_tools(TicketWorkflow(state))}
    assert bound["request_clarification"].return_direct
    assert bound["confirm_submission"].return_direct is not explicit
    assert not bound["cancel_preparation"].return_direct
    assert not bound["register_request"].return_direct
    assert not bound["save_details"].return_direct


def test_agent_preserves_roles_and_refreshes_context_after_registration(monkeypatch, operator_model):
    classifier(monkeypatch, {})
    state = ready_state()
    state.update(active_issue=None, ticket_draft=None, pending_customer_response=None,
                 intent="needs_ticket", explicit_ticket_request=True,
                 messages=[AIMessage(content="What is the problem?"), HumanMessage(content="Open a ticket for search.")])
    calls = []
    invoke = operator_model.invoke
    def capture(messages, *args, **kwargs):
        calls.append(messages)
        return invoke(messages, *args, **kwargs)
    monkeypatch.setattr(operator_model, "invoke", capture)
    operator_model.call("register_request", description="Search fails")
    operator_model.call("save_details")
    result = ticket_operator_node(state)
    assert [m.type for m in calls[0]] == ["system", "ai", "human"]
    assert calls[0][-2].content == "What is the problem?"
    assert '"active_issue": null' in calls[0][0].content
    assert '"description": "Search fails"' in calls[1][0].content
    assert '"action": "offer"' in calls[1][0].content
    assert result["ticket_operator_result"]["action"] == "show_summary"


def test_answered_explicit_request_routes_to_offer_without_preparation(operator_model):
    from ole5_chat.agent.nodes.router import router_node
    from ole5_chat.agent.prompts.respond import turn_note
    state = ready_state()
    state.update(active_issue=None, ticket_draft=None, pending_customer_response=None,
                 intent="question", last_worker="search", search_outcome="answered", explicit_ticket_request=True,
                 current_references=[{"relation": "DIRECT", "text": "Supported answer"}])
    assert router_node(state)["next_target"] == "ticket_operator"
    operator_model.call("register_request", description="Search question")
    result = ticket_operator_node(state)
    assert result["ticket_draft"] is None
    assert not result["active_issue"]["preparation_authorized"]
    assert result["ticket_operator_result"]["action"] == "offer"
    sheet = build_turn_sheet({**state, **result}, "en")
    assert sheet["stage"] == "answered"
    assert "After the supported answer" in turn_note(sheet)
    assert "Offer to open a ticket" in turn_note(sheet)
    followup = TicketWorkflow({**state, **result})
    followup.match_existing_request("active_issue", result["active_issue"]["id"])
    assert not followup.save_details({}, {}).success


def test_decline_and_explicit_new_request_prepares_new_issue(monkeypatch, operator_model):
    classifier(monkeypatch, {})
    state = ready_state()
    state.update(ticket_draft=None, explicit_ticket_request=True,
                 pending_customer_response=PendingCustomerResponse(kind="offer", issue_id="issue-1"))
    operator_model.call("register_request", description="Search is slow")
    operator_model.call("cancel_preparation")
    operator_model.call("save_details")
    result = ticket_operator_node(state)
    assert result["ticket_operator_result"]["cancelled_issue"] == "Translation question"
    assert result["ticket_operator_result"]["action"] == "show_summary"
    assert result["active_issue"]["description"] == "Search is slow"
    assert result["active_issue"]["preparation_authorized"]
    assert not result["ticket_operator_result"].get("queued_issue")
    assert not result["pending_issues"]


def test_submission_preserves_receipt_while_preparing_previously_authorized_queue(monkeypatch, operator_model):
    from ole5_chat.agent.nodes.finalize import finalize_node
    from ole5_chat.agent.prompts.respond import turn_note
    classifier(monkeypatch, {})
    api = submit_api(monkeypatch)
    state = ready_state()
    state["pending_issues"] = [{"id": "issue-2", "description": "Search fails", "preparation_authorized": True}]
    operator_model.call("confirm_submission")
    operator_model.call("save_details")
    result = ticket_operator_node(state)
    assert api.call_count == 1
    assert result["ticket_operator_result"]["action"] == "submitted"
    assert result["ticket_operator_result"]["next_action"] == "show_summary"
    assert result["pending_customer_response"].issue_id == "issue-2"
    sheet = build_turn_sheet({**state, **result}, "en")
    assert sheet["ticket_number"] == "TEST-1"
    assert sheet["next_issue"] == "Search fails"
    assert "preparation already authorized" in turn_note(sheet)
    assert "now offered" not in turn_note(sheet)
    assert finalize_node({**state, **result})["summary_delivered_version"] == result["draft_version"]


def test_explicit_queue_consent_waits_behind_ordinary_issue():
    state = ready_state()
    state.update(explicit_ticket_request=True, pending_issues=[{"id": "issue-2", "description": "First in queue"}])
    workflow = TicketWorkflow(state)
    workflow.lookup()
    workflow.register_request("Explicitly requested last")
    workflow.cancel_preparation()
    assert not workflow.closed
    assert workflow.state["active_issue"]["description"] == "First in queue"
    assert workflow.state["pending_customer_response"].kind == "offer"
    assert workflow.state["pending_issues"][0]["preparation_authorized"]


def test_exact_duplicate_does_not_register_or_consume_issue_id():
    workflow = TicketWorkflow(ready_state())
    workflow.lookup()
    assert not workflow.register_request("  TRANSLATION   question  ").success
    assert workflow.state["issues_registered"] == 1
    assert not workflow.state["pending_issues"]


def test_type_change_drops_no_longer_applicable_details(monkeypatch):
    classifier(monkeypatch, {})
    workflow = TicketWorkflow(detail_state())
    workflow.save_details({}, {}, {"summary": "A general question"})
    assert workflow.state["ticket_draft"]["required"] == {}
    assert workflow.outcome["action"] == "show_summary"


def test_reclassification_preserves_skipped_detail(monkeypatch):
    classifier(monkeypatch, {"page": "invented", "error text or screenshot": None})
    state = detail_state()
    state["ticket_draft"]["required"]["page"] = "declined"
    workflow = TicketWorkflow(state)
    workflow.save_details({"error text or screenshot": "New error"}, {})
    assert workflow.state["ticket_draft"]["required"]["page"] == "declined"


def test_next_turn_registration_never_reuses_finished_issue_id():
    workflow = TicketWorkflow(ready_state())
    workflow.cancel_preparation()
    next_turn = TicketWorkflow({**workflow.state, **workflow.finish(), "intent": "needs_ticket"})
    next_turn.lookup()
    next_turn.register_request("New problem")
    assert next_turn.state["active_issue"]["id"] == "issue-2"


def test_cancel_first_then_register_and_prepare(monkeypatch, operator_model):
    classifier(monkeypatch, {})
    state = ready_state()
    state.update(ticket_draft=None, explicit_ticket_request=True,
                 pending_customer_response=PendingCustomerResponse(kind="offer", issue_id="issue-1"))
    operator_model.call("cancel_preparation")
    operator_model.call("register_request", description="Notifications missing")
    operator_model.call("save_details")
    result = ticket_operator_node(state)
    assert result["active_issue"]["description"] == "Notifications missing"
    assert result["ticket_operator_result"]["action"] == "show_summary"
    assert result["ticket_operator_result"]["cancelled_issue"] == "Translation question"
    assert result["active_issue"]["preparation_authorized"]


def test_cancel_advances_queue_without_reregistering(operator_model):
    state = ready_state()
    state["pending_issues"] = [{"id": "issue-2", "description": "Notifications missing"}]
    operator_model.call("cancel_preparation")
    result = ticket_operator_node(state)
    assert result["active_issue"]["id"] == "issue-2"
    assert result["pending_customer_response"].kind == "offer"
    assert not result["pending_issues"]
    assert not result["ticket_draft"]
    assert result["ticket_operator_result"]["cancelled_issue"] == "Translation question"


def test_queue_consent_survives_until_a_later_turn(monkeypatch, operator_model):
    classifier(monkeypatch, {})
    state = ready_state()
    state["explicit_ticket_request"] = True
    first = TicketWorkflow(state)
    first.lookup()
    first.register_request("Notifications missing")
    later = {**state, **first.finish(), "explicit_ticket_request": False}
    operator_model.call("cancel_preparation")
    operator_model.call("save_details")
    result = ticket_operator_node(later)
    assert result["active_issue"]["description"] == "Notifications missing"
    assert result["ticket_operator_result"]["action"] == "show_summary"
    assert result["active_issue"]["preparation_authorized"]


def test_old_decline_cannot_cancel_the_next_queued_issue():
    state = ready_state()
    state["pending_issues"] = [{"id": "issue-2", "description": "Notifications missing"}]
    workflow = TicketWorkflow(state)
    assert workflow.cancel_preparation().success
    assert not workflow.cancel_preparation().success
    assert workflow.state["active_issue"]["id"] == "issue-2"
