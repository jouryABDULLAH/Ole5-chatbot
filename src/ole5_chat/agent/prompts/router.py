"""Router prompt builder. The instructions are in router_first_pass.md and router_return_pass.md; this file fills in
the configuration, this turn's context, the intents and examples for this turn, and the generated schema."""

import re
from pathlib import Path

from ole5_chat import llm, products
from ole5_chat.agent.context import router_context
from ole5_chat.agent.contracts import ReturnDecision, router_schema
from ole5_chat.agent.state import AgentState

ROUTER_ROUTES = {
    "question": "An in-scope product question or problem report that needs the knowledge base: a how-to, a failure, "
                "an error, a follow-up that adds a fact or device to a product answer, or the original request once a "
                "scope clarification is answered. A ticket request for such a problem stays question (Search runs "
                "first) unless the needs_ticket rules apply.",
    "pending_response": "The message answers or edits the specific ticket offer, detail request or summary recorded in "
                        "Pending customer response: accepting, declining, giving, refusing or skipping the detail, "
                        "confirming, changing a ticket value, or cancelling that preparation. Answering an assistant "
                        "question alone is not sufficient: an answer to a clarifying question, a question about the "
                        "step, and a separate request are not pending_response.",
    "ticket_enquiry": "Requests about the customer's existing tickets and follow-ups that continue them: lookups, "
                      "status explanations, clarifying or revising a previous lookup.",
    "needs_ticket": "An in-scope request that only support can handle: a configured always-ticket topic, a configured "
                    "urgent situation, a request to change or inspect an account on the customer's behalf, or a report "
                    "that suggested steps did not help. Answering a clarifying question is not a report that steps "
                    "failed and does not establish a need for support intervention.",
    "other": "A greeting or thanks alone; a capability, About, company or support-process question (hours, reply "
             "times, reply channel, how tickets work); a request to rephrase an earlier answer; a question about a "
             "pending step; a ticket request with no identifiable subject; a send or cancel with nothing waiting; "
             "cancelling a submitted ticket; an ambiguous reference; a request outside scope (out_of_scope=true); and "
             "a message needing a scope clarification (clarification_need).",
}

# One example per distinct behaviour. Wordings that only repeat one of these are regression cases in
# evals/datasets/reg_router.json, not examples. (context, customer message, decision, why)
ROUTER_EXAMPLES = [
    (None, "كيف أضيف علامة مائية؟", "question", "a product how-to"),
    (None, "A letter sent to the CEO for signature was signed and sent back, but it does not appear in the system.",
     "question", "a product problem reported without a question"),
    (None, "افتح لي تذكرة عن زر الأرشفة ما يشتغل", "question, explicit_ticket_request=true",
     "a named product problem with a ticket request: Search runs first"),
    (None, "افتح لي تذكرة عن الأيام الممطرة", "other, out_of_scope=true, explicit_ticket_request=false",
     "the subject is outside the product scope; asking for a ticket does not change that"),
    (None, "كيف أحدّث الويندوز في جهازي؟", "other, out_of_scope=true",
     "operating-system support with no product task: no clarification is needed"),
    (None, "قارئ الباركود ما يقرأ",
     'other, clarification_need="whether the barcode reader fails only while scanning in {product}, or does not '
     'work with any program"',
     "equipment used in a product workflow, and the message does not say whether the workflow or the equipment fails"),
    ("after the assistant asked whether the barcode reader fails only in {product} or with every program",
     "بس لما أمسح خطاب في النظام", "question",
     "the answer completes the original report as a product problem; it is not a ticket step and not failed "
     "troubleshooting"),
    (None, "بعد المطر ما عاد يفتح نظام {product} عند الموظفين", "needs_ticket, explicit_ticket_request=false",
     "a product failure that is an urgent situation; the rain is only when it started"),
    (None, "نبي ننقل بياناتنا من النظام القديم", "needs_ticket, explicit_ticket_request=false",
     "an always-ticket topic; no ticket was asked for"),
    ("after suggested steps", "جربت الخطوات وما قدرت", "needs_ticket", "the suggested steps did not help"),
    (None, "كيف أعيد تفعيل حساب معطل؟", "question", "documented account guidance"),
    (None, "غيروا إيميلي", "needs_ticket", "an account change only support can make"),
    ("after a product answer", "وعلى الآيباد؟", "question", "a follow-up that adds a device"),
    ("after archive steps, nothing pending", "رقم الصندوق 222", "question", "an added fact: Search looks again"),
    ("after a product answer", "اشرحها ببساطة", "other", "a request to rephrase the answer"),
    ("after a ticket offer", "ايه", "pending_response", "accepting the offer"),
    ("after a required-detail question", "ما أعرف", "pending_response", "not knowing the detail answers the step"),
    ("after a summary", "ايه، بس متى يردون علي؟", "pending_response", "an answer with a question is still an answer"),
    ("after a summary", "الخطأ مو كذا، هو …", "pending_response", "a change to a ticket value"),
    ("while a browser-name detail is pending", "لماذا تحتاج اسم المتصفح؟", "other",
     "a question about the step, not an answer"),
    ("while the page detail is pending", "مدري أي صفحة، وعندي مشكلة ثانية بالفواتير", "pending_response",
     "it answers the step and raises a new problem: the Operator records the answer and queues the problem"),
    ("while archive ticket details are pending", "وكمان ما أقدر أطبع المراسلات، تطلع صفحة فاضية", "question",
     "a separate product problem: the unrelated pending step does not decide its intent"),
    (None, "وش صار على تذكرتي؟", "ticket_enquiry", "an existing ticket"),
    ("after a status reply", "كيف يعني جديدة؟", "ticket_enquiry", "explaining a returned status"),
    (None, "هلا وش اقدم تذكرة عندي", "ticket_enquiry", "the oldest existing ticket; the greeting does not change it"),
    (None, "مرحبا", "other", "a greeting alone"),
    (None, "What can you do?", "other", "a capability question"),
    (None, "كم ساعات الدعم؟", "other", "a support-process question"),
    (None, "Who developed {product}?", "other", "a company question"),
    ("nothing in the conversation names a problem", "افتح لي تذكرة", "other",
     "no subject: Respond asks what the problem is"),
    ("no summary pending", "ارسلها", "other, explicit_ticket_request=false",
     "nothing to send, and it is not a new ticket request"),
    ("nothing pending and no active request", "الغها", "other", "nothing to cancel"),
    ("no clear referent", "الثانية", "other", "an ambiguous reference"),
]

