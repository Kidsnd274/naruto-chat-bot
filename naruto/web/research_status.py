"""Settings → Research: whether lookups can run, and a live connection check
that does what a lookup does first (certificate, token, identity) without
sending a task."""

from dataclasses import dataclass

from fastapi import APIRouter, Depends, Request

from naruto.research import TOKEN_ENV, ResearchError
from naruto.services import Services
from naruto.tls import CertificateError, describe
from naruto.web.auth import require_admin

router = APIRouter(dependencies=[Depends(require_admin)])

HINTS = {
    "unauthorized": f"The token wasn't accepted. {TOKEN_ENV} in the bot's .env must match the "
                    "naruto entry of A2A_PEER_TOKENS on Hermes. After editing .env, recreate the "
                    "bot's container (docker compose up -d); a restart doesn't re-read it.",
    "rejected": "The researcher refused this peer: add naruto to A2A_TRUSTED_PEERS on Hermes.",
    "misidentified": "Something else answers at this endpoint. Check the endpoint, Expected "
                     "profile and Expected agent name.",
    "busy": "The researcher is limiting requests right now. Try again in a minute.",
    "unavailable": "Check the endpoint address, and that Hermes and its HTTPS proxy are running.",
    "failed": "The endpoint answered in an unexpected way. Check that it is a Hermes A2A "
              "listener.",
}


@dataclass
class Line:
    label: str
    value: str
    ok: bool | None = None  # None: neutral


def status(services: Services) -> dict:
    """What decides whether research_web is offered, from settings and the
    environment only; no network."""
    settings = services.settings
    client = services.research
    mode = settings["research.mode"]
    overrides = settings.overrides_of("research.mode")
    on_groups = sorted(chat for chat, value in overrides.items() if value != "off")
    off_groups = sorted(chat for chat, value in overrides.items() if value == "off")
    endpoint = (settings["research.endpoint"] or "").strip()
    has_token = bool(getattr(client, "has_token", False))
    pem = settings["research.ca_certificate"]
    try:
        certificate = describe(pem) if pem else (
            "none: the usual public certificate authorities" if endpoint.startswith("https://")
            else "not needed")
    except CertificateError:
        certificate = "unreadable; upload it again"

    if mode == "off":
        mode_text = "off for all groups"
        if on_groups:
            mode_text += f", except {len(on_groups)} turned on in their own settings"
    else:
        mode_text = f"{mode} for all groups"
        if off_groups:
            mode_text += f", except {len(off_groups)} turned off in their own settings"
    lines = [
        Line("Mode", mode_text, ok=(mode != "off" or bool(on_groups))),
        Line("Endpoint", endpoint or "not set", ok=endpoint.startswith(("http://", "https://"))),
        Line("Token", f"{TOKEN_ENV} is set" if has_token else
             f"{TOKEN_ENV} isn't set in the bot's .env (read at startup)", ok=has_token),
        Line("CA certificate", certificate),
    ]
    problems = [line.label for line in lines if line.ok is False]
    if not problems:
        summary = "Lookups can run. Check the connection to make sure the researcher answers."
    elif problems == ["Mode"]:
        summary = "Everything is set up, but research is off everywhere."
    else:
        summary = "No lookups until these are fixed: " + ", ".join(problems).lower() + "."
    return {"lines": lines, "summary": summary, "ready": not problems,
            "can_check": client is not None and hasattr(client, "check")}


@router.post("/research/check")
async def check_connection(request: Request):
    services: Services = request.app.state.services
    client = services.research
    name = services.settings["research.expected_name"] or "the researcher"
    result: dict
    if client is None or not hasattr(client, "check"):
        result = {"ok": False, "text": "No research client is running in this process."}
    else:
        try:
            seconds = await client.check()
        except ResearchError as exc:
            result = {"ok": False, "text": f"{exc.reason}: {exc.detail}",
                      "hint": HINTS.get(exc.reason, "")}
        else:
            result = {"ok": True, "text": (
                f"Connected to {name} (profile {services.settings['research.expected_profile']}) "
                f"in {seconds * 1000:.0f} ms. The certificate, token and identity checks passed.")}
    return request.app.state.templates.TemplateResponse(
        request, "_research_check.html", {"result": result})
