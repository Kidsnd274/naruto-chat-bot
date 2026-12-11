"""Client for the local OpenAI-compatible inference server.

Settings are read on every call, so changes in the web admin apply to the next
request. Every request goes through one queue (naruto.model_queue): replies
to people go first, background work (digests, history summaries, memory)
within its own limit, and the web admin's queue page shows both.
"""

import asyncio
from dataclasses import dataclass, field, replace
import json
import logging
import re
import time
from typing import TYPE_CHECKING, Any

import openai

from naruto.bootstrap import LOCAL_API_KEY
from naruto.model_queue import (
    BACKGROUND,
    FOREGROUND,
    RETRYING,
    ModelQueue,
    QueueRefused,
    RequestInfo,
)
from naruto.settings.service import SettingsService

if TYPE_CHECKING:
    from naruto.db.model_requests import ModelRequestRepository

logger = logging.getLogger(__name__)

# Sampling params the OpenAI SDK accepts as keyword arguments.
_STANDARD_PARAMS = ("temperature", "top_p")
# Params the SDK does not know; they reach llama.cpp-style servers through
# extra_body.
_EXTRA_BODY_PARAMS = ("top_k", "min_p", "repeat_penalty")

_THINK_BLOCK = re.compile(r"<think>(.*?)</think>", re.DOTALL | re.IGNORECASE)
# Qwen's native tool-call format, for servers that don't parse it into
# structured tool_calls.
_INLINE_TOOL_CALL = re.compile(r"<tool_call>\s*(.*?)\s*(?:</tool_call>|$)", re.DOTALL)


# One more try after a connection error, a 5xx or a 429, outside the queue.
RETRY_DELAY_SECONDS = 2.0


class LLMError(Exception):
    """The model request failed; the message is safe to log. ``transient``
    errors (connection refused, 5xx, 429) are worth one retry."""

    def __init__(self, message: str = "", *, transient: bool = False,
                 category: str | None = None, status_code: int | None = None):
        super().__init__(message)
        self.transient = transient
        self.category = category
        self.status_code = status_code


