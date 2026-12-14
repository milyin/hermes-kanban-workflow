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
    "Put the supplied attribution on its own line in the body, before Verification in a PR. "
    "Use the supplied full model ID and effort, including auto or unknown, unless the runtime reports "
    "different values for this turn. Preserve other authors' text and signatures. Sign your additions "
    "and keep one copy of your signature when editing."
)


def signing_instructions(profile, model, effort=None):
    return f"{SIGNING_POLICY}\n\n{signature_line(profile, model, effort)}"
