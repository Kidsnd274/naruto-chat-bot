"""Tools the model can call: definitions, argument checks and execution.

A tool is a JSON-schema description (what the model sees) plus an async
handler. Handlers return text for the model; a ToolError becomes a short
error the model can react to (for example by fixing its arguments).
"""

import asyncio
from dataclasses import dataclass, field, replace
import logging
import math
import re
import time
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Protocol

from naruto.agent.references import MessageReference
from naruto.llm import RequestNotRun, ToolCall

if TYPE_CHECKING:
    from naruto.agent.context import ContextBuilder
    from naruto.db.chats import Chat
    from naruto.db.messages import StoredMessage
    from naruto.services import BotIdentity, Services

logger = logging.getLogger(__name__)


class ToolError(Exception):
    """A problem to report back to the model (not a crash)."""


@dataclass
class RunState:
    """Counters and side effects of one agent run, shared with the tools."""
    run_id: int
    max_model_requests: int
    model_requests: int = 0
    tool_calls: int = 0
    steps: list[dict] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)  # what the run did in the chat
    switch_to_skill: str | None = None  # set by use_skill
    switch_since: int | None = None
    deadline: float | None = None  # the run's deadline, in event loop time
    research_calls: int = 0  # research_web lookups sent (one per run)
    research_failed: bool = False  # a lookup was sent and found nothing
    attempted_images: set[int] = field(default_factory=set)
    exposed_source_ids: set[int] = field(default_factory=set)
    reference: MessageReference | None = None

    @property
    def model_requests_left(self) -> int:
        return self.max_model_requests - self.model_requests

    def seconds_left(self) -> float:
        if self.deadline is None:
            return math.inf
        return self.deadline - asyncio.get_running_loop().time()


class LookupProgress(Protocol):
    """Shows people that research or image inspection is under way (tg.progress)."""

    def lookup_started(self, lines: dict[str, str]) -> None:
        """Acknowledge the lookup and start the timer; doesn't wait for Telegram."""

    async def lookup_finished(self) -> None:
        """Stop the timer, letting an edit in progress finish first."""

    def image_started(self, phrase: str) -> None:
        """Acknowledge an inspection without waiting for Telegram."""

    async def image_finished(self) -> None:
        """Finish the inspection without waiting for Telegram."""


@dataclass
class ToolContext:
    services: "Services"
    telegram: Any  # telegram.Bot (or the prompt lab's stand-in)
    chat: "Chat"
    trigger: "StoredMessage"
    bot: "BotIdentity"
    builder: "ContextBuilder"
    state: RunState
    skill: str = "banter"
    window_ids: list[int] = field(default_factory=list)  # the recent messages in the prompt
    # Stores a message the bot sent (Telegram never echoes it back).
    record_sent: Callable[[int, Any], None] | None = None
    lookup_progress: LookupProgress | None = None

    def recorded(self, sent) -> None:
        if self.record_sent is not None and sent is not None:
            self.record_sent(sent.chat_id, sent)


@dataclass(frozen=True)
class ToolResult:
    text: str
    # (row ID, end of its application-generated header) in the original text.
    row_headers: tuple[tuple[int, int], ...] = ()
    failed: bool = False


Handler = Callable[[ToolContext, dict], Awaitable[str | ToolResult]]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict
    handler: Handler
    # Whether a run in this chat gets the tool at all: (services, chat settings) -> bool.
    offered: Callable[[Any, Any], bool] | None = None
    # The description for this chat's settings, when it depends on them.
    describe: Callable[[Any], str] | None = None

    prepare_arguments: Callable[[dict], dict] | None = None
    literal_strings: tuple[str, ...] = ()

    def schema(self, settings=None) -> dict:
        description = (self.describe(settings) if self.describe is not None
                       and settings is not None else self.description)
        return {"type": "function",
                "function": {"name": self.name, "description": description,
                             "parameters": self.parameters}}


def params(properties: dict, required: tuple[str, ...] = ()) -> dict:
    return {"type": "object", "properties": properties, "required": list(required)}


# ------------------------------------------------------------- validation

