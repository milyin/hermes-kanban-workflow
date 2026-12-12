"""Supply publication attribution to Hermes profiles and their workers."""

import os
import socket


def model_id(value):
    if isinstance(value, str) and len((value := value.strip()).splitlines()) == 1:
        return value
    return None


def signature_line(profile, model):
    installation = os.environ.get("HERMES_INSTALLATION_NAME", "").strip() or socket.gethostname()
    return f"— Hermes · Host: {installation} · Profile: {profile} · Model: {model_id(model) or 'unknown'}"


def signing_instructions(profile, model):
    return (
        "Sign every GitHub issue, pull request, comment (including inline comments), and review you publish. "
        "Put the following attribution on its own line in the body, even when using a body file or an API.\n\n"
        f"{signature_line(profile, model)}\n\n"
        "Use the actual model ID if the session exposes a different one. Keep auto or unknown if the runtime "
        "does not identify the model. For pull requests with a Verification section, put the attribution "
        "before that section so it stays separate from test evidence. When editing existing text, preserve "
        "other authors' wording and signatures and sign your own additions. Keep one copy of your signature "
        "when revising your own text."
    )
