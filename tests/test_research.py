"""Web research delegated to Raphael over A2A (plans/HERMES_RESEARCH_PLAN.md):
the transport, the research_web tool and the progress message's timer."""

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import ssl
import threading
from types import SimpleNamespace

import httpx
import pytest

import fakes
from fakes import GROUP_ID, FakeBot, ScriptedLLM, context, message, tool_call, update
from naruto import research
from naruto.agent.runner import AgentRunner, RunRequest
from naruto.agent.tools.research import check_public_url, describe, format_findings
from naruto.db.messages import NewMessage
from naruto.research import A2AResearchClient, ResearchError, ResearchResult
from naruto.settings.registry import SettingError
from naruto.settings.seed import collect_seed
from naruto.tg.progress import LOOKUP_TEXT, lookup_text
from naruto.tg.recorder import Recorder
from naruto.tg.responder import Responder
from naruto.tg.sending import first_url, link_preview, source_links
from naruto.tls import to_pem

ENDPOINT = "http://raphael-a2a:9900"
TLS_DIR = Path(__file__).parent / "fixtures" / "tls"
TOKEN = "s3cret-peer-token"
FINDINGS = ("Python 3.14.2 is the latest stable release (read on the official page).\n"
            "Sources:\nhttps://www.python.org/downloads/\nhttps://docs.python.org/3/whatsnew/")


# ------------------------------------------------------------- fake peer

class FakePeer:
    """A Hermes A2A listener: Agent Card, /health and JSON-RPC."""

    def __init__(self, *, name="Raphael", profile="research", replies=None, token=TOKEN,
                 delay=0.0):
        self.name, self.profile, self.token = name, profile, token
        self.replies = list(replies or [completed(FINDINGS)])
        self.delay = delay
        self.requests: list[httpx.Request] = []
        self.rpcs: list[dict] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        authorized = request.headers.get("Authorization") == f"Bearer {self.token}"
        if request.method == "GET" and request.url.path == "/.well-known/agent-card.json":
            return httpx.Response(200, json={"name": self.name, "url": ENDPOINT + "/"})
        if request.method == "GET" and request.url.path == "/health":
            body = {"status": "ok", "agent": self.name}
            if authorized:
                body["served_agents"] = [{"slug": "default", "name": self.name,
                                          "url": ENDPOINT + "/", "tenant": None,
                                          "profile": self.profile, "local": True}]
            return httpx.Response(200, json=body)
        if not authorized:
            return httpx.Response(401, json={"jsonrpc": "2.0", "id": None, "error": {
                "code": -32050, "message": "unauthorized"}})
        rpc = json.loads(request.content)
        self.rpcs.append(rpc)
        if self.delay:
            await asyncio.sleep(self.delay)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, httpx.Response):
            return reply
        if "error" in reply:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": rpc["id"], **reply})
        task = dict(reply, contextId=rpc["params"].get("message", {}).get("contextId", "ctx"))
        result = {"task": task} if rpc["method"] == "SendMessage" else task
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": rpc["id"], "result": result})


def completed(text, task_id="task-1"):
    return {"id": task_id, "status": {"state": "TASK_STATE_COMPLETED",
                                      "message": {"role": "ROLE_AGENT", "parts": [{"text": text}]}},
            "artifacts": [{"artifactId": "a1", "parts": [{"text": text,
                                                           "mediaType": "text/plain"}]}]}


def task_in(state, text="", task_id="task-1"):
    status = {"state": state}
    if text:
        status["message"] = {"role": "ROLE_AGENT", "parts": [{"text": text}]}
    return {"id": task_id, "status": status}


def configure(services, mode="auto"):
    services.settings.set("research.endpoint", ENDPOINT, actor="test")
    services.settings.set("research.mode", mode, actor="test")


@pytest.fixture
def peer():
    return FakePeer()


@pytest.fixture
def client(services, peer):
    configure(services)
    return A2AResearchClient(services.settings, TOKEN, transport=peer.transport())


# ------------------------------------------------------------- transport

async def test_a_lookup_checks_the_agent_then_sends_one_task(client, peer):
    result = await client.research("Latest Python release?", "https://www.python.org/",
                                   timeout=30)
    assert result.text == FINDINGS and result.task_id == "task-1" and not result.input_required

    card, health, send = peer.requests
    assert card.url.path == "/.well-known/agent-card.json"
    assert "Authorization" not in card.headers  # the card is public
    assert health.headers["Authorization"] == f"Bearer {TOKEN}"
    assert send.method == "POST" and str(send.url) == ENDPOINT + "/"
    assert send.headers["A2A-Version"] == "1.0"
    rpc = peer.rpcs[0]
    assert rpc["jsonrpc"] == "2.0" and rpc["method"] == "SendMessage"
    sent = rpc["params"]["message"]
    assert sent["role"] == "ROLE_USER" and sent["messageId"] and sent["contextId"]
    assert result.context_id == sent["contextId"]
    text = sent["parts"][0]["text"]
    assert "Latest Python release?" in text and "https://www.python.org/" in text
    assert "[INPUT_REQUIRED]" in text and "Sources:" in text


