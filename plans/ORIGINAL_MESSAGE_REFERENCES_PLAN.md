# Original-message references and tool instructions

**Implementation handoff · Proposed · 9 December 2026**

## Deliverables

1. **Original-message references.** Give Naruto a way to select one message from the current group as the source for its answer. The user can ask Naruto to find an original, or ask it to reply to or quote a message they have already identified. Both operations produce one answer through the existing Telegram sender. A native reply makes the original reachable. An optional native quote highlights the relevant passage. An explicit link request produces a message link wherever the stored identifiers support one.
2. **Clearer tool and skill instructions.** Describe what Naruto can accomplish by combining the tools each skill already has. Give the model enough information to choose a tool, interpret its result, continue a multi-step task, and accurately report the outcome. Ship these changes as tool descriptions and prompt defaults.

## Feature 1 · Original-message references

### Source discovery

Reuse the current message window, the replied-to source, and the history tools as inputs to the same selection mechanism. A message already visible to the agent is immediately eligible for selection. For older messages, the agent can narrow by sender or date, search distinctive words, then inspect the conversation around a match. When multiple sources fit and the choice affects the answer, ask for clarification. The first release supports one primary reference per answer in ordinary group conversation through the banter skill. [History tools](../naruto/agent/tools/history.py) · [Skill allowlists](../naruto/agent/skills.py)

### Selection contract

Suggested model-facing signature: `reference_message(message_id, mode="reply", quote?, require_target=false)`.

| Field | Meaning |
| --- | --- |
| `message_id` | Database row ID shown in brackets in the transcript or a history result. The application resolves the Telegram message and chat identifiers. |
| `mode` | `reply` attaches the final answer to the source. `link` asks the renderer to include one verified message link. |
| `quote` | Optional exact substring of the source text or caption for a native reply. An omitted quote selects the whole message. Return a recoverable error for a quote supplied in link mode. |
| `require_target` | Set for a request to deliver particular text *as a reply to that original*. If attachment fails, report the failure. For an informational lookup, an attributed answer can still be useful when the target is unavailable. |

The tool prepares delivery. Return a compact result indicating the selected source and supported form, or a specific error the agent can act on. Naruto supplies the answer through its usual final response. A successful selection alone cannot satisfy a request to post a message.

### Eligibility and evidence

| Source | Supported behavior |
| --- | --- |
| Live message from the current group | Resolve the stored Telegram coordinates. Offer native attachment in a compatible topic, and a message link where the chat type and metadata support it. Media-only posts support whole-message replies. |
| Imported raw message | Use the recorded author, date and text for attribution. Require a verified corresponding live row before promising native navigation. |
| Archive summary or generated media description | Use it as secondary evidence and identify its source. Verbatim quotations require original text or a caption. |
| Unknown, foreign-chat or known-deleted row | Reject selection. Keep foreign-chat errors indistinguishable from an unknown row. |

Use the existing same-chat lookup helper. Limit selection to row IDs actually exposed to this run, including across skill handoffs. Account for context trimming and truncated tool output. Generate links from application-verified metadata. A database row ID alone cannot establish a Telegram link. [Stored messages](../naruto/db/messages.py) · [Lookup helpers](../naruto/agent/tools/lookup.py) · [Archive results](../naruto/agent/tools/archive.py)

### Delivery and failure behavior

1. **Carry selection through the run.** Register the tool, keep the validated reference on run-local state, and pass it to final delivery through `RunOutcome`. A newer selection supersedes the previous one. Clear stale selections on a rejected replacement, suppression or failed run. Preserve normal empty-answer and action-accounting rules. [Tool registry](../naruto/agent/tools/__init__.py) · [Run state](../naruto/agent/tools/base.py) · [Runner](../naruto/agent/runner.py)
2. **Compose the outgoing reply.** A selected source takes precedence over the existing `[REPLY]` marker. With only the marker, retain the current trigger reply. Recheck source eligibility and quote text at delivery. Match the literal source span, including punctuation and Unicode. Use the pinned-library rules in the implementation notes below. For an ambiguous repeated span, use a distinctive excerpt or a whole-message reply.
3. **Preserve the destination and lifecycle.** Deliver in the requester's group and forum topic. Check topic compatibility using Telegram topic semantics: a stored thread ID in an ordinary group can identify a reply chain. For uncertain legacy or migrated coordinates, use the eligible fallback. Attach the reply or quote to the first chunk only. Keep progress cleanup, formatting fallback, sent-message recording, request reactions and private catch-up routing working through their existing paths. [Recorder input](../naruto/tg/content.py) · [Responder](../naruto/tg/responder.py) · [Sender](../naruto/tg/sending.py)
4. **Handle definite rejection at the right level.** For a selected source, surface attachment failures that the current send-without-reply option could hide. If Telegram rejects an excerpt, try a whole-message reply to the same original. If a link cannot be built, offer the native reply where eligible. If the source itself disappears, an informational answer may use dated attribution and disclose the unavailable original. For required-target delivery, report failure without broadcasting the requested text unattached.
5. **Record what was delivered.** Distinguish selected source, actual attachment, fallback and uncertain delivery in the run trace. Reuse the existing send error path for ambiguous timeouts. Retrying a confirmed rejection must never duplicate an already accepted chunk.

