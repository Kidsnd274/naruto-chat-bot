"""Public web research delegated to Raphael, a Hermes agent, over A2A
(plans/HERMES_RESEARCH_PLAN.md).

Naruto owns the conversation; the researcher gets one self-contained public
question (and maybe a public URL) per lookup and answers with findings and
source links. This module is the transport: it builds the A2A v1 JSON-RPC
request, checks that the endpoint really is the expected profile, and turns
the task into text. The research_web tool (naruto/agent/tools/research.py)
decides when a lookup may run and what the model sees.

The bearer token comes from HERMES_RESEARCH_TOKEN and is only read here: it
isn't a setting, so it stays out of settings history, traces, prompts and lab
exports. An https endpoint with a private certificate is trusted through the
CA certificate setting (naruto/tls.py), for this connection only. Tests and
the prompt lab use their own ResearchClient instead.
"""

import asyncio
from dataclasses import dataclass
import logging
import os
import ssl
import time
from typing import Any, Mapping, Protocol
import uuid

import httpx

from naruto.tls import CertificateError, ca_context

logger = logging.getLogger(__name__)

TOKEN_ENV = "HERMES_RESEARCH_TOKEN"
A2A_VERSION = "1.0"
CARD_PATH = "/.well-known/agent-card.json"
HEALTH_PATH = "/health"
IDENTITY_TTL_SECONDS = 600  # recheck the agent's identity this often
CHECK_TIMEOUT_SECONDS = 5  # for the Agent Card and /health
POLL_SECONDS = 2  # GetTask interval for a task that isn't finished yet
ERROR_DETAIL_CHARS = 300

# What Naruto asks for. The researcher answers in plain text; Hermes turns a
# reply that starts with [INPUT_REQUIRED] into the input-required state.
REQUEST_TEXT = (
    "Research this question with public web sources:\n{question}\n"
    "{page}"
    "Reply in plain text with concise findings (at most about 200 words). Then write a line "
    "\"Sources:\" and the URL of every source you used, one per line. Say which findings come "
    "from a page you opened and which only from a search result preview. If the question can't "
    "be researched without more detail, start your reply with [INPUT_REQUIRED] and ask one "
    "short question instead."
)
PAGE_TEXT = "Read this public page for it: {url}\n"

# Unfinished A2A task states, normalized (v1.0 TASK_STATE_INPUT_REQUIRED and
# v0.3 input-required both become "input-required").
PENDING_STATES = {"submitted", "working", "unspecified", ""}

# Hermes' JSON-RPC error codes for refused peers.
_RPC_REASONS = {-32050: "unauthorized", -32051: "busy", -32052: "rejected"}


class ResearchError(Exception):
    """A lookup that produced no findings. ``reason`` is one of:
    unavailable, unauthorized, rejected, busy, misidentified, timeout, failed."""

    def __init__(self, reason: str, detail: str, *, task_id: str | None = None,
                 context_id: str | None = None):
        super().__init__(detail)
        self.reason = reason
        self.detail = detail
        self.task_id = task_id
        self.context_id = context_id


@dataclass
class ResearchResult:
    text: str  # the findings, or the researcher's question when input_required
    input_required: bool = False
    task_id: str | None = None
    context_id: str | None = None


class ResearchClient(Protocol):
    """Where research_web sends a lookup. Injected as Services.research."""

    @property
    def name(self) -> str:
        """The researcher's name, as the model sees it."""

    def ready(self) -> bool:
        """Configured well enough to try a lookup."""

    async def research(self, question: str, url: str | None, *,
                       timeout: float) -> ResearchResult:
        """One lookup, within ``timeout`` seconds. Raises ResearchError."""


def request_text(question: str, url: str | None) -> str:
    return REQUEST_TEXT.format(question=question.strip(),
                               page=PAGE_TEXT.format(url=url) if url else "")


