"""Sending messages: Markdown with a plain-text fallback, long-message
splitting, link previews, ephemeral replies and the typing indicator."""

import asyncio
from contextlib import asynccontextmanager
import logging
import re

from telegram import LinkPreviewOptions, Message, ReplyParameters
from telegram.constants import ChatAction
from telegram.error import BadRequest, ChatMigrated, TelegramError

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


def first_url(text: str) -> str | None:
    """The first web link in ``text``, without the punctuation or Markdown
    around it: [title](https://a.b/c) gives https://a.b/c, and a link with
    balanced parentheses, such as a Wikipedia page, keeps them."""
    match = _URL.search(text)
    if match is None:
        return None
    url = match.group(0)
    while True:
        stripped = url.rstrip(_TRAILING)
        if stripped.endswith(")") and stripped.count("(") < stripped.count(")"):
            stripped = stripped[:-1]
        if stripped == url:
            return url or None
        url = stripped


def link_preview(mode: str | None, text: str) -> LinkPreviewOptions | None:
    """Link preview options for a message (Settings → Behaviour → Link
    previews). Telegram only shrinks a preview whose URL is named, so small
    names the first link, the one Telegram would preview anyway."""
    if mode == "off":
        return LinkPreviewOptions(is_disabled=True)
    if mode == "small":
        url = first_url(text)
        if url:
            return LinkPreviewOptions(url=url, prefer_small_media=True)
    return None


def topic_of(message) -> int | None:
    """The forum topic ``message`` is in, so the answer goes there too. In
    other groups message_thread_id names a chain of replies, which can't be
    sent to."""
    if message is not None and getattr(message, "is_topic_message", False):
        return message.message_thread_id
    return None


async def _send_one(bot, chat_id: int, text: str, reply_to: int | None, **options) -> Message:
    reply = (ReplyParameters(message_id=reply_to, allow_sending_without_reply=True)
             if reply_to is not None else None)
    try:
        return await bot.send_message(chat_id=chat_id, text=text, parse_mode="Markdown",
                                      reply_parameters=reply, **options)
    except BadRequest as exc:
        # Usually "can't parse entities": the model wrote unbalanced Markdown.
        logger.warning("Markdown send failed (%s); sending plain text.", exc.message)
        return await bot.send_message(chat_id=chat_id, text=text, reply_parameters=reply,
                                      **options)


async def send_text(
    bot,
    chat_id: int,
    text: str,
    *,
    reply_to: int | None = None,
    thread_id: int | None = None,
    silent: bool = False,
    on_migrated=None,
    preview: str | None = None,
) -> list[Message]:
    """Send ``text`` (split if long). Only the first chunk is a threaded
    reply; every chunk goes to the forum topic ``thread_id``. ``silent``
    sends without a notification. ``preview`` is the Link previews setting
    (None: Telegram's default). If the group was upgraded to a supergroup,
    ``on_migrated(old, new)`` is called and the send is retried once on the
    new ID."""
    options: dict = {}
    if thread_id is not None:
        options["message_thread_id"] = thread_id
    if silent:
        options["disable_notification"] = True
    sent = []
    for index, chunk in enumerate(split_message(text)):
        target_reply = reply_to if index == 0 else None
        chunk_options = dict(options)
        preview_options = link_preview(preview, chunk)
        if preview_options is not None:
            chunk_options["link_preview_options"] = preview_options
        try:
            sent.append(await _send_one(bot, chat_id, chunk, target_reply, **chunk_options))
        except ChatMigrated as exc:
            if on_migrated is not None:
                on_migrated(chat_id, exc.new_chat_id)
            chat_id = exc.new_chat_id
            sent.append(await _send_one(bot, chat_id, chunk, None, **chunk_options))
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
        return await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text,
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
