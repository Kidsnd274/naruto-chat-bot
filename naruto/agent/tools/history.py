"""Reading the chat beyond the recent window (live and imported messages)."""

from naruto.agent.references import MAX_QUOTE_CHARS, REFERENCE_TOOL, MessageReference, quote_problem
from naruto.agent.tools.base import Tool, ToolContext, ToolError, ToolResult, params
from naruto.agent.tools.lookup import find_person, message_in_chat, parse_day, user_ids_of
from naruto.db.messages import StoredMessage

MAX_AROUND = 15
MAX_EARLIER = 60


def _history_result(ctx: ToolContext, rows: list[StoredMessage], prefix: str = "") -> ToolResult:
    headers: list[tuple[int, int]] = []
    text = ctx.builder.describe_messages(rows, ctx.bot, prefix=prefix, row_headers=headers)
    return ToolResult(text, tuple(headers))


async def search_chat(ctx: ToolContext, args: dict) -> str | ToolResult:
    services = ctx.services
    sender_ids = None
    who = ""
    if args.get("from_person"):
        member = find_person(ctx, args["from_person"])
        sender_ids = user_ids_of(ctx, member)
        who = f" from {member.display_name}"
    since = parse_day(ctx, args["since"], name="since") if args.get("since") else None
    until = (parse_day(ctx, args["until"], name="until", through=True)
             if args.get("until") else None)
    query = args.get("query") or None
    if not query and not sender_ids and since is None and until is None:
        return "Give a query, a person or a date to search for."
    limit = services.settings["agent.search_results"]
    found = services.messages.search(ctx.chat.chat_id, query, sender_ids=sender_ids,
                                     since=since, until=until, limit=limit)
    if not found:
        what = f" for {query!r}" if query else ""
        return f"No messages found{what}{who}."
    found.sort(key=lambda m: (m.date, m.id))
    header = (f"{len(found)} messages" + (f" matching {query!r}" if query else "") + who
              + " (oldest first). Use get_messages_around for more context.")
    return _history_result(ctx, found, header)


async def get_messages_around(ctx: ToolContext, args: dict) -> ToolResult:
    target = message_in_chat(ctx, args["message_id"])
    before = min(args.get("before", 5), MAX_AROUND)
    after = min(args.get("after", 5), MAX_AROUND)
    found = ctx.services.messages.around(ctx.chat.chat_id, target.id, before=before, after=after)
    return _history_result(ctx, found)


async def get_earlier_messages(ctx: ToolContext, args: dict) -> str | ToolResult:
    if args.get("before_message_id"):
        anchor = message_in_chat(ctx, args["before_message_id"])
    elif ctx.window_ids:
        anchor = message_in_chat(ctx, ctx.window_ids[0])
    else:
        anchor = ctx.trigger
    count = min(args.get("count", 30), MAX_EARLIER)
    found = ctx.services.messages.before(ctx.chat.chat_id, anchor, limit=count)
    if not found:
        return f"There are no messages before message {anchor.id}."
    return _history_result(ctx, found,
                           f"The {len(found)} messages before message {anchor.id} (oldest first):")


async def reference_message(ctx: ToolContext, args: dict) -> str:
    row_id = args["message_id"]
    mode = args.get("mode", "reply")
    quote = args.get("quote")
    required = args.get("require_target", False)
    if mode == "link" and quote is not None:
        raise ToolError("A native quote needs reply mode. Omit the quote to request a link.")
    if required and mode != "reply":
        raise ToolError("Use reply mode when delivery must attach to the original.")
    if row_id not in ctx.state.exposed_source_ids:
        raise ToolError(f"There is no message {row_id} in this chat.")
    source = message_in_chat(ctx, row_id)
    if source.deleted_at is not None:
        raise ToolError(f"Message {row_id} was deleted. Choose another source if appropriate.")
    if quote is not None and (problem := quote_problem(source.text, quote)):
        raise ToolError(problem)
    live = (source.is_live and source.message_id > 0
            and source.origin_chat_id == ctx.trigger.origin_chat_id)
    if required and not live:
        raise ToolError("That source has no usable live Telegram target in this group.")
    ctx.state.reference = MessageReference(mode, source, quote, required)
    if not live:
        return f"Selected [{row_id}] for dated attribution. Delivery will explain the unavailable original."
    if mode == "link" and ctx.chat.type == "group":
        return f"Selected [{row_id}] for a native reply. Basic groups have no message links."
    form = "link" if mode == "link" else "quoted reply" if quote is not None else "reply"
    return (f"Selected [{row_id}] for a {form}, subject to Telegram delivery. "
            "Write the final answer now when you have enough information.")


TOOLS = [
    Tool(
        "search_chat",
        "Find stored originals, including raw imports. Combine words, person and dates to narrow "
        "results. Adjust one clue if needed and read around a hit for later corrections.",
        params({
            "query": {"type": "string", "description": "All terms must match word prefixes."},
            "from_person": {"type": "string",
                            "description": "Only messages from this person (name, @username "
                                           "or nickname; 'me' for the person asking)."},
            "since": {"type": "string", "description": "First day to include, YYYY-MM-DD."},
            "until": {"type": "string", "description": "Last day to include, YYYY-MM-DD."},
        }),
        search_chat,
    ),
    Tool(
        "get_messages_around",
        "Read a stored message and its immediate neighbors. Use its [id] from the transcript "
        "or a search result to check the surrounding discussion and follow-up corrections.",
        params({
            "message_id": {"type": "integer", "description": "The [id] of the message."},
            "before": {"type": "integer", "minimum": 0, "maximum": MAX_AROUND},
            "after": {"type": "integer", "minimum": 0, "maximum": MAX_AROUND},
        }, ("message_id",)),
        get_messages_around,
    ),
    Tool(
        "get_earlier_messages",
        "Read messages before an anchor [id], oldest first. The default anchor is the oldest "
        "message in the recent window. Use the first returned [id] to page back again.",
        params({
            "before_message_id": {"type": "integer",
                                  "description": "Read the messages before this [id]."},
            "count": {"type": "integer", "minimum": 1, "maximum": MAX_EARLIER},
        }),
        get_earlier_messages,
    ),
    Tool(
        REFERENCE_TOOL,
        "Select one visible original for final delivery. Reply attaches to it and can highlight "
        "an excerpt. Link adds a verified link where supported. Imports support attribution. "
        "After selection, write the actual answer or requested text.",
        params({
            "message_id": {"type": "integer", "description": "The stored [id] you were shown."},
            "mode": {"type": "string", "enum": ["reply", "link"], "default": "reply"},
            "quote": {"type": "string", "maxLength": MAX_QUOTE_CHARS,
                      "description": "Reply mode only. One exact, unique passage from original "
                                     "text or caption, with punctuation and whitespace preserved."},
            "require_target": {"type": "boolean", "default": False,
                               "description": "True when asked to post particular text as a "
                                              "reply to this original. Delivery must attach."},
        }, ("message_id",)),
        reference_message,
        literal_strings=("quote",),
    ),
]