### Implementation notes from the current checkout

**1. Track what the model saw.** In `AgentRunner._prepare`, the builder returns `Prompt.window_ids` after its first budget pass. `ToolContext.window_ids` also anchors pagination for `get_earlier_messages`. Keep that ordered list intact. Add a separate set of exposed source row IDs to `RunState`. Include the stored trigger and its resolved reply target when their IDs are presented in the current request. An ephemeral trigger has ID zero, and a reply snippet can exist without a resolved row. Neither supplies a selectable original. [Context construction](../naruto/agent/context.py) · [History tools](../naruto/agent/tools/history.py)

There are two more opportunities for truncation. `ToolRegistry.execute` applies `truncate_result`, then `AgentRunner._fit` can rebuild the transcript and shorten tool results again before the model reads them. Have the history formatter produce row IDs with the end positions of their application-generated row headers. Associate these positions with the tool call ID. After fitting, promote only headers present in the surviving original prefix of the result sent to the model. Use the fitted prompt’s kept IDs for the transcript. Retain IDs genuinely presented on earlier requests in the same run. Ignore bracketed numbers in message bodies, search query echoes and truncation notices. A test should put a guessed ID in each and a real candidate just beyond the cut. [Tool result truncation](../naruto/agent/tools/base.py) · [Runner fitting and dispatch](../naruto/agent/runner.py)

**2. Validate before state changes.** Place the handler alongside the history tools and add its name to `banter.tools` explicitly. Adding it to the shared `READ` tuple would also expose it to private catch-up and other skills. The registry’s generic validator strips strings and silently clips strings with a schema maximum. Validate the literal quote before those transformations, preserving leading/trailing whitespace and returning an error for excess length. A failed validation can bypass the handler entirely. Invalidate the prior selection at the dispatch boundary on every attempted reselection, including malformed arguments. Carry a target-required failure through to delivery so the bot cannot publish unattached user-supplied text after a failed selection. [Tool validation](../naruto/agent/tools/base.py) · [Skill definitions](../naruto/agent/skills.py)

Add an optional reference field with a default to `RunOutcome` so existing constructors keep working. Attach it in `_finish` only for a successful, deliverable final text. A handover rebuilds the builder and tool context while retaining run state. Clear an active selection when handing off to a skill outside the feature’s scope. Keep selection out of `state.actions` and `POSTING_TOOLS`; the runner uses both to decide whether it may finish without a final answer. On the final allowed model request, a discarded selection call cannot count as a delivered reference. Test this with a deliberately small request budget. [Agent loop](../naruto/agent/runner.py)

**3. Preserve the metadata that historical quotes need.** The recorder currently keeps `text or caption` and the raw thread ID. It drops Telegram text/caption entities and the source message’s topic flag. For newly observed live rows, store a nullable topic indicator and the relevant entity list as JSON. Use an empty list for observed unformatted text and SQL NULL for unknown historical metadata. Append a migration to the existing sequence. Extend `NewMessage`, `StoredMessage.from_row` and `_row_values` together because insert columns are derived from dataclass fields. Set defaults for imported rows and ephemeral/test constructors. Update entities in the same write as text in `Recorder.on_edit` / `MessageRepository.apply_edit`. Preserve existing history during upgrades. [Recorder input](../naruto/tg/content.py) · [Edit handling](../naruto/tg/recorder.py) · [Message repository](../naruto/db/messages.py) · [Migrations](../naruto/db/migrations.py)

