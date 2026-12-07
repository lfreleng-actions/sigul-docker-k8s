# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Read the shape of YAML values one line at a time.

pin-chart-images.py rewrites values.yaml line by line rather than
through a YAML parser, which would drop the comments documenting every
setting. A value can still run on past its line: a quoted scalar or a
flow collection to later lines at any indentation, a block scalar to
the more deeply indented lines below it. These helpers tell where a
line's value ends, so that the lines after it are not misread as keys.
"""

from __future__ import annotations

import re

# What a block scalar's header may hold after its `|` or `>`.
BLOCK_HEADER_TAIL = re.compile(r"^[-+1-9]{0,2}(?:\s+(?:#.*)?)?$")
# The indicators ahead of a key on its line, which its column follows.
LEADING_INDICATORS = re.compile(r"^ *(?:[-?](?: +|$))*")
# A block scalar that is itself a sequence entry or explicit key,
# perhaps behind an anchor or a tag, rather than a key's value.
ENTRY_SCALAR = re.compile(r"(?:[&!]\S* +)*[|>]")


def spill(line: str) -> str:
    """Tell how a line leaves the value it holds.

    A quoted scalar or a flow collection may run on to later lines at
    any indentation, even column 0, so a line that leaves one open
    makes every line after it unreadable here: a line that looks like a
    key may be text inside the value. A block scalar's content is
    always indented deeper than its key, so it can be skipped.

    Args:
        line: One line of values.yaml.

    Returns:
        ``"open"`` if a quoted scalar or flow collection is still open
        at the end of the line, ``"block"`` if the line starts a block
        scalar, and ``""`` otherwise.
    """
    text = line.rstrip("\r\n")
    quote = ""
    flow = 0
    # Whether a scalar or collection may begin here.
    start = True
    i = 0
    while i < len(text):
        char = text[i]
        if quote == "'":
            if text.startswith("''", i):
                i += 2
                continue
            if char == "'":
                quote = ""
        elif quote == '"':
            if char == "\\":
                i += 2
                continue
            if char == '"':
                quote = ""
        elif char in " \t":
            pass
        elif char == "#" and (i == 0 or text[i - 1] in " \t" or (flow and start)):
            # In a flow collection a comment may follow a comma or an
            # opening bracket directly, as in `[a,# ]`.
            break
        elif flow and char in "]}":
            flow -= 1
            start = False
        elif flow and char in ",:":
            # In a flow collection a value may follow a colon with no
            # space between, as in `{"a":"b"}`. Taking every colon
            # there for the start of one errs towards an open value.
            start = True
        elif char == ":" and text[i + 1 : i + 2] in ("", " ", "\t"):
            start = True
        elif not start:
            pass
        elif char in "'\"":
            quote = char
            start = False
        elif char in "[{":
            flow += 1
        elif char in "|>" and not flow:
            if BLOCK_HEADER_TAIL.match(text[i + 1 :]):
                return "block"
            start = False
        elif char in "-?" and text[i + 1 : i + 2] in ("", " ", "\t"):
            pass
        elif char in "&!":
            # An anchor or a tag; a value may follow it. A verbatim
            # tag, `!<...>`, runs to its `>` and may hold a comma;
            # any other name ends at a flow indicator.
            if text.startswith("!<", i):
                close = text.find(">", i)
                i = close if close != -1 else len(text)
            else:
                while i + 1 < len(text) and text[i + 1] not in " \t,[]{}":
                    i += 1
        else:
            start = False
        i += 1
    return "open" if quote or flow else ""


def runs_on(lines: list[str], index: int, depth: int) -> bool:
    """Tell whether the value on a line continues on later lines.

    Args:
        lines: Every line of values.yaml.
        index: Index of the line after the one holding the value.
        depth: Indentation of the key holding the value.

    Returns:
        True if the next line holding anything but a comment is
        indented deeper than the key, or is a sequence entry at the
        key's own depth, and so continues its value.
    """
    for line in lines[index:]:
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            indent = len(line) - len(line.lstrip(" "))
            # A sequence may be a key's value at the key's own depth.
            entry = stripped == "-" or stripped.startswith(("- ", "-\t"))
            return indent > depth or (indent == depth and entry)
    return False


def block_floor(line: str, depth: int) -> int:
    """Find the depth a block scalar's content must exceed.

    Args:
        line: The line holding the block scalar's header.
        depth: Indentation of that line.

    Returns:
        The column of the key whose value it is, which may follow a
        sequence or explicit-key indicator on the same line. A scalar
        that is the entry itself need only sit deeper than its
        indicator.
    """
    lead = LEADING_INDICATORS.match(line)
    end = lead.end() if lead else depth
    if end > depth and ENTRY_SCALAR.match(line, end):
        return len(line[:end].rstrip()) - 1
    return end
