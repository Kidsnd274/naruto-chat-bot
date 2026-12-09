"""Sending messages: Markdown with a plain-text fallback, long-message
splitting, link previews, ephemeral replies and the typing indicator."""

import asyncio
from contextlib import asynccontextmanager
import logging
import re
from typing import Callable

from telegram import LinkPreviewOptions, Message, ReplyParameters
from telegram.constants import ChatAction
from telegram.error import BadRequest, ChatMigrated, TelegramError
from telegram.helpers import escape_markdown

logger = logging.getLogger(__name__)

# Telegram allows 4096 characters; leave room for Markdown entities that the
# plain-text fallback would otherwise count.
CHUNK_LIMIT = 4000
TYPING_INTERVAL_SECONDS = 4.5


def split_message(text: str, limit: int = CHUNK_LIMIT) -> list[str]:
    """Split on paragraph, then line, then word boundaries."""
    text = text.strip()
    chunks = []
    while len(text) > limit:
        cut = -1
        for separator in ("\n\n", "\n", " "):
            cut = text.rfind(separator, 0, limit)
            if cut > limit // 2:
                break
        if cut <= 0:
            cut = limit
        chunks.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        chunks.append(text)
    return chunks


_URL = re.compile(r"https?://[^\s<>\[\]]+")
_TRAILING = ".,;:!?'\"*_`"


def _clean(url: str) -> str:
    """A matched link without the punctuation or Markdown after it; a link
    with balanced parentheses, such as a Wikipedia page, keeps them."""
    while True:
        stripped = url.rstrip(_TRAILING)
        if stripped.endswith(")") and stripped.count("(") < stripped.count(")"):
            stripped = stripped[:-1]
        if stripped == url:
            return url
        url = stripped


def first_url(text: str) -> str | None:
    """The first web link in ``text``: [title](https://a.b/c) gives
    https://a.b/c."""
    match = _URL.search(text)
    return (_clean(match.group(0)) or None) if match else None


def _bare_links(text: str) -> list[tuple[int, int, str]]:
    """(start, end, url) of every link written out in ``text``, not ones
    already inside a Markdown link ([label](url))."""
    links = []
    for match in _URL.finditer(text):
        start = match.start()
        if text[max(0, start - 2):start] == "](" or text[max(0, start - 1):start] == "[":
            continue
        url = _clean(match.group(0))
        if url:
            links.append((start, start + len(url), url))
    return links


def source_links(text: str) -> str:
    """Each link written out in ``text`` as a Markdown link labelled Source
    (Source 1, Source 2… when there are several; a repeated link keeps its
    number). Parentheses in a link are escaped so Markdown can't cut it."""
    links = _bare_links(text)
    numbers: dict[str, int] = {}
    for _start, _end, url in links:
        numbers.setdefault(url, len(numbers) + 1)
    if not numbers:
        return text
    parts, position = [], 0
    for start, end, url in links:
        label = "Source" if len(numbers) == 1 else f"Source {numbers[url]}"
        target = url.replace("(", "%28").replace(")", "%29")
        parts += [text[position:start], f"[{label}]({target})"]
        position = end
    parts.append(text[position:])
    return "".join(parts)


def link_preview(mode: str | None, text: str) -> LinkPreviewOptions | None:
    """Link preview options for a message (Settings → Behaviour → Link
    previews). Telegram only shrinks a preview whose URL is named, so small
    names the first link, the one Telegram would preview anyway. With
    source_links the links become "Source" links and there's no preview."""
    if mode in ("off", "source_links"):
        return LinkPreviewOptions(is_disabled=True)
    if mode == "small":
        url = first_url(text)
        if url:
            return LinkPreviewOptions(url=url, prefer_small_media=True)
    return None


def _formatted(mode: str | None, text: str, *, verified_link: str | None = None) -> str:
    """The Markdown text to send; the plain-text fallback sends ``text``."""
    if mode == "source_links":
        return source_links(text)
    if verified_link:
        for start, end, url in reversed(_bare_links(text)):
            if url == verified_link:
                text = text[:start] + escape_markdown(url) + text[end:]
    return text


def topic_of(message) -> int | None:
    """The forum topic ``message`` is in, so the answer goes there too. In
    other groups message_thread_id names a chain of replies, which can't be
    sent to."""
    if message is not None and getattr(message, "is_topic_message", False):
        return message.message_thread_id
    return None


def missing_reply_target(error: BadRequest) -> bool:
    detail = str(error).lower().replace("_", " ")
    return any(part in detail for part in (
        "message to be replied not found", "message to be replied to not found",
        "message to reply not found", "replied message not found", "reply message not found",
        "reply to message not found", "reply message id invalid", "reply message id is invalid",
        "message can't be replied", "message cannot be replied",
    ))


def _rejected_quote(detail: str) -> bool:
    return "quote" in detail and any(word in detail for word in (
        "invalid", "not found", "too long", "does not match", "doesn't match", "empty",
        "not allowed", "unsupported",
    ))