The [dependency pin](../requirements.txt) is python-telegram-bot 22.8. Its `Message.compute_quote_position_and_entities` handles text or caption and positions in UTF-16 code units. Use its behavior for entity intersections and offsets; an index into a Python string is insufficient after an astral emoji. Build `ReplyParameters` with the Telegram message ID, exact quote, position and applicable entities. The pinned library documents a 1,024-character maximum. Validate against stored original text before sending, since the transcript renderer strips mentions, indents newlines and truncates bodies. For a legacy row with unknown entities, a verified raw-text excerpt can be attempted with a strict target and whole-message fallback on explicit rejection. For forum routing, use the trigger’s live chat/topic metadata and the source’s known topic. Unknown source topic in a forum takes the attributed fallback. In a confirmed ordinary group, an arbitrary raw thread ID alone should never disqualify a same-chat reply.

**4. Resolve links during delivery.** `StoredMessage` has no Telegram link property and the persisted `Chat` has no username. Use the live request’s Telegram chat metadata after checking its ID against the source origin. Follow PTB 22.8’s `Message.link` conventions for eligible supergroups, including its member-accessible form when no username exists. Include a thread component only with verified thread information. Basic groups use the native-reply fallback. For v1, imported rows supply attribution only; a separate live search hit can be selected on its own merits. Do not infer identity from equal numeric IDs across imports or migrations. Append a verified link once to the final text before splitting and exercise both plain-text and `source_links` preview modes. [Chat record](../naruto/db/chats.py) · [Sending and previews](../naruto/tg/sending.py)

**5. Implement strict delivery at the first chunk.** Pass the selection from `Responder.deliver` through `_send` to `send_text`. Keep the ordinary `reply_to` behavior as the default for existing callers. Currently `_send_one` catches every Telegram `BadRequest` as a Markdown error, and `send_text` retries a migrated chat with the target cleared. On the selected-reference path, retry without Markdown only for a definite formatting rejection. Handle a rejected quote, missing target and migration separately. If both formatting and quoting fail on successive attempts, each recovery must consume its own bounded retry. For required-target delivery, migration or an unavailable target must produce a short failure notice in place of the requested text. If a later chunk fails, preserve the IDs and recording of earlier accepted chunks. The current helper returns its list only on full success, so record accepted chunks incrementally or propagate partial success explicitly. Keep reactions and cleanup tied to the trigger. [Responder and placeholder handling](../naruto/tg/responder.py) · [Chunked sending](../naruto/tg/sending.py)

**6. Trace the final outcome.** The runner persists model/tool steps before transport, and `Responder.deliver` writes `reply_message_ids` after transport. Append a compact delivery step there with selected row ID, requested mode, actual mode, delivered IDs and fallback reason. Preserve prior steps and distinguish partial/unknown outcomes. The admin steps template treats unknown step types as tool calls, so add an explicit rendering branch. Reuse the existing JSON trace column. [Run repository](../naruto/db/runs.py) · [Trace template](../naruto/web/templates/_steps.html)

## Feature 2 · Tool and skill instructions

The implementation unit is the tool or skill that owns a decision. Review its actual allowlist, arguments, return values and failure modes before editing its model-visible instructions. Keep each rule in one place wherever possible.

| Owner | Instruction change |
| --- | --- |
| History tool descriptions | Explain the available search dimensions and all-terms matching. Teach progressive narrowing, reading neighboring messages, and checking later corrections. Distinguish original text from archive evidence. |
| Reference tool description and banter skill | Explain when a source attachment helps, how to choose reply, quote or link, and how to finish the turn after selection. Keep ordinary conversational answers brief. |
| Shared operating rules | Make clear that tools can be combined to answer the current request. Read-only questions can draw on history and current state without triggering a board update, poll or other write. Confirm an action only from a successful tool result. |
| Reminder tools and reminder skill | Document rescheduling as a sequence using the existing create and cancel operations. Teach the agent to resolve one pending reminder, retain unaffected fields and report partial completion. Apply the guidance to free-form and command entry points. |

For reminder replacement, create the new reminder first. Cancel the identified old one after creation succeeds. If creation fails, the original is still scheduled. If cancellation fails, report what was created and the old reminder's last known state. On retry, inspect visible pending entries before creating another. The context shows at most ten pending reminders, and either reminder may become due during the operation. Ask for clarification if the intended ID cannot be established. These instructions describe the limits of the existing two-call operation. [Reminder tools](../naruto/agent/tools/reminders.py) · [Context builder](../naruto/agent/context.py)

