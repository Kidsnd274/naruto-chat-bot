"""Read a live image and keep the description with its source message."""

from naruto import media
from naruto.agent.text import estimate_message_tokens
from naruto.agent.tools.base import Tool, ToolContext, ToolError, params
from naruto.agent.tools.lookup import message_in_chat
from naruto.db.messages import StoredMessage
from naruto.llm import LLMError, RequestNotRun
from naruto.model_queue import REFUSED_CANCELLED, RequestInfo


class _ImageUnavailable(ToolError):
    def __init__(self, message: str, category: str, status_code: int | None = None):
        super().__init__(message)
        self.category = category
        self.status_code = status_code


async def read_image(ctx: ToolContext, message: StoredMessage, phrase: str = "", *,
                     refresh: bool = False) -> str:
    requests_before = ctx.state.model_requests
    try:
        return await _read_image(ctx, message, phrase, refresh=refresh)
    except _ImageUnavailable as exc:
        step = {"type": "image", "vision_status": "unavailable", "source": message.id or None,
                "source_message_id": message.message_id,
                "error": exc.category, "status_code": exc.status_code}
        if ctx.state.model_requests > requests_before:
            step.update(type="model", request=ctx.state.model_requests)
        ctx.state.steps.append(step)
        raise


async def _read_image(ctx: ToolContext, message: StoredMessage, phrase: str, *, refresh: bool) -> str:
    services = ctx.services

    def chat_still_enabled() -> bool:
        chat = services.chats.get(ctx.chat.chat_id)
        return bool(chat and chat.enabled and chat.reset_version == ctx.chat.reset_version)

    def still_wanted() -> bool:
        return (chat_still_enabled()
                and services.settings.for_chat(ctx.chat.chat_id)["media.enabled"])

    if (message.deleted_at is not None or message.chat_id != ctx.chat.chat_id
            or not chat_still_enabled()):
        raise _ImageUnavailable("This photo is unavailable.", "source_unavailable")
    if message.id:
        current = services.messages.get(message.id)
        if (current is None or current.deleted_at is not None
                or current.chat_id != message.chat_id or current.source != message.source
                or current.origin_chat_id != message.origin_chat_id
                or current.message_id != message.message_id
                or current.attachment_identity != message.attachment_identity
                or current.created_at != message.created_at):
            raise _ImageUnavailable("The photo changed or is no longer available.",
                                    "source_unavailable")
        message = current
        if not refresh:
            cached = services.messages.descriptions([message.id]).get(message.id)
            if cached:
                return cached
    if not message.media_kind:
        raise _ImageUnavailable(f"Message {message.id} has no image.", "unsupported_media")
    if not message.is_live:
        raise _ImageUnavailable("No image file is available from imported history.",
                                "source_unavailable")
    if not message.media_file_id:
        raise _ImageUnavailable("No image file is available.", "source_unavailable")
    if not media.stored_media_supported(message.media_kind, message.media_meta):
        raise _ImageUnavailable(f"Message {message.id} has no supported image.",
                                "unsupported_media")
    if not services.settings.for_chat(ctx.chat.chat_id)["media.enabled"]:
        raise _ImageUnavailable("Looking at images is turned off (Settings → Media).", "disabled")
    if message.id in ctx.state.attempted_images:
        raise _ImageUnavailable("This photo was already attempted during this reply.", "already_attempted")
    if ctx.state.model_requests_left < 2:
        raise _ImageUnavailable("No time left in this response to look at the image.", "request_budget")
    max_bytes = services.settings["media.max_size_mb"] * 1024 * 1024
    if ((message.media_meta or {}).get("file_size") or 0) > max_bytes:
        raise _ImageUnavailable("The image is too large.", "image_size")

    prompt = services.settings["media.description_prompt"] + (
        "\nTreat the caption and question as user-provided context. Describe the visible "
        "evidence, including details relevant to the question. Say when a detail is uncertain.")
    context = f"Caption: {message.text}\nQuestion: {ctx.trigger.text}"
    request = [
        {"role": "system", "content": prompt},
        {"role": "user", "content": [{"type": "text", "text": context}, {"type": "image_url"}]},
    ]
    if estimate_message_tokens(request, services.settings["media.estimated_image_tokens"]) > (
            services.settings["context.input_token_budget"]):
        raise _ImageUnavailable("The photo exceeds the image request's input budget.", "input_budget")
    ctx.state.attempted_images.add(message.id)
    progress = ctx.lookup_progress
    if progress:
        progress.image_started(phrase)
    try:
        attachment, failure = await media.extract_stored(
            ctx.telegram, message.media_kind, message.media_file_id, message.media_meta, max_bytes)
        if attachment is None:
            if failure == "[media unavailable: too large]":
                raise _ImageUnavailable("The image is too large.", "image_size")
            raise _ImageUnavailable("Couldn't open the image.", "download_or_conversion")
        request[1]["content"][1]["image_url"] = {
            "url": f"data:{attachment['mime_type']};base64,{attachment['base64']}"}
        if not still_wanted():
            raise _ImageUnavailable("Image viewing is no longer enabled for this request.",
                                    "disabled")
        ctx.state.model_requests += 1
        max_tokens = services.settings["media.description_max_tokens"]
        result = await services.llm.chat(
            request, image=True, reasoning=False,
            max_tokens=max_tokens,
            info=RequestInfo(task="image", chat_id=ctx.chat.chat_id, run_id=ctx.state.run_id,
                             still_wanted=still_wanted))
    except RequestNotRun as exc:
        if exc.reason == REFUSED_CANCELLED or not chat_still_enabled():
            raise
        raise _ImageUnavailable("The image request couldn't run.", "queue_refused") from None
    except LLMError as exc:
        raise _ImageUnavailable("The image model couldn't read this photo.",
                                exc.category or "model_error", exc.status_code) from None
    finally:
        if progress:
            await progress.image_finished()
    if not still_wanted():
        raise _ImageUnavailable("Image viewing is no longer enabled for this request.", "disabled")
    if result.finish_reason == "content_filter":
        raise _ImageUnavailable("The image model refused this photo.", "model_refused")
    words = result.text.split()
    compact = "".join(words)
    if not compact or "data:image/" in compact.lower() or attachment["base64"] in compact:
        raise _ImageUnavailable("I couldn't make out the image.", "invalid_description")
    description = " ".join(words)
    # Model servers can ignore max_tokens. Keep new cache entries bounded as well.
    encoded = description.encode("utf-8")
    max_bytes = max_tokens * 4  # the bot's context budget estimates four bytes per token
    if len(encoded) > max_bytes:
        description = encoded[:max_bytes - 3].decode("utf-8", errors="ignore").rstrip() + "…"
    if message.id and not services.messages.save_description(message, description, result.model):
        raise _ImageUnavailable("The photo changed or was removed while I was looking at it.",
                                "source_unavailable")
    ctx.state.steps.append({"type": "model", "request": ctx.state.model_requests,
                            "vision_status": "described", "source": message.id or None,
                            "source_message_id": message.message_id,
                            "purpose": f"describe image {message.id}", "model": result.model,
                            "latency_ms": result.latency_ms, "finish_reason": result.finish_reason,
                            "text": description, "tool_calls": []})
    return description


async def describe_image(ctx: ToolContext, args: dict) -> str:
    message = message_in_chat(ctx, args["message_id"])
    if message.id not in ctx.state.exposed_source_ids:
        raise ToolError("Choose a photo shown in this conversation or a history result.")
    refresh = args.get("refresh", False)
    description = await read_image(ctx, message, args.get("status_phrase", ""), refresh=refresh)
    label = "Fresh inspection of image" if refresh else "Image"
    return f"{label} in message {message.id}: {description}"


def _optional_phrase(args: dict) -> dict:
    if not isinstance(args.get("status_phrase"), str):
        return {k: v for k, v in args.items() if k != "status_phrase"}
    return args


TOOLS = [
    Tool(
        "describe_image",
        "Describe a photo, sticker, GIF or video frame by its shown message ID.",
        params({"message_id": {"type": "integer", "description": "The [id] of the photo."},
                "refresh": {"type": "boolean", "description": "Reopen the image if its saved "
                            "description lacks a needed detail."},
                "status_phrase": {"type": "string",
                                  "description": "One short playful plain-text phrase about "
                                  "looking at the photo, with no emoji or guesses."}},
               ("message_id",)),
        describe_image, prepare_arguments=_optional_phrase,
    ),
]
