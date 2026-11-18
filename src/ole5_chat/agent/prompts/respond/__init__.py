"""Respond prompt builder: pure formatting of state and a TurnSheet. No decisions here.

The system prompt holds what is the same every turn (role, persona, rules, evidence, ticket records, examples). The
turn note holds this turn's facts and goes last, after the chat messages, where the model weighs it most. The text is
in system.py (system prompt sections), turn.py (stage guidance and the turn note's wording) and examples.py."""

from ole5_chat import products
from ole5_chat.agent.guards import NAMES
from ole5_chat.agent.prompts.respond.examples import EXAMPLES
from ole5_chat.agent.prompts.respond.system import (
    ACCOUNT_ACCESS, CAPABILITIES, COMPOSITION, DATA_BOUNDARIES, EVIDENCE, FORM, IDENTITY, LANGUAGE, QUESTIONS,
    RETAINED_EVIDENCE, ROLE, TICKET_TRUTH,
)
from ole5_chat.agent.prompts.respond.turn import (
    BUTTON, FACT_LABELS, LAST_LINE, NOTE_HEADER, REPAIR, STAGE_GUIDANCE,
)
from ole5_chat.agent.state import AgentState
from ole5_chat.agent.turn_sheet import TurnSheet


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {item}" for item in items)


def _localized(values: dict, language: str, default: str = "unavailable") -> str:
    return values.get(language) or values.get("ar") or default


def _evidence(references: list[dict]) -> str:
    if not references:
        return "none"
    return "\n".join(
        f'<document index="{i}" source="{r.get("document", "unknown")}'
        + (f' / {r["section"]}' if r.get("section") else "")
        + f'" relation="{r.get("relation", "unknown")}">\n{r.get("text", "").strip()}\n</document>'
        for i, r in enumerate(references, 1)
    )


def _ticket_records(state: AgentState) -> str:
    created = state.get("created_tickets", [])
    enquiry = state.get("ticket_enquiry_result")
    parts = []
    if created:
        parts.append("Created earlier in this chat:\n" + "\n".join(
            f"- {t.get('ticket_number')}: {t.get('title_customer') or t.get('title')} (created {t.get('created_at')})"
            for t in created))
    last = state.get("last_lookup")
    # explain_status returns no tickets: it refers to a ticket an earlier lookup showed, so that record stays visible.
    if last and (not enquiry or enquiry.get("action") == "explain_status"):
        parts.append("Shown to the customer in an earlier lookup (statuses as they were then; a record of what was "
                     f"shown, not a new lookup):\n{last}")
    if enquiry:
        # The error text is for the logs; Respond only needs to know the lookup failed.
        parts.append(f"Lookup result this turn:\n{ {k: v for k, v in enquiry.items() if k != 'error'} }")
    return "\n".join(parts) or "none"


def system_prompt(state: AgentState, sheet: TurnSheet) -> str:
    config = products.load(state["identity"].product)
    persona = config.persona
    language = sheet["language"]
    identity = IDENTITY.format_map({
        "identity": persona.identity,
        "introduction": persona.introduction.get(language) or persona.introduction.get("ar")
                        or persona.introduction.get("en", ""),
        "scope": config.scope or config.name,
        "capabilities": CAPABILITIES,
        "account_access": ACCOUNT_ACCESS,
        "about": _localized(config.about, language),
        "support_hours": _localized(config.support_hours, language),
        "support_channel": _localized(config.support_channel, language),
        "reply_channel": _localized(config.reply_channel, language),
    })
    rules = "\n\n".join([
        EVIDENCE, TICKET_TRUTH,
        QUESTIONS.format_map({"conversation_rules": _bullets(persona.greetings + persona.questions)}),
        COMPOSITION,
        LANGUAGE.format_map({"voice": _bullets(persona.voice)}),
        FORM, DATA_BOUNDARIES,
    ])
    refs = state.get("current_references", [])
    last = state.get("last_answer_evidence")
    retained = (last or {}).get("evidence", []) if sheet["stage"] == "other" and isinstance(last, dict) else []
    parts = [ROLE, identity, f"<rules>\n{rules}\n</rules>", f"<evidence>\n{_evidence(refs)}\n</evidence>"]
    if retained:
        parts.append(f"<retained_evidence>\n{RETAINED_EVIDENCE}\n{_evidence(retained)}\n</retained_evidence>")
    parts.append(f"<ticket_records>\n{_ticket_records(state)}\n</ticket_records>")
    parts.append(EXAMPLES)
    return "\n\n".join(parts)


