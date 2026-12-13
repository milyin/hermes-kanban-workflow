"""Render workflow-generated Kanban comments without clickable links."""

from html.parser import HTMLParser
import re

from markdown_it import MarkdownIt


_MARKDOWN = MarkdownIt("commonmark")
_DESTINATION = r"(?:[^\s<>()]|\([^\s<>()]*\))+"
_BARE_URL = re.compile(rf"(?:https?://|\b(?:[a-z][a-z0-9+.-]*://|mailto:|www\.)){_DESTINATION}", re.I)
_GITHUB_SOURCE = re.compile(
    r"https?://github\.com/[\w.-]+/[\w.-]+/(pull|issues)/([1-9][0-9]*)(?:[/?#].*)?", re.I
)
_MARKUP = re.compile(r"[\[\]<>\\&]")


def _source_label(target):
    if source := _GITHUB_SOURCE.fullmatch(target or ""):
        kind = "PR" if source[1].lower() == "pull" else "Issue"
        return f"{kind} #{source[2]}"
    return "linked source"


def _bare_label(match):
    text = match[0]
    target = text.rstrip(".,;:!?]}`'\"")
    return _source_label(target) + text[len(target):]


def _html_text(content):
    class TextParser(HTMLParser):
        def handle_data(self, data):
            parts.append(data)

    parts = []
    parser = TextParser()
    parser.feed(content)
    parser.close()
    return "".join(parts)


def _inline_text(tokens):
    parts = []
    links = []
    for token in tokens:
        if token.type == "link_open":
            links.append((token, len(parts)))
        elif token.type == "link_close":
            link, label_start = links.pop()
            label = " ".join("".join(parts[label_start:]).split())
            if link.markup == "autolink" or not label:
                label = _source_label(link.attrGet("href"))
            parts[label_start:] = [label]
        elif token.type == "image":
            parts.append(_inline_text(token.children or []) or _source_label(token.attrGet("src")))
        elif token.type in {"softbreak", "hardbreak"}:
            parts.append("\n")
        elif token.type in {"text", "code_inline"}:
            parts.append(token.content)
    return "".join(parts)


def plain_comment(message):
    """Use CommonMark to resolve links and keep their visible text."""
    env = {}
    blocks = _MARKDOWN.parse(message, env)
    has_markup = any(
        block.type == "html_block" or any(
            child.type in {"link_open", "image", "html_inline"} for child in block.children or []
        ) for block in blocks
    )
    if not env.get("references") and not has_markup:
        return _BARE_URL.sub(_bare_label, message)

    text = []
    for block in blocks:
        if block.type == "inline":
            text.append(_inline_text(block.children or []))
        elif block.type in {"fence", "code_block"}:
            text.append(block.content.rstrip("\n"))
        elif block.type == "html_block" and (visible_text := _html_text(block.content).strip()):
            text.append(visible_text)
    # The visible text can itself contain Markdown punctuation from a label or
    # escaped source text. Keep it literal when the comment is rendered again.
    content = "\n\n".join(text) or "linked source"
    return _MARKUP.sub(r"\\\g<0>", _BARE_URL.sub(_bare_label, content))
