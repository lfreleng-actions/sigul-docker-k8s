# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
#
# Fuzz harness for build-scripts/pin-chart-images.py, which rewrites
# the image pins in the chart's values.yaml at release time.
#
# Fuzz:      python test/fuzz_pin_chart_images.py [libFuzzer options] [dir ...]
# Replay:    python test/fuzz_pin_chart_images.py <file> [<file> ...]
# No Atheris: python3 test/test_fuzz_replay.py replays every seed.
#
# The contract checked, in the script's own words:
#   - parse_digest() splits "a ``component=sha256:...`` argument" and
#     raises PinError "if the argument is malformed": it accepts a
#     non-empty component, "=", then sha256: and 64 lowercase hex
#     digits, and nothing else.
#   - pin_images() rewrites "the repository, tag and digest of each
#     named component" and raises PinError "if any component or field
#     was not found exactly once": "Every requested substitution must
#     land. A selector that silently matches nothing would leave a
#     stale pin in place". The layout it reads is "`images:` at column
#     0, components indented two spaces, their fields four", and "a
#     non-indented, non-comment line ends the images block".
#
# pin_images() must raise nothing but PinError, and must refuse a
# requested component whose block appears more than once. On success
# the result is the input with exactly those field lines rewritten,
# every other line byte-identical and the line count unchanged; it
# encodes as strict UTF-8, as main() writes it; and a second run with
# the same arguments changes nothing. The expected result is derived
# from the raw text by the line walk below, written without the
# script's regular expressions. Lines are str.splitlines() lines, the
# script's own definition, which also splits on \x0b, \x0c,
# \x1c-\x1e, \x85, \u2028 and \u2029; the seeds carry each of those.
#
# The release workflow passes a tag that tag-validate has checked and
# the repository's own registry path, so the image base and tag the
# harness passes hold no line break.

# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false, reportAny=false
# pyright: reportAttributeAccessIssue=false
#
# atheris ships no complete type information, and the script is loaded
# by path, so its names are untyped here.

from __future__ import annotations

import importlib.util
import string
import sys
import tempfile
import types
from collections.abc import Callable
from pathlib import Path

MODULE_PATH = (
    Path(__file__).resolve().parent.parent / "build-scripts/pin-chart-images.py"
)

FIELDS = ("repository", "tag", "digest")
NAME_CHARS = frozenset(string.ascii_letters + string.digits + "_-")
HEX_DIGITS = frozenset("0123456789abcdef")
# The characters str.splitlines() ends a line at.
LINE_BREAKS = frozenset("\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029")


