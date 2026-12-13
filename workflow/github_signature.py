"""Supply publication attribution to Hermes profiles and their workers."""

import os
import socket


INSTALLATION_NAME_ENV = "HERMES_INSTALLATION_NAME"


def model_id(value):
    if isinstance(value, str) and len((value := value.strip()).splitlines()) == 1:
        return value
    return None


def signature_line(profile, model, effort=None):
    installation = os.environ.get(INSTALLATION_NAME_ENV, "").strip() or socket.gethostname()
    model = model_id(model) or "unknown"
    effort = model_id(effort)
    if effort:
        model += ", " + ("xHigh" if effort.lower() == "xhigh" else effort)
    return f"— Hermes · Host: {installation} · Profile: {profile} · Model: {model}"


SIGNING_POLICY = (
    "Sign every GitHub issue, pull request, comment (including inline comments), and review you publish. "
    "Put the supplied attribution on its own line in the body, even when using a body file or an API. "
    "Use the full model ID and reasoning effort supplied for the current turn. Keep auto or unknown if "
    "the runtime does not identify the model. Update either value only if the runtime reports a different "
    "model ID or effort for this turn. For pull requests with a Verification section, put the attribution "
    "before that section so it stays separate from test evidence. When editing existing text, preserve "
    "other authors' wording and signatures and sign your own additions. Keep one copy of your signature "
    "when revising your own text."
)


def signing_instructions(profile, model, effort=None):
    return f"{SIGNING_POLICY}\n\n{signature_line(profile, model, effort)}"