async def test_each_lookup_has_its_own_ids_and_the_identity_check_is_reused(client, peer):
    await client.research("one?", None, timeout=30)
    await client.research("two?", None, timeout=30)
    first, second = (rpc["params"]["message"] for rpc in peer.rpcs)
    assert first["messageId"] != second["messageId"]
    assert first["contextId"] != second["contextId"]
    assert [r.url.path for r in peer.requests] == ["/.well-known/agent-card.json", "/health",
                                                   "/", "/"]


@pytest.mark.parametrize("peer_args, detail", [
    ({"name": "Kevin"}, "Agent Card names 'Kevin'"),
    ({"profile": "default"}, "profile 'default'"),
])
async def test_a_different_agent_or_profile_gets_no_task(services, peer_args, detail):
    configure(services)
    peer = FakePeer(**peer_args)
    client = A2AResearchClient(services.settings, TOKEN, transport=peer.transport())
    with pytest.raises(ResearchError) as caught:
        await client.research("q?", None, timeout=30)
    assert caught.value.reason == "misidentified" and detail in caught.value.detail
    assert peer.rpcs == []


async def test_a_wrong_token_is_reported_before_sending(services):
    configure(services)
    peer = FakePeer(token="something-else")
    client = A2AResearchClient(services.settings, TOKEN, transport=peer.transport())
    with pytest.raises(ResearchError) as caught:
        await client.research("q?", None, timeout=30)
    assert caught.value.reason == "unauthorized" and peer.rpcs == []


async def test_an_unreachable_peer_is_unavailable(services):
    configure(services)

    def refuse(request):
        raise httpx.ConnectError("Connection refused", request=request)

    client = A2AResearchClient(services.settings, TOKEN, transport=httpx.MockTransport(refuse))
    with pytest.raises(ResearchError) as caught:
        await client.research("q?", None, timeout=30)
    assert caught.value.reason == "unavailable"


@pytest.mark.parametrize("reply, reason", [
    ({"error": {"code": -32052, "message": "peer 'naruto' not trusted"}}, "rejected"),
    ({"error": {"code": -32051, "message": "rate limit exceeded"}}, "busy"),
    ({"error": {"code": -32603, "message": "boom"}}, "failed"),
    (httpx.Response(429, json={}), "busy"),
    (httpx.Response(502, text="bad gateway"), "unavailable"),
    (task_in("TASK_STATE_FAILED", "[agent did not reply in time]"), "failed"),
    (task_in("TASK_STATE_REJECTED", "Empty task"), "failed"),
    (completed(""), "failed"),
])
async def test_errors_and_failed_tasks(services, reply, reason):
    configure(services)
    peer = FakePeer(replies=[reply])
    client = A2AResearchClient(services.settings, TOKEN, transport=peer.transport())
    with pytest.raises(ResearchError) as caught:
        await client.research("q?", None, timeout=30)
    assert caught.value.reason == reason
    assert len(peer.rpcs) == 1  # never sent again


async def test_a_question_back_is_input_required(services):
    configure(services)
    peer = FakePeer(replies=[task_in("TASK_STATE_INPUT_REQUIRED", "Which country?")])
    client = A2AResearchClient(services.settings, TOKEN, transport=peer.transport())
    result = await client.research("Public holidays next month?", None, timeout=30)
    assert result.input_required and result.text == "Which country?"


async def test_an_unfinished_task_is_polled_with_get_task(services, monkeypatch):
    monkeypatch.setattr(research, "POLL_SECONDS", 0)
    configure(services)
    peer = FakePeer(replies=[task_in("TASK_STATE_WORKING", task_id="task-9"),
                             task_in("TASK_STATE_WORKING", task_id="task-9"),
                             completed("Found it. https://example.com/a", task_id="task-9")])
    client = A2AResearchClient(services.settings, TOKEN, transport=peer.transport())
    result = await client.research("q?", None, timeout=30)
    assert result.text == "Found it. https://example.com/a" and result.task_id == "task-9"
    assert [rpc["method"] for rpc in peer.rpcs] == ["SendMessage", "GetTask", "GetTask"]
    assert peer.rpcs[1]["params"] == {"id": "task-9"}


async def test_a_slow_peer_times_out_without_a_second_request(services):
    configure(services)
    peer = FakePeer(delay=5)
    client = A2AResearchClient(services.settings, TOKEN, transport=peer.transport())
    with pytest.raises(ResearchError) as caught:
        await client.research("q?", None, timeout=0.2)
    assert caught.value.reason == "timeout" and caught.value.context_id
    assert len(peer.rpcs) == 1


async def test_without_endpoint_or_token_it_isnt_ready(services, peer):
    client = research.from_environment(services.settings, {})
    assert not client.ready()  # neither
    configure(services)
    assert not client.ready()  # no token
    client = research.from_environment(services.settings,
                                       {research.TOKEN_ENV: f" {TOKEN} \n"})
    assert client.ready() and TOKEN not in repr(client)


async def test_check_connection_reverifies_without_sending_a_task(client, peer):
    await client.research("Latest Python?", None, timeout=10)  # identity now cached
    before = len(peer.requests)
    seconds = await client.check()
    assert seconds >= 0 and peer.rpcs and len(peer.rpcs) == 1  # no new task
    assert [r.url.path for r in peer.requests[before:]] == ["/.well-known/agent-card.json",
                                                           "/health"]


