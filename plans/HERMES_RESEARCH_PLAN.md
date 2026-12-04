# Delegate public research to Raphael over A2A

Proposed for Naruto on 2026-11-30. A Telegram user can ask Naruto to look something up, or Halogen can decide during a reply that it needs outside evidence. Naruto owns the conversation, Raphael researches one self-contained question, and Naruto replies with the findings and source links.

## Implementation status

Naruto's side was implemented on 2026-12-04 on branch `hermes_research`. It was tested against a fake peer that follows the upstream adapter's wire format, not against the deployed Hermes. Research stays off until Settings → Research has a mode and an endpoint and `HERMES_RESEARCH_TOKEN` is set, so merging changes nothing on its own.

| Part | Where |
| --- | --- |
| A2A client: identity check (Agent Card name, authenticated `/health` root entry with `profile` and `name`), v1 `SendMessage`, `GetTask` for an unfinished task, error mapping, no automatic resend | [naruto/research.py](../naruto/research.py) |
| `research_web(question, url?)`: mode, URL, time and one-per-turn checks; findings returned untrusted with sources first; a `research` trace step with the task and context IDs | [naruto/agent/tools/research.py](../naruto/agent/tools/research.py) |
| Offered in `banter` and `plan` only, and only when the chat's mode isn't `off` and a client is ready; the description follows the mode | [skills](../naruto/agent/skills.py), [runner](../naruto/agent/runner.py) |
| Settings `research.mode` (per chat), `research.endpoint`, `research.expected_profile`, `research.expected_name`, `research.timeout_seconds`; `research` section of `config.json` seeded on first start | [registry](../naruto/settings/registry.py), [seed](../naruto/settings/seed.py) |
| Acknowledgement, 5-second timer and wording, edit throttling, cleanup; a lookup that finds nothing turns the placeholder into the answer | [progress](../naruto/tg/progress.py), [responder](../naruto/tg/responder.py) |
| Prompt lab: a scenario's `research` replies stand in for Raphael | [sandbox](../naruto/lab/sandbox.py), [docs/LAB.md](../docs/LAB.md) |
| Tests: transport against a fake peer, tool rules, two groups, fake-clock timer cases | [tests/test_research.py](../tests/test_research.py) |

Choices made during implementation:

- `asked_only` and `auto` differ only in the tool description the model sees. No keyword filter gates `asked_only`.
- The identity check runs before the first lookup, again every 10 minutes, and after a connection or HTTP failure. A mismatch fails that lookup and is logged; there is no separate check button in the web admin.
- The acknowledgement is posted even when *Progress message after* is 0, because the plan requires it for lookups.
- The text sent to Raphael (`REQUEST_TEXT` in `naruto/research.py`) asks for about 200 words, a `Sources:` list, a preview-vs-read distinction, and a reply starting with `[INPUT_REQUIRED]` for a question back, which Hermes maps to `input-required`. It and the tool description are new model-facing wording in code; no prompt file or prompt setting changed.

### Deployment over the LAN (2026-12-05)

Naruto runs on another machine on the LAN, so the shared container network in step 2 doesn't apply. Instead:

- Raphael's A2A listener binds `0.0.0.0` inside the `hermes` container (`A2A_HOST`). Port 9900 stays unpublished.
- A Caddy container (`raphael-proxy`) on the Hermes compose network serves `https://<Hermes host>:9443` with `tls internal` and forwards to `hermes:9900`. Any LAN device can connect; authentication is the peer token alone. The owner chose this over an IP allow-list, which would have needed Caddy in pasta network mode because a proxy on the rootless bridge network sees a bridge address instead of the caller. The Fedora firewall is left unchanged. Setup and operations are in `~/docker-compose-files/hermes/README.md`.
- Naruto trusts Caddy's root certificate (`root.crt`) through Settings → Research → CA certificate, uploaded in the web admin. That CA is trusted only for the research connection ([naruto/tls.py](../naruto/tls.py)).
- `A2A_PEER_TOKENS=naruto:<token>` and `A2A_TRUSTED_PEERS=naruto`. The old `default` peer token was removed: Kevin reaches Raphael through Bot Mode (`hermes peer dm`, the gateway on port 8642), not A2A.

Checked on 2026-12-05 from a container on the Hermes network: the Agent Card and authenticated `/health` report Raphael and profile `research`; a test lookup completed in 31 s and matched Raphael's session `20261205_012545_36a6ee25` by context ID. Caddy's `tls internal` certificate for the IP address verified with Naruto's client in a throwaway compose project.

The research profile sets no `platform_toolsets.a2a`, and the test lookup used `terminal` (on `research-runner`) for the grounded-citations skill, so a token holder gets Raphael's shell, not just web tools. The owner accepted this on 2026-12-05 because `research-runner` is a sandboxed container; plan step 4 is not being pursued.