def send_message_payload(text: str, *, message_id: str, context_id: str) -> dict:
    """An A2A v1.0 SendMessage request with one text part."""
    return {
        "jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": "SendMessage",
        "params": {
            "message": {"role": "ROLE_USER", "messageId": message_id, "contextId": context_id,
                        "parts": [{"text": text, "mediaType": "text/plain"}]},
            "configuration": {"acceptedOutputModes": ["text/plain"]},
        },
    }


def get_task_payload(task_id: str) -> dict:
    return {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": "GetTask",
            "params": {"id": task_id}}


def task_state(task: dict) -> str:
    raw = str((task.get("status") or {}).get("state") or "")
    return raw.lower().removeprefix("task_state_").replace("_", "-")


def parts_text(parts: Any) -> str:
    """The text of A2A parts: text parts (v1.0, v0.3), file parts by URL."""
    chunks = []
    for part in parts if isinstance(parts, list) else []:
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("text"), str):
            chunks.append(part["text"])
        elif isinstance(part.get("url"), str):
            chunks.append(part["url"])
    return "\n".join(chunk for chunk in chunks if chunk.strip()).strip()


def message_text(message: Any) -> str:
    return parts_text(message.get("parts")) if isinstance(message, dict) else ""


def artifacts_text(task: dict) -> str:
    texts = [parts_text(a.get("parts")) for a in task.get("artifacts") or []
             if isinstance(a, dict)]
    return "\n\n".join(t for t in texts if t)


def _short(text: str) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= ERROR_DETAIL_CHARS else text[:ERROR_DETAIL_CHARS - 1] + "…"


