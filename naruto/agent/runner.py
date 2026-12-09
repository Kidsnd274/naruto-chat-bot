"""The bounded agent loop: model -> tool calls -> model ... -> final answer.

Limits come from the settings (agent.*): model requests per run, tool calls
per run and a deadline that includes waiting for the model server. The last
allowed request is reserved for the answer: its tool results say that no
more tools are available, and only the calls that post something (the
board, a poll) still run on it. A hand-over to another skill (use_skill) does no
work of its own, so it doesn't use up a request. Every model request and
tool call is traced in the run's ``steps``.

Every request, follow-ups with tool results included, is kept within
context.input_token_budget (an estimate): the oldest recent messages go
first, then long tool results are shortened. A request whose instructions,
background and current message alone don't fit isn't sent.
"""

import asyncio
from dataclasses import dataclass, field
import json
import logging
import re
from typing import Callable

from naruto.agent.claims import check_note, missing_actions
from naruto.agent.context import ContextBuilder, ImageInput, Prompt
from naruto.agent.references import REFERENCE_TOOL, MessageReference
from naruto.agent.skills import Skill, get_skill
from naruto.agent.text import (
    clean_model_output,
    estimate_request_tokens,
    estimate_text_tokens,
    has_images,
    strip_bot_mention,
    strip_internal_json,
    without_image_data,
    without_images,
)
from naruto.agent.tools import RunState, ToolContext, ToolRegistry, default_registry
from naruto.agent.tools.base import LookupProgress, timed
from naruto.agent.tools.group import POSTING_TOOLS
from naruto.db.chats import Chat
from naruto.db.messages import StoredMessage
from naruto.llm import ChatResult, LLMError, RequestNotRun, ToolCall
from naruto.model_queue import REFUSED_BUSY, RequestInfo
from naruto.services import BotIdentity, Services

logger = logging.getLogger(__name__)

FAILURE_TEXT = "Sorry, I couldn't get a response right now. Please try again later."
DEADLINE_TEXT = "Sorry, that took too long. Please try again."
STUCK_TEXT = "Sorry, I got stuck on that one. Could you ask again, a bit more specifically?"
LAST_CALL_NOTE = ("[No more tool calls are available in this response. Write your answer "
                  "now with what you have.]")
IMAGES_REFUSED_NOTE = "[The image can't be shown: the model server doesn't accept images.]"
CHAT_DISABLED_ERROR = "Stopped: the chat was disabled while it ran."
SHORTENED_NOTE = "\n…[shortened to fit the input budget]"
MIN_TOOL_RESULT_CHARS = 400  # tool results aren't shortened below this
BUSY_TEXT = "Sorry, I'm handling too many requests right now. Please try again in a minute."
TRACE_TEXT_CHARS = 20_000
# Tools that read further back in the chat: the "reading" stage.
READING_TOOLS = ("search_chat", "get_messages_around", "get_earlier_messages",
                 "search_history_summaries")
# How OpenAI-compatible servers word a refused image (Halogen without a
# vision tower, llama.cpp without an mmproj, text-only models).
_IMAGES_REFUSED = re.compile(r"image|vision|multimodal|mmproj", re.IGNORECASE)


class RequestTooLarge(LLMError):
    """Even without recent messages the request is over the input budget."""


@dataclass
class RunRequest:
    chat: Chat
    trigger: StoredMessage
    bot: BotIdentity
    skill: str = "banter"
    images: list[ImageInput] = field(default_factory=list)
    trigger_message_id: int | None = None  # the Telegram message ID
    since: int | None = None  # read every message since then instead of the recent window
    note: str | None = None  # added to the current request, e.g. what a command asked for
    force_reply: bool = False  # always thread the answer to the trigger (commands)
    on_skill: Callable[[str], None] | None = None  # told the skill at the start and on hand-over
    # Told the stage the run reaches, for the progress message: "reading" when it
    # reads further back in the chat (the next request reads what it found),
    # "writing" for a request after other tools, or once no tools are left.
    on_stage: Callable[[str], None] | None = None
    lookup_progress: LookupProgress | None = None  # shows a research lookup in the chat