Still to do: Deploy the Caddy service, upload `root.crt`, copy `HERMES_RESEARCH_TOKEN` to the Naruto machine's `.env`, and run the Telegram checks under [Verification](#verification).

## Connect to the deployed profile

The main `hermes` container hosts Kevin (`default`) and Raphael (`research`) under one multiplexing gateway. Raphael uses ChatGPT via `openai-codex`. `research-runner` is Raphael’s SSH execution environment. Inbound A2A is enabled for `research`, per the deployment owner. Endpoint reachability and routing still need verification from Naruto’s runtime. [Deployment architecture](/home/samueltee/docker-compose-files/hermes/planning/Architecture.md) · [Hermes A2A guide](https://hermes-agent.nousresearch.com/docs/user-guide/messaging/a2a)

1. Verify that `research` has a dedicated listener in the existing gateway. Check the following settings in the **research profile’s** environment. The hostname below is a proposed network alias. Generate a unique token and provide its secret value to both services.

   ```dotenv
   A2A_AGENT_NAME=Raphael
   A2A_PORT=9900
   A2A_HOST=0.0.0.0
   A2A_PUBLIC_URL=http://raphael-a2a:9900
   A2A_PEER_TOKENS=naruto:<dedicated-secret>
   A2A_TRUSTED_PEERS=naruto
   ```

2. If both projects run under the same rootless Podman user, attach only Naruto and the gateway to a shared bridge, give the gateway the alias `raphael-a2a`, and keep port 9900 unpublished. Binding to all interfaces inside the container also makes the listener reachable on its existing Hermes bridge, so require the peer token. If Naruto runs in Docker or on another host, use a reachable private TLS endpoint. Container network names are local to their runtime.
3. Make the root of this listener serve only its owning profile. Leave additional A2A served agents unconfigured. At setup, check the Agent Card and the authenticated `GET /health` served-agent list from Naruto’s network. Require the root entry to identify `profile=research` and the expected card name. Send authenticated JSON-RPC `SendMessage` to that fixed root. A routing or identity mismatch disables delegation. This route needs neither Matrix membership nor an outbound A2A toolset on Raphael. [Installed adapter’s upstream source](https://github.com/NousResearch/hermes-agent/blob/main/plugins/platforms/a2a/adapter.py)
4. Limit the tools for Raphael’s **A2A sessions** to web research. Set the actual platform tool policy, since the Agent Card’s advertised skills only describe capabilities. Verify effective tools and profile memory injection with the installed build. Fresh task contexts separate conversation turns, but durable Raphael memories and Matrix session-search tools can still expose other conversations. Keep shared private memory, history retrieval, terminal, file access and messaging out of Naruto-facing turns. If Raphael needs private memories in Matrix and the installed build cannot exclude them for A2A, use a dedicated research home for group traffic. The SSH sandbox only covers commands executed there.
5. Verify native search on an A2A turn. For requests to read a supplied public page, configure an extract-capable backend on Raphael and enable `web_extract` there. The architecture records native search configuration, but leaves the end-to-end search unverified. [Hermes web search and extraction](https://hermes-agent.nousresearch.com/docs/user-guide/features/web-search#openai-native-codex-responses)

## Naruto configuration and tool contract

Implement one async `research_web(question, url?)` tool. Keep A2A request construction and task parsing in a client injected into the tool handler. Changing the endpoint or research agent then requires only an operator configuration change. A test client can return fixtures without contacting Hermes.

| Proposed configuration | Purpose |
| --- | --- |
| `research.mode` | `off`, `asked_only`, or `auto`. Default to off on upgrade. For the requested behaviour, select `auto`. Allow a per-chat override. |
| `research.endpoint`, `research.expected_profile`, `research.expected_name` | Owner-controlled destination and routing check. For this deployment use `http://raphael-a2a:9900`, `research`, and `Raphael`. |
| `research.timeout_seconds` | Start with a 120-second cap for one delegation. Use the smaller of this cap and the time left in Naruto’s run after reserving 20 seconds for Halogen’s final reply. The whole-run deadline defaults to 150 seconds. Tune the cap using measured Raphael lookup times. |
| `HERMES_RESEARCH_TOKEN` | Secret supplied at deployment, read only by the transport. Omit it from settings history, traces, model prompts and lab exports. |

Register the nonsecret fields in Naruto’s settings registry for the web admin. Extend the existing first-start `config.json` reader with a `research` section for those fields. An existing database takes updates through Settings. [Settings registry](../naruto/settings/registry.py) · [Config seeding](../naruto/settings/seed.py)

## One Telegram turn

1. Offer the tool in enabled interactive skills that answer public information questions, starting with `banter` (mentions and replies) and `plan` for public facts relevant to a plan. In this deployment, use `auto`. When the user explicitly asks Naruto to find, verify, or read public information, have Halogen call `research_web` on its first decision once the question is clear. A time-sensitive fact or a specific gap in Naruto’s knowledge can also trigger it. “What did we decide last week?” uses local chat history. Respect “don’t browse” and keep background jobs local.
2. Validate the mode, arguments, public URL and remaining time before dispatch. Send only the self-contained public question and relevant public URL. Give each lookup a fresh message ID and context ID. Start with one remote task per Telegram turn, counted across skill handoffs. A new user follow-up can become another self-contained question. Credentials, agent selection and the Telegram transcript stay outside the tool arguments.
3. Start the lookup and the Telegram acknowledgement together. Post one silent reply such as “Let me look that up.” If the turn already has a progress message, reuse it. Keep 👀 on the original message. The progress update and the async HTTP request run independently, so Telegram delays do not hold up dispatch and Halogen’s model slot is available for other chats while this turn waits. [Progress lifecycle](../naruto/tg/progress.py) · [Tool dispatch](../naruto/agent/runner.py)
4. Use the existing async HTTP client with A2A v1 JSON-RPC and bearer auth. Request concise findings and supporting URLs. Check HTTP status, JSON-RPC errors and task state. Extract text from completed result artifacts or the returned message. If a peer returns an accepted task ID before it finishes, use `GetTask` within the same delegation deadline. Surface `input-required` as a question for the user. On a local timeout, tell the user the lookup took too long. Raphael may still be working, so avoid submitting the same request again automatically.
5. Return bounded findings with their source URLs to Halogen as untrusted tool output. Retain links when shortening the result, distinguish a search preview from an actual page read, and let Naruto write the answer. If lookup fails, say what could not be verified. Recheck chat enablement before delivery, clean up the progress reply, and set 👌 upon successful delivery. [Responder](../naruto/tg/responder.py)

## Progress while Raphael works

- Measure elapsed time locally from dispatch with a monotonic clock. While the lookup is pending, edit the same message every five seconds. At five seconds it can read “Let me look that up… (5s).” Switch to “Still searching… does this count as a training arc? (30s)” at 30 seconds, “Good things take time… even instant ramen. (60s)” at 60 seconds, and “Should’ve sent a shadow clone… (90s)” at 90 seconds. Keep the latest wording as the timer advances. Use the existing progress message’s edit throttling. Skip missed ticks if Telegram is slow or rate-limits edits.
- Stop the timer when the lookup returns, asks for clarification, fails, times out, or the turn is cancelled. Finish any in-flight timer edit before changing the message to the writing stage or handling the terminal reply. On success, delete the placeholder once the final answer is sent. On timeout or failure, reuse it for the user-facing error where possible.
- The HTTP wait is the time between Naruto’s `SendMessage` request and Hermes’ reply. In the upstream Hermes adapter, ordinary `SendMessage` typically returns the task with the completed result, an input request, or an error after that wait. Naruto may have no task ID if its own deadline expires first. The five-second Telegram updates use the local clock and make zero extra A2A calls. [Hermes `SendMessage` implementation](https://github.com/NousResearch/hermes-agent/blob/main/plugins/platforms/a2a/adapter.py#L638-L663)
- A2A can report task state. `GetTask` requires a task ID, and `SendStreamingMessage` can provide that ID early along with status and artifact events. The upstream Hermes stream reports submission, a working state, and the outcome. A keepalive shows the connection is open. A2A defines no standard percentage or current tool step, and the upstream Hermes stream provides neither. Keep ordinary `SendMessage` for the first version. Revisit streaming if Naruto needs a task ID early or the deployed adapter starts exposing useful milestones. [A2A task operations](https://a2a-protocol.org/latest/specification/#31-core-operations) · [Hermes streaming implementation](https://github.com/NousResearch/hermes-agent/blob/main/plugins/platforms/a2a/adapter.py#L676-L704)

## Verification

- Use a recorded A2A task or a fake peer in tests and in the prompt lab. Cover explicit search, automatic lookup, a local question, opt-out, two different groups, and an unavailable or misidentified peer. Assert the outgoing payload, tool result, status message count and reaction order.
- Use a fake clock and a delayed peer to check that a lookup finishing before five seconds gets just the acknowledgement, a slow lookup edits the same message at five-second intervals, and the wording changes at 30, 60, and 90 seconds. Cover placeholder reuse, Telegram edit failure, and a result or timeout arriving during an edit. Verify that timer ticks send no A2A requests and that edits stop on completion, timeout and cancellation.
- Check reachability and peer authentication from Naruto’s runtime. Confirm the root route reports `research`. Send one harmless lookup and correlate its task or context ID with Raphael’s session in the research profile. A card name alone cannot establish which profile actually answered.
- In one enabled Telegram group, ask for a current release with an official source. Then supply a public changelog URL and ask for a detail from its body. Verify linked answers, a single progress reply per delegation, and 👀 → 👌 on each original request. Repeat once with the peer unavailable to check failure reporting.
