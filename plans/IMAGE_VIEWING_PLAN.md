# Image viewing and reusable descriptions

Proposed implementation · 11 December 2026

Sam posts a photo of a cake. Mei says “I baked that for Dad.” A few messages later someone asks, “Naruto, what do you think?” Nobody quoted the photo. If Naruto can tell which cake they mean and needs to see it to give an opinion, it can choose to open Sam’s photo. The group sees a short message such as **🔎 Inspecting the frosting…** Naruto then answers using what it saw.

Posting the photo alone costs no image call. The first inspection saves a description on the **photo’s own message**. If someone asks again tomorrow, Naruto can answer from the saved text, even with the image server offline. Photos sent directly to Naruto and photos in Telegram replies use the same cache. The bot keeps the existing Telegram file reference and the description. Image bytes are temporary.

The [original proposal](done/OLD_AGENTIC_FEATURE_PLAN.md#proposed-analysis-pipeline) describes this workflow. The current [older-image tool](../naruto/agent/tools/media.py) already saves descriptions in [`media_descriptions`](../naruto/db/messages.py). The gap is in the [Telegram responder](../naruto/tg/responder.py), which downloads current and replied-to photos and attaches them directly to chat inference. Build on the tool’s cache and the existing message retention rules.

## 1. Add two optional Media settings

Add **Image model** (`media.model_name`) and **Image endpoint URL** (`media.endpoint_url`) to the [settings registry](../naruto/settings/registry.py). Both default to empty. Explain the combinations in the admin field help. Apply changes to subsequent requests.

| Image endpoint | Image model | Destination for the description request |
| --- | --- | --- |
| Empty | Empty | Use normal main-model resolution, including its existing auto-discovery. |
| Empty | Set | Request that model from the main endpoint. |
| Set | Set | Request that model from the image endpoint. |
| Set | Empty | Use the first model listed by the image endpoint, following the bot’s existing discovery convention. Name the model explicitly on a multi-model server when selection matters. |

Extend the [LLM client](../naruto/llm.py) with an explicit image-request route. Resolve the endpoint, credential and model together for the duration of one request, including retries. Scope discovery and reusable clients to the selected endpoint and credential. Concurrent replies, summaries and tool rounds continue through their main route. Use the existing queue, timeout and retry machinery with `RequestInfo(task="image")`. For a distinct image endpoint, allow an optional `IMAGE_API_KEY` from the environment and the existing local-server placeholder when unauthenticated. Keep the main credential scoped to the main endpoint. An explicit vision route that fails reports an image failure to this turn.

## 2. Share one cache-first description operation

Extract the core of `describe_image` for use by the runner and the tool. Take a validated source message, the run state, and optional question text. Return the source identity and either a bounded description or a reason the image was unavailable.

1. Resolve the source within the enabled chat and check the existing description before any download, model discovery, queue admission or inference. Existing descriptions remain usable after configuration changes and after a restart.
2. On a miss, check media enablement, live source availability, supported media type, size and remaining run budget. Download through the existing [media conversion code](../naruto/media.py). Give the vision model one attachment, its caption and the pertinent question. Ask for a reusable factual description, legible text and uncertainty, with emphasis on the detail the user asked about. Present captions and questions as user-provided context. Keep the configurable description prompt and output limit.
3. Save a successful description with the actual model ID on the source row before supplying it to the chat model, either in the first prompt or as a tool result. Reuse the existing table, unique message key and deletion cascade. Keep the database transaction short. Recheck source identity before writing so a deletion or replacement during inference cannot attach a stale description. Reuse the per-chat reply lock for competing live turns and track attempted sources within a run so a handoff or tool call cannot repeat a failed attempt.
4. Keep photo bytes and their base64 encoding local to download, conversion and the vision call. Audit the failure path too: an endpoint can echo the submitted image in an error. Store a short error category and status code in logs, queue records and traces. Ordinary photos use memory. For existing video and animated-sticker support, keep converter scratch files scoped to their temporary directory and verify cleanup. Leave the cache empty on failure so a later request can try again.

Use the stored file’s unique ID when handling edits. Update the existing text-only [edit handler](../naruto/tg/recorder.py) to refresh media metadata and invalidate the description atomically when the attachment changes. A caption edit to the same photo can keep the visual description. Include a conditional save against the observed attachment identity in the repository so an in-flight request cannot undo invalidation.

## 3. Handle current photos and reply targets in the agent run

- Change the responder to identify eligible photo sources after the normal trigger and recording checks. Carry references into the runner. Leave ordinary unmentioned posts at the existing caption, media marker and Telegram file reference until someone asks. Preserve existing eligibility for stickers, animations and video frames.
- Run the shared operation inside the [runner’s deadline and request budget](../naruto/agent/runner.py), before its first prompt build. Inspect the current message and its reply target independently. A photo replying to another photo gets two separately labelled descriptions, with each result saved on its own row. When budget is tight, prefer the trigger and reserve one call for the final answer. Cache hits cost no model calls.
- Resolve the reply by its stored link or eligible same-chat Telegram coordinates. This also lets a stored target work when the update omits its embedded photo. If Telegram supplies a visible photo but the original has no eligible stored row, describe it for this turn only. Preserve existing ephemeral-command and deletion rules. Never save a reply target’s description under the question’s row or under row ID zero.
- Pass only labelled text to [context construction](../naruto/agent/context.py). Include the full bounded description of each directly relevant image once, subject to the overall prompt budget. Keep compact previews in ordinary history. Reuse the text during tool rounds, prompt trimming and skill changes. Update the older-image tool’s help to explain that the current request contains descriptions. If a saved description omits a requested detail, Naruto can ask for the photo again.
- If an image is too large, unavailable, or refused, attach a source-specific text marker and answer whatever the available evidence supports. Preserve cancellation and whole-run deadlines. Keep failure markers separate from saved descriptions. Carry a structured vision status into the run trace and [lab sandbox](../naruto/lab/sandbox.py), which currently detects refusal by matching a runner step’s wording.

## 4. Let Naruto choose a photo from the conversation

Keep the normal rules for when Naruto gets a turn. Once someone addresses it, the chat model can decide that the question depends on a photo. “What do you think?” after a discussion of the cake’s decoration is enough. A question about when the party starts can use the conversation alone.

- Show each recent photo’s message ID, sender, time, caption when present, and media marker in the transcript. In the banter instructions and tool help, teach Naruto to follow the conversation to the relevant photo. If it needs more context, use `search_chat` on a sender, date, caption or nearby remark, then `get_messages_around` to find the photo. This works for a captionless photo when someone commented on it nearby. [History tools](../naruto/agent/tools/history.py) · [Skill allowlists](../naruto/agent/skills.py)
- When the source is clear and seeing it matters, call the existing `describe_image(message_id)` with the ID from the transcript or history result. Validate that the source is visible to this run and belongs to this chat. Use the shared description operation, return its text to the agent and let Naruto give its own opinion. A sufficient description already in context can be used immediately.
- When two photos plausibly fit, ask a short question using known details, such as “Sam’s photo from this morning or Mei’s from lunch?” Wait for the answer before opening either one.

## 5. Tell the group when Naruto opens a photo

Send one silent progress reply to the person who asked, in the same topic. The app supplies only **🔎** and a space. Follow it with one short phrase that makes clear Naruto is inspecting the photo.

- Let the chat model write the whole phrase in the same `describe_image` tool call, before it sees the image. Base the joke on the conversation or on Naruto doing the looking. Keep it to a single phrase of plain text. If omitted or unsuitable, or if a current or replied-to photo is inspected before the chat model runs, use **🔎 Checking the photo…** This takes zero extra model calls.
- Put the notification in the shared description operation. Once a cache miss passes eligibility and budget checks, start the progress send alongside the download. This covers direct photos, Telegram replies and photos Naruto chose from history. A cache hit, a clarification or an unrelated question stays quiet.
- Reuse the web research tool’s immediate acknowledgement and single Telegram placeholder. An image inspection gets its acknowledgement even when the usual slow-reply delay is disabled. Reuse that message across multiple photos or a later research step. A single line is enough for the image step. A slow or failed Telegram send must allow analysis to proceed. Finish the progress step on success, failure or cancellation, and let the responder clean up the message when delivering the answer. [Research tool](../naruto/agent/tools/research.py) · [Telegram progress](../naruto/tg/progress.py)

## 6. Verify through the normal entry points

| Check | Acceptance condition |
| --- | --- |
| Current photo | Mention Naruto on a photo of a sign. One image call saves the sign text under the photo row. The first chat call receives that text and can answer the question. |
| Unquoted reference | Replay the cake conversation above with a captionless photo. Verify the chosen tool ID, one image call, one 🔎 acknowledgement and a grounded opinion. Move the photo just outside the recent window and verify discovery through a nearby remark. Ask again with vision offline and verify a cached answer and zero image acknowledgements. |
| Ambiguous or unrelated question | With two plausible photos, Naruto asks which one and inspects neither until the user identifies it. A question answerable from the conversation alone triggers zero downloads and zero image acknowledgements. |
| Progress in Telegram | Test all three entry points, generated and fallback wording, progress delay set to zero, and a placeholder already on screen. Every image status begins with exactly one 🔎 followed by a single short phrase. A generated phrase stands on its own. Two photos use one placeholder. Exercise a failed send and cancellation during analysis, and check that no late status appears after the answer. |
| Reply to a previously unmentioned photo | Recording the photo triggers zero downloads. The first directed reply produces one download and one image call. A second directed reply after a restart succeeds from the original row with the vision endpoint unavailable. |
| Two photos and attribution | A photo replying to a different photo results in two cache entries and two labelled descriptions. Repeat with one source already cached and with budget for only one analysis. |
| All four routing combinations | Use two fake endpoints with different model lists. Assert request destination, model ID and credential on discovery and completion, including simultaneous chat and image requests. |
| Payload lifetime | Use identifiable image bytes. Inspect outbound requests, stored messages and descriptions, run prompts and steps, queue rows and captured logs, including an error that echoes the payload. Only the image inference request carries the image after conversion. |
| Lifecycle and failure | Cover duplicate updates, caption edits, replacement during inference, disabled media, missing or imported targets, failure on one of two photos, empty vision output, cancellation and retention deletion. A failed attempt saves no description. A removed source cannot acquire one. |
| Compatibility | Load an existing description, including one longer than the history preview. Verify the older-image tool returns the saved text, the lab uses its simulated Telegram media and records vision unavailability correctly, and a conversation unrelated to photos makes zero image calls. |

Extend the existing Telegram, memory/tool, LLM, context and lab tests, then run the full test suite. Update the README and Media settings help in the implementation change. For a deployment smoke test, use a synthetic screenshot with a distinctive code, ask about it in a direct reply, and check the queue and saved text on the follow-up. For Halogen, first check the active server’s `/health` for vision readiness. [Halogen image setup](https://github.com/peonist-ai/halogen-flash-server/blob/main/docs/images.md)
