#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
#
# Tests for build-scripts/pin-chart-images.py, which rewrites the image
# pins in the chart's values.yaml when a release packages the chart.
#
# Checks:
#   - a requested component whose block appears once has its
#     repository, tag and digest rewritten, and nothing else changes
#   - a requested component whose block appears more than once is
#     refused, although each of its fields appears once: a second
#     block with no pin field, and an empty block ahead of the real one
#   - a second `images:` mapping is refused, whether or not a line
#     separates it from the first and whatever it holds: Helm reads
#     the last one alone, so the first one's pins would be dead
#   - both repeats are refused in every spelling Helm reads as the
#     same key: with a value or a comment after the colon, quoted, or
#     with a space before the colon; so is a repeated pin field
#   - a pin field in one of those spellings is still pinned
#   - a key the script cannot read is refused at all three levels,
#     since Helm may decode it to `images`, a component or a pin
#     field: an escape in double quotes, an explicit key, and one
#     behind an anchor, a tag or an alias; the same characters in a
#     value, or deeper, are no concern
#   - a merge key is refused at all three levels, since Helm applies
#     it where it stands and it may replace a pin; deeper, or under a
#     component that was not requested, it is no concern
#   - a quoted value or flow collection left open at the end of a
#     line is refused anywhere: Helm runs it on to later lines at any
#     depth, so one that looks like a pin or a component may be text
#   - a pin whose value spans lines is refused, since only its own
#     line is rewritten; a block scalar's content is skipped as text,
#     a sequence entry's included, and quotes in a plain value or a
#     comment are no concern
#   - a pin holding anything but a scalar or an alias is refused: an
#     anchor, anywhere in the value, a tag or a collection, since the
#     rewrite would drop it and an anchor's aliases would dangle
#   - a component under a key in one of those spellings is not
#     rewritten, and its fields are not taken for the block above;
#     nor are those under a sibling key no pattern reads, such as
#     `extra.settings:`
#   - a repeated block of a component that was not requested is left
#     alone
#   - a repeated field and a missing field are still refused
#   - run as the release runs it, the script exits 1 on a repeated
#     block and leaves the file as it was
#   - the chart's own values.yaml still pins cleanly
#
# Needs nothing beyond the standard library:
#   python3 test/test_pin_chart_images.py

# pyright: reportAny=false
#
# The script is loaded by path, since its name has hyphens, so its
# names are untyped here.

import importlib.util
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "build-scripts/pin-chart-images.py"
CHART_VALUES = ROOT / "K8S/charts/sigul/values.yaml"

# The script imports its sibling yaml_lines.py, which Python finds by
# itself when the script runs, but not when it is loaded from here.
sys.path.insert(0, str(SCRIPT.parent))

_spec = importlib.util.spec_from_file_location("pin_chart_images", SCRIPT)
if _spec is None or _spec.loader is None:
    raise ImportError(f"cannot load {SCRIPT}")
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)

PinError: type[Exception] = _module.PinError
pin_images: Callable[[str, str, str, dict[str, str]], str] = _module.pin_images

BASE = "ghcr.io/owner/repo"
TAG = "v1.2.3"
OLD_DIGEST = "sha256:" + "0" * 64
BRIDGE = {"bridge": "sha256:" + "a" * 64}
COMPONENTS = ("bridge", "server", "client")
ALL = {
    name: "sha256:" + char * 64 for name, char in zip(COMPONENTS, "abc", strict=True)
}

FAILURES: list[str] = []


def check(label: str, ok: bool, detail: str) -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {label}: {detail}")
    if not ok:
        FAILURES.append(label)


def pins(repository: str, tag: str, digest: str) -> str:
    """The three pin lines of a component, as the chart writes them."""
    lines = (
        f"    repository: {repository}\n",
        f"    tag: {tag}\n",
        f'    digest: "{digest}"\n',
    )
    return "".join(lines)


def old_pins(name: str) -> str:
    return pins(f"ghcr.io/example/old/{name}", "v0.1.6", OLD_DIGEST)


def new_pins(name: str) -> str:
    return pins(f"{BASE}/{name}", TAG, ALL[name])


