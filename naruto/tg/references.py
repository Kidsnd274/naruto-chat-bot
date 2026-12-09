"""Resolve a selected source against the live Telegram request before sending."""

from dataclasses import dataclass
from datetime import datetime, timezone
import re

from telegram import Message, MessageEntity, ReplyParameters

from naruto.agent.references import MessageReference, quote_problem
from naruto.db.messages import StoredMessage
from naruto.services import Services
from naruto.tg.sending import topic_of

TARGET_FAILURE_TEXT = "I couldn’t reply to the original, so your message wasn’t sent."


@dataclass(frozen=True)
class ReferenceDelivery:
    text: str
    mode: str
    reply: ReplyParameters | None = None
    reason: str | None = None
    link: str | None = None


def _message_link(message: Message, source: StoredMessage) -> str | None:
    chat = message.chat
    if chat.type != "supergroup":
        return None
    if chat.username:
        destination = chat.username
    elif re.fullmatch(r"-100[1-9][0-9]*", str(chat.id)):
        destination = f"c/{str(chat.id)[4:]}"
    else:
        return None
    link = f"https://t.me/{destination}/{source.message_id}"
    if source.thread_id and (source.is_topic_message or source.reply_to_message_id is not None):
        link += f"?thread={source.thread_id}"
    return link


def _compatible_topic(message: Message, source: StoredMessage) -> bool:
    if not (message.chat.is_forum or message.is_topic_message):
        return not source.is_topic_message
    if source.is_topic_message is None:
        return False
    if (message.is_topic_message and not topic_of(message)
            or source.is_topic_message and not source.thread_id):
        return False
    return topic_of(message) == (source.thread_id if source.is_topic_message else None)


def _quote_parameters(message: Message, source: StoredMessage, quote: str) -> ReplyParameters | None:
    if quote_problem(source.text, quote):
        return None
    original = Message(message_id=source.message_id, chat=message.chat, text=source.text,
                       date=datetime.fromtimestamp(source.date, timezone.utc),
                       entities=tuple(MessageEntity.de_json(entity) for entity in source.text_entities or ()))
    position, entities = original.compute_quote_position_and_entities(quote)
    # PTB searches UTF-16 bytes. Ensure its match starts on the literal
    # character boundary if those bytes also happen to occur unaligned.
    if position != len(source.text[:source.text.index(quote)].encode("utf-16-le")) // 2:
        return None
    return ReplyParameters(message_id=source.message_id, allow_sending_without_reply=False,
                           quote=quote, quote_position=position, quote_entities=entities)


def reference_fallback(services: Services, reference: MessageReference, text: str,
                       reason: str) -> ReferenceDelivery:
    source = reference.source
    if reference.require_target:
        return ReferenceDelivery(TARGET_FAILURE_TEXT, "failure_notice", reason=reason)
    if source is None:
        return ReferenceDelivery(text, "unattached", reason=reason)
    when = datetime.fromtimestamp(source.date, services.timezone()).strftime("%d %b %Y, %H:%M")
    author = " ".join(source.sender_name.split())
    origin = "Imported message" if not source.is_live else "Original message"
    attribution = f"{origin} by {author} · {when}. I couldn’t attach the original here."
    return ReferenceDelivery(f"{text}\n\n{attribution}", "attribution", reason=reason)


def resolve_reference(services: Services, chat_id: int, message: Message,
                      reference: MessageReference, text: str) -> ReferenceDelivery:
    selected = reference.source
    if selected is None:
        return reference_fallback(services, reference, text, reference.failure or "selection_failed")
    source = services.messages.get(selected.id)
    if (source is None or source.deleted_at is not None or source.chat_id != chat_id
            or (source.source, source.origin_chat_id, source.message_id, source.import_id)
            != (selected.source, selected.origin_chat_id, selected.message_id, selected.import_id)):
        return reference_fallback(services, reference, text, "source_unavailable")
    if not source.is_live:
        return reference_fallback(services, reference, text, "imported_source")
    if source.origin_chat_id != message.chat_id or source.message_id <= 0:
        return reference_fallback(services, reference, text, "unverified_coordinates")

    if reference.mode == "link" and (link := _message_link(message, source)):
        if not re.search(re.escape(link) + r"(?=$|[\s)\]>.,!])", text):
            text = f"{text}\n\n{link}"
        return ReferenceDelivery(text, "link", link=link)
    if not _compatible_topic(message, source):
        return reference_fallback(services, reference, text, "incompatible_or_unknown_topic")
    if reference.quote is not None:
        quote = _quote_parameters(message, source, reference.quote)
        if quote is not None:
            return ReferenceDelivery(text, "quote", quote)
    reason = None
    if reference.mode == "link":
        reason = "link_unavailable"
    elif reference.quote is not None:
        reason = "quote_changed"
    reply = ReplyParameters(message_id=source.message_id, allow_sending_without_reply=False)
    return ReferenceDelivery(text, "reply", reply, reason)
