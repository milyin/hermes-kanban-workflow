"""Render workflow-generated Kanban comments without clickable links."""

import re


_DESTINATION = r"(?:[^\s<>()]|\([^\s<>()]*\))+"
_MARKDOWN_TARGET = rf"(?:<[^<>\n]*>|{_DESTINATION})"
_MARKDOWN_TITLE = r"""(?:[ \t]+(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\)))?"""
_MARKDOWN_LINK = re.compile(
    rf"!?\[((?:[^\[\]\n\\]|\\.|\[[^\[\]\n]*\])*)\]\(\s*{_MARKDOWN_TARGET}?{_MARKDOWN_TITLE}\s*\)"
)
_REFERENCE_DEFINITION = re.compile(
    rf"^ {{0,3}}\[[^\]\n]+\]:[ \t]*{_MARKDOWN_TARGET}{_MARKDOWN_TITLE}[ \t]*$", re.MULTILINE
)
_AUTOLINK = re.compile(r"<([a-z][a-z0-9+.-]*:[^<>\s]+|[^<>\s@]+@[^<>\s@]+)>", re.I)
_BARE_URL = re.compile(rf"(?:https?://|\b(?:[a-z][a-z0-9+.-]*://|mailto:|www\.)){_DESTINATION}", re.I)
_GITHUB_SOURCE = re.compile(
    r"https?://github\.com/[\w.-]+/[\w.-]+/(pull|issues)/([1-9][0-9]*)(?:[/?#].*)?", re.I
)


def _source_label(target):
    if source := _GITHUB_SOURCE.fullmatch(target):
        kind = "PR" if source[1].lower() == "pull" else "Issue"
        return f"{kind} #{source[2]}"
    return "linked source"


def _bare_label(match):
    text = match[0]
    target = text.rstrip(".,;:!?]}`'\"")
    return _source_label(target) + text[len(target):]


def plain_comment(message):
    """Keep Markdown labels and describe unlabeled URLs in plain text."""
    message = _REFERENCE_DEFINITION.sub("", message)
    message = _MARKDOWN_LINK.sub(lambda match: match[1] or "linked source", message)
    message = _AUTOLINK.sub(lambda match: _source_label(match[1]), message)
    return _BARE_URL.sub(_bare_label, message)
