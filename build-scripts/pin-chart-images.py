#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Pin the Sigul chart's container images to one release.

The chart carries a repository, tag and digest per component so that a
deployment names exactly the images it was tested against. Those values
are edited by hand between releases, so by release time they name
whichever build was current when somebody last touched the file -
publishing the chart without rewriting them ships a deployment contract
for the wrong images, and the version on the chart makes it look
deliberate.

All three fields move together. A release from a fork resolves its
digests against the fork's registry namespace, so rewriting the digest
alone would leave the chart naming the upstream images with digests
that exist only in the fork - references that resolve nowhere.

The rewrite is line-based rather than a round-trip through a YAML
parser. Every setting in values.yaml is documented by the comments
around it, and `helm show values` on the published chart is the only
place a consumer sees them; a re-serialised copy would drop all of it.

Every requested substitution must land. A selector that silently
matches nothing would leave a stale pin in place and still exit zero,
which is the failure this script exists to prevent.

A requested component must also appear once, and so must the
`images:` mapping itself. Helm keeps the last of two mappings with the
same key and says nothing, so pins written to an earlier block, or to
any block of an earlier `images:` mapping, would never be read, and
the chart would deploy whatever the later one names. A field is
counted the same way. A key this script cannot read, or a merge key,
is refused for the same reason wherever it could override a pin. So
is a quoted value or flow collection left open at the end of a line,
since the lines it runs on to cannot be told from keys, and a pin
whose value spans lines, since only its own line is rewritten.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import cast

from yaml_lines import block_floor, runs_on, spill

# `images:` at column 0, components indented two spaces, their fields
# four. Anchored so that a `tag:` belonging to some other block cannot
# match while the parser believes it is inside a component.
IMAGES_KEY = re.compile(r"^images:\s*$")
COMPONENT_KEY = re.compile(r"^  (?P<name>[A-Za-z0-9_-]+):\s*$")
# The same two keys however they are spelt: quoted, with a space
# before the colon, or with a value or comment after it. Only the bare
# forms above open a block this script rewrites, but Helm reads every
# spelling as the same key, so each one counts as an appearance.
ANY_IMAGES_KEY = re.compile(r"""^(?P<quote>["']?)images(?P=quote)\s*:(?:\s|$)""")
ANY_COMPONENT_KEY = re.compile(
    r"""^  (?P<quote>["']?)(?P<name>[A-Za-z0-9_-]+)(?P=quote)\s*:(?:\s|$)"""
)
# A plain or single-quoted key is spelt as it reads, so the patterns
# above see it. These are the forms whose text is not the key: an
# explicit key (`?`), one behind an anchor or tag (`&`, `!`), an alias
# (`*`), and a double-quoted one holding an escape. Helm decodes them;
# this script cannot, so at the three levels where a repeat matters
# such a line is refused, never guessed at.
UNREADABLE_KEY = re.compile(r"""^ *(?:[?&!*]|"[^"]*\\)""")
# A merge key copies the keys of another mapping into this one. Helm
# applies it where it stands, so one after a pin replaces the pin, and
# what it copies may be written anywhere in the file. A quoted `<<` is
# an ordinary key, and a tagged one is refused above.
MERGE_KEY = re.compile(r"^ *<<\s*:")
# A pin field in any spelling Helm reads as that key. Each counts as
# an appearance, and each is written back in the bare form.
FIELD_KEY = re.compile(
    r"""^    (?P<quote>["']?)(?P<key>repository|tag|digest)(?P=quote)\s*:(?:\s|$)"""
)
# A non-indented, non-comment line ends the images block.
BLOCK_END = re.compile(r"^[^\s#]")
FIELDS = ("repository", "tag", "digest")
# The values a pin may hold and be rewritten whole: nothing, a quoted
# or plain scalar, or an alias, perhaps followed by a comment. The
# rewrite would drop anything else, an anchor, a tag or a collection,
# and an anchor dropped leaves its aliases pointing at nothing.
SCALAR_VALUE = re.compile(
    r"""[ \t]*(?:
        "(?:[^"\\]|\\.)*"
      | '(?:[^']|'')*'
      | \*[^\s,\[\]{}]+
      | (?:[^\s\-?:,\[\]{}\#&*!|>'"%@`]|[-?:](?=\S))(?:\S|[ \t]+(?=[^\s\#]))*
    )?[ \t]*(?:\#.*)?$""",
    re.VERBOSE,
)