class RequestNotRun(LLMError):
    """The request never reached the model: cancelled on the queue page
    ("cancelled"), no longer wanted when its turn came ("expired"), or too
    many requests were waiting ("busy")."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict
    raw_arguments: str = ""
    error: str | None = None  # the arguments were not a JSON object

    def as_request_part(self) -> dict:
        """The call as it goes back to the model in the assistant message."""
        return {"id": self.id, "type": "function",
                "function": {"name": self.name,
                             "arguments": self.raw_arguments or json.dumps(self.arguments)}}

    def summary(self) -> dict:
        data = {"id": self.id, "name": self.name, "arguments": self.arguments}
        if self.error:
            data["error"] = self.error
            data["raw_arguments"] = self.raw_arguments[:2000]
        return data


def parse_arguments(raw: Any) -> tuple[dict, str | None]:
    """Tool arguments arrive as a JSON string (sometimes already decoded)."""
    if isinstance(raw, dict):
        return raw, None
    text = (raw or "").strip()
    if not text:
        return {}, None
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        return {}, f"Arguments are not valid JSON ({exc.msg})."
    if not isinstance(value, dict):
        return {}, "Arguments must be a JSON object."
    return value, None


def make_tool_call(call_id: str | None, name: str, raw_arguments: Any, index: int) -> ToolCall:
    arguments, error = parse_arguments(raw_arguments)
    raw = raw_arguments if isinstance(raw_arguments, str) else json.dumps(raw_arguments or {})
    return ToolCall(id=call_id or f"call_{index}", name=(name or "").strip(),
                    arguments=arguments, raw_arguments=raw, error=error)


def split_inline_tool_calls(text: str) -> tuple[str, list[ToolCall]]:
    """Pull ``<tool_call>{"name": ..., "arguments": {...}}</tool_call>``
    blocks out of the answer text."""
    calls = []
    for index, match in enumerate(_INLINE_TOOL_CALL.finditer(text)):
        try:
            payload = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and payload.get("name"):
            calls.append(make_tool_call(None, str(payload["name"]),
                                        payload.get("arguments") or {}, index))
    if not calls:
        return text, []
    return _INLINE_TOOL_CALL.sub("", text).strip(), calls


@dataclass
class ChatResult:
    text: str
    reasoning: str | None
    model: str
    latency_ms: int
    usage: dict | None
    finish_reason: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    ttft_ms: int | None = None  # streamed requests only


def split_reasoning(content: str) -> tuple[str, str | None]:
    """Separate inline <think> blocks from the answer. An unclosed <think>
    (output cut off while reasoning) leaves no answer."""
    reasoning_parts = [match.strip() for match in _THINK_BLOCK.findall(content)]
    text = _THINK_BLOCK.sub("", content)
    lowered = text.lower()
    if "<think>" in lowered:
        start = lowered.index("<think>")
        reasoning_parts.append(text[start + len("<think>"):].strip())
        text = text[:start]
    reasoning = "\n\n".join(part for part in reasoning_parts if part) or None
    return text.strip(), reasoning


@dataclass(frozen=True)
class _Endpoint:
    url: str
    api_key: str = field(repr=False)


class LLMClient:
    def __init__(self, settings: SettingsService, api_key: str,
                 requests: "ModelRequestRepository | None" = None, *,
                 queue: ModelQueue | None = None, image_api_key: str = ""):
        """``queue`` shares another client's queue: a prompt-lab sandbox
        builds requests from its own settings but waits its turn with the
        bot's requests."""
        self.settings = settings
        self.api_key = api_key
        self.image_api_key = image_api_key or LOCAL_API_KEY
        self.requests = requests
        self._clients: dict[bool, tuple[_Endpoint, int, openai.AsyncOpenAI]] = {}
        self._queue: ModelQueue | None = queue
        self._listed_models: dict[_Endpoint, str] = {}

    @property
    def queue(self) -> ModelQueue:
        """Created on first use, unless one was passed in (a prompt-lab
        sandbox shares the bot's)."""
        if self._queue is None:
            self._queue = ModelQueue(self.settings, self.requests)
        return self._queue

    @property
    def in_flight(self) -> int:
        return self._queue.in_flight if self._queue else 0

    @property
    def waiting(self) -> int:
        return self._queue.waiting if self._queue else 0

    # -------------------------------------------------------------- client

    def _main_endpoint(self) -> _Endpoint:
        return _Endpoint(self.settings["model.endpoint_url"].rstrip("/"), self.api_key)

    def _get_client(self, separate_image_endpoint: _Endpoint | None = None) -> openai.AsyncOpenAI:
        endpoint = separate_image_endpoint or self._main_endpoint()
        timeout = self.settings["model.request_timeout_seconds"]
        separate = separate_image_endpoint is not None
        cached = self._clients.get(separate)
        if cached is None or cached[:2] != (endpoint, timeout):
            client = openai.AsyncOpenAI(
                api_key=endpoint.api_key,
                base_url=endpoint.url,
                timeout=float(timeout),
                max_retries=0,  # chat() retries itself, outside its queue slot
            )
            self._clients[separate] = (endpoint, timeout, client)
            return client
        return cached[2]

    def _image_route(self, main: _Endpoint, main_model: str) -> tuple[_Endpoint, str]:
        url = self.settings["media.endpoint_url"].rstrip("/")
        name = self.settings["media.model_name"]
        if not url:
            return main, name or main_model
        endpoint = main if url == main.url else _Endpoint(url, self.image_api_key)
        return endpoint, name

    # ------------------------------------------------------------- request

    def build_request(
        self,
        messages: list[dict],
        *,
        model: str,
        reasoning: bool | None = None,
        max_tokens: int | None = None,
        tools: list[dict] | None = None,
    ) -> dict[str, Any]:
        """Keyword arguments for chat.completions.create(). Unset (None)
        params are omitted so the server's defaults apply."""
        kwargs: dict[str, Any] = {"model": model, "messages": messages}
        if tools:
            kwargs["tools"] = tools
        extra_body: dict[str, Any] = {}
        for name in _STANDARD_PARAMS:
            value = self.settings[f"model.{name}"]
            if value is not None:
                kwargs[name] = value
        for name in _EXTRA_BODY_PARAMS:
            value = self.settings[f"model.{name}"]
            if value is not None:
                extra_body[name] = value
        template_kwargs = dict(self.settings["model.chat_template_kwargs"] or {})
        if reasoning is not None:
            template_kwargs["enable_thinking"] = reasoning
        effort = self.settings["model.reasoning_effort"]
        if reasoning and effort:
            extra_body["reasoning_effort"] = effort
        if template_kwargs:
            extra_body["chat_template_kwargs"] = template_kwargs
        if max_tokens is None:
            max_tokens = self.settings["model.max_output_tokens"]
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        if extra_body:
            kwargs["extra_body"] = extra_body
        return kwargs

    async def resolve_model(self) -> str:
        """The configured model name, or the first model the server lists."""
        return await self._resolve_model(self._main_endpoint(), self.settings["model.name"],
                                         self._get_client())

    async def _resolve_model(self, endpoint: _Endpoint, name: str,
                             client: openai.AsyncOpenAI) -> str:
        if name:
            return name
        if endpoint in self._listed_models:
            return self._listed_models[endpoint]
        models = await self.list_models(client=client)
        if not models:
            raise LLMError("No model name is set and the server lists no models.",
                           category="no_models")
        if len(self._listed_models) >= 2:
            self._listed_models.pop(next(iter(self._listed_models)))
        self._listed_models[endpoint] = models[0]
        return models[0]

    async def chat(
        self,
        messages: list[dict],
        *,
        reasoning: bool | None = None,
        max_tokens: int | None = None,
        tools: list[dict] | None = None,
        stream: bool = False,
        background: bool = False,
        image: bool = False,
        info: RequestInfo | None = None,
    ) -> ChatResult:
        """One model request through the queue. ``background`` work waits
        while replies are waiting; ``info`` says what the request is for (the
        queue page). ``image`` selects the image endpoint and model.
        Raises LLMError (RequestNotRun if the queue refused it)."""
        if info is None:
            task = "image" if image else "background" if background else "reply"
            info = RequestInfo(task=task)
        elif image and info.task != "image":
            info = replace(info, task="image")
        priority = BACKGROUND if background else FOREGROUND
        try:
            main = self._main_endpoint()
            name = self.settings["model.name"]
            endpoint, name = self._image_route(main, name) if image else (main, name)
            client = self._get_client() if endpoint == main else self._get_client(endpoint)
            model = await self._resolve_model(endpoint, name, client)  # takes no slot
            kwargs = self.build_request(messages, model=model, reasoning=reasoning,
                                        max_tokens=max_tokens, tools=tools)
        except Exception as exc:
            if image:
                raise _image_error(exc, "route_setup") from None
            raise
        queue = self.queue
        ticket = None
        while True:
            try:
                ticket = await queue.acquire(info, priority, retry_of=ticket)
            except QueueRefused as exc:
                raise RequestNotRun(exc.reason, str(exc)) from None
            try:
                result = await request_completion(client, kwargs, stream=stream,
                                                  tools_offered=bool(tools))
            except asyncio.CancelledError:
                queue.release(ticket, "expired", "The caller stopped waiting.")
                raise
            except BaseException as exc:
                error = _image_error(exc, "response_error") if image else exc
                if isinstance(error, LLMError) and error.transient and ticket.attempt == 1:
                    logger.warning("Model request failed (%s); trying once more.", error)
                    queue.release(ticket, RETRYING, str(error))
                    try:
                        await asyncio.sleep(RETRY_DELAY_SECONDS)
                    except asyncio.CancelledError:
                        queue.abandon(ticket, "The caller stopped waiting.")
                        raise
                    continue
                message = (str(error) if isinstance(error, LLMError)
                           else f"{type(exc).__name__}: {exc}")
                queue.release(ticket, "failed", message)
                if error is not exc and isinstance(exc, Exception):
                    raise error from None
                raise
            queue.release(ticket, "done")
            return result

    # -------------------------------------------------------------- health

    async def list_models(self, timeout: float = 10.0, *,
                          client: openai.AsyncOpenAI | None = None) -> list[str]:
        client = (client or self._get_client()).with_options(timeout=timeout, max_retries=0)
        models = []
        async for model in client.models.list():
            models.append(model.id)
        return models


