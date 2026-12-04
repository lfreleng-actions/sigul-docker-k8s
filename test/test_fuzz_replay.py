# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
#
# Replays the fuzz harnesses' seeds without Atheris (#229).
#
# Each harness under test/ (fuzz_*.py) checks a documented contract;
# the central fuzz job runs them under Atheris. This script runs every
# seed through each harness's check, and shows each oracle rejecting a
# deliberately wrong result, so an oracle that would pass anything
# fails here.
#
#   python3 test/test_fuzz_replay.py
#
# Labels and details name properties only: nothing derived from a
# password or salt is printed.

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fuzz_crypt_compat as fc  # noqa: E402
import fuzz_pin_chart_images as fp  # noqa: E402

FAILURES: list[str] = []


def check(label: str, ok: bool, detail: str) -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {label}: {detail}")
    if not ok:
        FAILURES.append(label)


def replay(name: str, seeds: tuple[bytes, ...], fn: Callable[[bytes], None]) -> None:
    """Run every seed through ``fn``; any exception fails that seed."""
    failed: list[int] = []
    for index, seed in enumerate(seeds):
        try:
            fn(seed)
        except Exception as error:  # noqa: BLE001 - report every failing seed
            print(f"  seed {index}: {type(error).__name__}")
            failed.append(index)
    check(
        f"{name}: every seed holds",
        not failed,
        f"{len(seeds)} seeds, failing: {failed or 'none'}",
    )


def rejects(label: str, fn: Callable[[], None]) -> None:
    """The oracle call ``fn`` must raise AssertionError."""
    try:
        fn()
    except AssertionError:
        check(label, True, "oracle rejected it")
        return
    check(label, False, "oracle accepted a wrong result")


def accepts(label: str, fn: Callable[[], None]) -> None:
    """The oracle call ``fn`` must return."""
    try:
        fn()
    except AssertionError as error:
        check(label, False, f"oracle refused a right result: {error}")
        return
    check(label, True, "oracle accepted it")


def crypt_controls() -> None:
    """Each crypt() oracle property rejects a wrong result."""
    real = fc.CRYPT
    placeholder = "xx"
    sha = "$6$rounds=6000$abc"

    def run(word: str | bytes, salt: str) -> tuple[str, list[fc.Call]]:
        fc.STUB.calls.clear()
        result = real(word, salt)
        return result, list(fc.STUB.calls)

    p_result, p_calls = run("pw", placeholder)
    s_result, s_calls = run("pw", sha)
    rounds, salt_value, secret = s_calls[0]

    accepts(
        "crypt: the real placeholder result",
        lambda: fc.verify_crypt("pw", placeholder, p_result, p_calls, real),
    )
    accepts(
        "crypt: the real $6$ result",
        lambda: fc.verify_crypt("pw", sha, s_result, s_calls, real),
    )
    rejects(
        "crypt: a result that is not a str",
        lambda: fc.verify_crypt("pw", sha, s_result.encode(), s_calls, real),
    )
    rejects(
        "crypt: a placeholder result equal to the salt",
        lambda: fc.verify_crypt(
            "pw", placeholder, placeholder, p_calls, lambda w, s: placeholder
        ),
    )
    rejects(
        "crypt: a placeholder result shaped like a crypt hash",
        lambda: fc.verify_crypt(
            "pw", placeholder, "$6$x", p_calls, lambda w, s: "$6$x"
        ),
    )
    rejects(
        "crypt: a placeholder result in the DES alphabet",
        lambda: fc.verify_crypt(
            "pw", placeholder, "abcdefghijklm", p_calls, lambda w, s: "abcdefghijklm"
        ),
    )
    rejects(
        "crypt: an empty placeholder result",
        lambda: fc.verify_crypt("pw", placeholder, "", p_calls, lambda w, s: ""),
    )
    rejects(
        "crypt: a placeholder salt that reached the hash",
        lambda: fc.verify_crypt("pw", placeholder, p_result, s_calls, real),
    )
    counter = iter(range(1_000_000))
    rejects(
        "crypt: a placeholder result that changes between calls",
        lambda: fc.verify_crypt(
            "pw", placeholder, p_result, p_calls, lambda w, s: f"!{next(counter)}"
        ),
    )
    rejects(
        "crypt: a $6$ salt that never reached the hash",
        lambda: fc.verify_crypt("pw", sha, s_result, [], real),
    )
    rejects(
        "crypt: a $6$ salt hashed twice",
        lambda: fc.verify_crypt("pw", sha, s_result, s_calls * 2, real),
    )
    rejects(
        "crypt: the default rounds where the salt names 6000",
        lambda: fc.verify_crypt(
            "pw", sha, s_result, [(fc.DEFAULT_ROUNDS, salt_value, secret)], real
        ),
    )
    rejects(
        "crypt: rounds of True where the salt names 1",
        lambda: fc.verify_crypt(
            "pw",
            "$6$rounds=1$abc",
            fc.stub_hash(1, "abc", b"pw"),
            [(True, "abc", b"pw")],
            real,
        ),
    )
    rejects(
        "crypt: a salt value other than the one named",
        lambda: fc.verify_crypt(
            "pw", sha, s_result, [(rounds, salt_value + "x", secret)], real
        ),
    )
    rejects(
        "crypt: a password other than the one given",
        lambda: fc.verify_crypt(
            "pw", sha, s_result, [(rounds, salt_value, b"pW")], real
        ),
    )
    rejects(
        "crypt: a result other than the hash's",
        lambda: fc.verify_crypt("pw", sha, s_result + "x", s_calls, real),
    )
    rejects(
        "crypt: a $6$ result that changes between calls",
        lambda: fc.verify_crypt("pw", sha, s_result, s_calls, lambda w, s: "$6$y"),
    )

    def no_round_trip(_word: str | bytes, salt: str) -> str:
        return s_result if salt == sha else "$6$other"

    rejects(
        "crypt: a stored hash that does not verify its password",
        lambda: fc.verify_crypt("pw", sha, s_result, s_calls, no_round_trip),
    )


