"""Every setting stored in the database: type, range, default and help text.

This one list drives validation, defaults and the web admin's Settings page.
Values are stored as JSON; a setting with no stored row uses its default.
"""

from dataclasses import dataclass, field, replace
import json
import math
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from naruto.prompts import load_prompt
from naruto.tls import CertificateError, ca_context, describe


class SettingError(ValueError):
    """A value was rejected; the message is shown to the owner."""


@dataclass(frozen=True)
class Section:
    id: str
    title: str
    description: str = ""


@dataclass(frozen=True)
class Setting:
    key: str
    section: str
    label: str
    description: str
    type: str  # int | float | bool | str | text | json | choice | timezone | certificate
    default: Any
    nullable: bool = False  # None means "not sent / server default"
    min: float | None = None
    max: float | None = None
    choices: tuple[str, ...] = field(default_factory=tuple)
    restart_required: bool = False
    per_chat: bool = False  # a chat may override it (Settings for one chat)

    # ------------------------------------------------------------ validate

    def validate(self, value: Any) -> Any:
        """Check a Python value (from JSON, a seed or code). Returns the
        normalized value or raises SettingError."""
        if value is None:
            if self.nullable:
                return None
            raise SettingError("A value is required.")
        match self.type:
            case "int":
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise SettingError("Must be a whole number.")
                if isinstance(value, float) and not value.is_integer():
                    raise SettingError("Must be a whole number.")
                value = int(value)
                self._check_range(value)
            case "float":
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise SettingError("Must be a number.")
                value = float(value)
                if not math.isfinite(value):
                    raise SettingError("Must be a finite number.")
                self._check_range(value)
            case "bool":
                if not isinstance(value, bool):
                    raise SettingError("Must be true or false.")
            case "str" | "text":
                if not isinstance(value, str):
                    raise SettingError("Must be text.")
                value = value.strip() if self.type == "str" else value.strip("\n")
                if self.min is not None and len(value) < self.min:
                    raise SettingError(f"Must be at least {int(self.min)} characters.")
                if self.max is not None and len(value) > self.max:
                    raise SettingError(f"Must be at most {int(self.max)} characters.")
            case "choice":
                if value not in self.choices:
                    raise SettingError(f"Must be one of: {', '.join(self.choices)}.")
            case "json":
                if not isinstance(value, dict):
                    raise SettingError("Must be a JSON object, e.g. {\"key\": \"value\"}.")
            case "timezone":
                if not isinstance(value, str):
                    raise SettingError("Must be a time zone name.")
                value = value.strip()
                if value:
                    try:
                        ZoneInfo(value)
                    except (ZoneInfoNotFoundError, ValueError):
                        raise SettingError(
                            "Unknown time zone. Use a name like Asia/Singapore."
                        ) from None
            case "certificate":
                if not isinstance(value, str):
                    raise SettingError("Must be a PEM certificate.")
                value = value.replace("\r\n", "\n").strip()
                if value:
                    try:
                        ca_context(value)
                    except CertificateError as exc:
                        raise SettingError(str(exc)) from None
                    value += "\n"
            case _:
                raise SettingError(f"Unsupported setting type {self.type!r}.")
        return value

    def _check_range(self, value: float) -> None:
        if self.min is not None and value < self.min:
            raise SettingError(f"Must be at least {_fmt(self.min)}.")
        if self.max is not None and value > self.max:
            raise SettingError(f"Must be at most {_fmt(self.max)}.")

    # --------------------------------------------------------------- forms

    def parse_form(self, raw: str | None) -> Any:
        """Parse a web form value. For bool settings the form sends the
        checkbox value, or nothing when unchecked."""
        if self.type == "bool":
            return self.validate(raw in ("on", "true", "1", "yes"))
        text = (raw or "").strip() if self.type != "text" else (raw or "")
        if self.type not in ("str", "text", "timezone", "certificate") and text == "":
            return self.validate(None)
        match self.type:
            case "int":
                try:
                    number = int(text)
                except ValueError:
                    raise SettingError("Must be a whole number.") from None
                return self.validate(number)
            case "float":
                try:
                    number = float(text)
                except ValueError:
                    raise SettingError("Must be a number.") from None
                return self.validate(number)
            case "json":
                try:
                    parsed = json.loads(text)
                except json.JSONDecodeError as exc:
                    raise SettingError(f"Invalid JSON: {exc.msg}.") from None
                return self.validate(parsed)
            case _:
                if self.nullable and self.type in ("str", "text") and not text.strip():
                    return self.validate(None)
                return self.validate(text.replace("\r\n", "\n"))

    def form_value(self, value: Any) -> str:
        """Render a value for an input field."""
        if value is None:
            return ""
        if self.type == "json":
            return json.dumps(value, indent=2, ensure_ascii=False)
        if self.type == "float":
            return _fmt(value)
        return str(value)

    def display(self, value: Any) -> str:
        """Short one-line rendering for history tables and notices."""
        if value is None:
            return "(server default)" if self.nullable else "(empty)"
        if self.type == "bool":
            return "on" if value else "off"
        if self.type == "json":
            return json.dumps(value, ensure_ascii=False)
        if self.type == "float":
            return _fmt(value)
        if self.type == "certificate":
            try:
                return describe(value) if value else "(none)"
            except CertificateError:
                return "(unreadable certificate)"
        text = str(value)
        if self.type == "text" and len(text) > 80:
            return text[:77].replace("\n", " ") + "…"
        return text or "(empty)"