def block(name: str) -> str:
    return f"  {name}:\n" + old_pins(name) + "    pullPolicy: IfNotPresent\n"


def outcome(text: str, digests: dict[str, str]) -> str:
    """The rewritten text, or "PinError: <message>" when refused."""
    try:
        return pin_images(text, BASE, TAG, digests)
    except PinError as error:
        return f"PinError: {error}"


VALUES = (
    "replicaCount: 1\nimages:\n  # Rewritten at release time.\n"
    + "".join(block(name) for name in COMPONENTS)
    + "resources: {}\n"
)

# Each holds every bridge field exactly once, across two bridge blocks.
REPEATED_BLOCKS = {
    "a second block with no pin field": (
        "images:\n" + block("bridge") + "  bridge:\n    pullPolicy: Always\n"
    ),
    "an empty block ahead of the real one": (
        "images:\n  bridge:\n  # c\n" + block("bridge")
    ),
}

# Helm keeps the last `images:` alone, so the first one's pins are dead.
REPEATED_MAPPINGS = {
    "a second images mapping after another key": (
        "images:\n" + block("bridge") + "x: 1\nimages:\n  bridge:\n"
    ),
    "a second images mapping straight after the first": (
        "images:\n" + block("bridge") + "images:\n  bridge:\n"
    ),
    "a second images mapping holding another component": (
        "images:\n" + block("bridge") + "images:\n" + block("server")
    ),
    "an empty second images mapping": (
        "images:\n" + block("bridge") + "x: 1\nimages:\n"
    ),
}


def test_rewrites_each_field_once() -> None:
    got = outcome(VALUES, ALL)
    want = VALUES
    for name in COMPONENTS:
        want = want.replace(old_pins(name), new_pins(name))
    check(
        "every requested component is pinned and nothing else changes",
        got == want and got != VALUES,
        f"{len(got.splitlines())} lines, {got.count(TAG)} tags written",
    )


def test_repeated_block_is_refused() -> None:
    for label, text in REPEATED_BLOCKS.items():
        got = outcome(text, BRIDGE)
        check(
            f"{label} is refused",
            got == "PinError: bridge appears more than once",
            got.splitlines()[0][:80] if got else "empty result",
        )


def test_repeated_mapping_is_refused() -> None:
    for label, text in REPEATED_MAPPINGS.items():
        got = outcome(text, BRIDGE)
        check(
            f"{label} is refused",
            got == "PinError: the images mapping appears more than once",
            got.splitlines()[0][:80] if got else "empty result",
        )
    text = "images:\n" + block("bridge") + "server:\n  images:\n  bridge:\n"
    got = outcome(text, BRIDGE)
    check(
        "an images key that is not at the top level is not a second mapping",
        got.count(f"{BASE}/bridge\n") == 1 and got.endswith("  bridge:\n"),
        got.splitlines()[0][:80] if got else "empty result",
    )


# Other spellings of a key, as the line that repeats it.
SPELLINGS = {
    "an inline value": "{key}: {{}}\n",
    "a comment": "{key}: # override\n",
    "double quotes": '"{key}":\n',
    "single quotes": "'{key}':\n",
    "a space before the colon": "{key} :\n",
}


def test_other_spellings_are_refused() -> None:
    for label, spelling in SPELLINGS.items():
        text = "images:\n" + block("bridge") + spelling.format(key="images")
        got = outcome(text, BRIDGE)
        check(
            f"a second images key with {label} is refused",
            got == "PinError: the images mapping appears more than once",
            got.splitlines()[0][:80] if got else "empty result",
        )
        text = "images:\n" + block("bridge") + "  " + spelling.format(key="bridge")
        got = outcome(text, BRIDGE)
        check(
            f"a second bridge key with {label} is refused",
            got == "PinError: bridge appears more than once",
            got.splitlines()[0][:80] if got else "empty result",
        )
        text = "images:\n" + block("bridge") + "    " + spelling.format(key="digest")
        got = outcome(text, BRIDGE)
        check(
            f"a second digest key with {label} is refused",
            got == "PinError: bridge.digest appears more than once",
            got.splitlines()[0][:80] if got else "empty result",
        )