def crypt_regressions() -> None:
    """Inputs the harness found raising before they were fixed."""
    for label, word in (
        ("bytes that are not UTF-8", b"\xff"),
        ("a str with a lone surrogate", "\udcff"),
    ):
        fc.STUB.calls.clear()
        for kind, salt in (("a placeholder", "xx"), ("a $6$", "$6$abc")):
            name = f"crypt: {label} with {kind} salt does not raise"
            try:
                result = fc.CRYPT(word, salt)
            except UnicodeError:
                check(name, False, "UnicodeError")
                continue
            check(name, type(result) is str, "returns a str")
    fc.STUB.calls.clear()
    as_bytes = fc.CRYPT(b"p\xc3\xa4ss", "$6$abc")
    as_str = fc.CRYPT("p\u00e4ss", "$6$abc")
    check(
        "crypt: UTF-8 bytes hash as their decoded str did",
        as_bytes == as_str and fc.STUB.calls[0][2] == fc.STUB.calls[1][2],
        "same result, same secret",
    )
    fc.STUB.calls.clear()
    _ = fc.CRYPT("pw", "$6$rounds=6000=1$abc")
    check(
        "crypt: a rounds field that is not a number means 5000",
        [call[0] for call in fc.STUB.calls] == [fc.DEFAULT_ROUNDS],
        "rounds=6000=1 hashes with the default rounds",
    )