def _fmt(number: float) -> str:
    return f"{number:g}"


SECTIONS: tuple[Section, ...] = (
    Section("general", "General"),
    Section("model", "Model", "The OpenAI-compatible inference server (Gufo)."),
    Section("persona", "Persona and skills",
            "Prompt texts. The persona comes first in every request, then the "
            "operating rules, then the skill's instructions."),
    Section("context", "Context", "What goes into each request."),
    Section("memory", "Memory",
            "The digest (what's going on now) and group memory notes (durable facts). "
            "Both are kept up to date in the background, after replies to people."),
    Section("agent", "Agent limits",
            "Bounds for one bot response: model requests, tool calls and time."),
    Section("history", "History",
            "Dated summaries of past months or weeks (history digests): made from imported "
            "exports, and from live chat once each month is over. The original messages stay "
            "searchable; a summary answers “what happened then?” without reading them all."),
    Section("lab", "Lab",
            "The prompt lab: experiments with the bot's prompts and model parameters, run in "
            "sandboxes by you or an external agent (docs/LAB.md). Nothing changes the live bot "
            "until a candidate is activated."),
    Section("research", "Research",
            "Public web lookups delegated to a Hermes research agent (Raphael) over A2A "
            "(plans/HERMES_RESEARCH_PLAN.md). The access token is HERMES_RESEARCH_TOKEN in .env; "
            "it is never stored here."),
    Section("board", "Board", "The pinned board of plans, decisions and open questions."),
    Section("import", "Import", "Telegram Desktop history import."),
    Section("media", "Media", "Photos, stickers and other visual media."),
    Section("retention", "Cleanup",
            "How long operational records are kept: logs, agent traces, lab runs and finished "
            "reminders. 0 keeps them forever. Chat messages are kept until you delete them "
            "(Chats → a group → Delete messages)."),
    Section("behaviour", "Behaviour"),
)