class PinError(RuntimeError):
    """Raised when the rewrite cannot be applied exactly as requested."""


def parse_digest(value: str) -> tuple[str, str]:
    """Split a ``component=sha256:...`` argument into its two parts.

    Args:
        value: The raw ``--digest`` argument.

    Returns:
        The component name and its digest.

    Raises:
        PinError: If the argument is malformed.
    """
    component, separator, digest = value.partition("=")
    if not separator or not component:
        raise PinError(f"expected component=digest, got {value!r}")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise PinError(f"not a sha256 digest: {digest!r}")
    return component, digest


class _Pinner:
    """One pass over values.yaml, rewriting the requested pins."""

    def __init__(
        self, lines: list[str], image_base: str, tag: str, digests: dict[str, str]
    ) -> None:
        self.lines: list[str] = lines
        self.image_base: str = image_base
        self.tag: str = tag
        self.digests: dict[str, str] = digests
        self.out: list[str] = []
        self.in_images: bool = False
        self.images_found: bool = False
        self.component: str | None = None
        self.blocks: set[str] = set()
        self.seen: set[tuple[str, str]] = set()
        # Lines deeper than this are a block scalar's content: text, not keys.
        self.block_floor: int | None = None

    def feed(self, number: int, line: str) -> None:
        """Read one line, refusing it or passing it on, rewritten or not."""
        depth = len(line) - len(line.lstrip(" "))
        if self.block_floor is not None:
            if not line.strip() or depth > self.block_floor:
                self.out.append(line)
                return
            self.block_floor = None

        shape = spill(line)
        if shape == "open":
            raise PinError(
                f"line {number}: a quoted value or flow collection runs on "
                + "past this line, so cannot tell which keys follow"
            )
        if shape == "block":
            self.block_floor = block_floor(line, depth)
        self.refuse_unread_keys(number, line, depth)

        # The line that ends one images mapping may open another, so
        # it falls through to the test below.
        if self.in_images and BLOCK_END.match(line):
            self.in_images = False
            self.component = None

        if not self.in_images:
            self.outside_images(line)
            return

        # Any other key above the fields' depth, such as
        # `extra.settings:` or a three-space `nested:`, is one the
        # patterns here do not read. It still ends the component
        # above, so the fields under it are not taken for that
        # component's.
        if depth < 4 and line.strip() and not line.lstrip().startswith("#"):
            self.component = None

        component_match = ANY_COMPONENT_KEY.match(line)
        if component_match:
            self.component_key(line, component_match.group("name"))
            return

        field_match = FIELD_KEY.match(line)
        if field_match and self.component in self.digests:
            spans = shape == "block" or runs_on(self.lines, number, depth)
            rest = line[field_match.end() :].rstrip("\r\n")
            self.pin_field(number, field_match.group("key"), rest, spans)
            return

        self.out.append(line)

    def refuse_unread_keys(self, number: int, line: str, depth: int) -> None:
        """Refuse a key that could override a pin unseen."""
        # The levels where a key could override a pin: the top, the
        # components, and the fields of a requested component.
        guarded = depth == 0 or (
            self.in_images
            and (depth == 2 or (depth == 4 and self.component in self.digests))
        )
        if guarded and UNREADABLE_KEY.match(line):
            raise PinError(
                f"line {number}: cannot read this key, so cannot tell "
                + "whether it repeats images, a component or a pin"
            )
        if guarded and MERGE_KEY.match(line):
            raise PinError(
                f"line {number}: a merge key may override images, "
                + "a component or a pin"
            )

    def outside_images(self, line: str) -> None:
        """Pass on a line outside images, noting any images key."""
        if ANY_IMAGES_KEY.match(line):
            if self.images_found:
                raise PinError("the images mapping appears more than once")
            self.images_found = True
            self.in_images = bool(IMAGES_KEY.match(line))
        self.out.append(line)

    def component_key(self, line: str, name: str) -> None:
        """Pass on a component key, counting a requested one."""
        # Counting fields alone misses this: a second block that
        # repeats none of them, or one that holds them all after
        # an empty first block, has each field exactly once.
        if name in self.digests:
            if name in self.blocks:
                raise PinError(f"{name} appears more than once")
            self.blocks.add(name)
        # A key in any other spelling opens no block here, so the
        # fields under it belong to no component: a requested one
        # is then reported as not found.
        self.component = name if COMPONENT_KEY.match(line) else None
        self.out.append(line)

    def pin_field(self, number: int, key: str, rest: str, spans: bool) -> None:
        """Write a requested component's pin field in its new value."""
        component = cast(str, self.component)
        if (component, key) in self.seen:
            raise PinError(f"{component}.{key} appears more than once")
        self.seen.add((component, key))
        # Only the line is rewritten, so a value that spans lines
        # would leave the rest of it behind, under the new pin.
        if spans:
            raise PinError(
                f"line {number}: {component}.{key} spans more than "
                + "one line, so cannot be rewritten"
            )
        if not SCALAR_VALUE.match(rest):
            raise PinError(
                f"line {number}: {component}.{key} holds an anchor, a tag "
                + "or a collection, which the rewrite would drop"
            )
        # The repository is rewritten alongside the digest because
        # the two have to agree. A release from a fork resolves its
        # digests against the fork's registry namespace, and
        # leaving the repository as committed would publish a
        # chart naming the upstream images with digests that only
        # exist in the fork.
        if key == "repository":
            value = f"{self.image_base}/{component}"
        elif key == "tag":
            value = self.tag
        else:
            value = f'"{self.digests[component]}"'
        self.out.append(f"    {key}: {value}\n")


