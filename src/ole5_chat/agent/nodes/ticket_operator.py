"""Run the Ticket Operator with LangChain's standard tool agent."""

import logging

from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain_core.messages import SystemMessage
from langgraph.errors import GraphRecursionError

from ole5_chat import llm
from ole5_chat.agent.prompts.ticket_operator import ticket_operator_tool_prompt
from ole5_chat.agent.state import AgentState
from ole5_chat.agent.ticket_workflow import TicketWorkflow
from ole5_chat.agent.tools.ticket_operator import build_ticket_operator_tools

log = logging.getLogger(__name__)
TOOL_AGENT_STEPS = 32


class OperatorContext(AgentMiddleware):
    """Refresh the workflow snapshot; stop before another model call when work has closed."""

    def __init__(self, workflow: TicketWorkflow, lookup: dict):
        self.workflow = workflow
        self.lookup = lookup

    @hook_config(can_jump_to=["end"])
    def before_model(self, state, runtime):
        workflow = self.workflow
        action = workflow.outcome.get("next_action") or workflow.outcome.get("action")
        just_cancelled = bool(workflow.results and workflow.results[-1].operation == "cancel_preparation"
                              and workflow.results[-1].success)
        if (workflow.closed or action == "show_summary"
                or (action in {"offer", "already_submitted"} and not workflow.requires_preparation
                    and not just_cancelled)):
            return {"jump_to": "end"}
        return None

    def wrap_model_call(self, request, handler):
        workflow = self.workflow
        prompt = ticket_operator_tool_prompt(workflow.state, self.lookup, workflow.outcome,
                                           workflow.initial_pending)
        available = list(request.tools)
        if workflow.outcome.get("cancelled_issue"):
            available = [t for t in available if t.name not in {"cancel_preparation", "confirm_submission"}]
            if not workflow.requires_preparation:
                available = [t for t in available if t.name in {"register_request", "match_existing_request"}]
        must_prepare = (workflow.requires_preparation and not workflow.state.get("ticket_draft")
                        and workflow.outcome.get("action") == "offer")
        if must_prepare:
            available = [t for t in available if t.name == "save_details"]
        if workflow.outcome.get("action"):
            # Once details are being collected, only extraction of supplied missing values remains.
            if workflow.outcome.get("action") == "request_detail":
                available = [t for t in available if t.name == "save_details"]
            else:
                available = [t for t in available if t.name != "request_clarification"]
        # A Search handoff must end in a registration or a match, never in prose or a clarification.
        handoff = (workflow.state.get("search_outcome") in {"no_answer", "partial"}
                   and not any(r.success and r.operation in {"register_request", "match_existing_request"}
                               for r in workflow.results))
        if handoff:
            available = [t for t in available if t.name in {"register_request", "match_existing_request"}]
        if (workflow.changed or workflow.delivered_version is None
                or getattr(workflow.initial_pending, "kind", None) != "summary"):
            available = [t for t in available if t.name != "confirm_submission"]
        return handler(request.override(
            system_message=SystemMessage(content=prompt),
            tools=available,
            tool_choice="required" if must_prepare or handoff else None,
            model_settings={**request.model_settings, "parallel_tool_calls": False},
        ))


def _ticket_operator_node(state: AgentState) -> dict:
    workflow = TicketWorkflow(state)
    if state.get("input_event") == "submit":
        workflow.confirm_submission()
        # No model is needed for the submitted issue. An already-authorized next issue may need preparation.
        if workflow.closed or not workflow.requires_preparation:
            return workflow.finish()

    try:
        agent = create_agent(
            model=llm.tool_client(0),
            tools=build_ticket_operator_tools(workflow),
            middleware=[OperatorContext(workflow, workflow.lookup())],
            name="ticket_operator_tools",
        )
        # Preserve message roles. Earlier assistant statements are context, not fresh customer instructions.
        agent.invoke({"messages": list(state.get("messages", []))},
                     config={"recursion_limit": TOOL_AGENT_STEPS, "max_concurrency": 1})
    except GraphRecursionError:
        log.warning("ticket_operator reached its step limit; keeping completed operations")
    except Exception:
        log.exception("ticket_operator agent failed; keeping completed operations")
    return workflow.finish()


def ticket_operator_node(state: AgentState) -> dict:
    result = _ticket_operator_node(state)
    result["last_worker"] = "ticket_operator"
    return result