# ------------------------------------------------------------------ requests

def _image_error(exc: BaseException, fallback: str) -> LLMError:
    """An image server or transport can echo the request in an error."""
    source = exc.__cause__ if isinstance(exc, LLMError) else exc
    category = getattr(exc, "category", None) or fallback
    status_code = None
    transient = isinstance(source, OSError)
    if isinstance(source, openai.APIError):
        transient = _transient(source)
    if isinstance(source, openai.APITimeoutError):
        category = "api_timeout"
    elif isinstance(source, openai.APIConnectionError):
        category = "api_connection"
    elif isinstance(source, openai.APIStatusError):
        category = "api_status"
        status_code = source.status_code
    details = f"{category}, HTTP {status_code}" if status_code is not None else category
    return LLMError(f"Image request failed ({details}).", transient=transient,
                    category=category, status_code=status_code)


async def request_completion(client, kwargs: dict, *, stream: bool = False,
                             tools_offered: bool = False) -> ChatResult:
    """Send one chat completion and normalize the answer: reasoning split off,
    tool calls parsed. Streaming measures time to first token."""
    started = time.monotonic()
    try:
        if stream:
            parts = await _consume_stream(client, kwargs, started)
        else:
            parts = _from_response(await client.chat.completions.create(**kwargs))
    except LLMError:
        raise
    except openai.APIError as exc:
        raise LLMError(f"{type(exc).__name__}: {exc}", transient=_transient(exc)) from exc
    except openai.OpenAIError as exc:
        raise LLMError(type(exc).__name__) from exc
    except OSError as exc:
        raise LLMError(f"{type(exc).__name__}: {exc}"[:300] if str(exc)
                       else type(exc).__name__, transient=True) from exc
    latency_ms = int((time.monotonic() - started) * 1000)
    text, inline_reasoning = split_reasoning(parts["content"])
    tool_calls = parts["tool_calls"]
    if tools_offered and not tool_calls:
        text, tool_calls = split_inline_tool_calls(text)
    return ChatResult(
        text=text,
        reasoning=parts["reasoning"] or inline_reasoning,
        model=parts["model"] or kwargs["model"],
        latency_ms=latency_ms,
        usage=parts["usage"],
        finish_reason=parts["finish_reason"],
        tool_calls=tool_calls,
        ttft_ms=parts.get("ttft_ms"),
    )


