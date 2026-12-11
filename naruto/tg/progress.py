"""A short "working on it" line for slow skills (plan §13; its lifecycle:
plans/TELEGRAM_PERMISSIONS_AND_CHAT_CLUTTER_PLAN.md §6).

Summaries, plans and lists of open questions read a lot and think first, so
they can take half a minute, more when the model server has to read the
prompt from scratch. When such a run is still going after a while
(Settings → Behaviour → Progress message after), a placeholder is posted
silently as a reply to the request. It says when the run reaches a stage
the runner knows about (reading further back, writing the answer). Once the
answer is sent, the placeholder is deleted; when the run fails, it turns
into the error message and stays. Reactions on the request also show when
the responder is working and when the answer has arrived.

A web research lookup (plans/HERMES_RESEARCH_PLAN.md) is acknowledged at
once, whatever the skill: a new silent reply, or the placeholder already
there. While it is pending, the same message shows the time since the
lookup started, every few seconds, measured locally (no extra requests to
the researcher). A slow edit makes the timer skip ticks rather than queue
them.

Image inspection uses the same immediate acknowledgement and placeholder,
with a single line and no timer.
"""

import asyncio
import contextlib
import logging
import math
import re

import emoji

from telegram import Message, MessageEntity
from telegram.error import TelegramError

from naruto.services import Services
from naruto.tg.own_messages import delete_sent
from naruto.tg.sending import edit_text, send_text

logger = logging.getLogger(__name__)

PLACEHOLDERS = {
    "summarize": "📖 Reading back through the chat…",
    "plan": "🗓 Pulling the plan together…",
    "questions": "❓ Collecting the open questions…",
}
# Stages the runner reports (RunRequest.on_stage).
STAGES = {
    "reading": "📖 Reading further back…",
    "writing": "✍️ Writing it up…",
}
STAGE_EDIT_SECONDS = 5.0  # at most one edit this often
LOOKUP_TEXT = "🔎 Let me look that up."
LOOKUP_TICK_SECONDS = 5
LOOKUP_DEFAULTS = {
    "0": LOOKUP_TEXT,
    "15": "📚 Looking into it. This one gets homework credit.",
    "30": "🔍 Still on the case. My patience is getting a workout.",
    "45": "🍵 Still waiting. Anyone else put the kettle on?",
    "60": "🍜 This lookup is taking its sweet ramen time.",
    "75": "🐢 The waiting part is more of a stroll.",
    "90": "🥷 Counting this as patience training.",
    "105": "⏳ Still here. I think the hourglass and I are friends now.",
}
LONG_LOOKUP_TEXT = "🔎 Still waiting for the research to come back."
IMAGE_TEXT = "🔎 Checking the photo…"
_IMAGE_LOOKING = re.compile(
    r"\b(?:check(?:ing)?|inspect(?:ing)?|examin(?:e|ing)|study(?:ing)?|view(?:ing)?|"
    r"open(?:ing)?|look(?:ing)? (?:at|closely|closer)|\ba (?:closer |quick )?look|"
    r"zoom(?:ing)? in|scan(?:ning)?|sizing up|see (?:what|the)|once-over|"
    r"peer(?:ing)? (?:at|into)|squint(?:ing)? at)\b", re.I)


def image_text(phrase: str) -> str:
    """An inspection phrase is a short plain-text line with our own prefix."""
    if not isinstance(phrase, str) or re.search(r"[^\S ]", phrase):
        return IMAGE_TEXT
    phrase = phrase.strip()
    if (len(phrase) > 120 or len(phrase.split()) > 15 or not _IMAGE_LOOKING.search(phrase)
            or emoji.emoji_count(phrase)
            or re.search(r"[.!?…。！？;@`*<>_\x00-\x1f\x7f]", phrase.rstrip(".!?…。！？"))):
        return IMAGE_TEXT
    return f"🔎 {phrase}"