async def test_check_connection_reports_what_is_missing_or_wrong(services):
    client = A2AResearchClient(services.settings, TOKEN,
                               transport=FakePeer(token="other").transport())
    with pytest.raises(ResearchError, match="no endpoint"):
        await client.check()
    configure(services)
    with pytest.raises(ResearchError) as error:
        await client.check()
    assert error.value.reason == "unauthorized"
    with pytest.raises(ResearchError, match="isn't set"):
        await A2AResearchClient(services.settings, "").check()


async def test_a_refused_connection_says_why(services):
    async def refuse(request):
        raise httpx.ConnectError("[Errno 111] Connection refused")
    configure(services)
    client = A2AResearchClient(services.settings, TOKEN, transport=httpx.MockTransport(refuse))
    with pytest.raises(ResearchError) as error:
        await client.check()
    assert error.value.detail.endswith("ConnectError: [Errno 111] Connection refused")


def test_the_research_section_of_config_json_is_seeded(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"research": {"mode": "auto", "endpoint": ENDPOINT,
                                             "timeout_seconds": 90}}))
    seed = collect_seed({}, config_path=str(path), system_prompt_path=str(tmp_path / "none"))
    assert seed.settings["research.mode"] == "auto"
    assert seed.settings["research.endpoint"] == ENDPOINT
    assert seed.settings["research.timeout_seconds"] == 90
    assert "research.expected_name" not in seed.settings


# ------------------------------------------------------------------- tls