def load_pin_chart_images() -> types.ModuleType:
    """Load pin-chart-images.py by path; its name has hyphens."""
    spec = importlib.util.spec_from_file_location("pin_chart_images", MODULE_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {MODULE_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PIN = load_pin_chart_images()
PinError: type[Exception] = PIN.PinError

ParseOutcome = tuple[str, str] | Exception
PinOutcome = str | Exception
PinFn = Callable[[str], str]

parse_digest: Callable[[str], tuple[str, str]] = PIN.parse_digest
pin_images: Callable[[str, str, str, dict[str, str]], str] = PIN.pin_images


def decode_input(data: bytes) -> tuple[str, str, list[str], str]:
    """Split fuzz bytes into image base, tag, --digest arguments, text.

    The first byte counts the --digest arguments. The image base, the
    tag and each argument follow, each ended by a NUL: none of them can
    hold a NUL on a command line, and an empty one is a lone NUL. The
    text is everything after the last of them. Where the input ends
    first, the field it ends in runs to the end, later fields are empty
    and so is the text. The rest decodes as UTF-8 with replacement, as
    values.yaml is read strictly; a NUL is never part of a multi-byte
    sequence.
    """
    if not data:
        return "", "", [], ""
    count = data[0] + 2
    parts = data[1:].decode("utf-8", "replace").split("\x00", count)
    text = parts.pop() if len(parts) > count else ""
    fields = parts + [""] * (count - len(parts))
    return fields[0], fields[1], fields[2:], text


def encode_input(image_base: str, tag: str, args: list[str], text: str) -> bytes:
    """Inverse of decode_input, for writing seeds."""
    fields = (image_base, tag, *args)
    if len(args) > 255 or any("\x00" in field for field in fields):
        raise ValueError("a seed's header does not fit the framing")
    header = "".join(f"{field}\x00" for field in fields)
    return bytes([len(args)]) + (header + text).encode("utf-8")


def _drop_line_breaks(value: str) -> str:
    return "".join(ch for ch in value if ch not in LINE_BREAKS)


def expected_digest(arg: str) -> tuple[str, str] | None:
    """The (component, digest) a --digest argument names, or None."""
    if "=" not in arg:
        return None
    split = arg.index("=")
    component, digest = arg[:split], arg[split + 1 :]
    hex_part = digest[len("sha256:") :]
    if (
        not component
        or not digest.startswith("sha256:")
        or len(hex_part) != 64
        or not all(ch in HEX_DIGITS for ch in hex_part)
    ):
        return None
    return component, digest


def verify_parse_digest(arg: str, outcome: object) -> None:
    """Raise AssertionError if parse_digest(arg) broke its contract."""
    want = expected_digest(arg)
    if want is None:
        if not isinstance(outcome, PinError):
            raise AssertionError("a malformed --digest was not refused")
        return
    if isinstance(outcome, Exception):
        raise AssertionError("a well-formed --digest was refused")
    if type(outcome) is not tuple or outcome != want:
        raise AssertionError("parse_digest did not return the argument's parts")


def _only_space(rest: str) -> bool:
    return all(ch.isspace() for ch in rest)


def _opens_images(line: str) -> bool:
    return line.startswith("images:") and _only_space(line[len("images:") :])


def _ends_block(line: str) -> bool:
    return not line[0].isspace() and line[0] != "#"


def _component(line: str) -> str | None:
    if not line.startswith("  "):
        return None
    end = 2
    while end < len(line) and line[end] in NAME_CHARS:
        end += 1
    if end == 2 or line[end : end + 1] != ":" or not _only_space(line[end + 1 :]):
        return None
    return line[2:end]


def _field(line: str) -> str | None:
    for key in FIELDS:
        prefix = f"    {key}:"
        if line.startswith(prefix) and line[len(prefix) : len(prefix) + 1].isspace():
            return key
    return None


def expected_pin(
    text: str, image_base: str, tag: str, digests: dict[str, str]
) -> str | None:
    """The rewritten text, or None where PinError is the answer."""
    values = {
        name: {
            "repository": f"{image_base}/{name}",
            "tag": tag,
            "digest": f'"{digest}"',
        }
        for name, digest in digests.items()
    }
    out: list[str] = []
    found: dict[tuple[str, str], int] = {}
    headers: dict[str, int] = {}
    in_images = False
    current: str | None = None
    for line in text.splitlines(keepends=True):
        if not in_images:
            # The line that closes a block is not read as `images:`
            # again: a second top-level key of that name is invalid
            # YAML, and the script does not reopen there either.
            in_images = _opens_images(line)
            out.append(line)
            continue
        if _ends_block(line):
            in_images = False
            current = None
            out.append(line)
            continue
        name = _component(line)
        if name is not None:
            current = name
            headers[name] = headers.get(name, 0) + 1
            out.append(line)
            continue
        key = _field(line)
        if key is not None and current is not None and current in values:
            found[(current, key)] = found.get((current, key), 0) + 1
            out.append(f"    {key}: {values[current][key]}\n")
            continue
        out.append(line)
    for name in values:
        # "If any component or field was not found exactly once": a
        # second block for a requested component is refused even when
        # it holds no field, since a YAML reader that keeps the last
        # block would never see the pins written to the first.
        if headers.get(name, 0) != 1:
            return None
        for key in FIELDS:
            if found.get((name, key), 0) != 1:
                return None
    return "".join(out)


def verify_pin(
    text: str,
    image_base: str,
    tag: str,
    digests: dict[str, str],
    outcome: object,
    rerun: PinFn,
) -> None:
    """Raise AssertionError if pin_images() broke its contract.

    ``rerun`` runs pin_images() with the same arguments on new text.
    """
    want = expected_pin(text, image_base, tag, digests)
    if want is None:
        if not isinstance(outcome, PinError):
            raise AssertionError(
                "a missing or repeated component or field was not refused"
            )
        return
    if isinstance(outcome, Exception):
        raise AssertionError("every field was found once but PinError was raised")
    if type(outcome) is not str:
        raise AssertionError("pin_images did not return a str")
    try:
        _ = outcome.encode("utf-8")
    except UnicodeEncodeError as error:
        raise AssertionError("the result does not encode as UTF-8") from error
    if len(outcome.splitlines()) != len(text.splitlines()):
        raise AssertionError("the line count changed")
    if outcome != want:
        raise AssertionError("the result is not the input with the pins rewritten")
    try:
        again = rerun(outcome)
    except PinError as error:
        raise AssertionError("a second run refused the first run's output") from error
    if again != outcome:
        raise AssertionError("a second run changed the first run's output")


def check(data: bytes) -> None:
    """Run one fuzz input through parse_digest() and pin_images()."""
    raw_base, raw_tag, args, text = decode_input(data)
    image_base = _drop_line_breaks(raw_base)
    tag = _drop_line_breaks(raw_tag)
    digests: dict[str, str] = {}
    for arg in args:
        parsed: ParseOutcome
        try:
            parsed = parse_digest(arg)
        except PinError as error:
            parsed = error
        verify_parse_digest(arg, parsed)
        if isinstance(parsed, tuple):
            digests[parsed[0]] = parsed[1]

    def rerun(new_text: str) -> str:
        return pin_images(new_text, image_base, tag, dict(digests))

    outcome: PinOutcome
    try:
        outcome = pin_images(text, image_base, tag, dict(digests))
    except PinError as error:
        outcome = error
    verify_pin(text, image_base, tag, digests, outcome, rerun)


def _digest(char: str) -> str:
    return "sha256:" + char * 64


def _component_fields(name: str, eol: str = "\n") -> str:
    return "".join(
        (
            f"    repository: ghcr.io/example/old/{name}{eol}",
            f"    tag: v0.1.6{eol}",
            f'    digest: "{_digest("0")}"{eol}',
            f"    pullPolicy: IfNotPresent{eol}",
        )
    )


def _component_block(name: str, eol: str = "\n") -> str:
    return f"  {name}:{eol}" + _component_fields(name, eol)


VALUES = "".join(
    (
        "replicaCount: 1\n",
        "images:\n",
        "  # Rewritten at release time.\n",
        "  # yamllint disable rule:line-length\n",
        _component_block("bridge"),
        _component_block("server"),
        _component_block("client"),
        "resources: {}\n",
        "server:\n",
        "    tag: not-an-image\n",
    )
)
BASE = "ghcr.io/owner/repo"
TAG = "v1.2.3"
ALL = [f"bridge={_digest('a')}", f"server={_digest('b')}", f"client={_digest('c')}"]

SEED_CASES: tuple[tuple[str, str, list[str], str], ...] = (
    (BASE, TAG, ALL, VALUES),
    (BASE, TAG, ALL[1:2], VALUES),
    (BASE, TAG, [], VALUES),
    (BASE, "", ALL[:1], VALUES),
    ("", "", ALL[:1], VALUES),
    ("", TAG, ["", *ALL[:1]], VALUES),
    # A component not asked for may repeat.
    (BASE, TAG, ALL[:1], VALUES + "images:\n" + _component_block("server")),
    (
        BASE,
        TAG,
        ALL[:1],
        "images:\n" + _component_block("bridge") + _component_block("server") * 2,
    ),
    (BASE, TAG, [f"signer={_digest('d')}"], VALUES),
    (BASE, TAG, ALL, VALUES.replace("\n", "\r\n")),
    (BASE, TAG, ALL, VALUES.replace("\n", "\r")),
    (BASE, TAG, ALL[:1], "images:\n" + _component_block("bridge").rstrip("\n")),
    (BASE, TAG, ALL[:1], "images:  \t\n" + _component_block("bridge")),
    (BASE, TAG, ALL[:1], "images: {}\n" + _component_block("bridge")),
    (BASE, TAG, ALL[:1], "images:\n  bridge:  # c\n    tag: x\n"),
    (BASE, TAG, ALL[:1], "images:\n    tag: x\n" + _component_block("bridge")),
    (BASE, TAG, ALL[:1], "images:\n" + _component_block("bridge") + "    tag: y\n"),
    (
        BASE,
        TAG,
        ALL[:1],
        "images:\n"
        + _component_block("bridge")
        + "images:\n"
        + _component_block("bridge"),
    ),
    (
        BASE,
        TAG,
        ALL[:1],
        "images:\n"
        + _component_block("bridge")
        + "x: 1\nimages:\n"
        + _component_block("bridge"),
    ),
    (
        BASE,
        TAG,
        ALL[:1],
        "images:\n  bridge:\n    tag:\n    repository:\t\n    digest: \n",
    ),
    (BASE, TAG, ALL[:1], "images:\n  bridge:\n    tag:x\n    tag:"),
    (
        BASE,
        TAG,
        ALL[:1],
        "images:\n  bridge:\n    repository: a\n    tag: b\n    digest:\x0b",
    ),
    # Line breaks splitlines() honours and YAML 1.2 does not.
    *(
        (
            BASE,
            TAG,
            ALL[:2],
            "images:\n"
            + _component_block("bridge")
            + f"  # note{brk}  server:\n"
            + _component_fields("server"),
        )
        for brk in sorted(LINE_BREAKS)
    ),
    (BASE, TAG, ALL[:1], "images:\n" + _component_block("bridge", "\u2028")),
    (BASE, TAG, ALL[:1], "images:\x85" + _component_block("bridge", "\x0c")),
    (BASE, TAG, ALL[:1], "# images:\x1cimages:\n" + _component_block("bridge", "\x1e")),
    (BASE, TAG, ALL[:1], "images:\n" + _component_block("bridge") + "\u00a0x: 1\n"),
    (BASE, TAG, ALL[:1], "images:\n" + _component_block("bridge") + "\x00x: 1\n"),
    (BASE, "v1\u2028x", ALL[:1], "images:\n" + _component_block("bridge")),
    (BASE + "/", "v1 # c", ALL[:1], "images:\n" + _component_block("bridge")),
    # Malformed --digest arguments, each with a well-formed one.
    *(
        (BASE, TAG, [*ALL[:1], bad], VALUES)
        for bad in (
            "bridge",
            "bridge=",
            f"={_digest('a')}",
            "bridge=sha256:" + "A" * 64,
            "bridge=sha256:" + "a" * 63,
            "bridge=sha256:" + "a" * 65,
            "bridge=sha512:" + "a" * 64,
            "bridge=SHA256:" + "a" * 64,
            f"bridge={_digest('a')}\n",
            f"bridge= {_digest('a')}",
            "bridge=sha256:" + "\u0661" * 64,
            f"bridge=x={_digest('a')}",
        )
    ),
    (BASE, TAG, [f"b=r=idge={_digest('a')}", f"server={_digest('e')}"], VALUES),
    (
        BASE,
        TAG,
        [f"c{index}={_digest('f')}" for index in range(40)],
        "images:\n" + "".join(_component_block(f"c{index}") for index in range(40)),
    ),
)
SEEDS: tuple[bytes, ...] = tuple(encode_input(*case) for case in SEED_CASES)

# Inputs on which pin_images() breaks its contract today: a requested
# component whose block appears twice is rewritten, not refused, when
# each of its fields appears once across the blocks. They are kept out of
# the seeds so the replay passes; test_fuzz_replay.py checks the oracle
# still rejects each. Move them to SEED_CASES once the script refuses
# them.
KNOWN_DEFECT_CASES: tuple[tuple[str, str, list[str], str], ...] = (
    (
        BASE,
        TAG,
        ALL[:1],
        "images:\n"
        + _component_block("bridge")
        + "  bridge:\n    pullPolicy: Always\n",
    ),
    (
        BASE,
        TAG,
        ALL[:1],
        "images:\n  bridge:\n  # c\n" + _component_block("bridge"),
    ),
    (
        BASE,
        TAG,
        ALL[:1],
        "images:\n" + _component_block("bridge") + "x: 1\nimages:\n  bridge:\n",
    ),
)
KNOWN_DEFECTS: tuple[bytes, ...] = tuple(
    encode_input(*case) for case in KNOWN_DEFECT_CASES
)


def main() -> None:
    """Fuzz the pin rewrite under Atheris, from the seeds unless given files."""
    import atheris  # type: ignore[import-not-found]  # pyright: ignore[reportMissingModuleSource]

    args = list(sys.argv)
    if not any(Path(arg).is_file() for arg in args[1:]):
        seed_dir = tempfile.mkdtemp(prefix="fuzz-pin-chart-images-seeds-")
        for index, seed in enumerate(SEEDS):
            _ = (Path(seed_dir) / f"seed-{index:03d}").write_bytes(seed)
        args.append(seed_dir)
    atheris.instrument_all()
    _ = atheris.Setup(args, check)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
