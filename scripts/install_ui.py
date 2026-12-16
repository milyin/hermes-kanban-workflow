"""Terminal input and output for the guided installer."""
# Copyright (c) 2026

import os
import sys
import unicodedata


def _console(stream):
    if not stream.isatty() or os.environ.get("TERM", "dumb") == "dumb" or "NO_COLOR" in os.environ:
        return None
    try:
        from rich.console import Console
    except ImportError:
        # Early setup runs before the workflow Python dependencies are available.
        return None
    return Console(file=stream, markup=False, highlight=False, emoji=False, soft_wrap=True)


def _display(message, stream):
    text = str(message)
    if stream.encoding:
        return text.encode(stream.encoding, errors="replace").decode(stream.encoding)
    return text


def write(message="", *, stream=None, style=None, flush=False):
    stream = sys.stdout if stream is None else stream
    text = _display(message, stream)
    console = _console(stream) if style else None
    if console is None:
        print(text, file=stream, flush=flush)
    else:
        console.print(text, style=style)


def section(title):
    write(f"\n{title}", style="bold cyan")


def error(message):
    write(message, stream=sys.stderr, style="bold red", flush=True)


def progress(message):
    write(message, stream=sys.stderr, flush=True)


def ask(label, default="", validate=str, *, strip=True):
    prompt = f"{label} [{default}]: " if default else f"{label}: "
    console = _console(sys.stdout)
    while True:
        try:
            display = _display(prompt, sys.stdout)
            if console is None:
                answer = input(display)
            else:
                console.print(display, style="bold yellow", end="")
                answer = input()
            # Some terminals use surrogateescape instead of rejecting undecodable bytes.
            answer.encode("utf-8")
        except UnicodeError:
            error(f"Could not read the answer for {label}. Retype it using a UTF-8 terminal.")
            continue
        value = answer.strip() if strip else answer
        if any(unicodedata.category(char) == "Cc" for char in value):
            error("Remove control characters from the answer and try again.")
            continue
        try:
            return validate(value or str(default))
        except ValueError as exc:
            error(exc)


def choose(label, choices, *, default="", aliases=None):
    def validate(value):
        value = value.casefold()
        if aliases:
            value = aliases.get(value, value)
        if value not in choices:
            raise ValueError(f"Enter one of these choices ({', '.join(choices)}).")
        return value

    return ask(f"{label} ({'/'.join(choices)})", default, validate)


def confirm(label, *, default=False):
    return choose(label, ("yes", "no"), default="yes" if default else "no",
                  aliases={"y": "yes", "n": "no"}) == "yes"