def _transient(exc: openai.APIError) -> bool:
    """Worth one retry: the server was unreachable, overloaded or failed.
    Not a time-out (that already took the full request time)."""
    if isinstance(exc, openai.APITimeoutError):
        return False
    return isinstance(exc, (openai.APIConnectionError, openai.InternalServerError,
                            openai.RateLimitError))


def _from_response(response) -> dict:
    if not getattr(response, "choices", None):
        raise LLMError("The server returned no choices.", category="no_choices")
    choice = response.choices[0]
    message = choice.message
    calls = []
    for index, call in enumerate(getattr(message, "tool_calls", None) or []):
        function = getattr(call, "function", None)
        calls.append(make_tool_call(getattr(call, "id", None),
                                    getattr(function, "name", "") or "",
                                    getattr(function, "arguments", "") or "", index))
    return {
        "content": getattr(message, "content", None) or "",
        "reasoning": getattr(message, "reasoning_content", None),
        "tool_calls": calls,
        "model": getattr(response, "model", None),
        "usage": response.usage.model_dump() if getattr(response, "usage", None) else None,
        "finish_reason": getattr(choice, "finish_reason", None),
    }


async def _consume_stream(client, kwargs: dict, started: float) -> dict:
    content, reasoning = [], []
    calls: dict[int, dict] = {}
    ttft = usage = finish_reason = model = None
    events = await client.chat.completions.create(
        **kwargs, stream=True, stream_options={"include_usage": True})
    async for chunk in events:
        model = model or getattr(chunk, "model", None)
        if getattr(chunk, "usage", None):
            usage = (chunk.usage.model_dump() if hasattr(chunk.usage, "model_dump")
                     else dict(chunk.usage))
        if not getattr(chunk, "choices", None):
            continue
        choice = chunk.choices[0]
        delta = choice.delta
        piece = getattr(delta, "content", None)
        extra = getattr(delta, "model_extra", None) or {}
        thought = getattr(delta, "reasoning_content", None) or extra.get("reasoning_content")
        call_parts = getattr(delta, "tool_calls", None) or []
        if (piece or thought or call_parts) and ttft is None:
            ttft = int((time.monotonic() - started) * 1000)
        if piece:
            content.append(piece)
        if thought:
            reasoning.append(thought)
        for part in call_parts:
            slot = calls.setdefault(getattr(part, "index", None) or 0,
                                    {"id": None, "name": "", "arguments": ""})
            if getattr(part, "id", None):
                slot["id"] = part.id
            function = getattr(part, "function", None)
            if function is not None:
                if getattr(function, "name", None) and not slot["name"]:
                    slot["name"] = function.name
                if getattr(function, "arguments", None):
                    slot["arguments"] += function.arguments
        if getattr(choice, "finish_reason", None):
            finish_reason = choice.finish_reason
    tool_calls = [make_tool_call(slot["id"], slot["name"], slot["arguments"], index)
                  for index, slot in sorted(calls.items())]
    return {"content": "".join(content), "reasoning": "".join(reasoning) or None,
            "tool_calls": tool_calls, "model": model, "usage": usage,
            "finish_reason": finish_reason, "ttft_ms": ttft}