Keep shared rules short and put task-specific guidance in the relevant default prompt. Verify which instructions a free-form mention and a skill handoff actually receive. Preserve owner overrides when shipping new defaults, and document how an owner with a customized prompt can adopt the wording. [Operating rules](../naruto/prompts/rules.md) · [Banter](../naruto/prompts/banter.md) · [Reminder skill](../naruto/prompts/remind.md) · [Settings defaults](../naruto/settings/registry.py)

**Two entry points need different wording.** `banter` directly offers both reminder tools. The routable skill list excludes `remind`, while `/remind` enters that skill through `command_request`, which currently injects “set this reminder” for every request. Make that command note neutral about the operation, and update the remind prompt plus both tool descriptions so either entry point can express a move. Instruct the agent to await successful creation before issuing cancellation on a subsequent model turn. The runner executes sibling tool calls in order and continues after a failed tool; batching both would risk cancelling the original after a failed create. The existing claim checker accepts either successful reminder tool as evidence of an action. Verify the actual two tool results in tests. [Command dispatch](../naruto/tg/skill_commands.py) · [Handoffs](../naruto/agent/tools/skills.py) · [Claim checks](../naruto/agent/claims.py)

## Implementation and acceptance

| Milestone | Evidence for completion |
| --- | --- |
| Source resolution | Deterministic tests distinguish transcript row ID, source Telegram ID and trigger ID. Cover visible and retrieved rows, imports, deleted rows, foreign chats, topic compatibility and concurrent runs. |
| Native delivery | Inspect the actual fake Telegram payload for whole-message reply, exact caption quote with preceding emoji, and explicit link. Exercise source edits, disappearing targets, quote rejection, required-target failure, migration, progress placeholders and split answers. Assert final destination, reference and message count. |
| Agent integration | A scripted tool call selects a source, carries it through the runner, and produces one final answer. Failed reselection, suppressed output and fallback cannot accidentally use an earlier target. Existing trigger replies still use the request. |
| Instruction delivery | Inspect effective tool schemas and prompts for the affected skills. Check that each described operation is available at that decision point. Run the existing suite and targeted regression tests for changed code. |
| Handoff | Update the README with the user-visible capability. Report tests run, the selected and delivered target from a sample trace, and any checks still requiring Telegram or the configured model. |

Use the existing [agent tests](../tests/test_agent.py), [Telegram fake](../tests/telegram_fake.py), [Telegram tests](../tests/test_tg.py) and [end-to-end tests](../tests/test_e2e.py). The required implementation checks run locally with scripted model responses.

### Local verification commands

Use `tests/fakes.py::ScriptedLLM` to script search → selection → final text, and `FakeBot` to inject send failures. At least one end-to-end test should inspect the serialized `reply_parameters` captured by `tests/telegram_fake.py` through its `sent("sendMessage")` helper. Deliberately give the trigger, stored source row and Telegram source three different IDs. Add a migration fixture with unknown legacy metadata and verify reading, updating and quoting both old and newly recorded rows. [Test doubles](../tests/fakes.py) · [Database tests](../tests/test_db.py)

From the repository root, run the focused suites during implementation, then the full suite before handoff.

```sh
.venv/bin/python -m pytest tests/test_context.py tests/test_agent.py tests/test_db.py tests/test_tg.py tests/test_e2e.py
.venv/bin/python -m pytest
```

**Baseline verified for this brief.** Six existing tests passed before feature implementation: prompt-budget fitting, rendering an out-of-window reply target, distinguishing a reply chain from a topic, recording a threaded reply, Markdown fallback, and a mention through the real bot handlers with the fake HTTP transport. The new feature still needs the assertions in the milestone table.

### Optional checks after implementation

A manual Telegram check answers a rendering question: does tapping the reply open the original and highlight the intended text on the client? A model check answers a selection question: given an ordinary request, does Naruto choose the right source and reference form on its own?

If the configured bot is available, start with a few manual requests covering lookup from partial clues, a direct quotation and an ordinary question that needs no reference. Inspect the trace when the result surprises you. A wrong Telegram target after correct model selection points to delivery code. Repeated wrong tool choices despite correct delivery are grounds for a focused prompt-lab comparison. Compare the shipped wording with one candidate on the same model and tool set. The lab is optional and its use is separate from feature acceptance. [Prompt lab workflow](../docs/LAB.md)