def pin_images(text: str, image_base: str, tag: str, digests: dict[str, str]) -> str:
    """Rewrite the repository, tag and digest of each named component.

    Args:
        text: The contents of values.yaml.
        image_base: Registry and namespace holding the images, for
            example ``ghcr.io/owner/repo``.
        tag: Release tag to write, for example ``v1.2.3``.
        digests: Digest keyed by component name.

    Returns:
        The rewritten contents.

    Raises:
        PinError: If any component or field was not found exactly once.
    """
    lines = text.splitlines(keepends=True)
    pinner = _Pinner(lines, image_base, tag, digests)
    for number, line in enumerate(lines, start=1):
        pinner.feed(number, line)

    expected = {(name, key) for name in digests for key in FIELDS}
    missing = expected - pinner.seen
    if missing:
        detail = ", ".join(sorted(f"{name}.{key}" for name, key in missing))
        raise PinError(f"not found in values.yaml: {detail}")

    return "".join(pinner.out)


def main() -> int:
    """Parse arguments and rewrite the values file in place.

    Returns:
        Zero on success, one on failure.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument(
        "--values", required=True, type=Path, help="path to values.yaml"
    )
    _ = parser.add_argument(
        "--image-base",
        required=True,
        metavar="ghcr.io/OWNER/REPO",
        help="registry and namespace holding the images",
    )
    _ = parser.add_argument("--tag", required=True, help="release tag, e.g. v1.2.3")
    _ = parser.add_argument(
        "--digest",
        required=True,
        action="append",
        metavar="COMPONENT=sha256:...",
        help="digest for a component; repeat per component",
    )
    args = parser.parse_args()

    # argparse hands back Any; name the types once here so the rest of
    # the function is checkable.
    values_path = cast(Path, args.values)
    image_base = cast(str, args.image_base).rstrip("/")
    tag = cast(str, args.tag)
    digest_args = cast("list[str]", args.digest)

    try:
        digests = dict(parse_digest(item) for item in digest_args)
        original = values_path.read_text(encoding="utf-8")
        updated = pin_images(original, image_base, tag, digests)
    except PinError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    _ = values_path.write_text(updated, encoding="utf-8")
    for name in sorted(digests):
        print(f"pinned {name} to {image_base}/{name}:{tag} ({digests[name]})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