async def _send_one(bot, chat_id: int, text: str, reply: ReplyParameters | None, *,
                    markdown: str | None = None, plain: bool = False, strict: bool = False,
                    **options) -> tuple[Message, ReplyParameters | None]:
    """Send ``markdown`` (default ``text``) as Markdown, or ``text`` as plain
    text if Telegram can't parse it."""
    while True:
        try:
            formatting = {} if plain else {"parse_mode": "Markdown"}
            sent = await bot.send_message(chat_id=chat_id, text=text if plain else markdown or text,
                                          reply_parameters=reply, **formatting, **options)
            return sent, reply
        except BadRequest as exc:
            detail = exc.message.lower().replace("_", " ")
            if strict and reply is not None and reply.quote is not None and _rejected_quote(detail):
                # The quote was rejected. Keep the same strict target and any
                # plain-text recovery already applied to this chunk.
                logger.info("Quote rejected (%s); replying to the whole message.", exc.message)
                reply = ReplyParameters(message_id=reply.message_id, allow_sending_without_reply=False)
            elif not plain and (not strict or "can't parse entities" in detail
                                or "cannot parse entities" in detail):
                logger.warning("Markdown send failed (%s); sending plain text.", exc.message)
                plain = True
            else:
                raise


async def send_text(
    bot,
    chat_id: int,
    text: str,
    *,
    reply_to: int | None = None,
    thread_id: int | None = None,
    silent: bool = False,
    plain: bool = False,
    on_migrated=None,
    preview: str | None = None,
    reply_parameters: ReplyParameters | None = None,
    strict: bool = False,
    verified_link: str | None = None,
    on_sent: Callable[[Message, ReplyParameters | None], None] | None = None,
) -> list[Message]:
    """Send ``text`` (split if long). Only the first chunk is a threaded
    reply; every chunk goes to the forum topic ``thread_id``. ``silent``
    sends without a notification. ``preview`` is the Link previews setting
    (None: Telegram's default). If the group was upgraded to a supergroup,
    ``on_migrated(old, new)`` is called and the send is retried once on the
    new ID. On strict sends, the caller handles migration and any loss of
    the selected target. ``on_sent`` runs after each acknowledged chunk."""
    options: dict = {}
    if thread_id is not None:
        options["message_thread_id"] = thread_id
    if silent:
        options["disable_notification"] = True
    sent = []
    for index, chunk in enumerate(split_message(text)):
        reply = None
        if index == 0:
            reply = reply_parameters
            if reply is None and reply_to is not None:
                reply = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True)
        markdown = _formatted(preview, chunk, verified_link=verified_link)
        chunk_options = dict(options, markdown=markdown, plain=plain, strict=strict)
        preview_options = link_preview(preview, chunk)
        if preview_options is not None:
            chunk_options["link_preview_options"] = preview_options
        try:
            accepted, applied = await _send_one(bot, chat_id, chunk, reply, **chunk_options)
        except ChatMigrated as exc:
            if on_migrated is not None:
                on_migrated(chat_id, exc.new_chat_id)
            if strict:
                raise
            chat_id = exc.new_chat_id
            accepted, applied = await _send_one(bot, chat_id, chunk, None, **chunk_options)
        sent.append(accepted)
        if on_sent is not None:
            on_sent(accepted, applied)
    return sent


async def edit_text(bot, chat_id: int, message_id: int, text: str, *,
                    preview: str | None = None):
    """Replace a message's text (Markdown, with the plain-text fallback).
    ``preview`` is the Link previews setting. Returns the edited Message (or
    True when Telegram doesn't send it)."""
    options: dict = {}
    preview_options = link_preview(preview, text)
    if preview_options is not None:
        options["link_preview_options"] = preview_options
    try:
        return await bot.edit_message_text(chat_id=chat_id, message_id=message_id,
                                           text=_formatted(preview, text),
                                           parse_mode="Markdown", **options)
    except BadRequest as exc:
        if "not modified" in str(exc).lower():
            return True
        logger.warning("Markdown edit failed (%s); editing as plain text.", exc.message)
        return await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text,
                                           **options)


async def send_ephemeral(
    bot,
    chat_id: int,
    user_id: int,
    text: str,
    *,
    reply_to_ephemeral_id: int | None = None,
    callback_query_id: str | None = None,
) -> Message:
    """Send a message only ``user_id`` can see (Bot API 10.3). Replying to
    an ephemeral command or a button press works within 15 seconds for any
    bot; an admin bot can send ephemeral messages at any time."""
    parameters: dict = {"receiver_user_id": user_id}
    if callback_query_id:
        parameters["callback_query_id"] = callback_query_id
    api_kwargs: dict = {"ephemeral_message_parameters": parameters}
    if reply_to_ephemeral_id is not None:
        api_kwargs["reply_parameters"] = {"ephemeral_message_id": reply_to_ephemeral_id}
    return await bot.send_message(chat_id=chat_id, text=text, api_kwargs=api_kwargs)


@asynccontextmanager
async def typing(bot, chat_id: int):
    """Keep the typing indicator on while the block runs. The first action
    is sent right away; Telegram shows it for about five seconds, so a
    background task repeats it."""
    async def send():
        try:
            await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except TelegramError as exc:
            logger.debug("Typing indicator failed: %s", exc)

    async def repeat():
        while True:
            await asyncio.sleep(TYPING_INTERVAL_SECONDS)
            await send()

    await send()
    task = asyncio.create_task(repeat())
    try:
        yield
    finally:
        task.cancel()
