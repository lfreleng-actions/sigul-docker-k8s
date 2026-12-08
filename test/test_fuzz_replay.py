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

import importlib
import importlib.util
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Protocol, cast

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fuzz_crypt_compat as fc  # noqa: E402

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
            "pw", sha, s_result, [(rounds, salt_value, "pW")], real
        ),
    )
    rejects(
        "crypt: a str password handed to the hash as bytes",
        lambda: fc.verify_crypt(
            "pw", sha, s_result, [(rounds, salt_value, b"pw")], real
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
    rejects(
        "crypt: an accepted password that reached the hash as None",
        lambda: fc.verify_crypt(
            "pw", sha, s_result, [(rounds, salt_value, None)], real
        ),
    )
    rejects(
        "crypt: garbage for a password the backend accepts",
        lambda: fc.verify_crypt("pw", sha, "!" + sha, s_calls, lambda w, s: "!" + sha),
    )

    nul = b"p\x00w"
    n_result, n_calls = run(nul, sha)
    bad_rounds = "$6$rounds=999$abc"
    r_result, r_calls = run("pw", bad_rounds)
    accepts(
        "crypt: the real result for a refused password",
        lambda: fc.verify_crypt(nul, sha, n_result, n_calls, real),
    )
    accepts(
        "crypt: the real result for refused rounds",
        lambda: fc.verify_crypt("pw", bad_rounds, r_result, r_calls, real),
    )
    hashed = fc.stub_hash(rounds, salt_value, nul)
    rejects(
        "crypt: a hash for a password the backend refuses",
        lambda: fc.verify_crypt(nul, sha, hashed, n_calls, lambda w, s: hashed),
    )
    rejects(
        "crypt: a refused password's result equal to the salt",
        lambda: fc.verify_crypt(nul, sha, sha, n_calls, lambda w, s: sha),
    )
    rejects(
        "crypt: a refused password's result that changes between calls",
        lambda: fc.verify_crypt(
            nul, sha, n_result, n_calls, lambda w, s: f"!{next(counter)}"
        ),
    )
    r_hashed = fc.stub_hash(999, "abc", b"pw")
    rejects(
        "crypt: a hash for rounds the backend refuses",
        lambda: fc.verify_crypt(
            "pw", bad_rounds, r_hashed, r_calls, lambda w, s: r_hashed
        ),
    )
    rejects(
        "crypt: refused rounds whose result equals the salt",
        lambda: fc.verify_crypt(
            "pw", bad_rounds, bad_rounds, r_calls, lambda w, s: bad_rounds
        ),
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
    for label, word, salt in (
        ("a password with a NUL byte", b"p\x00w", "$6$abc"),
        ("a password over 4096 characters", "x" * 4097, "$6$abc"),
        ("a password over 4096 two-byte characters", "\u00e4" * 4097, "$6$abc"),
        ("rounds below 1000", "pw", "$6$rounds=-1$abc"),
        ("a salt over 16 characters", "pw", "$6$" + "a" * 17),
        ("a salt outside [./0-9A-Za-z]", "pw", "$6$a!c"),
    ):
        name = f"crypt: {label} returns non-crypt garbage"
        try:
            result = fc.CRYPT(word, salt)
        except ValueError:
            check(name, False, "ValueError")
            continue
        check(
            name,
            type(result) is str
            and result[:1] not in fc.CRYPT_FIRST_CHARS
            and result != salt,
            "no exception, no crypt-shaped result",
        )

    for label, word in (
        ("4096 two-byte characters", "\u00e4" * 4096),
        ("4096 two-byte characters as UTF-8 bytes", ("\u00e4" * 4096).encode()),
    ):
        result = fc.CRYPT(word, "$6$abc")
        check(
            f"crypt: {label} hash and verify",
            result.startswith(fc.SHA512_PREFIX) and fc.CRYPT(word, result) == result,
            "passlib counts a str in characters",
        )


class Hasher(Protocol):
    def hash(self, secret: str | bytes) -> str: ...


class Backend(Protocol):
    def using(self, *, rounds: int, salt: str) -> Hasher: ...


def load_real_crypt() -> tuple[fc.CryptFn, Backend] | None:
    """crypt() bound to the real passlib, or None where it is absent."""
    stubs: dict[str, types.ModuleType] = {
        name: sys.modules.pop(name)
        for name in ("passlib", "passlib.hash")
        if name in sys.modules
    }
    try:
        try:
            passlib_hash = importlib.import_module("passlib.hash")
        except ImportError:
            return None
        spec = importlib.util.spec_from_file_location(
            "crypt_compat_real", fc.MODULE_PATH
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load {fc.MODULE_PATH}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return (
            cast("fc.CryptFn", module.crypt),
            cast("Backend", passlib_hash.sha512_crypt),
        )
    finally:
        sys.modules.update(stubs)


def real_backend() -> None:
    """Check the stub's refusals and every seed against real passlib.

    The images pin passlib (build-scripts/requirements/sigul.txt); the
    replay needs no passlib, so this runs only where one is installed.
    """
    loaded = load_real_crypt()
    if loaded is None:
        print("SKIP  crypt: real passlib: not installed")
        return
    real_crypt, backend = loaded
    disagree: list[int] = []
    failed: list[int] = []
    for index, (word, salt) in enumerate(fc.SEED_CASES):
        refused = False
        if salt.startswith(fc.SHA512_PREFIX):
            rounds, salt_value = fc.expected_sha512_call(salt)
            want = fc.expected_secret(word)
            secret = (
                want if want is not None else str(word).encode("utf-8", "surrogatepass")
            )
            try:
                _ = backend.using(rounds=rounds, salt=salt_value).hash(secret)
            except ValueError:
                refused = True
            stub_refused = fc.params_refused(rounds, salt_value) or fc.secret_refused(
                secret
            )
            if refused != stub_refused:
                disagree.append(index)
        try:
            result = real_crypt(word, salt)
        except Exception as error:  # noqa: BLE001 - report every failing seed
            print(f"  seed {index}: {type(error).__name__}")
            failed.append(index)
            continue
        if type(result) is not str or result == salt:
            failed.append(index)
        elif salt.startswith(fc.SHA512_PREFIX) and not refused:
            if (
                not result.startswith(fc.SHA512_PREFIX)
                or real_crypt(word, result) != result
            ):
                failed.append(index)
        elif result[:1] in fc.CRYPT_FIRST_CHARS:
            failed.append(index)
    check(
        "crypt: the stub refuses what real passlib refuses",
        not disagree,
        f"{len(fc.SEED_CASES)} seeds, disagreeing: {disagree or 'none'}",
    )
    check(
        "crypt: every seed holds against real passlib",
        not failed,
        f"{len(fc.SEED_CASES)} seeds, failing: {failed or 'none'}",
    )


def main() -> int:
    replay("crypt_compat", fc.SEEDS, fc.check)
    crypt_controls()
    crypt_regressions()
    real_backend()

    if FAILURES:
        print(f"\n{len(FAILURES)} check(s) failed:")
        for label in FAILURES:
            print(f"  - {label}")
        return 1
    print("\nAll checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