def test_other_field_spellings_are_pinned() -> None:
    head = "images:\n  bridge:\n"
    text = head + "    'repository': old\n    tag : v0.1.6\n    \"digest\": x # c\n"
    got = outcome(text, BRIDGE)
    check(
        "a pin field in another spelling is pinned in the bare form",
        got == head + new_pins("bridge"),
        got.splitlines()[0][:80] if got else "empty result",
    )


# Keys Helm decodes and this script cannot, at the top level, among
# the components and among bridge's fields. The first four read as
# `images`, `bridge` or `digest`; an alias may, depending on its anchor.
UNREADABLE = {
    "an escape in double quotes": (
        '"im\\u0061ges": {}\n',
        '"bri\\u0064ge": {}\n',
        '"di\\u0067est": x\n',
    ),
    "an explicit key": (
        "? images\n: {}\n",
        "? bridge\n  : {}\n",
        "? digest\n    : x\n",
    ),
    "a key behind an anchor": ("&a images: {}\n", "&a bridge: {}\n", "&a digest: x\n"),
    "a key behind a tag": (
        "!!str images: {}\n",
        "!!str bridge: {}\n",
        "!!str digest: x\n",
    ),
    "an alias as the key": ("*a : {}\n", "*a : {}\n", "*a : x\n"),
}


def test_unreadable_keys_are_refused() -> None:
    head = "images:\n" + block("bridge")
    for label, (top, nested, field) in UNREADABLE.items():
        for where, text in (
            ("at the top level", head + top),
            ("among the components", head + "  " + nested),
            ("among a requested component's fields", head + "    " + field),
        ):
            got = outcome(text, BRIDGE)
            check(
                f"{label} is refused {where}",
                got.startswith("PinError: line 7: cannot read this key"),
                got.splitlines()[0][:80] if got else "empty result",
            )
    # The same characters where they spell no key at these levels.
    harmless = "".join(
        (
            head,
            "    extra: &a 1\n",
            '    note: "a\\u0062c"\n',
            "    nested:\n",
            "      &b deeper: *a\n",
            block("server"),
            "    &c tag: v0.1.7\n",
            'other: "x\\ty"\n',
            '"plain": !!str 1\n',
            "nested:\n",
            "  ? odd\n",
            "  : 1\n",
            "  &c key: 2\n",
        )
    )
    got = outcome(harmless, BRIDGE)
    check(
        "the same characters elsewhere do not stop the pin",
        got == harmless.replace(old_pins("bridge"), new_pins("bridge")),
        got.splitlines()[0][:80] if got else "empty result",
    )


# Helm applies a merge key where it stands, so each of these replaces
# the bridge digest written above it. The merged mapping may be inline
# or behind an alias whose anchor is anywhere in the file.
MERGES = {
    "at the top level": "<<: {images: {bridge: {digest: x}}}\n",
    "at the top level, spaced, through an alias": "<< : *d\n",
    "among the components": "  <<: {bridge: {digest: x}}\n",
    "among a requested component's fields": "    <<: {digest: x}\n",
    "of a list of mappings": "    <<: [{tag: x}, {digest: x}]\n",
}


def test_merge_keys_are_refused() -> None:
    head = "images:\n" + block("bridge")
    for label, merge in MERGES.items():
        got = outcome(head + merge, BRIDGE)
        check(
            f"a merge key {label} is refused",
            got.startswith("PinError: line 7: a merge key may override"),
            got.splitlines()[0][:80] if got else "empty result",
        )
    got = outcome("<<: {x: 1}\n" + head, BRIDGE)
    check(
        "a merge key at the top level is refused ahead of images too",
        got.startswith("PinError: line 1: a merge key may override"),
        got.splitlines()[0][:80] if got else "empty result",
    )
    harmless = "".join(
        (
            head,
            "    nested:\n",
            "      <<: {digest: x}\n",
            block("server"),
            "    <<: {digest: x}\n",
            "defaults:\n",
            "  <<: {images: {}}\n",
            '"<<": {images: {}}\n',
        )
    )
    got = outcome(harmless, BRIDGE)
    check(
        "a merge key deeper, unrequested, nested or quoted does not stop the pin",
        got == harmless.replace(old_pins("bridge"), new_pins("bridge")),
        got.splitlines()[0][:80] if got else "empty result",
    )