_PLACEHOLDER = re.compile(r"\{\{([A-Z_]+)\}\}")


def _fill(template: str, values: dict[str, str]) -> str:
    """One pass over the template only, so text inserted from the conversation is never read as a placeholder. A
    placeholder with no value raises KeyError: no prompt goes out with one left in it."""
    return _PLACEHOLDER.sub(lambda match: values[match[1]], template)


def _template(name: str) -> str:
    return (Path(__file__).parent / name).read_text(encoding="utf-8")


def join_values(items: list[str]) -> str:
    return "; ".join(items) if items else "none"


def _named_step(step, state: AgentState) -> str:
    """A pending step with the name of the request it belongs to, so a step on one request is not read as another's.
    A request the worker just cancelled is no longer in the state; its name is in the Operator's result."""
    if step is None:
        return "none"
    requests = [state.get("active_issue") or {}, *(state.get("pending_issues") or [])]
    name = next((r.get("description") for r in requests if r.get("id") == step.issue_id), None) \
        or (state.get("ticket_operator_result") or {}).get("cancelled_issue") or step.issue_id
    return f"{step.kind}{f' ({step.item})' if step.item else ''} for the request «{name}»"


def router_return_prompt(state: AgentState) -> str:
    """The Router's job once a worker has completed: route the worker's result. The customer's message is not
    classified again; its intent was decided on the first pass."""
    context = router_context(state)
    worker = context["last_worker"]
    summary = {"search": context.get("search_summary"), "ticket_operator": context.get("ticket_operator_summary"),
               "ticket_enquiry": context.get("ticket_enquiry_summary")}[worker]
    return _fill(_template("router_return_pass.md"), {
        "ORIGINAL_INTENT": str(state.get("intent")),
        "LAST_WORKER": str(worker),
        "LATEST_CUSTOMER_MESSAGE": context["latest_customer_message"] or "none",
        "PENDING_BEFORE_WORKER": _named_step(state.get("pending_before_worker"), state),
        "PENDING_AFTER_WORKER": _named_step(context["pending_customer_response"], state),
        "WORKER_RESULT": str(summary),
        "RETURN_SCHEMA": llm.schema_text(ReturnDecision),
    })


def router_prompt(state: AgentState) -> str:
    config = products.load(state["identity"].product)
    context = router_context(state)
    language = state.get("language") or getattr(context.get("identity"), "language", "en")
    pending = context["pending_customer_response"]
    return _fill(_template("router_first_pass.md"), {
        "PRODUCT_NAME": config.name,
        "PRODUCT_SCOPE": config.scope or "none",
        "ABOUT": config.about.get(language) or config.about.get("ar") or "none",
        "ALWAYS_TICKET_TOPICS": join_values(config.always_ticket),
        "URGENT_SITUATIONS": join_values(config.urgent_when),
        "PENDING_CUSTOMER_RESPONSE": pending.model_dump_json() if pending is not None else "none",
        "LATEST_CUSTOMER_MESSAGE": context["latest_customer_message"] or "none",
        "PREVIOUS_ASSISTANT_MESSAGE": context["previous_assistant_message"] or "none",
        "INTENTS": "\n".join(f"- {route}: {meaning}" for route, meaning in ROUTER_ROUTES.items()
                             if pending is not None or route != "pending_response"),
        "EXAMPLES": "\n".join(
            f"- {f'({where}) ' if where else ''}«{message}» → {decision}: {why}".replace("{product}", config.name)
            for where, message, decision, why in ROUTER_EXAMPLES
            if pending is not None or not decision.startswith("pending_response")),
        "ROUTER_SCHEMA": llm.schema_text(router_schema(pending is not None)),
    })
