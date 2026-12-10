"""Customer-scoped ticket records and common display fields for ticket workflows."""

from datetime import datetime, timezone

from ole5_chat import sheets


def customer_tickets(customer_email: str) -> list[dict]:
    """Return only this customer's tickets for enquiry and duplicate matching."""
    email = customer_email.strip().casefold()
    return [row for row in sheets.tickets() if str(row.get("customer_email") or "").strip().casefold() == email]


def ticket_summary(row: dict) -> dict:
    created = ticket_created_at(row)
    return {**{key: str(row.get(key) or "") for key in ("ticket_number", "title", "product")},
            "created_at": created.date().isoformat() if created else str(row.get("created_at") or "")}


def ticket_created_at(row: dict) -> datetime | None:
    """The creation time as a date; None when the sheet has none or it cannot be read as a date."""
    value = row.get("created_at")
    if not isinstance(value, datetime):
        try:
            value = datetime.fromisoformat(str(value or "").strip())
        except ValueError:
            return None
    # Older rows have no time zone; the chatbot writes UTC.
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