def test_other_spellings_open_no_block() -> None:
    # Helm reads these fields as bridge's. The script rewrites bare
    # blocks alone, so it must not take them for server's either.
    text = "images:\n" + block("server") + "  bridge: # c\n" + old_pins("bridge")
    got = outcome(text, {"server": ALL["server"]})
    check(
        "fields under a commented key are not taken for the block above",
        got == text.replace(old_pins("server"), new_pins("server")),
        got.splitlines()[0][:80] if got else "empty result",
    )
    got = outcome(text, BRIDGE)
    check(
        "a requested component under a commented key is reported not found",
        got.startswith("PinError: not found in values.yaml: bridge."),
        got.splitlines()[0][:80] if got else "empty result",
    )
    got = outcome("images: # c\n" + block("bridge"), BRIDGE)
    check(
        "a requested component under a commented images key is not found",
        got.startswith("PinError: not found in values.yaml: bridge."),
        got.splitlines()[0][:80] if got else "empty result",
    )


def test_unread_sibling_ends_the_component() -> None:
    # `extra.settings` matches no component pattern, yet ends bridge's
    # block as Helm reads it, so a digest under it is not bridge's.
    no_digest = block("bridge").replace(f'    digest: "{OLD_DIGEST}"\n', "")
    for spelling in ("digest", '"digest"'):
        text = f"images:\n{no_digest}  extra.settings:\n    {spelling}: x\n"
        got = outcome(text, BRIDGE)
        check(
            f"{spelling} under an unread sibling is not taken for bridge's",
            got == "PinError: not found in values.yaml: bridge.digest",
            got.splitlines()[0][:80] if got else "empty result",
        )
        # A key between the component and its fields' depth nests
        # what follows under itself.
        text = f"images:\n{no_digest}   nested:\n    {spelling}: x\n"
        got = outcome(text, BRIDGE)
        check(
            f"{spelling} under a three-space key is not taken for bridge's",
            got == "PinError: not found in values.yaml: bridge.digest",
            got.splitlines()[0][:80] if got else "empty result",
        )
    text = "images:\n" + block("bridge") + "  extra.settings:\n    <<: {a: 1}\n"
    got = outcome(text, BRIDGE)
    check(
        "a merge key under an unread sibling does not stop the pin",
        got == text.replace(old_pins("bridge"), new_pins("bridge")),
        got.splitlines()[0][:80] if got else "empty result",
    )


# Each leaves a value open at line 5, so the lines after it may be
# text that only looks like a pin, a component or the images key.
RUNS_ON = {
    "a single-quoted value holding a quoted pin": "    note: 'a\n    \"digest\": x'\n",
    "a single-quoted value holding a bare pin": "    note: 'a\n    digest: x'\n",
    "a double-quoted value running on to a component": '    note: "a\n  server: x"\n',
    "a flow mapping holding a pin": "    note: {a: 1,\n    digest: x}\n",
    "a flow sequence running on to a component": "    note: [a,\n  server: x]\n",
    "a quoted value running on to column 0": "    note: 'a\nimages: x'\n",
    "a flow mapping whose quoted key's value follows the colon": (
        '    note: {"a":"}",\n    digest: x\n    }\n'
    ),
    "the same with a space before the colon": "    note: {'a' :'}',\n    digest: x}\n",
    "a flow mapping with a collection straight after a plain key": (
        "    note: {a:[],\n    digest: x\n    }\n"
    ),
    "a flow sequence with an anchor before a comma": (
        "    note: [&a,[1, 2],\n    digest: x\n    ]\n"
    ),
    "a flow mapping behind a verbatim tag holding a comma": (
        "    note: !<tag:yaml.org,2002:map> {a: 1,\n    digest: x\n    }\n"
    ),
    "a flow sequence whose comma a comment follows": (
        "    note: [a,# ]\n    digest: x\n    ]\n"
    ),
}

