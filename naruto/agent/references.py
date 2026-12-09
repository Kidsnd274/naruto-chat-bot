"""A source selected for final delivery, or a failed required selection."""

from dataclasses import dataclass

from naruto.db.messages import StoredMessage

REFERENCE_TOOL = "reference_message"
MAX_QUOTE_CHARS = 1024


@dataclass(frozen=True)
class MessageReference:
    mode: str
    source: StoredMessage | None = None
    quote: str | None = None
    require_target: bool = False
    failure: str | None = None


def quote_problem(text: str, quote: str) -> str | None:
    if not quote or len(quote) > MAX_QUOTE_CHARS:
        return f"A quote must be 1–{MAX_QUOTE_CHARS} characters."
    first = text.find(quote)
    if first == -1:
        return "That quote does not match the original text or caption exactly."
    if text.find(quote, first + 1) != -1:
        return "That quote appears more than once. Use a distinctive excerpt or omit it."
    return None
