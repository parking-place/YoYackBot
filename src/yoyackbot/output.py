"""Summary presentation and Discord delivery."""

import re

_MARKDOWN = re.compile(r"([\\*_~`|>#\[\]])")


def escape_markdown(text: str) -> str:
    """Display a plain-text name or a single line literally inside Discord markup."""
    return _MARKDOWN.sub(r"\\\1", text)