class A2AResearchClient:
    """The researcher behind one A2A listener (Settings → Research). The
    root of the listener must report the expected profile and name, or no
    lookup is sent."""

    def __init__(self, settings, token: str, *,
                 transport: httpx.AsyncBaseTransport | None = None):
        self._settings = settings
        self._token = token
        self._transport = transport  # tests pass httpx.MockTransport
        self._verified: tuple[tuple[str, str, str], float] | None = None
        self._tls: tuple[str, ssl.SSLContext] | None = None  # (CA PEM, its context)

    def __repr__(self) -> str:  # never the token
        return f"A2AResearchClient(endpoint={self.endpoint!r})"

    @property
    def endpoint(self) -> str:
        return (self._settings["research.endpoint"] or "").strip().rstrip("/")

    @property
    def name(self) -> str:
        return self._settings["research.expected_name"] or "the researcher"

    @property
    def has_token(self) -> bool:
        return bool(self._token)

    def ready(self) -> bool:
        return bool(self._token and self.endpoint.startswith(("http://", "https://")))

    async def check(self) -> float:
        """Check the endpoint now (Settings → Research → Check connection),
        without the cached result: reachable, certificate trusted, token
        accepted, and the expected agent and profile at the root. Returns
        the seconds it took; raises ResearchError. Sends no task."""
        if not self.endpoint.startswith(("http://", "https://")):
            raise ResearchError("unavailable", "no endpoint is set")
        if not self._token:
            raise ResearchError("unauthorized", f"{TOKEN_ENV} isn't set in the bot's environment")
        start = time.monotonic()
        self._verified = None
        async with httpx.AsyncClient(transport=self._transport, verify=self._trust(),
                                     timeout=httpx.Timeout(CHECK_TIMEOUT_SECONDS + 5, connect=5),
                                     follow_redirects=False) as http:
            await self._verify(http, self.endpoint)
        return time.monotonic() - start

    async def research(self, question: str, url: str | None, *,
                       timeout: float) -> ResearchResult:
        if not self.ready():
            raise ResearchError("unavailable", f"no endpoint or {TOKEN_ENV} configured")
        endpoint = self.endpoint
        verify = self._trust()
        message_id, context_id = uuid.uuid4().hex, uuid.uuid4().hex
        task_id: str | None = None
        try:
            async with asyncio.timeout(timeout):
                async with httpx.AsyncClient(transport=self._transport, verify=verify,
                                             timeout=httpx.Timeout(timeout + 5, connect=5),
                                             follow_redirects=False) as http:
                    await self._verify(http, endpoint)
                    payload = send_message_payload(request_text(question, url),
                                                   message_id=message_id, context_id=context_id)
                    reply = self._unwrap(await self._rpc(http, endpoint, payload))
                    if "status" not in reply:  # a Message: answered directly
                        return self._result(message_text(reply), task_id, context_id)
                    task_id = str(reply.get("id") or "") or None
                    while task_state(reply) in PENDING_STATES:
                        if task_id is None:
                            raise ResearchError("failed", "an unfinished task without an ID",
                                                context_id=context_id)
                        await asyncio.sleep(POLL_SECONDS)
                        reply = self._unwrap(await self._rpc(http, endpoint,
                                                             get_task_payload(task_id)))
                    return self._finished(reply, task_id, context_id)
        except TimeoutError:
            # Raphael may still be working; it isn't asked again.
            raise ResearchError("timeout", f"no answer within {timeout:.0f} s",
                                task_id=task_id, context_id=context_id) from None
        except ResearchError as exc:
            exc.task_id = exc.task_id or task_id
            exc.context_id = exc.context_id or context_id
            raise

    def _trust(self) -> ssl.SSLContext | bool:
        """The CAs this connection trusts: the uploaded CA certificate, or
        the usual public ones when there is none."""
        pem = (self._settings["research.ca_certificate"] or "").strip()
        if not pem:
            return True
        if self._tls is None or self._tls[0] != pem:
            try:
                self._tls = (pem, ca_context(pem))
            except CertificateError as exc:
                raise ResearchError("unavailable", f"the CA certificate setting: {exc}") from None
        return self._tls[1]

    # ------------------------------------------------------------ identity

    async def _verify(self, http: httpx.AsyncClient, endpoint: str) -> None:
        """The Agent Card and the authenticated served-agent list must name
        the expected agent, and the root must route to the expected profile."""
        profile = self._settings["research.expected_profile"]
        name = self._settings["research.expected_name"]
        key = (endpoint, profile, name)
        if (self._verified is not None and self._verified[0] == key
                and time.monotonic() - self._verified[1] < IDENTITY_TTL_SECONDS):
            return
        self._verified = None
        card = await self._get(http, endpoint + CARD_PATH, auth=False)
        if card.get("name") != name:
            raise ResearchError("misidentified",
                                f"the Agent Card names {card.get('name')!r}, not {name!r}")
        health = await self._get(http, endpoint + HEALTH_PATH, auth=True)
        agents = health.get("served_agents")
        if not isinstance(agents, list):
            raise ResearchError("unauthorized", "/health didn't list the served agents: the "
                                                "token wasn't accepted")
        root = next((a for a in agents if isinstance(a, dict) and a.get("slug") == "default"),
                    None)
        if root is None:
            raise ResearchError("misidentified", "/health lists no root agent")
        if root.get("profile") != profile or root.get("name") != name:
            raise ResearchError("misidentified",
                                f"the root serves {root.get('name')!r} (profile "
                                f"{root.get('profile')!r}), not {name!r} (profile {profile!r})")
        if len(agents) > 1:
            logger.warning("The research endpoint serves %s agents; only the root is used.",
                           len(agents))
        self._verified = (key, time.monotonic())
        logger.info("Research endpoint verified: %s, profile %s.", name, profile)

    # ---------------------------------------------------------------- http

    def _headers(self, auth: bool) -> dict:
        headers = {"Accept": "application/json", "A2A-Version": A2A_VERSION}
        if auth:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    async def _get(self, http: httpx.AsyncClient, url: str, *, auth: bool) -> dict:
        try:
            async with asyncio.timeout(CHECK_TIMEOUT_SECONDS):
                response = await http.get(url, headers=self._headers(auth))
        except (httpx.HTTPError, TimeoutError) as exc:
            raise ResearchError("unavailable", f"{url}: {_failure(exc)}") from None
        self._check_status(response)
        return self._json(response)

    async def _rpc(self, http: httpx.AsyncClient, endpoint: str, payload: dict) -> Any:
        try:
            response = await http.post(endpoint + "/", json=payload, headers=self._headers(True))
        except httpx.TimeoutException:
            raise TimeoutError from None
        except httpx.HTTPError as exc:
            self._verified = None  # check who answers before the next lookup
            raise ResearchError("unavailable", _failure(exc)) from None
        self._check_status(response, rpc=True)
        body = self._json(response)
        error = body.get("error")
        if isinstance(error, dict):
            code = error.get("code")
            raise ResearchError(_RPC_REASONS.get(code, "failed"),
                                f"JSON-RPC error {code}: {_short(str(error.get('message')))}")
        if "result" not in body:
            raise ResearchError("failed", "a JSON-RPC response without a result")
        return body["result"]

    def _check_status(self, response: httpx.Response, *, rpc: bool = False) -> None:
        status = response.status_code
        if status == 200 or (rpc and status < 500 and status not in (401, 403, 429)):
            return  # JSON-RPC errors come with 200 or 400; read the body
        self._verified = None
        reason = {401: "unauthorized", 403: "rejected", 429: "busy"}.get(status, "unavailable")
        raise ResearchError(reason, f"HTTP {status}")

    @staticmethod
    def _json(response: httpx.Response) -> dict:
        try:
            body = response.json()
        except ValueError:
            raise ResearchError("failed", f"HTTP {response.status_code}: not JSON") from None
        if not isinstance(body, dict):
            raise ResearchError("failed", "the response isn't a JSON object")
        return body

    # --------------------------------------------------------------- tasks

    @staticmethod
    def _unwrap(result: Any) -> dict:
        """The Task or Message in a v1.0 response (legacy bare ones pass)."""
        if isinstance(result, dict):
            for key in ("task", "message"):
                if isinstance(result.get(key), dict):
                    return result[key]
            return result
        raise ResearchError("failed", "the result isn't a task or a message")

    def _finished(self, task: dict, task_id: str | None, context_id: str) -> ResearchResult:
        state = task_state(task)
        status_text = message_text((task.get("status") or {}).get("message"))
        if state == "completed":
            return self._result(artifacts_text(task) or status_text, task_id, context_id)
        if state == "input-required":
            question = status_text or artifacts_text(task)
            if not question:
                raise ResearchError("failed", "asked for more detail without a question",
                                    task_id=task_id, context_id=context_id)
            return ResearchResult(question, input_required=True, task_id=task_id,
                                  context_id=context_id)
        detail = f"the task ended {state or 'without a state'}"
        if status_text:
            detail += f": {_short(status_text)}"
        raise ResearchError("failed", detail, task_id=task_id, context_id=context_id)

    @staticmethod
    def _result(text: str, task_id: str | None, context_id: str) -> ResearchResult:
        if not text.strip():
            raise ResearchError("failed", "the answer was empty", task_id=task_id,
                                context_id=context_id)
        return ResearchResult(text.strip(), task_id=task_id, context_id=context_id)


def _failure(exc: Exception) -> str:
    """A connection failure in a few words; a refused certificate says why."""
    message = str(exc)
    marker = "certificate verify failed:"
    if "CERTIFICATE_VERIFY_FAILED" in message:
        why = message.split(marker, 1)[1].split("(_ssl", 1)[0].strip() if marker in message else ""
        return (f"the server's certificate wasn't accepted ({why or 'verify failed'}); check "
                "Settings → Research → CA certificate and that the endpoint address matches "
                "the certificate")
    detail = " ".join(message.split())
    return f"{type(exc).__name__}: {_short(detail)}" if detail else type(exc).__name__


def from_environment(settings, env: Mapping[str, str] | None = None) -> A2AResearchClient:
    """The deployment's research client; HERMES_RESEARCH_TOKEN is read here only."""
    env = os.environ if env is None else env
    return A2AResearchClient(settings, (env.get(TOKEN_ENV) or "").strip())