def lookup_text(elapsed: float, lines: dict[str, str] | None = None) -> str:
    """The active line and, from the first tick, its elapsed-time footer."""
    seconds = int(elapsed // LOOKUP_TICK_SECONDS) * LOOKUP_TICK_SECONDS
    if seconds >= 120:
        words = LONG_LOOKUP_TEXT
    else:
        slot = str(seconds // 15 * 15)
        words = (lines or {}).get(slot, LOOKUP_DEFAULTS[slot])
    return f"{words}\n{seconds}s elapsed" if seconds else words


class LoopClock:
    """The event loop's clock. Tests pass one they move by hand."""

    def time(self) -> float:
        return asyncio.get_running_loop().time()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class Progress:
    def __init__(self, services: Services, telegram, chat_id: int, reply_to: int | None, *,
                 skill: str, after_seconds: float, thread_id: int | None = None,
                 clock: LoopClock | None = None):
        self.services = services
        self.telegram = telegram
        self.clock = clock or LoopClock()
        self.chat_id = chat_id
        self.reply_to = reply_to
        self.thread_id = thread_id  # the request's forum topic
        self.skill = skill
        self.message: Message | None = None  # the placeholder, once posted
        self._slow = asyncio.Event()  # the current skill gets a placeholder
        self._stage: str | None = None  # the latest stage reported
        self._shown = ""  # the placeholder's text
        self._shown_at = 0.0  # clock time it was posted or last edited
        self._lookup_lines: dict[str, str] = {}
        self._lookup_at: float | None = None  # clock time a pending lookup started
        self._image_active = False
        self._image_ack: str | None = None  # an image line still to be sent or edited
        self._stopped = False
        self._editing = False
        self._edits: asyncio.Task | None = None
        self._stop_task: asyncio.Task | None = None
        self.skill_changed(skill)
        self._sending = False
        self._task = (asyncio.create_task(self._post_later(after_seconds))
                      if after_seconds > 0 else None)

    async def react(self, emoji: str | None) -> bool:
        """Replace or clear our reaction on the original group message."""
        if not self.reply_to:
            return False
        try:
            async with asyncio.timeout(2):
                return await self.telegram.set_message_reaction(
                    chat_id=self.chat_id, message_id=self.reply_to,
                    reaction=[emoji] if emoji else [])
        except (TelegramError, TimeoutError) as exc:
            logger.debug("Couldn't update the reply status reaction: %s", exc)
            return False

    def skill_changed(self, skill: str) -> None:
        """The run's skill: the one it started with, then any hand-over
        (a mention that turns out to be a summary request)."""
        self.skill = skill
        self._stage = None
        if skill in PLACEHOLDERS:
            self._slow.set()
        else:
            self._slow.clear()

    def stage(self, name: str) -> None:
        """The run reached a stage. Shown on the placeholder, if there is
        one, with at most one edit every few seconds."""
        if name in STAGES:
            self._stage = name
            self._drive_edits()

    def lookup_started(self, lines: dict[str, str]) -> None:
        """A research lookup went out: acknowledge it now and keep the time.
        Posting doesn't hold up the lookup (it runs in its own task)."""
        if self._stopped:
            return
        self._lookup_lines = lines
        self._lookup_at = self.clock.time()
        self._stage = None  # what came before the lookup is over
        self._acknowledge(lookup_text(0, lines), kind="lookup")

    def image_started(self, phrase: str) -> None:
        """Acknowledge an inspection without waiting for Telegram."""
        if self._stopped:
            return
        self._image_active = True
        self._image_ack = image_text(phrase)
        self._stage = None
        self._acknowledge(self._image_ack, kind="image")

    async def image_finished(self) -> None:
        """End the inspection. An acknowledgement already queued can finish."""
        self._image_active = False
        self._drive_edits()

    def _acknowledge(self, text: str, *, kind: str) -> None:
        if self.message is not None:
            self._shown_at = -math.inf  # the acknowledgement doesn't wait for the throttle
            if self._edits is not None and not self._editing:
                self._edits.cancel()  # wake an edit that may be sleeping on the throttle
                self._edits = None
            self._drive_edits()
            return
        if self._sending:
            return  # the placeholder is on its way; once it's there it becomes the acknowledgement
        task = self._task
        if task is not None:
            task.cancel()  # no other placeholder: this is the one
        self._sending = True  # stop() waits for it, even if the run ends first
        self._task = asyncio.create_task(self._post(text, kind=kind))

    async def lookup_finished(self) -> None:
        """The lookup is over: the timer stops. An edit being sent is
        finished first, so the next stage or the answer comes after it."""
        self._lookup_at = None
        edits = self._edits
        if edits is not None:
            if not self._editing:
                edits.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await edits
            if self._edits is edits:  # cancellation before the edit task started
                self._edits = None
        self._drive_edits()  # a stage reached meanwhile

    def _wanted(self) -> str | None:
        """What the placeholder should say now (None: leave it)."""
        if self._image_ack is not None or self._image_active:
            return self._image_ack
        if self._lookup_at is not None:
            return lookup_text(self.clock.time() - self._lookup_at, self._lookup_lines)
        return STAGES.get(self._stage) if self._stage else None

    def _drive_edits(self) -> None:
        if self.message is None or self._edits is not None:
            return
        if self._image_ack is not None or (not self._stopped and
                (self._lookup_at is not None or self._wanted() not in (None, self._shown))):
            self._edits = asyncio.create_task(self._edit_loop())

    async def _edit_loop(self) -> None:
        """Bring the placeholder to what it should say, at most one edit
        every STAGE_EDIT_SECONDS; during a lookup, keep the timer going."""
        try:
            while self.message is not None and (not self._stopped or self._image_ack is not None):
                text = self._wanted()
                immediate = self._image_ack is not None
                if immediate:
                    self._image_ack = None  # one attempt per image acknowledgement
                    if text == self._shown:
                        continue
                now = self.clock.time()
                if text is None or text == self._shown:
                    if self._lookup_at is None or self._image_active or self._stopped:
                        return
                    elapsed = now - self._lookup_at
                    await self.clock.sleep(LOOKUP_TICK_SECONDS - elapsed % LOOKUP_TICK_SECONDS)
                    continue
                wait = self._shown_at + STAGE_EDIT_SECONDS - now
                if wait > 0 and not immediate:
                    await self.clock.sleep(wait)
                    continue  # the stage or the timer may have moved on meanwhile
                options = {}
                if self._lookup_at is not None and "\n" in text:
                    line, footer = text.split("\n")
                    offset = len((line + "\n").encode("utf-16-le")) // 2
                    options["entities"] = [MessageEntity("italic", offset, len(footer))]
                self._editing = True
                try:
                    await self.telegram.edit_message_text(
                        chat_id=self.message.chat_id, message_id=self.message.message_id,
                        text=text, **options)
                except TelegramError as exc:
                    logger.info("Couldn't update the progress message: %s", exc)
                finally:
                    self._editing = False
                # Even when refused: the next edit waits, and a missed tick is skipped.
                self._shown, self._shown_at = text, now
        finally:
            if self._edits is asyncio.current_task():
                self._edits = None

    async def _post_later(self, after_seconds: float) -> None:
        await self.clock.sleep(after_seconds)
        await self._slow.wait()  # a hand-over may still come
        if not self._stopped:
            await self._post(PLACEHOLDERS[self.skill])

    async def _post(self, text: str, *, kind: str | None = None) -> None:
        self._sending = True
        if kind == "image" and text == self._image_ack:
            self._image_ack = None
        started = self.clock.time()
        try:
            sent = await send_text(self.telegram, self.chat_id, text, reply_to=self.reply_to,
                                   thread_id=self.thread_id, silent=True, plain=kind is not None)
            self.message = sent[0] if sent else None
            self._shown = text
            # A lookup that started while this was sent is acknowledged at once.
            self._shown_at = (-math.inf if self._lookup_at is not None and kind != "lookup"
                              else started)
        except TelegramError as exc:
            logger.info("Couldn't post the progress message: %s", exc)
        finally:
            self._sending = False
        if self.message is None and kind != "image" and self._image_ack is not None:
            # A failed placeholder never got to show the queued image acknowledgement.
            await self._post(self._image_ack, kind="image")
        self._drive_edits()  # a stage or lookup reached before it was posted

    async def stop(self) -> None:
        """The run is over: no placeholder or stage edit from now on. One
        being sent right now is waited for, so it can be dealt with rather
        than left behind."""
        self._stopped = True
        if self._stop_task is None:
            self._stop_task = asyncio.create_task(self._drain())
        await asyncio.shield(self._stop_task)

    async def _drain(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            if not self._sending:
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        edits = self._edits
        if edits is not None:
            if not self._editing and self._image_ack is None:
                edits.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await edits

    async def discard(self) -> None:
        """Delete the placeholder (the result is in the chat, or nothing
        more is said). If Telegram refuses, it's logged and left."""
        if self.message is None:
            return
        await delete_sent(self.services, self.telegram, self.message, self.chat_id)
        self.message = None

    async def show(self, text: str) -> Message | None:
        """Turn the placeholder into ``text`` (an error message), which then
        stays in the chat. None if Telegram refused the edit."""
        placeholder = self.message
        if placeholder is None:
            return None
        try:
            preview = self.services.settings.for_chat(self.chat_id)["behaviour.link_preview"]
            edited = await edit_text(self.telegram, placeholder.chat_id, placeholder.message_id,
                                     text, preview=preview)
        except TelegramError as exc:
            logger.info("Couldn't turn the progress message into the error: %s", exc)
            return None
        self.message = None  # not a placeholder any more
        return edited if isinstance(edited, Message) else placeholder
