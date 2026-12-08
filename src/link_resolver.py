import re
import unicodedata
from uuid import UUID

_LINK = re.compile(
    r"\[([^\[\]\\`<>\n]+)\]\(https://(?:www\.)?notion\.so/"
    r"(?:[a-zA-Z0-9_-]*-)?([0-9a-fA-F]{32}|[0-9a-fA-F-]{36})\)"
)
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_TICKS = re.compile(r"`+")
_ATTACHMENT = re.compile(r'<file src="https://prod-files-secure\.s3\.us-west-2\.amazonaws\.com/'
                         r'[^\s<>"\\]+\?[^\s<>"\\]+">([^<>"\n]+)</file>')


def label(text: str) -> str:
    if not text or "://" in text or any(c in "|[]<>\\`*_&!#~" or unicodedata.category(c)[0] == "C"
                       or unicodedata.category(c) in {"Zl", "Zp"} for c in text):
        return "ページ"
    return text


def resolve(body: str, pages: set[UUID]) -> str:
    """Convert simple standalone Markdown links outside fenced code."""
    def replace(match: re.Match[str]) -> str:
        try:
            identifier = UUID(match[2])
        except ValueError:
            return match[0]
        if match[2].lower() not in (identifier.hex, str(identifier)) or identifier not in pages:
            return match[0]
        return f"[[{identifier.hex}|{label(match[1])}]]"

    lines = []
    fence = ""
    ticks = 0
    html_block = False
    for line in body.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        marker = _FENCE.fullmatch(line)
        if marker and not fence and not ticks and not html_block:
            fence = marker[1]
        elif fence and marker and marker[1].startswith(fence) and not marker[2].strip():
            fence = ""
        elif not fence:
            attachment = _ATTACHMENT.fullmatch(line)
            if attachment is not None and not html_block and not ticks:
                lines.append(f"{label(attachment[1])}（未同期）")
                continue
            # After raw HTML, leave the remaining document alone. A blank line
            # is insufficient to prove that a raw HTML region has ended.
            html_block = html_block or "<" in line or ">" in line
            in_code = ticks != 0
            for run in _TICKS.finditer(line):
                if ticks == 0:
                    ticks = len(run[0])
                elif ticks == len(run[0]):
                    ticks = 0
            if html_block or in_code or line.startswith((" ", "\t")) or any(
                    character in line for character in "`\\!"):
                lines.append(line)
                continue
            # A single simple link per line avoids nested syntax and already formed Wiki links.
            if line.count("[") == line.count("]") == 1 and _LINK.fullmatch(line.strip()):
                line = _LINK.sub(replace, line)
        lines.append(line)
    return "\n".join(lines)