SETTINGS: tuple[Setting, ...] = (
    # ------------------------------------------------------------- general
    Setting(
        "general.timezone", "general", "Time zone",
        "Used for times shown to the model and in the web admin. Empty uses "
        "the server's time zone (UTC in Docker unless TZ is set).",
        "timezone", "",
    ),
    Setting(
        "general.log_level", "general", "Log level",
        "Minimum level for application logs (console and Logs page).",
        "choice", "INFO", choices=("DEBUG", "INFO", "WARNING", "ERROR"),
    ),
    # --------------------------------------------------------------- model
    Setting(
        "model.endpoint_url", "model", "Endpoint URL",
        "Base URL of the OpenAI-compatible API, including /v1.",
        "str", "http://localhost:8080/v1", min=1,
    ),
    Setting(
        "model.name", "model", "Model name",
        "Model ID to request. Empty uses the first model the server lists.",
        "str", "",
    ),
    Setting("model.temperature", "model", "temperature", "Sampling temperature.",
            "float", None, nullable=True, min=0, max=2),
    Setting("model.top_p", "model", "top_p", "Nucleus sampling.",
            "float", None, nullable=True, min=0, max=1),
    Setting("model.top_k", "model", "top_k", "Top-k sampling (sent in extra_body).",
            "int", None, nullable=True, min=0, max=1000),
    Setting("model.min_p", "model", "min_p", "Min-p sampling (sent in extra_body).",
            "float", None, nullable=True, min=0, max=1),
    Setting("model.repeat_penalty", "model", "repeat_penalty",
            "Repetition penalty (sent in extra_body).",
            "float", None, nullable=True, min=0.5, max=2),
    Setting(
        "model.chat_template_kwargs", "model", "chat_template_kwargs",
        "Extra chat-template arguments as a JSON object (sent in extra_body). "
        "Each skill's reasoning switch sets enable_thinking on top of this.",
        "json", None, nullable=True,
    ),
    Setting(
        "model.reasoning_effort", "model", "Reasoning effort",
        "How much the model thinks when a skill's reasoning is on (sent as "
        "reasoning_effort). Low keeps replies quick and is enough for picking the right "
        "tool; higher helps long summaries. Server default: Halogen uses xhigh. Servers "
        "that don't know it ignore it.",
        "choice", "low", nullable=True,
        choices=("none", "minimal", "low", "medium", "high", "xhigh"),
    ),
    Setting("model.max_output_tokens", "model", "Max output tokens",
            "Upper limit on generated tokens per request, including reasoning.",
            "int", 2048, nullable=True, min=16, max=65536),
    Setting("model.parallel_requests", "model", "Parallel requests",
            "How many requests the model server works on at once, in total. 1 for a server "
            "with one slot (llama-server without --parallel); Halogen lists its slots on /props "
            "(4 by default). This doesn't create slots on the server: match what it has. Replies "
            "always start before waiting background work. The Model queue page shows what is "
            "running and waiting.",
            "int", 1, min=1, max=16),
    Setting("model.background_requests", "model", "Background parallel requests",
            "At most this many background requests (digest upkeep, history summaries, import "
            "memory) run at once. 0 holds them all.",
            "int", 1, min=0, max=16),
    Setting("model.foreground_reserved", "model", "Slots kept for replies",
            "Background work never takes these slots, so a new reply can start straight away. "
            "At most parallel requests − 1 applies, so background work still runs on a "
            "one-slot server (a reply then waits for the request in progress, but goes ahead "
            "of the next one).",
            "int", 1, min=0, max=16),
    Setting("model.background_paused", "model", "Pause background work",
            "No new background request starts; running ones finish. Replies are not affected. "
            "Imports and history summaries wait and continue when this is turned off.",
            "bool", False),
    Setting("model.request_timeout_seconds", "model", "Request timeout (seconds)",
            "Give up on a model request after this long.",
            "int", 180, min=5, max=1800),
    # ------------------------------------------------------------- persona
    Setting("persona.prompt", "persona", "Persona prompt",
            "Who the bot is and how it talks. Used for every skill.",
            "text", load_prompt("persona"), max=20000),
    Setting("prompt.rules", "persona", "Operating rules",
            "How the chat is laid out in the request and the rules for "
            "answering. Shared by every skill.",
            "text", load_prompt("rules"), max=20000),
    Setting("skills.banter.instructions", "persona", "Banter: instructions",
            "Task and output format for normal chat replies.",
            "text", load_prompt("banter"), max=20000),
    Setting("skills.banter.reasoning", "persona", "Banter: reasoning",
            "Let the model think before answering chat replies. A little slower, but local "
            "models pick the right tool (reminders, polls, memory) far more reliably.",
            "bool", True),
    Setting("skills.summarize.instructions", "persona", "Summarize: instructions",
            "Task and output format for /summary and summary requests.",
            "text", load_prompt("summarize"), max=20000),
    Setting("skills.summarize.reasoning", "persona", "Summarize: reasoning",
            "Let the model think before answering (slower, often better for this task).",
            "bool", True),
    Setting("skills.catchup.instructions", "persona", "Catch-up: instructions",
            "Task and output format for /catchup: what someone missed (only they see it).",
            "text", load_prompt("catchup"), max=20000),
    Setting("skills.catchup.reasoning", "persona", "Catch-up: reasoning",
            "Let the model think before answering (slower, often better for this task).",
            "bool", True),
    Setting("skills.plan.instructions", "persona", "Plan: instructions",
            "Task and output format for /plan and planning requests: keep the plan on the board.",
            "text", load_prompt("plan"), max=20000),
    Setting("skills.plan.reasoning", "persona", "Plan: reasoning",
            "Let the model think before answering (slower, often better for this task).",
            "bool", True),
    Setting("skills.questions.instructions", "persona", "Open questions: instructions",
            "Task and output format for /questions: the open questions, kept on the board.",
            "text", load_prompt("questions"), max=20000),
    Setting("skills.questions.reasoning", "persona", "Open questions: reasoning",
            "Let the model think before answering (slower, often better for this task).",
            "bool", True),
    Setting("skills.decide.instructions", "persona", "Decide: instructions",
            "Task and output format for recording a decision or taking a vote.",
            "text", load_prompt("decide"), max=20000),
    Setting("skills.decide.reasoning", "persona", "Decide: reasoning",
            "Let the model think before answering (slower, often better for this task).",
            "bool", False),
    Setting("skills.remind.instructions", "persona", "Reminders: instructions",
            "Task and output format for /remind and reminder requests.",
            "text", load_prompt("remind"), max=20000),
    Setting("skills.remind.reasoning", "persona", "Reminders: reasoning",
            "Let the model think before answering (slower, often better for this task).",
            "bool", True),
    Setting("skills.remember.instructions", "persona", "Memory: instructions",
            "Task and output format for /remember and “remember / forget / what do you remember”.",
            "text", load_prompt("remember"), max=20000),
    Setting("skills.remember.reasoning", "persona", "Memory: reasoning",
            "Let the model think before answering (slower, often better for this task).",
            "bool", True),
    # ------------------------------------------------------------- context
    Setting("context.recent_window", "context", "Recent-window size",
            "Minimum number of earlier messages shown before the current request.",
            "int", 40, min=1, max=500),
    Setting("context.window_step", "context", "Recent-window step",
            "The window's start moves forward in steps of this many messages, "
            "so the prompt prefix stays the same and the server can reuse its "
            "cache. The window holds up to size + step - 1 messages.",
            "int", 20, min=1, max=500),
    Setting("context.input_token_budget", "context", "Input token budget",
            "Estimated input tokens of every reply request, follow-ups with tool results "
            "included. The oldest recent messages are dropped to fit, then long tool results "
            "are shortened. The server's context per slot must hold this plus the output.",
            "int", 12000, min=1000, max=1_000_000),
    Setting("context.max_message_chars", "context", "Max characters per message",
            "Longer messages are shortened in the recent window.",
            "int", 1500, min=50, max=100_000),
    # -------------------------------------------------------------- memory
    Setting("memory.auto_notes", "memory", "Automatic notes",
            "Let digest updates add and correct group memory notes (durable facts people "
            "mention in live chat; imports never add notes). “Remember that…” works either way.",
            "bool", True),
    Setting("memory.max_notes_per_chat", "memory", "Max notes per chat",
            "The bot and members can't add notes beyond this (the owner can).",
            "int", 300, min=10, max=5000),
    Setting("memory.prompt_notes", "memory", "Notes per request",
            "At most this many notes go into a request as background: notes about the "
            "people in the conversation and general notes first.",
            "int", 40, min=0, max=500),
    Setting("memory.digest_every_messages", "memory", "Update the digest every (messages)",
            "Update the digest once this many new messages have arrived.",
            "int", 60, min=5, max=2000),
    Setting("memory.digest_quiet_minutes", "memory", "…or after a quiet gap (minutes)",
            "Also update it when at least 10 new messages are waiting and the chat has been "
            "quiet this long. 0 turns this off.",
            "int", 30, min=0, max=1440),
    Setting("memory.digest_max_chars", "memory", "Digest size (characters)",
            "The digest is kept under this length.",
            "int", 1500, min=200, max=10000),
    Setting("memory.digest_input_tokens", "memory", "Tokens per update",
            "Estimated input of one digest update: the instructions, the digest, the notes and "
            "as many new messages as fit; a longer backlog is read over several updates. Keep "
            "it plus Max output tokens within the context of one server slot.",
            "int", 12000, min=2000, max=100_000),
    Setting("memory.reasoning", "memory", "Reasoning",
            "Let the model think during digest updates (slower).",
            "bool", False),
    Setting("memory.max_output_tokens", "memory", "Max output tokens",
            "Output limit for digest updates.",
            "int", 2500, min=200, max=16000),
    Setting("memory.instructions", "memory", "Digest and notes: instructions",
            "System prompt for digest updates. {bot_name} and {digest_max_chars} are "
            "filled in. The answer must be the JSON object it describes.",
            "text", load_prompt("digest"), max=20000),
    # --------------------------------------------------------------- agent
    Setting("agent.max_model_requests", "agent", "Model requests per run",
            "Upper limit on model requests for one response, including image descriptions and the final "
            "answer. The last request gets no more tool results. A hand-over to "
            "another mode doesn't count.",
            "int", 5, min=1, max=20),
    Setting("agent.max_tool_calls", "agent", "Tool calls per run",
            "Upper limit on tool calls for one response.",
            "int", 6, min=0, max=50),
    Setting("agent.deadline_seconds", "agent", "Run deadline (seconds)",
            "Give up on a response after this long, including time spent waiting "
            "for the model server.",
            "int", 150, min=10, max=1800),
    Setting("agent.tool_result_chars", "agent", "Max characters per tool result",
            "Longer tool results are shortened before they go back to the model.",
            "int", 5000, min=200, max=100_000),
    Setting("agent.search_results", "agent", "Search results",
            "How many messages search_chat returns at most.",
            "int", 12, min=1, max=100),
    # ------------------------------------------------------------- history
    Setting("history.instructions", "history", "Summary instructions",
            "System prompt for history digests. {bot_name}, {period} and {max_chars} are filled "
            "in. Changing it means re-uploading an export makes new summaries instead of "
            "reusing the old ones.",
            "text", load_prompt("history"), max=20000),
    Setting("history.chunk_tokens", "history", "Tokens per request",
            "Estimated input of one summary request: the instructions, the summary so far and "
            "as many messages as fit. A busy month takes several requests. Keep it plus Max "
            "output tokens within the context of one server slot.",
            "int", 8000, min=2000, max=100_000),
    Setting("history.digest_max_chars", "history", "Summary size (characters)",
            "Each period's summary is kept under about this length.",
            "int", 2500, min=300, max=10000),
    Setting("history.max_output_tokens", "history", "Max output tokens",
            "Output limit for one summary request (with reasoning on, it includes the reasoning).",
            "int", 2000, min=200, max=16000),
    Setting("history.reasoning", "history", "Reasoning",
            "Let the model think while summarizing (slower).",
            "bool", False),
    Setting("history.lookup_results", "history", "Summaries per lookup",
            "How many period summaries the bot's history lookup returns at once.",
            "int", 3, min=1, max=10),
    Setting("history.source_keep_days", "history", "Keep a paused import's file (days)",
            "An import that paused (after errors, or by you) keeps its uploaded file this long so "
            "it can resume. After that the file is deleted and unfinished work needs a new upload.",
            "int", 7, min=1, max=90),
    Setting("history.live_archive", "history", "Summarize live chat monthly",
            "Once a month is over, summarize its live messages into a history digest. A month "
            "that keeps failing is marked failed (retry it on the History page); later months "
            "still go ahead.",
            "bool", True),
    # ----------------------------------------------------------------- lab
    Setting("lab.parallel_attempts", "lab", "Parallel attempts",
            "How many lab attempts run at once. Their model requests wait behind replies to "
            "people, and count against Background parallel requests.",
            "int", 1, min=1, max=4),
    Setting("lab.model_servers", "lab", "Other model servers",
            "Other local model servers a run may test, besides the configured one, as a JSON "
            "object: name → endpoint URL, e.g. {\"gufo-27b\": \"http://localhost:8081/v1\"}. "
            "An agent can't point the lab at a server that isn't here.",
            "json", {}),
    Setting("lab.max_attempts_per_run", "lab", "Most attempts per run",
            "No run's budget can allow more attempts than this.",
            "int", 500, min=10, max=5000),
    Setting("lab.default_budget", "lab", "Default budget",
            "The budget of a run that doesn't set its own: attempts, model requests and hours.",
            "json", {"attempts": 60, "model_requests": 300, "hours": 4}),
    # ------------------------------------------------------------ research
    Setting("research.mode", "research", "Research",
            "off: no web lookups. asked_only: the bot looks something up only when someone asks "
            "it to find, check or read something public. auto: also when the answer depends on "
            "a recent fact or something it doesn't know. One lookup per message, in mentions "
            "and replies (banter) and plans; background work never looks anything up.",
            "choice", "off", choices=("off", "asked_only", "auto")),
    Setting("research.endpoint", "research", "Endpoint",
            "Root URL of the research agent's A2A listener, e.g. http://raphael-a2a:9900 on a "
            "shared container network, or https://<Hermes machine address>:9443 behind a TLS proxy on "
            "another machine. Empty turns research off.",
            "str", ""),
    Setting("research.ca_certificate", "research", "CA certificate",
            "For an https endpoint whose certificate comes from a private certificate authority, "
            "such as Caddy's tls internal: that CA's root certificate (Caddy: root.crt). Choose "
            "the file or paste the PEM text. When set, the endpoint's certificate must be signed "
            "by this CA and no other, and its address must match the endpoint. Empty: the usual "
            "public certificate authorities. A CA certificate is public; never upload a "
            "private key.",
            "certificate", ""),
    Setting("research.expected_profile", "research", "Expected profile",
            "The Hermes profile the endpoint's root must report on /health. Any other profile "
            "and no lookup is sent.",
            "str", "research", min=1),
    Setting("research.expected_name", "research", "Expected agent name",
            "The name the endpoint's Agent Card and root must have. The model also knows the "
            "researcher by this name.",
            "str", "Raphael", min=1, max=60),
    Setting("research.timeout_seconds", "research", "Lookup time limit (seconds)",
            "Longest wait for one lookup. It is also kept 20 seconds inside the run deadline "
            "(Agent limits), so the bot has time to write the answer.",
            "int", 120, min=10, max=600),
    # --------------------------------------------------------------- board
    Setting("board.format", "board", "Board format",
            "rich: a Telegram rich message (headings and lists). html: a plain "
            "formatted message. Rich falls back to html if Telegram refuses it.",
            "choice", "rich", choices=("rich", "html")),
    Setting("board.pin", "board", "Pin the board",
            "Pin the board message (silently). Needs the “Pin messages” admin right.",
            "bool", True),
    Setting("board.ping_questions", "board", "Mention who questions are for",
            "When the bot adds a question for someone to the board, also send a short "
            "message mentioning them. Editing the board doesn't notify anyone.",
            "bool", True),
    # -------------------------------------------------------------- import
    Setting("import.max_upload_mb", "import", "Max upload size (MB)",
            "Largest result.json the Import page accepts.",
            "int", 200, min=1, max=4096),
    # --------------------------------------------------------------- media
    Setting("media.enabled", "media", "Media enabled",
            "Open images when someone asks about one. The bot reuses saved descriptions.",
            "bool", True),
    Setting("media.model_name", "media", "Image model",
            "Model used to describe images on the endpoint below. Leave both fields empty "
            "to use the main model, including automatic discovery. With only an image "
            "endpoint set, use the first model it lists. Set the name explicitly if that "
            "server offers multiple models and the choice matters.",
            "str", ""),
    Setting("media.endpoint_url", "media", "Image endpoint URL",
            "OpenAI-compatible endpoint for image descriptions. Leave empty to use the "
            "main endpoint, with the image model above if entered. For a separate "
            "endpoint that requires a key, set IMAGE_API_KEY in the environment.",
            "str", ""),
    Setting("media.max_size_mb", "media", "Max media size (MB)",
            "Media larger than this is not downloaded.",
            "int", 20, min=1, max=20),
    Setting("media.estimated_image_tokens", "media", "Estimated tokens per image",
            "Used for the input token budget.",
            "int", 2048, min=1, max=100_000),
    Setting("media.description_max_tokens", "media", "Image description length (tokens)",
            "Output limit when the bot describes an image on request. Descriptions are "
            "kept with the message.",
            "int", 400, min=50, max=4000),
    Setting("media.description_prompt", "media", "Image description prompt",
            "Instructions for describing an image.",
            "text", load_prompt("describe_image"), max=5000),
    # ----------------------------------------------------------- retention
    Setting("retention.reminders_days", "retention", "Finished reminders (days)",
            "Sent and cancelled reminders are deleted this long after they finish. Pending "
            "reminders are never cleaned up.",
            "int", 30, min=0, max=36500),
    Setting("retention.agent_runs_days", "retention", "Agent runs (days)",
            "Agent traces contain full prompts, so they are cleaned up daily.",
            "int", 30, min=0, max=36500),
    Setting("retention.lab_days", "retention", "Lab runs (days)",
            "Finished lab runs, their attempts and traces are deleted this long after they "
            "finish. Activations are kept.",
            "int", 90, min=0, max=36500),
    Setting("retention.logs_days", "retention", "Logs (days)",
            "Stored application logs are cleaned up daily.",
            "int", 30, min=0, max=36500),
    # ----------------------------------------------------------- behaviour
    Setting("behaviour.progress_after_seconds", "behaviour", "Progress message after (seconds)",
            "When a summary, plan or list of open questions is still being worked on after "
            "this long, post a short, silent “working on it” line. It is deleted once the "
            "answer is sent, or shows the error if the run fails. Set to 0 to turn off "
            "the progress message. A web research lookup is always acknowledged.",
            "int", 8, min=0, max=120),
    Setting("behaviour.link_preview", "behaviour", "Link previews",
            "Links in the bot's answers. small: shrink the first link's preview picture "
            "(Telegram can't shrink every site's preview; those stay as they are). normal: "
            "Telegram's usual preview. off: no previews. source_links: no previews, and each "
            "link written out becomes a short “Source” link (Source 1, Source 2… for several).",
            "choice", "small", choices=("small", "normal", "off", "source_links")),
    Setting("behaviour.pending_leave_hours", "behaviour", "Leave pending groups after (hours)",
            "Leave a group that nobody approved after this many hours. 0 never leaves.",
            "int", 0, min=0, max=24 * 365),
)

# Settings one chat may override on its Settings page (a different persona
# for one group, fewer digest updates in a busy one...). Everything that runs
# for a chat reads them through SettingsService.for_chat().
PER_CHAT: frozenset[str] = frozenset({
    "persona.prompt",
    "skills.banter.reasoning",
    "context.recent_window",
    "context.input_token_budget",
    "memory.auto_notes",
    "memory.prompt_notes",
    "memory.digest_every_messages",
    "memory.digest_quiet_minutes",
    "history.live_archive",
    "board.format",
    "board.pin",
    "board.ping_questions",
    "media.enabled",
    "behaviour.progress_after_seconds",
    "behaviour.link_preview",
    "research.mode",
})
SETTINGS = tuple(replace(s, per_chat=True) if s.key in PER_CHAT else s for s in SETTINGS)

REGISTRY: dict[str, Setting] = {setting.key: setting for setting in SETTINGS}

assert len(REGISTRY) == len(SETTINGS), "duplicate setting keys"
assert PER_CHAT <= set(REGISTRY), "unknown per-chat setting"
assert {s.section for s in SETTINGS} <= {s.id for s in SECTIONS}, "unknown section"
for _setting in SETTINGS:  # defaults must pass their own validation
    _setting.validate(_setting.default)