# Each is bridge's digest written across lines 5 and 6.
SPANS = {
    "a literal block scalar": "    digest: |-\n      x\n",
    "a quoted key with a folded block scalar": '    "digest": >\n      x\n',
    "a value on the next line": "    digest:\n      x\n",
    "a plain value that continues": "    digest: x\n      y\n",
    "an indentless sequence": '    "digest":\n    - x\n',
}


def test_multiline_values() -> None:
    head = "images:\n  bridge:\n" + old_pins("bridge").replace(
        f'    digest: "{OLD_DIGEST}"\n', ""
    )
    for label, tail in RUNS_ON.items():
        got = outcome(head + tail, BRIDGE)
        check(
            f"{label} is refused",
            got.startswith("PinError: line 5: a quoted value or flow collection"),
            got.splitlines()[0][:80] if got else "empty result",
        )
    for label, tail in SPANS.items():
        got = outcome(head + tail, BRIDGE)
        check(
            f"a pin written as {label} is refused",
            got
            == "PinError: line 5: bridge.digest spans more than one line, "
            + "so cannot be rewritten",
            got.splitlines()[0][:80] if got else "empty result",
        )
    # Quotes and keys in a block scalar's content, unbalanced quotes in
    # plain values and comments, and flow collections closed on their
    # own line.
    harmless = "".join(
        (
            "notes: |\n",
            "  it's 'open\n",
            '  "digest": [x\n',
            "entries:\n",
            "  - |\n",
            '    "unterminated\n',
            "  - - >-\n",
            "      'unterminated\n",
            "  - &a |\n",
            "    {unclosed\n",
            "images:\n",
            block("bridge"),
            "    extra: it's 'quoted' text # and a 'comment\n",
            "    opts: {a: [1, 2], b: \"x, y\", c: 'it''s'}\n",
            "    script: >-\n",
            "      ? odd\n",
            "      <<: {digest: x}\n",
            "  # it's a comment\n",
        )
    )
    got = outcome(harmless, BRIDGE)
    check(
        "block scalar content and balanced or plain values do not stop the pin",
        got == harmless.replace(old_pins("bridge"), new_pins("bridge")),
        got.splitlines()[0][:80] if got else "empty result",
    )


def test_pins_other_than_scalars_are_refused() -> None:
    # The rewrite replaces the whole line, so an anchor on a pin would
    # go and leave its aliases dangling, wherever in the value it sits.
    head = "images:\n  bridge:\n" + old_pins("bridge").replace(
        f'    digest: "{OLD_DIGEST}"\n', ""
    )
    for spelling in (
        '"digest": &d x',
        "digest: &d x",
        "digest: !!str &d x",
        "digest: !<tag:yaml.org,2002:str> &d x",
        '"digest": [&d x]',
        '"digest": {item: &d x}',
    ):
        got = outcome(f"{head}    {spelling}\nsaved: *d\n", BRIDGE)
        check(
            f"a pin written as {spelling!r} is refused",
            got
            == "PinError: line 5: bridge.digest holds an anchor, a tag or "
            + "a collection, which the rewrite would drop",
            got.splitlines()[0][:80] if got else "empty result",
        )
    # An alias as the pin, an anchor on another field, and the scalar
    # spellings are no concern.
    for spelling in (
        "digest: *d",
        "digest: 'it''s' # c",
        '"digest": "a\\"b"',
        "digest: sha256:x#y",
        "digest:",
    ):
        text = f"saved: &d x\n{head}    {spelling}\n    note: &n y\n"
        got = outcome(text, BRIDGE)
        check(
            f"a pin written as {spelling!r} is pinned",
            got.count(f'    digest: "{BRIDGE["bridge"]}"\n') == 1
            and got.endswith("    note: &n y\n"),
            got.splitlines()[0][:80] if got else "empty result",
        )