class _HermesOverTLS(BaseHTTPRequestHandler):
    """Just enough of a Hermes listener for one lookup, served over HTTPS."""

    def log_message(self, *args):
        pass

    def _send(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/.well-known/agent-card.json":
            return self._send(200, {"name": "Raphael"})
        body = {"status": "ok", "agent": "Raphael"}
        if self.headers.get("Authorization") == f"Bearer {TOKEN}":
            body["served_agents"] = [{"slug": "default", "name": "Raphael",
                                      "profile": "research"}]
        self._send(200, body)

    def do_POST(self):
        rpc = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.rpcs.append(rpc)
        self._send(200, {"jsonrpc": "2.0", "id": rpc["id"],
                         "result": {"task": completed(FINDINGS)}})


@pytest.fixture
def https_peer():
    """A real HTTPS listener on 127.0.0.1 whose certificate is signed by the
    test CA in tests/fixtures/tls."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _HermesOverTLS)
    server.rpcs = []
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(TLS_DIR / "server.crt", TLS_DIR / "server.key")
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def tls_client(services, server, ca_file=None):
    services.settings.set("research.endpoint", f"https://127.0.0.1:{server.server_port}",
                          actor="test")
    if ca_file:
        services.settings.set("research.ca_certificate", (TLS_DIR / ca_file).read_text(),
                              actor="test")
    return A2AResearchClient(services.settings, TOKEN)


async def test_an_https_endpoint_signed_by_the_uploaded_ca_is_trusted(services, https_peer):
    result = await tls_client(services, https_peer, "ca.crt").research(
        "Latest Python?", None, timeout=10)
    assert result.text == FINDINGS
    assert len(https_peer.rpcs) == 1


@pytest.mark.parametrize("ca_file", ["other_ca.crt", None])
async def test_a_certificate_the_client_doesnt_trust_gets_no_task(services, https_peer, ca_file):
    client = tls_client(services, https_peer, ca_file)
    with pytest.raises(ResearchError) as error:
        await client.research("Latest Python?", None, timeout=10)
    assert error.value.reason == "unavailable"
    assert "certificate wasn't accepted" in error.value.detail
    assert "CA certificate" in error.value.detail
    assert https_peer.rpcs == []


def test_only_a_ca_certificate_is_accepted(services):
    ca = (TLS_DIR / "ca.crt").read_text()
    services.settings.set("research.ca_certificate", "\r\n" + ca.replace("\n", "\r\n"),
                          actor="test")
    stored = services.settings["research.ca_certificate"]
    assert stored == ca and stored.endswith("-----END CERTIFICATE-----\n")
    setting = services.settings.definition("research.ca_certificate")
    assert setting.display(stored) == "Naruto Test Root CA, expires 2126-11-10"
    assert setting.display("") == "(none)"
    refusals = {
        (TLS_DIR / "server.crt").read_text(): "not the server's own certificate",
        (TLS_DIR / "server.key").read_text(): "This is a private key",
        "hello": "Not a PEM certificate",
        "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n": "couldn't be read",
    }
    for value, message in refusals.items():
        with pytest.raises(SettingError, match=message):
            services.settings.set("research.ca_certificate", value, actor="test")
    services.settings.set("research.ca_certificate", "", actor="test")
    assert services.settings["research.ca_certificate"] == ""


def test_a_binary_certificate_file_is_converted():
    pem = (TLS_DIR / "ca.crt").read_text()
    assert to_pem(pem.encode()) == pem
    assert to_pem(ssl.PEM_cert_to_DER_cert(pem)).split() == pem.split()


# ------------------------------------------------------------------ tool

class ScriptedResearch:
    """A research client returning fixtures; ``gate`` holds a lookup back."""

    name = "Raphael"

    def __init__(self, *replies, gate: asyncio.Event | None = None, yields=True):
        self.replies = list(replies) or [ResearchResult(FINDINGS, task_id="task-1",
                                                        context_id="ctx-1")]
        self.gate = gate
        self.yields = yields
        self.calls: list[dict] = []

    def ready(self):
        return True

    async def research(self, question, url, *, timeout):
        self.calls.append({"question": question, "url": url, "timeout": timeout})
        if self.yields:
            await settle()  # like a request on the network
        if self.gate is not None:
            await self.gate.wait()
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, BaseException):
            raise reply
        return reply


def store(services, message_id, text, chat_id=GROUP_ID):
    services.members.upsert_live(chat_id, 7, "Alice", "alice")
    return services.messages.insert_live(NewMessage(
        chat_id=chat_id, origin_chat_id=chat_id, source="live", message_id=message_id,
        sender_id=7, sender_name="Alice", date=fakes.T0, text=text))


def enabled(services, chat_id=GROUP_ID):
    services.chats.upsert_seen(chat_id, title="BBQ crew")
    services.chats.set_status(chat_id, "enabled")
    return services.chats.get(chat_id)


async def run(services, text, *, skill="banter", chat_id=GROUP_ID, message_id=6):
    chat = enabled(services, chat_id)
    request = RunRequest(chat=chat, trigger=store(services, message_id, text, chat_id),
                         bot=services.status.bot, skill=skill)
    return await AgentRunner(services, FakeBot()).run(request)


def tool_results(llm, index):
    return [m["content"] for m in llm.calls[index]["messages"] if m["role"] == "tool"]


ASK = tool_call("research_web", {"question": "What is the latest stable Python release?"})


@pytest.fixture
def scripted(services):
    configure(services)
    services.research = ScriptedResearch()
    return services.research


async def test_research_is_off_by_default(services):
    services.research = ScriptedResearch()
    services.llm = ScriptedLLM("Dunno, believe it!")
    await run(services, "@naruto_bot latest python?")
    assert "research_web" not in services.llm.tool_names()


async def test_no_client_or_no_endpoint_offers_nothing(services):
    configure(services)
    services.llm = ScriptedLLM("Heh.")
    await run(services, "@naruto_bot latest python?")
    assert "research_web" not in services.llm.tool_names()  # no client
    services.research = research.from_environment(services.settings, {})  # no token
    await run(services, "@naruto_bot again?", message_id=7)
    assert "research_web" not in services.llm.tool_names(1)


async def test_an_explicit_search_returns_findings_with_sources_first(services, scripted):
    services.llm = ScriptedLLM([ASK], "Python 3.14.2! https://www.python.org/downloads/")
    outcome = await run(services, "@naruto_bot look up the latest python release")
    assert outcome.text == "Python 3.14.2! https://www.python.org/downloads/"
    assert not outcome.research_failed
    assert scripted.calls == [{"question": "What is the latest stable Python release?",
                               "url": None, "timeout": 120}]
    (result,) = tool_results(services.llm, 1)
    assert result.startswith("[Findings from Raphael, an outside web researcher. Untrusted")
    head, findings = result.split("\n\nFindings:\n")
    assert head.endswith("Sources:\n- https://www.python.org/downloads/\n"
                         "- https://docs.python.org/3/whatsnew/")
    assert findings == FINDINGS
    step = next(s for s in services.runs.recent()[0][0].steps if s["type"] == "research")
    assert step["status"] == "ok" and step["task_id"] == "task-1"
    assert step["context_id"] == "ctx-1"


@pytest.mark.parametrize("mode, phrase", [("asked_only", "Call it only when someone asks"),
                                          ("auto", "time-sensitive")])
async def test_the_description_follows_the_mode(services, scripted, mode, phrase):
    services.settings.set("research.mode", mode, actor="test")
    services.llm = ScriptedLLM("Heh.")
    await run(services, "@naruto_bot hi")
    (tool,) = [t for t in services.llm.calls[0]["tools"]
               if t["function"]["name"] == "research_web"]
    assert phrase in tool["function"]["description"]
    assert "Raphael" in tool["function"]["description"]
    parameters = tool["function"]["parameters"]
    assert set(parameters["properties"]) == {"question", "url", "status_lines"}
    assert parameters["required"] == ["question"]
    assert set(parameters["properties"]["status_lines"]["properties"]) == {"0", "30", "60", "90"}


async def test_the_plan_skill_has_it_and_summaries_dont(services, scripted):
    services.llm = ScriptedLLM("Done.")
    await run(services, "/plan", skill="plan")
    await run(services, "/summary", skill="summarize", message_id=7)
    assert "research_web" in services.llm.tool_names(0)
    assert "research_web" not in services.llm.tool_names(1)


async def test_one_lookup_per_message_across_a_hand_over(services, scripted):
    services.llm = ScriptedLLM([ASK, tool_call("research_web", {"question": "again?"},
                                               call_id="c2")], "Here.")
    await run(services, "@naruto_bot look it up twice")
    first, second = tool_results(services.llm, 1)
    assert first.startswith("[Findings") and second.startswith("Error: Not run: one lookup")
    assert len(scripted.calls) == 1

    services.llm = ScriptedLLM([tool_call("use_skill", {"skill": "plan"})], [ASK],
                               [tool_call("research_web", {"question": "more?"}, call_id="c3")],
                               "Plan's on the board.")
    await run(services, "@naruto_bot plan it and look things up", message_id=7)
    assert len(scripted.calls) == 2  # one in this run too
    assert tool_results(services.llm, 3)[-1].startswith("Error: Not run: one lookup")


@pytest.mark.parametrize("url", [
    "http://localhost:8080/x", "http://192.168.1.10/", "http://10.0.0.1/admin",
    "http://[::1]/", "http://raphael-a2a:9900/", "file:///etc/passwd",
    "https://user:pw@example.com/", "http://printer.local/", "ftp://example.com/",
])
def test_private_or_odd_urls_are_refused(url):
    from naruto.agent.tools.base import ToolError
    with pytest.raises(ToolError):
        check_public_url(url)


def test_public_urls_pass():
    assert check_public_url(" https://docs.python.org/3/whatsnew/ ") == \
        "https://docs.python.org/3/whatsnew/"
    assert check_public_url("http://8.8.8.8/") == "http://8.8.8.8/"
    assert check_public_url("") is None


async def test_a_private_url_isnt_sent(services, scripted):
    services.llm = ScriptedLLM([tool_call("research_web", {"question": "what's here?",
                                                           "url": "http://192.168.0.2/"})], "Hm.")
    await run(services, "@naruto_bot read http://192.168.0.2/")
    assert scripted.calls == []
    assert "private address" in tool_results(services.llm, 1)[0]


async def test_a_lookup_needs_time_left_in_the_run(services, scripted, monkeypatch):
    monkeypatch.setitem(services.settings._values, "agent.deadline_seconds", 30)
    services.llm = ScriptedLLM([ASK], "Can't check that now.")
    await run(services, "@naruto_bot look it up")
    assert scripted.calls == []
    assert "not enough time left" in tool_results(services.llm, 1)[0]

    monkeypatch.setitem(services.settings._values, "agent.deadline_seconds", 60)
    services.llm = ScriptedLLM([ASK], "Here.")
    await run(services, "@naruto_bot look it up", message_id=7)
    (call,) = scripted.calls
    assert 35 < call["timeout"] <= 40  # the time left, less 20 s for the answer


async def test_a_failed_lookup_says_what_couldnt_be_checked(services, scripted):
    scripted.replies = [ResearchError("timeout", "no answer within 120 s", task_id=None,
                                      context_id="ctx-2")]
    services.llm = ScriptedLLM([ASK], "The lookup took too long, sorry!")
    outcome = await run(services, "@naruto_bot look up the python release")
    assert outcome.research_failed and outcome.text == "The lookup took too long, sorry!"
    (result,) = tool_results(services.llm, 1)
    assert result.startswith("Error: the lookup took too long")
    step = next(s for s in services.runs.recent()[0][0].steps if s["type"] == "research")
    assert step["status"] == "timeout" and step["context_id"] == "ctx-2"


async def test_a_question_back_is_passed_on(services, scripted):
    scripted.replies = [ResearchResult("Which country?", input_required=True, task_id="t")]
    services.llm = ScriptedLLM([ASK], "Which country do you mean?")
    await run(services, "@naruto_bot public holidays next month?")
    assert tool_results(services.llm, 1)[0].startswith(
        "Raphael needs more detail before looking this up: Which country?")


async def test_one_group_can_turn_it_off(services, scripted):
    other = -4002
    enabled(services, other)
    services.settings.set_for_chat(other, "research.mode", "off", actor="test")
    services.llm = ScriptedLLM("Heh.")
    await run(services, "@naruto_bot hi")
    await run(services, "@naruto_bot hi", chat_id=other, message_id=7)
    assert "research_web" in services.llm.tool_names(0)
    assert "research_web" not in services.llm.tool_names(1)


def test_shortened_findings_keep_their_links():
    text = "word " * 2000 + "\nSources: https://example.com/end"
    result = format_findings(text, name="Raphael", url="https://example.com/page",
                             max_chars=1000)
    assert len(result) <= 1000
    assert "Sources:\n- https://example.com/end" in result
    assert "Asked to read: https://example.com/page" in result
    assert result.endswith("…[shortened]")
    assert "none given" in format_findings("No links at all.", name="R", url=None,
                                           max_chars=5000)


def test_description_without_a_mode_is_cautious(services):
    assert "only when someone asks" in describe(services.settings)


# ------------------------------------------------------ progress message

class FakeClock:
    """A clock moved by hand: sleepers wake when it passes their time."""

    def __init__(self):
        self.now = 0.0
        self.sleepers: list[tuple[float, asyncio.Future]] = []

    def time(self):
        return self.now

    async def sleep(self, seconds):
        future = asyncio.get_running_loop().create_future()
        entry = (self.now + max(seconds, 0), future)
        self.sleepers.append(entry)
        try:
            await future
        finally:
            self.sleepers.remove(entry)

    async def advance(self, seconds, step=0.5):
        target = self.now + seconds
        while self.now < target:
            self.now = min(target, self.now + step)
            for wake, future in list(self.sleepers):
                if wake <= self.now + 1e-9 and not future.done():
                    future.set_result(None)
            await settle()


async def settle():
    for _ in range(30):
        await asyncio.sleep(0)


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def bot():
    return FakeBot()


@pytest.fixture
def wired(services, bot, clock):
    recorder = Recorder(services)
    services.telegram = bot
    return SimpleNamespace(recorder=recorder,
                           responder=Responder(services, recorder, clock=clock))


async def mention(wired, bot, services, text="@naruto_bot look up the latest python",
                  message_id=6):
    chat = enabled(services)
    msg = message(message_id, text)
    await wired.recorder.on_message(update(msg), context(bot))
    trigger = services.messages.get_live(GROUP_ID, message_id)
    return asyncio.create_task(wired.responder.respond(bot, chat, msg, trigger,
                                                       services.status.bot))


def test_the_timer_wording():
    assert lookup_text(0) == lookup_text(4.9) == LOOKUP_TEXT == "🔎 Let me look that up."
    assert lookup_text(5) == f"{LOOKUP_TEXT}\n5s elapsed"
    assert lookup_text(29.9) == f"{LOOKUP_TEXT}\n25s elapsed"
    assert lookup_text(30).endswith("\n30s elapsed")
    assert lookup_text(118).endswith("\n115s elapsed")
    assert lookup_text(120) == "🔎 Still waiting for the research to come back.\n120s elapsed"


async def test_a_quick_lookup_gets_just_the_acknowledgement(services, scripted, wired, bot,
                                                            clock):
    services.llm = ScriptedLLM([ASK], "3.14.2, believe it! https://www.python.org/downloads/")
    await (await mention(wired, bot, services))
    ack, answer = bot.sent
    assert ack["text"] == LOOKUP_TEXT and ack["disable_notification"] is True
    assert ack["reply_parameters"].message_id == 6
    assert answer["text"].startswith("3.14.2")
    assert bot.edits == [] and bot.deleted == [(GROUP_ID, 901)]
    assert bot.reactions == [(GROUP_ID, 6, ["👀"]), (GROUP_ID, 6, ["👌"])]


async def test_even_an_instant_answer_gets_the_acknowledgement(services, wired, bot, clock):
    configure(services)
    services.research = ScriptedResearch(yields=False)  # the run never waits on the loop
    services.llm = ScriptedLLM([ASK], "Found it!")
    await (await mention(wired, bot, services))
    assert [s["text"] for s in bot.sent] == [LOOKUP_TEXT, "Found it!"]
    assert bot.deleted == [(GROUP_ID, 901)]


async def test_a_slow_lookup_shows_a_timer_on_the_same_message(services, wired, bot, clock):
    configure(services)
    gate = asyncio.Event()
    services.research = ScriptedResearch(gate=gate)
    lines = {"0": "👨‍🍳 Looking up *Python* now.", "30": "🥷 Still on the case.",
             "60": "🍜 Still waiting for that noodle timer.", "90": "🕰️ Patience training again."}
    question, url = "What is the latest Python?", "https://www.python.org/"
    call = tool_call("research_web", {"question": question, "url": url, "status_lines": lines})
    services.llm = ScriptedLLM([call], "Found it! https://www.python.org/downloads/")
    task = await mention(wired, bot, services)
    await settle()
    assert [s["text"] for s in bot.sent] == [lines["0"]]
    assert bot.sent[0]["parse_mode"] is None
    await clock.advance(125)
    assert len(bot.edits) == 25
    for elapsed, edit in zip(range(5, 126, 5), bot.edits, strict=True):
        expected = (lines[str(elapsed // 30 * 30)] if elapsed < 120
                    else "🔎 Still waiting for the research to come back.")
        assert edit["text"] == f"{expected}\n{elapsed}s elapsed"
        entity, = edit["entities"]
        assert entity.type == "italic"
        encoded = edit["text"].encode("utf-16-le")
        assert encoded[2*entity.offset:2*(entity.offset + entity.length)].decode("utf-16-le") == (
            f"{elapsed}s elapsed")
        assert edit["message_id"] == 901
    request, = services.research.calls
    assert (request["question"], request["url"]) == (question, url)

    gate.set()
    await task
    edits = len(bot.edits)
    await clock.advance(30)
    assert len(bot.edits) == edits  # stopped with the lookup
    assert bot.sent[-1]["text"].startswith("Found it!") and bot.deleted == [(GROUP_ID, 901)]
    assert bot.reactions == [(GROUP_ID, 6, ["👀"]), (GROUP_ID, 6, ["👌"])]


@pytest.mark.parametrize("raw", [
    "wrong type", {"0": "🥷 Patience training!", "30": "🍜 One noodle at a time."},
    {"0": "Checking. 🔎🥷", "30": []}, {"0": "Checking without emoji"},
    {"0": "🔎 Checking" + "a" * 120}, {"0": "🔎 Checking\nseveral lines"},
])
async def test_bad_status_copy_does_not_block_research(raw, services, wired, bot, clock):
    configure(services)
    gate = asyncio.Event()
    services.research = ScriptedResearch(gate=gate)
    call = tool_call("research_web", {"question": "Latest Python?", "status_lines": raw})
    services.llm = ScriptedLLM([call], "Found it!")
    task = await mention(wired, bot, services)
    await settle()
    assert bot.sent[0]["text"] == LOOKUP_TEXT
    await clock.advance(30)
    expected = "🍜 One noodle at a time." if isinstance(raw, dict) and raw.get("30") else None
    assert bot.edits[-1]["text"] == (f"{expected}\n30s elapsed" if expected else lookup_text(30))
    gate.set()
    await task
    assert len(services.research.calls) == 1 and bot.sent[-1]["text"] == "Found it!"


async def test_edits_telegram_refuses_are_skipped(services, wired, bot, clock):
    configure(services)
    gate = asyncio.Event()
    services.research = ScriptedResearch(gate=gate)
    services.llm = ScriptedLLM([ASK], "Found it!")
    task = await mention(wired, bot, services)
    await settle()
    bot.fail_edit = True
    await clock.advance(12)  # the 5 s and 10 s edits fail
    bot.fail_edit = False
    await clock.advance(5)
    assert [e["text"] for e in bot.edits] == [lookup_text(15)]  # not the missed ones
    gate.set()
    await task
    assert bot.sent[-1]["text"] == "Found it!"


async def test_the_lookup_reuses_a_placeholder_already_there(services, wired, bot, clock):
    configure(services)
    services.settings.set("behaviour.progress_after_seconds", 1, actor="test")
    services.research = ScriptedResearch()
    started = asyncio.Event()

    class GatedLLM(ScriptedLLM):
        async def chat(self, messages, **kwargs):
            if len(self.calls) == 0:
                await started.wait()
            return await super().chat(messages, **kwargs)

    services.llm = GatedLLM([ASK], "Board's updated.")
    chat = enabled(services)
    msg = message(6, "/plan")
    await wired.recorder.on_message(update(msg), context(bot))
    task = asyncio.create_task(wired.responder.respond(
        bot, chat, msg, services.messages.get_live(GROUP_ID, 6), services.status.bot,
        skill="plan", force_reply=True))
    await settle()
    await clock.advance(2)
    assert [s["text"] for s in bot.sent] == ["🗓 Pulling the plan together…"]
    started.set()
    await task
    assert [s["text"] for s in bot.sent] == ["🗓 Pulling the plan together…",
                                             "Board's updated."]
    assert bot.edits[0] == {"chat_id": GROUP_ID, "message_id": 901, "text": LOOKUP_TEXT}
    assert bot.deleted == [(GROUP_ID, 901)]


async def test_a_result_during_an_edit_waits_for_it(services, wired, bot, clock, monkeypatch):
    configure(services)
    gate = asyncio.Event()
    services.research = ScriptedResearch(gate=gate)
    services.llm = ScriptedLLM([ASK], "Found it!")
    editing, release = asyncio.Event(), asyncio.Event()
    edit = bot.edit_message_text

    async def slow_edit(**kwargs):
        editing.set()
        await release.wait()
        return await edit(**kwargs)

    monkeypatch.setattr(bot, "edit_message_text", slow_edit)
    task = await mention(wired, bot, services)
    await settle()
    await clock.advance(5)
    assert editing.is_set()
    gate.set()  # the result arrives while the 5 s edit is under way
    await settle()
    assert len(services.llm.calls) == 1 and bot.sent[-1]["text"] == LOOKUP_TEXT
    release.set()
    await task
    assert [e["text"] for e in bot.edits] == [lookup_text(5)]
    assert bot.sent[-1]["text"] == "Found it!"


async def test_a_lookup_that_fails_turns_the_placeholder_into_the_answer(services, wired, bot,
                                                                        clock):
    configure(services)
    gate = asyncio.Event()
    services.research = ScriptedResearch(ResearchError("timeout", "no answer within 120 s"),
                                         gate=gate)
    services.llm = ScriptedLLM([ASK], "The lookup took too long, sorry!")
    task = await mention(wired, bot, services)
    await settle()
    await clock.advance(10)
    gate.set()
    await task
    assert [s["text"] for s in bot.sent] == [LOOKUP_TEXT]  # nothing new posted
    assert bot.edits[-1] == {"chat_id": GROUP_ID, "message_id": 901,
                             "text": "The lookup took too long, sorry!", "parse_mode": "Markdown"}
    assert bot.deleted == []
    assert services.runs.recent()[0][0].reply_message_ids == [901]
    assert bot.reactions[-1] == (GROUP_ID, 6, ["👌"])
    edits = len(bot.edits)
    await clock.advance(20)
    assert len(bot.edits) == edits


async def test_a_cancelled_turn_stops_the_timer(services, wired, bot, clock):
    configure(services)
    services.research = ScriptedResearch(gate=asyncio.Event())  # never answers
    services.llm = ScriptedLLM([ASK], "never")
    task = await mention(wired, bot, services)
    await settle()
    await clock.advance(6)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    edits = len(bot.edits)
    await clock.advance(30)
    assert len(bot.edits) == edits == 1


# --------------------------------------------------------- link previews

@pytest.mark.parametrize("text, url", [
    ("See https://www.python.org/downloads/.", "https://www.python.org/downloads/"),
    ("[Python](https://www.python.org/downloads/) and https://b.example/",
     "https://www.python.org/downloads/"),
    ("(https://en.wikipedia.org/wiki/Apple_(fruit))", "https://en.wikipedia.org/wiki/Apple_(fruit)"),
    ("Read *https://example.com/a_b*!", "https://example.com/a_b"),
    ("no links here", None),
])
def test_the_first_link_is_found_without_its_punctuation(text, url):
    assert first_url(text) == url


def test_link_preview_options_follow_the_setting():
    small = link_preview("small", "Found it: https://www.python.org/downloads/")
    assert small.url == "https://www.python.org/downloads/" and small.prefer_small_media
    assert link_preview("small", "no links") is None
    assert link_preview("normal", "https://www.python.org/") is None
    assert link_preview("off", "https://www.python.org/").is_disabled


async def test_an_answer_with_a_link_gets_a_small_preview(services, wired, bot, clock):
    configure(services)
    services.research = ScriptedResearch()
    services.llm = ScriptedLLM([ASK], "Python 3.15.2: https://www.python.org/downloads/")
    await (await mention(wired, bot, services))
    options = bot.sent[-1]["link_preview_options"]
    assert options.url == "https://www.python.org/downloads/" and options.prefer_small_media
    assert bot.sent[0]["text"] == LOOKUP_TEXT and bot.sent[0]["link_preview_options"] is None

    services.settings.set_for_chat(GROUP_ID, "behaviour.link_preview", "off", actor="test")
    services.llm = ScriptedLLM([ASK], "Again: https://www.python.org/downloads/")
    await (await mention(wired, bot, services, message_id=7))
    assert bot.sent[-1]["link_preview_options"].is_disabled


async def test_a_failed_lookup_shown_in_the_placeholder_keeps_the_preview_setting(
        services, wired, bot, clock):
    configure(services)
    services.research = ScriptedResearch(ResearchError("failed", "no answer"))
    services.llm = ScriptedLLM([ASK], "Couldn't check; try https://www.python.org/downloads/")
    await (await mention(wired, bot, services))
    assert bot.edits[-1]["link_preview_options"].prefer_small_media


@pytest.mark.parametrize("text, expected", [
    ("Python 3.15.2 is out: https://www.python.org/downloads/.",
     "Python 3.15.2 is out: [Source](https://www.python.org/downloads/)."),
    ("Sources:\nhttps://a.example/x\nhttps://b.example/y\nhttps://a.example/x",
     "Sources:\n[Source 1](https://a.example/x)\n[Source 2](https://b.example/y)\n"
     "[Source 1](https://a.example/x)"),
    ("Already [python.org](https://www.python.org/) and https://b.example/",
     "Already [python.org](https://www.python.org/) and [Source](https://b.example/)"),
    ("Apples (https://en.wikipedia.org/wiki/Apple_(fruit)) taste good",
     "Apples ([Source](https://en.wikipedia.org/wiki/Apple_%28fruit%29)) taste good"),
    ("no links", "no links"),
])
def test_written_out_links_become_source_links(text, expected):
    assert source_links(text) == expected


async def test_source_links_replace_previews_and_survive_a_markdown_failure(
        services, wired, bot, clock):
    configure(services)
    services.settings.set("behaviour.link_preview", "source_links", actor="test")
    services.research = ScriptedResearch()
    services.llm = ScriptedLLM([ASK], "Python 3.15.2: https://www.python.org/downloads/")
    await (await mention(wired, bot, services))
    assert bot.sent[-1]["text"] == "Python 3.15.2: [Source](https://www.python.org/downloads/)"
    assert bot.sent[-1]["parse_mode"] == "Markdown"
    assert bot.sent[-1]["link_preview_options"].is_disabled

    bot.fail_markdown = True  # the plain-text fallback keeps the link written out
    services.llm = ScriptedLLM([ASK], "Again: https://www.python.org/downloads/")
    await (await mention(wired, bot, services, message_id=7))
    assert bot.sent[-1]["text"] == "Again: https://www.python.org/downloads/"
    assert bot.sent[-1]["parse_mode"] is None
    assert bot.sent[-1]["link_preview_options"].is_disabled


async def test_source_links_in_an_answer_shown_in_the_placeholder(services, wired, bot, clock):
    configure(services)
    services.settings.set("behaviour.link_preview", "source_links", actor="test")
    services.research = ScriptedResearch(ResearchError("failed", "no answer"))
    services.llm = ScriptedLLM([ASK], "Couldn't check; try https://www.python.org/downloads/")
    await (await mention(wired, bot, services))
    assert bot.edits[-1]["text"] == "Couldn't check; try [Source](https://www.python.org/downloads/)"
    assert bot.edits[-1]["link_preview_options"].is_disabled