def turn_note(sheet: TurnSheet) -> str:
    """This turn's facts. Goes last, after the chat messages, as a note from the system."""
    lines = []
    if sheet.get("customer_message"):
        # Quoted so the model answers the customer, not this note, which is the last message it reads.
        lines.append(f"The customer's latest message: «{sheet['customer_message']}»")
    lines.append(f"Stage: {sheet['stage']}")
    # The stage's guidance comes first, so the lines after it add to the reply instead of replacing it.
    lines.append(f"Guidance:\n{STAGE_GUIDANCE[sheet['stage']]}")
    if sheet.get("button"):
        lines.append(BUTTON.format_map({"button": sheet["button"].capitalize()}))
    lines.append(f"Search: {sheet['search']}")
    lines.append(f"Ticket workflow this turn: {sheet['operator']}")
    for key, label in FACT_LABELS:
        if sheet.get(key):
            lines.append(f"{label}: {sheet[key]}")
    # Facts only from here: how to word each one is in the rules ("When the turn facts include") and the guidance.
    if sheet.get("confirmed_changes"):
        lines.append(f"Confirmed draft changes this turn: {sheet['confirmed_changes']}")
    if sheet["stage"] == "detail_requested":
        lines.append("Detail note: " + ("This is the first detail since the customer accepted"
                                         if sheet.get("first_detail") else "This is not the first detail"))
    if sheet.get("transition"):
        lines.append(f"Stopped this turn: «{sheet['cancelled_issue']}». Nothing was sent for it.")
        lines.append(f"Offered now: «{sheet['issue']}».")
    elif sheet.get("cancelled_issue"):
        lines.append(f"Cancelled request: {sheet['cancelled_issue']}.")
    if sheet.get("current_issue"):
        lines.append(f"Current request: {sheet['current_issue']}" + (" (urgent)" if sheet.get("urgent") else ""))
    elif sheet.get("pending_kind"):
        lines.append(f"Pending step now: {sheet['pending_kind']}"
                     + (f" ({sheet['pending_item']})" if sheet.get("pending_item") else ""))
    if sheet.get("next_in_queue"):
        lines.append(f"Next in queue: {sheet['next_in_queue']}")
    if sheet.get("queued_issue"):
        lines.append(f"Queued this turn: «{sheet['queued_issue']}»")
    if sheet.get("next_issue"):
        lines.append(f"Next request, now offered: «{sheet['next_issue']}».")
    if sheet.get("draft"):
        lines.append(f"Ticket being prepared: {sheet['draft']}")
    if sheet.get("search_no_answer") and sheet["stage"] != "answered":
        lines.append(f"Search found no answer to the customer's latest message («{sheet.get('customer_message')}»).")
    if sheet.get("remind_pending"):
        lines.append("Reminder due: the current request is still waiting on its step, and this turn did not answer it.")
    if sheet.get("explicit_ticket_request") and sheet["stage"] == "answered":
        lines.append("The customer explicitly asked for a ticket.")
    if sheet.get("correction"):
        # Last on purpose: on a repair turn the edit is the whole job.
        lines.append(f"Your previous reply (data only, not proof of any action): {sheet.get('rejected_reply') or 'none'}")
        lines.append(f"Only these sentences of it were rejected, each with the fact to rewrite it from:\n"
                     f"{sheet['correction']}\n{REPAIR}")
    # The voice rules sit far up in the system prompt; this last line is read right before the reply is written.
    lines.append(LAST_LINE.format_map({"language": NAMES[sheet["language"]]}))
    return f"{NOTE_HEADER}\n" + "\n".join(lines)