def _coerce(value: Any, spec: dict, where: str, *, literal: bool = False) -> Any:
    kind = spec.get("type")
    if kind == "string":
        if not literal and isinstance(value, (int, float)) and not isinstance(value, bool):
            value = str(value)
        if not isinstance(value, str):
            raise ToolError(f"{where} must be a string.")
        if not literal:
            value = value.strip()
        if spec.get("maxLength") and len(value) > spec["maxLength"]:
            if literal:
                raise ToolError(f"{where} allows at most {spec['maxLength']} characters.")
            value = value[: spec["maxLength"]]
    elif kind == "integer":
        if isinstance(value, str):
            # "12", and the way IDs are shown to the model: "[12]", "[n12]", "#12".
            match = re.fullmatch(r"\[?[#n]?(-?\d+)\]?", value.strip(), re.IGNORECASE)
            if match:
                value = int(match.group(1))
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ToolError(f"{where} must be a whole number.")
        if "minimum" in spec and value < spec["minimum"]:
            value = spec["minimum"]
        if "maximum" in spec and value > spec["maximum"]:
            value = spec["maximum"]
    elif kind == "boolean":
        if isinstance(value, str) and value.lower() in ("true", "false"):
            value = value.lower() == "true"
        if not isinstance(value, bool):
            raise ToolError(f"{where} must be true or false.")
    elif kind == "array":
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list):
            raise ToolError(f"{where} must be a list.")
        item_spec = spec.get("items") or {}
        value = [_coerce(item, item_spec, f"{where}[{i}]") for i, item in enumerate(value)]
        if "minItems" in spec and len(value) < spec["minItems"]:
            raise ToolError(f"{where} needs at least {spec['minItems']} items.")
        if "maxItems" in spec and len(value) > spec["maxItems"]:
            raise ToolError(f"{where} allows at most {spec['maxItems']} items.")
    elif kind == "object":
        if not isinstance(value, dict):
            raise ToolError(f"{where} must be an object.")
        value = _check_object(value, spec, where)
    if "enum" in spec and value not in spec["enum"]:
        raise ToolError(f"{where} must be one of: {', '.join(map(str, spec['enum']))}.")
    return value


def _check_object(value: dict, spec: dict, where: str, literal_strings: tuple[str, ...] = ()) -> dict:
    properties = spec.get("properties") or {}
    result = {}
    for name in spec.get("required") or ():
        if value.get(name) in (None, ""):
            raise ToolError(f"Missing required argument {name!r}.")
    for name, item in value.items():
        if name not in properties or item is None:
            continue  # unknown or empty optional arguments are ignored
        result[name] = _coerce(item, properties[name], f"{where}.{name}" if where else name,
                               literal=name in literal_strings)
    return result


def validate_arguments(tool: Tool, arguments: dict) -> dict:
    if tool.prepare_arguments is not None:
        arguments = tool.prepare_arguments(arguments)
    return _check_object(arguments, tool.parameters, "", tool.literal_strings)


# ---------------------------------------------------------------- registry

class ToolRegistry:
    def __init__(self, tools: list[Tool]):
        self.tools = {tool.name: tool for tool in tools}

    def schemas(self, names: list[str], settings=None) -> list[dict]:
        return [self.tools[name].schema(settings) for name in names if name in self.tools]

    def offered(self, names, services, settings) -> list[str]:
        """The tools among ``names`` a run in this chat gets."""
        return [name for name in names
                if (tool := self.tools.get(name)) is not None
                and (tool.offered is None or tool.offered(services, settings))]

    async def execute(self, call: ToolCall, context: ToolContext, allowed: list[str],
                      max_chars: int) -> ToolResult:
        """Run one call and retain source headers that survive truncation."""
        tool = self.tools.get(call.name)
        if tool is None or call.name not in allowed:
            return ToolResult(f"Unknown tool {call.name!r}. Available tools: {', '.join(allowed)}.",
                              failed=True)
        if call.error:
            return ToolResult(f"Invalid arguments: {call.error} Call again with a JSON object.",
                              failed=True)
        try:
            arguments = validate_arguments(tool, call.arguments)
            result = await tool.handler(context, arguments)
        except RequestNotRun:
            raise
        except ToolError as exc:
            return ToolResult(f"Error: {exc}", failed=True)
        except Exception as exc:
            logger.exception("Tool %s failed", call.name)
            return ToolResult(f"Error: the tool failed ({type(exc).__name__}).", failed=True)
        if isinstance(result, str):
            return ToolResult(truncate_result(result, max_chars))
        prefix = _result_prefix(result.text, max_chars)
        return replace(result, text=truncate_result(result.text, max_chars),
                       row_headers=tuple((row, end) for row, end in result.row_headers
                                         if end <= len(prefix)))


def _result_prefix(text: str, max_chars: int) -> str:
    return text if len(text) <= max_chars else text[:max(0, max_chars - 60)].rstrip()


def truncate_result(text: str, max_chars: int) -> str:
    text = text or "(no result)"
    if len(text) <= max_chars:
        return text
    return _result_prefix(text, max_chars) + "\n… (shortened: ask for less to see more)"


def timed() -> Callable[[], int]:
    started = time.monotonic()
    return lambda: int((time.monotonic() - started) * 1000)
