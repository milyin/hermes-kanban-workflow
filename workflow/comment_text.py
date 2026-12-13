"""Render workflow-generated Kanban comments without clickable links."""

import re


_DESTINATION = r"(?:[^\s<>()]|\([^\s<>()]*\))+"
_MARKDOWN_TARGET = rf"(?:<[^<>\n]*>|{_DESTINATION})"
_LABEL = r"(?:[^\[\]\\]|\\[^\n]|\[[^\[\]]*\])*"
_LINE_SPACE = r"[ \t]*(?:\r?\n[ \t]*)?"
_MARKDOWN_TITLE = (
    r"""(?:(?:[ \t]+|[ \t]*\r?\n[ \t]*)"""
    r"""(?:"(?:[^"\\]|\\[^\n])*"|'(?:[^'\\]|\\[^\n])*'|\((?:[^()\\]|\\[^\n])*\)))?"""
)
_MARKDOWN_LINK = re.compile(
    rf"!?\[({_LABEL})\]\({_LINE_SPACE}{_MARKDOWN_TARGET}?{_MARKDOWN_TITLE}{_LINE_SPACE}\)"
)
_REFERENCE_DEFINITION = re.compile(
    rf"^ {{0,3}}\[({_LABEL})\]:{_LINE_SPACE}{_MARKDOWN_TARGET}{_MARKDOWN_TITLE}[ \t]*\r?$", re.MULTILINE
)
_REFERENCE_LINK = re.compile(rf"!?\[({_LABEL})\](?:\[({_LABEL})\])?")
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


def _readable_label(label):
    return re.sub(r"[ \t]*\r?\n[ \t]*", " ", label).strip() or "linked source"


def _reference_key(label):
    return " ".join(label.split()).casefold()


def plain_comment(message):
    """Keep Markdown labels and describe unlabeled URLs in plain text."""
    references = set()

    def remove_definition(match):
        references.add(_reference_key(match[1]))
        return ""

    def replace_reference(match):
        if _reference_key(match[2] or match[1]) in references:
            return _readable_label(match[1])
        return match[0]

    message = _REFERENCE_DEFINITION.sub(remove_definition, message)
    message = _MARKDOWN_LINK.sub(lambda match: _readable_label(match[1]), message)
    if references:
        message = _REFERENCE_LINK.sub(replace_reference, message).rstrip("\r\n")
    message = _AUTOLINK.sub(lambda match: _source_label(match[1]), message)
    return _BARE_URL.sub(_bare_label, message)