def pin_controls() -> None:
    """Each parse_digest() and pin_images() oracle property rejects a wrong result."""
    good = f"bridge={fp.ALL[0].split('=', 1)[1]}"
    parts = ("bridge", good.split("=", 1)[1])
    other = "sha256:" + "9" * 64
    refusal = fp.PinError("refused")

    accepts(
        "parse_digest: the real parts",
        lambda: fp.verify_parse_digest(good, fp.parse_digest(good)),
    )
    try:
        _ = fp.parse_digest("")
    except fp.PinError:
        check("parse_digest: an empty argument is refused", True, "PinError")
    else:
        check("parse_digest: an empty argument is refused", False, "accepted")
    rejects(
        "parse_digest: a malformed argument accepted",
        lambda: fp.verify_parse_digest("bridge=sha256:" + "A" * 64, parts),
    )
    rejects(
        "parse_digest: a malformed argument refused with ValueError",
        lambda: fp.verify_parse_digest("bridge", ValueError("refused")),
    )
    rejects(
        "parse_digest: a well-formed argument refused",
        lambda: fp.verify_parse_digest(good, refusal),
    )
    rejects(
        "parse_digest: another digest returned",
        lambda: fp.verify_parse_digest(good, ("bridge", other)),
    )
    rejects(
        "parse_digest: the parts swapped",
        lambda: fp.verify_parse_digest(good, (parts[1], parts[0])),
    )

    text = fp.VALUES
    digests = dict(fp.parse_digest(arg) for arg in fp.ALL)
    real_out: str = fp.pin_images(text, fp.BASE, fp.TAG, dict(digests))

    def real_rerun(new_text: str) -> str:
        return fp.pin_images(new_text, fp.BASE, fp.TAG, dict(digests))

    def verify(outcome: object, rerun: fp.PinFn = real_rerun) -> Callable[[], None]:
        return lambda: fp.verify_pin(text, fp.BASE, fp.TAG, digests, outcome, rerun)

    def refuse_rerun(_new_text: str) -> str:
        raise fp.PinError("refused")

    accepts("pin_images: the real result", verify(real_out))
    rejects("pin_images: the pins left as they were", verify(text))
    rejects(
        "pin_images: another line changed",
        verify(real_out.replace("replicaCount: 1", "replicaCount: 2")),
    )
    rejects(
        "pin_images: the repositories of two components swapped",
        verify(
            real_out.replace("/bridge\n", "/TMP\n")
            .replace("/server\n", "/bridge\n")
            .replace("/TMP\n", "/server\n")
        ),
    )
    rejects("pin_images: a line added", verify(real_out + "extra: 1\n"))
    rejects("pin_images: a result that is not a str", verify(real_out.encode()))
    rejects("pin_images: every field found but PinError raised", verify(refusal))
    rejects(
        "pin_images: a second run that changes the output",
        verify(real_out, lambda new_text: new_text + "x"),
    )
    rejects(
        "pin_images: a second run that refuses the output",
        verify(real_out, refuse_rerun),
    )
    missing = {"signer": "sha256:" + "d" * 64}
    rejects(
        "pin_images: a missing component not refused",
        lambda: fp.verify_pin(text, fp.BASE, fp.TAG, missing, text, real_rerun),
    )
    rejects(
        "pin_images: a missing component refused with ValueError",
        lambda: fp.verify_pin(
            text, fp.BASE, fp.TAG, missing, ValueError("refused"), real_rerun
        ),
    )
    surrogate = "\udc80\n"
    rejects(
        "pin_images: a result that does not encode as UTF-8",
        lambda: fp.verify_pin(surrogate, fp.BASE, fp.TAG, {}, surrogate, real_rerun),
    )

    bridge = dict(fp.parse_digest(arg) for arg in fp.ALL[:1])

    def same_text(new_text: str) -> str:
        return new_text

    def verify_dup(dup_text: str, outcome: object) -> Callable[[], None]:
        return lambda: fp.verify_pin(
            dup_text, fp.BASE, fp.TAG, bridge, outcome, same_text
        )

    for index, (_, _, _, dup_text) in enumerate(fp.KNOWN_DEFECT_CASES):
        rewritten = dup_text.replace("old/bridge", "owner/repo/bridge")
        rejects(
            f"pin_images: a repeated component block {index} accepted",
            verify_dup(dup_text, rewritten),
        )
        accepts(
            f"pin_images: a repeated component block {index} refused",
            verify_dup(dup_text, refusal),
        )


def pin_framing() -> None:
    """Every seed's header and text survive encoding, empty fields too."""
    cases: tuple[tuple[str, str, list[str], str], ...] = (
        *fp.SEED_CASES,
        *fp.KNOWN_DEFECT_CASES,
        ("", "", [], ""),
        ("", "", ["", ""], ""),
        ("", "", [""], "\x00\x00text"),
    )
    lost = [
        index
        for index, case in enumerate(cases)
        if fp.decode_input(fp.encode_input(*case)) != case
    ]
    check(
        "pin-chart-images: seed framing round-trips",
        not lost,
        f"{len(cases)} cases, lost: {lost or 'none'}",
    )
    empty_tag = fp.encode_input(fp.BASE, "", fp.ALL[:1], fp.VALUES)
    check(
        "pin-chart-images: an empty tag keeps its --digest argument",
        fp.decode_input(empty_tag) == (fp.BASE, "", fp.ALL[:1], fp.VALUES),
        "header and text as given",
    )
    check(
        "pin-chart-images: input that ends in the header",
        fp.decode_input(b"\x02a\x00b") == ("a", "b", ["", ""], "")
        and fp.decode_input(b"") == ("", "", [], ""),
        "missing fields and text are empty",
    )


def pin_known_defects() -> None:
    """Inputs pin_images() accepts against its contract, still caught."""
    for index, seed in enumerate(fp.KNOWN_DEFECTS):
        try:
            fp.check(seed)
        except AssertionError:
            caught = True
        else:
            caught = False
        check(
            f"pin_images: known defect {index} still caught",
            caught,
            "if this fails, the script refuses it now: move it to SEED_CASES",
        )


def main() -> int:
    replay("crypt_compat", fc.SEEDS, fc.check)
    crypt_controls()
    crypt_regressions()
    replay("pin-chart-images", fp.SEEDS, fp.check)
    pin_controls()
    pin_framing()
    pin_known_defects()

    if FAILURES:
        print(f"\n{len(FAILURES)} check(s) failed:")
        for label in FAILURES:
            print(f"  - {label}")
        return 1
    print("\nAll checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