@dataclass
class RunOutcome:
    run_id: int
    status: str  # ok | empty | error
    text: str = ""  # what to send ("" sends nothing)
    threaded: bool = False
    fallback: bool = False  # text is a canned failure message, not the model's
    error: str | None = None
    actions: list[str] = field(default_factory=list)
    research_failed: bool = False  # a research lookup ran and found nothing
    reference: MessageReference | None = None


class AgentRunner:
    def __init__(self, services: Services, telegram, *, record_sent=None,
                 registry: ToolRegistry | None = None, llm=None, stream: bool = False):
        """``llm`` defaults to services.llm (tests pass a scripted one)."""
        self.services = services
        self.telegram = telegram
        self.record_sent = record_sent
        self.registry = registry or default_registry()
        self.llm = llm
        self.stream = stream

    async def run(self, request: RunRequest) -> RunOutcome:
        services = self.services
        settings = services.settings
        run_id = services.runs.start(
            chat_id=request.chat.chat_id, skill=request.skill,
            trigger_row_id=request.trigger.id or None,  # 0: an ephemeral command, not stored
            trigger_message_id=request.trigger_message_id, user_id=request.trigger.sender_id)
        state = RunState(run_id=run_id, max_model_requests=settings["agent.max_model_requests"])
        deadline = settings["agent.deadline_seconds"]
        state.deadline = asyncio.get_running_loop().time() + deadline
        try:
            async with asyncio.timeout(deadline):
                return await self._loop(request, state)
        except TimeoutError:
            logger.warning("Run %s hit the %s s deadline", run_id,
                           settings["agent.deadline_seconds"])
            return self._finish(state, status="error", text=DEADLINE_TEXT, fallback=True,
                                error="Deadline reached")
        except Exception as exc:
            self._finish(state, status="error", error=f"{type(exc).__name__}: {exc}"[:500])
            raise

    # ----------------------------------------------------------------- loop

    def _prepare(self, request: RunRequest, skill: Skill, since: int | None,
                 state: RunState, builder: ContextBuilder) -> tuple:
        """The first request for ``skill``: prompt, tools and tool context."""
        if request.on_skill is not None:
            request.on_skill(skill.name)
        services = self.services
        settings = services.settings.for_chat(request.chat.chat_id)
        allowed = (self.registry.offered(skill.tools, services, settings)
                   if settings["agent.max_tool_calls"] else [])
        tools = self.registry.schemas(allowed, settings)
        reserved = estimate_text_tokens(json.dumps(tools)) if tools else 0
        prompt = builder.build(request.chat, request.trigger, bot=request.bot,
                               images=request.images, skill=skill.name, since=since,
                               note=request.note, reserved_tokens=reserved)
        services.runs.update(state.run_id, skill=skill.name,
                             prompt=without_image_data(prompt.messages),
                             prompt_tokens=prompt.estimated_tokens + reserved,
                             window_size=prompt.window_size, dropped=prompt.dropped,
                             image_count=prompt.image_count)
        if prompt.dropped:
            logger.warning("Dropped %s old messages to fit the input budget (%s tokens).",
                           prompt.dropped, settings["context.input_token_budget"])
        context = ToolContext(services=services, telegram=self.telegram, chat=request.chat,
                              trigger=request.trigger, bot=request.bot, builder=builder,
                              state=state, skill=skill.name, window_ids=prompt.window_ids,
                              record_sent=self.record_sent,
                              lookup_progress=request.lookup_progress)
        return prompt, list(prompt.messages), allowed, tools, context

    async def _loop(self, request: RunRequest, state: RunState) -> RunOutcome:
        services = self.services
        settings = services.settings.for_chat(request.chat.chat_id)
        skill = get_skill(request.skill)
        since = request.since
        builder = ContextBuilder(services)
        prompt, messages, allowed, tools, context = self._prepare(request, skill, since, state,
                                                                  builder)
        max_tool_calls = settings["agent.max_tool_calls"]
        max_chars = settings["agent.tool_result_chars"]
        reasoning = settings[f"skills.{skill.name}.reasoning"]
        totals = {"latency_ms": 0, "prompt_tokens": 0, "completion_tokens": 0}
        result: ChatResult | None = None
        switched = False
        checked = False
        posted = False  # the last request's posts ran
        next_stage = None  # reported when the next request starts
        # Include the message index because the model may reuse a tool call ID.
        # Only outputs awaiting their first request need tracking.
        pending_headers: dict[tuple[int, str], tuple[tuple[int, int], ...]] = {}

        while True:
            state.model_requests += 1
            if next_stage:
                self._stage(request, next_stage)
                next_stage = None
            try:
                prompt = self._fit(request, skill, since, builder, messages, tools, state,
                                   prompt, pending_headers)
                result = await self._request(request.chat, messages, tools, reasoning, state)
            except LLMError as exc:
                logger.error("Model request failed: %s", exc)
                state.steps.append({"type": "model", "request": state.model_requests,
                                    "error": str(exc)})
                return self._failed(state, exc, result=result, totals=totals)
            state.exposed_source_ids.update(prompt.window_ids, prompt.request_ids)
            for headers in pending_headers.values():
                state.exposed_source_ids.update(row_id for row_id, _ in headers)
            pending_headers.clear()
            self._add_totals(totals, result)
            state.steps.append(self._model_step(state.model_requests, result))
            self._save_progress(state)

            calls = result.tool_calls
            last_request = state.model_requests >= state.max_model_requests
            if not calls and not checked and state.model_requests + 2 <= state.max_model_requests:
                # One more try when the answer skipped the tool the request
                # needs ("Reminder set!" without set_reminder). Two requests
                # must be left: one for the call, one for the answer.
                checked = True
                missing = missing_actions(self._request_text(request), result.text or "",
                                          allowed, self._done_tools(state))
                if missing:
                    note = check_note(missing)
                    logger.info("The answer skipped a needed tool; asking again (%s).",
                                ", ".join(check.tools[0] for check in missing))
                    state.steps.append({"type": "check", "note": note})
                    messages.append({"role": "assistant", "content": result.text or ""})
                    messages.append({"role": "user", "content": note})
                    continue
            if last_request and calls:
                # Reading can't help any more, but a post the request asked
                # for (the board, a poll) still runs: the group sees
                # it, so the run may end without an answer.
                posts = [call for call in calls if call.name in POSTING_TOOLS]
                for call in calls:
                    if call.name == REFERENCE_TOOL and REFERENCE_TOOL in allowed:
                        self._replace_reference(state, call, "selection_discarded_at_request_limit")
                if len(posts) < len(calls):
                    logger.info("Ignoring %s tool calls on the last allowed request.",
                                len(calls) - len(posts))
                calls = posts
            if not calls:
                break

            messages.append({"role": "assistant", "content": result.text or "",
                             "tool_calls": [call.as_request_part() for call in calls]})
            switching = any(call.name == "use_skill" for call in calls) and not switched
            acted = len(state.actions)
            read = False
            for call in calls:
                if not self._chat_enabled(request.chat):
                    # Disabled while the model was busy (or by an earlier
                    # tool's await): nothing more may happen in the chat.
                    logger.info("Run %s stopped: the chat was disabled while it ran.",
                                state.run_id)
                    return self._finish(state, status="error", error=CHAT_DISABLED_ERROR,
                                        result=result, totals=totals)
                elapsed = timed()
                if call.name == REFERENCE_TOOL and REFERENCE_TOOL in allowed:
                    self._replace_reference(state, call, "selection_rejected")
                if switching and call.name != "use_skill":
                    content, failed = "Not run: handing over to another mode.", True
                elif state.tool_calls >= max_tool_calls:
                    content, failed = ("Not run: the tool call limit for this response is "
                                       "reached. Answer with what you have."), True
                else:
                    state.tool_calls += 1
                    if call.name in READING_TOOLS:
                        read = True
                        self._stage(request, "reading")
                    tool_result = await self.registry.execute(call, context, allowed, max_chars)
                    content, failed = tool_result.text, tool_result.failed
                    if tool_result.row_headers:
                        pending_headers[len(messages), call.id] = tool_result.row_headers
                messages.append({"role": "tool", "tool_call_id": call.id, "content": content})
                state.steps.append({"type": "tool", "id": call.id, "name": call.name,
                                    "arguments": call.arguments, "result": content,
                                    "error": failed, "duration_ms": elapsed()})
                self._save_progress(state)
            if last_request:
                posted = len(state.actions) > acted
                break
            if state.switch_to_skill and not switched:
                switched = True
                state.max_model_requests += 1  # the hand-over request did no work
                skill = get_skill(state.switch_to_skill)
                since = state.switch_since or since
                reasoning = settings[f"skills.{skill.name}.reasoning"]
                state.steps.append({"type": "switch", "skill": skill.name})
                logger.info("Handing over to the %s skill", skill.name)
                builder = ContextBuilder(services)
                prompt, messages, allowed, tools, context = self._prepare(
                    request, skill, since, state, builder)
                pending_headers.clear()
                if REFERENCE_TOOL not in allowed and state.reference is not None:
                    state.reference = (MessageReference(state.reference.mode, require_target=True,
                                                        failure="selection_cleared_on_handoff")
                                       if state.reference.require_target else None)
                continue
            last_call = (state.model_requests + 1 >= state.max_model_requests
                         or state.tool_calls >= max_tool_calls)
            if last_call:
                messages[-1]["content"] += f"\n\n{LAST_CALL_NOTE}"
            if last_call or not read:
                next_stage = "writing"

        answer, removed = strip_internal_json(result.text)
        if removed is not None and not answer and not result.tool_calls \
                and state.model_requests < state.max_model_requests:
            # The model answered in a background request's JSON format
            # instead of chatting. Ask again with the identical request.
            logger.warning("The answer was internal JSON instead of a reply; asking again.")
            state.model_requests += 1
            try:
                self._fit(request, skill, since, builder, messages, tools, state,
                          prompt, pending_headers)
                result = await self._request(request.chat, messages, tools, reasoning, state)
            except LLMError as exc:
                logger.error("Model request failed: %s", exc)
                return self._failed(state, exc, result=result, totals=totals)
            self._add_totals(totals, result)
            step = self._model_step(state.model_requests, result)
            step["purpose"] = "asked again: the previous answer was internal JSON"
            state.steps.append(step)
            self._save_progress(state)
            for call in result.tool_calls:
                if call.name == REFERENCE_TOOL and REFERENCE_TOOL in allowed:
                    self._replace_reference(state, call, "selection_discarded_on_answer_retry")
            answer, removed = strip_internal_json(result.text)
        if removed is not None:
            logger.warning("Dropped internal JSON from the answer: %s", removed[:200])
            if not answer:
                return self._finish(state, status="error", text=STUCK_TEXT, fallback=True,
                                    error="The model answered with internal JSON instead of a "
                                          "reply; it was not posted.",
                                    result=result, totals=totals)
        should_reply, text = clean_model_output(answer, request.bot.name)
        if not text:
            if (result.tool_calls and not posted) or (state.tool_calls and not state.actions):
                # Still wanted tools when it had to answer.
                return self._finish(state, status="error", text=STUCK_TEXT, fallback=True,
                                    error="No answer after the last allowed request",
                                    result=result, totals=totals)
            logger.warning("The model returned an empty answer (finish reason %s).",
                           result.finish_reason)
            return self._finish(state, status="ok" if state.actions else "empty",
                                result=result, totals=totals)
        logger.info("Answered in %s ms (%s estimated prompt tokens, %s recent messages, "
                    "%s model requests, %s tool calls).", totals["latency_ms"],
                    prompt.estimated_tokens, prompt.window_size, state.model_requests,
                    state.tool_calls)
        if skill.name == "summarize" and services.keeper is not None:
            services.keeper.request_update(request.chat.chat_id)  # plan: digest on /summary
        return self._finish(state, status="ok", text=text,
                            threaded=should_reply or request.force_reply,
                            result=result, totals=totals)

    def _fit(self, request: RunRequest, skill: Skill, since: int | None,
             builder: ContextBuilder, messages: list[dict], tools: list[dict],
             state: RunState, prompt: Prompt,
             pending_headers: dict[tuple[int, str], tuple[tuple[int, int], ...]]) -> Prompt:
        """Keep the next request within the input budget, in place: rebuild
        the first three messages (system, context, current request) with
        room for the follow-up rounds, which drops the oldest recent
        messages, then shorten the longest tool results. Raises
        RequestTooLarge when it still doesn't fit."""
        settings = self.services.settings.for_chat(request.chat.chat_id)
        budget = settings["context.input_token_budget"]
        image_tokens = settings["media.estimated_image_tokens"]
        if estimate_request_tokens(messages, tools, image_tokens) <= budget:
            return prompt
        dropped = shortened = 0
        if len(messages) > 3:
            follow_ups = estimate_request_tokens(messages[3:], tools, image_tokens)
            prompt = builder.build(request.chat, request.trigger, bot=request.bot,
                                   images=request.images, skill=skill.name, since=since,
                                   note=request.note, reserved_tokens=follow_ups)
            base = prompt.messages
            if has_images(base) and not has_images(messages):
                base = without_images(base, IMAGES_REFUSED_NOTE)  # refused earlier
            messages[:3] = base
            dropped = prompt.dropped
        while estimate_request_tokens(messages, tools, image_tokens) > budget:
            results = [(index, m) for index, m in enumerate(messages) if m.get("role") == "tool"
                       and len(m["content"]) > MIN_TOOL_RESULT_CHARS + len(SHORTENED_NOTE)]
            if not results:
                break
            index, longest = max(results, key=lambda item: len(item[1]["content"]))
            text = longest["content"].removesuffix(SHORTENED_NOTE)
            keep = max(MIN_TOOL_RESULT_CHARS, len(text) // 2)
            longest["content"] = text[:keep] + SHORTENED_NOTE
            key = index, longest["tool_call_id"]
            if key in pending_headers:
                pending_headers[key] = tuple((row, end) for row, end in pending_headers[key]
                                             if end <= keep)
            shortened += 1
        total = estimate_request_tokens(messages, tools, image_tokens)
        state.steps.append({"type": "fit", "request": state.model_requests, "budget": budget,
                            "dropped": dropped, "shortened": shortened, "tokens": total})
        if total > budget:
            raise RequestTooLarge(
                f"The request needs about {total} tokens even without recent messages, over "
                f"the input budget of {budget} (Settings → Context → Input token budget). "
                "Raise the budget, or make the background smaller (notes per request, digest "
                "size, tool result length).")
        logger.info("Fitted request %s to the input budget: dropped %s recent messages, "
                    "shortened tool results %s times.", state.model_requests, dropped, shortened)
        return prompt

    @staticmethod
    def _replace_reference(state: RunState, call: ToolCall, failure: str) -> None:
        # A rejected replacement must never reuse an older target. Malformed
        # arguments cannot reliably tell us whether unattached delivery was allowed.
        required = (call.error or str(call.arguments.get("require_target", False)).lower() != "false"
                    or (state.reference is not None and state.reference.require_target))
        mode = "link" if call.arguments.get("mode") == "link" else "reply"
        state.reference = (MessageReference(mode, require_target=True, failure=failure)
                           if required else None)

    async def _request(self, chat: Chat, messages: list[dict], tools: list[dict], reasoning,
                       state: RunState) -> ChatResult:
        llm = self.llm or self.services.llm
        info = RequestInfo(task="reply", chat_id=chat.chat_id, run_id=state.run_id,
                           still_wanted=lambda: self._chat_enabled(chat))
        try:
            return await llm.chat(messages, reasoning=reasoning, tools=tools or None,
                                  stream=self.stream, info=info)
        except LLMError as exc:
            if not (has_images(messages) and _IMAGES_REFUSED.search(str(exc))):
                raise
            # A text-only model: answer without the images rather than not at all.
            logger.warning("The model server refused images (%s); asking without them.", exc)
            state.steps.append({"type": "model", "request": state.model_requests,
                                "error": str(exc)[:500],
                                "purpose": "refused the images; asked again without them"})
            messages[:] = without_images(messages, IMAGES_REFUSED_NOTE)
            return await llm.chat(messages, reasoning=reasoning, tools=tools or None,
                                  stream=self.stream, info=info)

    def _failed(self, state: RunState, exc: LLMError, *, result: ChatResult | None,
                totals: dict) -> RunOutcome:
        """A model request failed or never ran. Cancelled (queue page) and
        expired (the chat was disabled) runs send nothing."""
        if isinstance(exc, RequestNotRun) and exc.reason != REFUSED_BUSY:
            return self._finish(state, status="error", error=f"Not sent to the model: {exc}",
                                result=result, totals=totals)
        text = BUSY_TEXT if isinstance(exc, RequestNotRun) else FAILURE_TEXT
        return self._finish(state, status="error", text=text, fallback=True, error=str(exc),
                            result=result, totals=totals)

    @staticmethod
    def _stage(request: RunRequest, stage: str) -> None:
        if request.on_stage is not None:
            request.on_stage(stage)

    def _chat_enabled(self, chat: Chat) -> bool:
        current = self.services.chats.get(chat.chat_id)
        return current is not None and current.enabled

    @staticmethod
    def _request_text(request: RunRequest) -> str:
        """What the current request asks for, for the action check."""
        text = strip_bot_mention(request.trigger.text or "", request.bot.username)
        return f"{text}\n{request.note}" if request.note else text

    @staticmethod
    def _done_tools(state: RunState) -> set[str]:
        return {step["name"] for step in state.steps
                if step.get("type") == "tool" and not step.get("error")}

    # --------------------------------------------------------------- traces

    @staticmethod
    def _model_step(number: int, result: ChatResult) -> dict:
        step = {"type": "model", "request": number, "latency_ms": result.latency_ms,
                "finish_reason": result.finish_reason,
                "text": (result.text or "")[:TRACE_TEXT_CHARS],
                "tool_calls": [call.summary() for call in result.tool_calls]}
        if result.ttft_ms is not None:
            step["ttft_ms"] = result.ttft_ms
        if result.reasoning:
            step["reasoning"] = result.reasoning[:TRACE_TEXT_CHARS]
        if result.usage:
            step["usage"] = {k: v for k, v in result.usage.items()
                             if isinstance(v, (int, float))}
        return step

    @staticmethod
    def _add_totals(totals: dict, result: ChatResult) -> None:
        totals["latency_ms"] += result.latency_ms
        for key in ("prompt_tokens", "completion_tokens"):
            value = (result.usage or {}).get(key)
            if isinstance(value, int):
                totals[key] += value

    def _save_progress(self, state: RunState) -> None:
        self.services.runs.update(state.run_id, steps=state.steps,
                                  model_requests=state.model_requests,
                                  tool_calls=state.tool_calls)

    def _finish(self, state: RunState, *, status: str, text: str = "", threaded: bool = False,
                fallback: bool = False, error: str | None = None,
                result: ChatResult | None = None, totals: dict | None = None) -> RunOutcome:
        fields: dict = dict(status=status, steps=state.steps, model_requests=state.model_requests,
                            tool_calls=state.tool_calls, error=error)
        if result is not None:
            reasonings = [step["reasoning"] for step in state.steps
                          if step.get("type") == "model" and step.get("reasoning")]
            fields.update(model=result.model, finish_reason=result.finish_reason,
                          reasoning="\n\n---\n\n".join(reasonings) or None,
                          response=None if fallback else (text or None))
        if totals is not None:
            usage = {k: v for k, v in totals.items() if k != "latency_ms" and v}
            fields.update(latency_ms=totals["latency_ms"], usage=usage or None)
        self.services.runs.update(state.run_id, **fields)
        if status != "ok" or not text or fallback:
            state.reference = None
        return RunOutcome(run_id=state.run_id, status=status, text=text, threaded=threaded,
                          fallback=fallback, error=error, actions=list(state.actions),
                          research_failed=state.research_failed, reference=state.reference)