def test_unrequested_repeat_is_left_alone() -> None:
    text = "images:\n" + block("bridge") + block("server") + "  server:\n"
    got = outcome(text, BRIDGE)
    check(
        "a repeated block of a component not requested is left alone",
        got.count(f"{BASE}/bridge\n") == 1 and got.endswith("  server:\n"),
        got.splitlines()[0][:80] if got else "empty result",
    )


def test_fields_are_still_counted() -> None:
    repeated = "images:\n" + block("bridge") + "    tag: v0.1.7\n"
    got = outcome(repeated, BRIDGE)
    check(
        "a repeated field is still refused",
        got == "PinError: bridge.tag appears more than once",
        got.splitlines()[0][:80],
    )
    missing = "images:\n" + block("bridge").replace("    tag: v0.1.6\n", "")
    got = outcome(missing, BRIDGE)
    check(
        "a missing field is still refused",
        got == "PinError: not found in values.yaml: bridge.tag",
        got.splitlines()[0][:80],
    )
    got = outcome(VALUES, {"proxy": BRIDGE["bridge"]})
    check(
        "a component the file does not hold is still refused",
        got.startswith("PinError: not found in values.yaml: proxy."),
        got.splitlines()[0][:80],
    )


def run_script(
    values: Path, digests: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    args = [sys.executable, str(SCRIPT), "--values", str(values)]
    args += ["--image-base", BASE, "--tag", TAG]
    for name, digest in digests.items():
        args += ["--digest", f"{name}={digest}"]
    return subprocess.run(args, capture_output=True, text=True, check=False)


def test_script_leaves_a_refused_file_alone(tmp: Path) -> None:
    text = REPEATED_BLOCKS["a second block with no pin field"]
    values = tmp / "repeated.yaml"
    _ = values.write_text(text, encoding="utf-8")
    done = run_script(values, BRIDGE)
    check(
        "the script exits 1 on a repeated block",
        done.returncode == 1
        and done.stderr.strip() == "error: bridge appears more than once",
        f"exit {done.returncode}, stderr {done.stderr.strip()[:60]!r}",
    )
    check(
        "and leaves the file as it was",
        values.read_text(encoding="utf-8") == text,
        "compared with the text written",
    )


def test_chart_values_still_pin(tmp: Path) -> None:
    values = tmp / "values.yaml"
    original = CHART_VALUES.read_text(encoding="utf-8")
    _ = values.write_text(original, encoding="utf-8")
    done = run_script(values, ALL)
    pinned = values.read_text(encoding="utf-8")
    written = [new_pins(name) in pinned for name in COMPONENTS]
    changed = sum(
        before != after
        for before, after in zip(
            original.splitlines(), pinned.splitlines(), strict=False
        )
    )
    check(
        "the chart's own values.yaml pins all three components",
        done.returncode == 0 and all(written),
        f"exit {done.returncode}, written {written}"
        + (f", stderr {done.stderr.strip()[:60]!r}" if done.returncode else ""),
    )
    check(
        "and no other line of it changes",
        len(pinned.splitlines()) == len(original.splitlines())
        and changed == 3 * len(COMPONENTS),
        f"{len(pinned.splitlines())} lines, {changed} changed",
    )


def main() -> int:
    print("Tests for build-scripts/pin-chart-images.py")
    print(f"script: {SCRIPT}")
    print()
    test_rewrites_each_field_once()
    test_repeated_block_is_refused()
    test_repeated_mapping_is_refused()
    test_other_spellings_are_refused()
    test_other_field_spellings_are_pinned()
    test_unreadable_keys_are_refused()
    test_merge_keys_are_refused()
    test_other_spellings_open_no_block()
    test_unread_sibling_ends_the_component()
    test_multiline_values()
    test_pins_other_than_scalars_are_refused()
    test_unrequested_repeat_is_left_alone()
    test_fields_are_still_counted()
    with tempfile.TemporaryDirectory() as tmp:
        test_script_leaves_a_refused_file_alone(Path(tmp))
        test_chart_values_still_pin(Path(tmp))
    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILED: {FAILURES}")
        return 1
    print("a requested component is pinned only where its block appears once")
    return 0


if __name__ == "__main__":
    sys.exit(main())
