# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
#
# Fuzz harness for build-scripts/crypt_compat.py, the module the server
# and bridge images install as their interpreter's `crypt`. Sigul calls
# crypt() to check admin passwords, so a client-supplied password
# reaches it.
#
# Fuzz:      python test/fuzz_crypt_compat.py [libFuzzer options] [dir ...]
# Replay:    python test/fuzz_crypt_compat.py <file> [<file> ...]
# No Atheris: python3 test/test_fuzz_replay.py replays every seed.
#
# The contract checked, in crypt()'s own words:
#   - "Returns: The hashed password string in crypt format, or - for
#     placeholder/invalid salts - a deterministic non-crypt string that
#     will never equal a real crypt result and will never equal the
#     salt itself."  It documents no exception: "raising here would
#     crash the request handler".
#   - "Format: $6$salt or $6$rounds=N$salt", and `rounds = 5000` when
#     N is absent or does not parse as a number.
#
# passlib is not available to the fuzz job, so a stub `passlib.hash`
# stands in for it. The stub records the rounds, salt and secret each
# hash is asked for, and formats its result as SHA-crypt does
# (`$6$[rounds=N$]salt$hash`, `rounds=` omitted at 5000), so a stored
# hash can be fed back in as the salt. It records the secret as given,
# str or bytes, since passlib measures a str in characters, and hashes
# a str as strict UTF-8, as passlib does. It does not model passlib's own salt
# alphabet, salt length, rounds range or NUL-byte refusals.

# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false, reportAny=false
# pyright: reportAttributeAccessIssue=false
#
# atheris ships no complete type information.

from __future__ import annotations

import hashlib
import importlib.util
import string
import sys
import tempfile
import types
from collections.abc import Callable
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parent.parent / "build-scripts/crypt_compat.py"

DEFAULT_ROUNDS = 5000
SHA512_PREFIX = "$6$"
ROUNDS_PREFIX = "rounds="
# Every crypt(3) result starts with "$" (modular formats), "_" (BSDi)
# or a character of the DES salt alphabet.
CRYPT_FIRST_CHARS = frozenset(string.ascii_letters + string.digits + "./$_")

# One recorded call to the stub: rounds, salt, and the secret as given.
Call = tuple[int, str, str | bytes]
CryptFn = Callable[[str | bytes, str], str]


def stub_hash(rounds: int, salt: str, secret: str | bytes) -> str:
    """Format a SHA-crypt-shaped string for the stub's inputs."""
    digest = hashlib.sha512(
        str(rounds).encode("ascii")
        + b"$"
        + salt.encode("utf-8", "surrogatepass")
        + b"$"
        + (secret.encode("utf-8") if isinstance(secret, str) else secret)
    ).hexdigest()
    rounds_field = "" if rounds == DEFAULT_ROUNDS else f"{ROUNDS_PREFIX}{rounds}$"
    return f"{SHA512_PREFIX}{rounds_field}{salt}${digest}"


class StubHasher:
    """What ``sha512_crypt.using(...)`` returns."""

    def __init__(self, calls: list[Call], rounds: int, salt: str) -> None:
        self._calls: list[Call] = calls
        self._rounds: int = rounds
        self._salt: str = salt

    def hash(self, secret: str | bytes) -> str:
        """Hash ``secret``, encoding a str as strict UTF-8 as passlib does."""
        data = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
        self._calls.append((self._rounds, self._salt, secret))
        return stub_hash(self._rounds, self._salt, data)


class StubSha512Crypt:
    """Stand-in for ``passlib.hash.sha512_crypt``."""

    def __init__(self) -> None:
        self.calls: list[Call] = []

    def using(self, *, rounds: int, salt: str) -> StubHasher:
        """Bind rounds and salt, as passlib's ``using()`` does."""
        return StubHasher(self.calls, rounds, salt)


STUB = StubSha512Crypt()


def load_crypt_compat() -> types.ModuleType:
    """Load crypt_compat.py by path against the stub passlib."""
    passlib = types.ModuleType("passlib")
    passlib_hash = types.ModuleType("passlib.hash")
    setattr(passlib_hash, "sha512_crypt", STUB)  # noqa: B010
    setattr(passlib, "hash", passlib_hash)  # noqa: B010
    sys.modules["passlib"] = passlib
    sys.modules["passlib.hash"] = passlib_hash
    spec = importlib.util.spec_from_file_location("crypt_compat_fuzzed", MODULE_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {MODULE_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CRYPT_COMPAT = load_crypt_compat()
CRYPT: CryptFn = CRYPT_COMPAT.crypt


def decode_input(data: bytes) -> tuple[str | bytes, str]:
    """Split fuzz bytes into a password and a salt.

    Byte 0 bit 0 picks a bytes password (set) or a str one (clear);
    bytes 1-2 are the password's length, big-endian, so a password can
    be up to 65535 bytes; the salt is the rest. Text is decoded with
    surrogateescape, so undecodable bytes become lone surrogates.
    """
    flags = data[0] if data else 0
    length = int.from_bytes(data[1:3], "big")
    raw_word = data[3 : 3 + length]
    raw_salt = data[3 + length :]
    word: str | bytes = (
        raw_word if flags & 1 else raw_word.decode("utf-8", "surrogateescape")
    )
    return word, raw_salt.decode("utf-8", "surrogateescape")


def encode_input(word: str | bytes, salt: str) -> bytes:
    """Inverse of decode_input, for writing seeds."""
    if isinstance(word, bytes):
        flags, raw_word = 1, word
    else:
        flags, raw_word = 0, word.encode("utf-8", "surrogateescape")
    return (
        bytes([flags])
        + len(raw_word).to_bytes(2, "big")
        + raw_word
        + salt.encode("utf-8", "surrogateescape")
    )


def expected_sha512_call(salt: str) -> tuple[int, str]:
    """The rounds and salt a ``$6$`` salt names, derived from its text.

    The rounds field is everything between ``rounds=`` and the next
    ``$``; a field that int() refuses means the 5000 default.
    """
    first, _, remainder = salt[len(SHA512_PREFIX) :].partition("$")
    if not first.startswith(ROUNDS_PREFIX):
        return DEFAULT_ROUNDS, first
    try:
        rounds = int(first[len(ROUNDS_PREFIX) :])
    except ValueError:
        rounds = DEFAULT_ROUNDS
    return rounds, remainder.partition("$")[0]


def expected_secret(word: str | bytes) -> str | bytes | None:
    """What the hash must be given, where the password defines it.

    passlib measures a str in characters, so a password with a UTF-8
    form must reach it as that str: UTF-8 bytes as their decoded str.
    Bytes that are not UTF-8 go as given.
    """
    if isinstance(word, bytes):
        try:
            return word.decode("utf-8")
        except UnicodeDecodeError:
            return word
    try:
        _ = word.encode("utf-8")
        return word
    except UnicodeEncodeError:
        # A lone surrogate has no UTF-8 form; any deterministic secret
        # will do, so only "does not raise" and determinism are checked.
        return None


def verify_crypt(
    word: str | bytes,
    salt: str,
    result: object,
    calls: list[Call],
    crypt_fn: CryptFn,
) -> None:
    """Raise AssertionError if ``result`` breaks crypt()'s contract.

    ``calls`` holds what the stub was asked to hash while ``result``
    was produced; ``crypt_fn`` is called again for determinism and,
    on the SHA-512 path, to verify ``result`` against itself. Messages
    name the property, never the password or salt.
    """
    if type(result) is not str:
        raise AssertionError("crypt() did not return a str")
    if not salt.startswith(SHA512_PREFIX):
        if calls:
            raise AssertionError("placeholder salt reached the SHA-512 hash")
        if result == salt:
            raise AssertionError("placeholder result equals the salt")
        if not result or result[0] in CRYPT_FIRST_CHARS:
            raise AssertionError("placeholder result could be a crypt hash")
        if crypt_fn(word, salt) != result:
            raise AssertionError("placeholder result is not deterministic")
        return

    if len(calls) != 1:
        raise AssertionError("$6$ salt did not hash exactly once")
    rounds, salt_value, secret = calls[0]
    want_rounds, want_salt = expected_sha512_call(salt)
    if type(rounds) is not int or rounds != want_rounds:
        raise AssertionError("hash used rounds the salt does not name")
    if salt_value != want_salt:
        raise AssertionError("hash used a salt the salt string does not name")
    want_secret = expected_secret(word)
    if want_secret is not None and (
        type(secret) is not type(want_secret) or secret != want_secret
    ):
        raise AssertionError("hash was not given the password as it should be")
    if result != stub_hash(want_rounds, want_salt, secret):
        raise AssertionError("crypt() did not return the hash unchanged")
    if crypt_fn(word, salt) != result:
        raise AssertionError("$6$ result is not deterministic")
    # A salt value starting "rounds=" would read back as a rounds field;
    # passlib refuses "=" in a salt, so it never stores such a hash.
    if not want_salt.startswith(ROUNDS_PREFIX) and crypt_fn(word, result) != result:
        raise AssertionError("a stored hash does not verify its own password")


def check(data: bytes) -> None:
    """Run one fuzz input through crypt() and its contract."""
    word, salt = decode_input(data)
    STUB.calls.clear()
    result = CRYPT(word, salt)
    calls = list(STUB.calls)
    verify_crypt(word, salt, result, calls, CRYPT)


_STORED = stub_hash(DEFAULT_ROUNDS, "abc", b"pw")

SEED_CASES: tuple[tuple[str | bytes, str], ...] = (
    ("pw", "xx"),
    ("pw", ""),
    ("pw", "$6"),
    ("pw", "!xx!invalid-crypt-salt"),
    ("pw", "$5$abc"),
    ("pw", "$6$"),
    ("pw", "$6$abc"),
    ("pw", "$6$abc$"),
    ("pw", _STORED),
    ("pw", "$6$rounds=5000$abc"),
    ("pw", "$6$rounds=6000$abc"),
    ("pw", "$6$rounds=6000$abc$def"),
    ("pw", "$6$rounds=6000"),
    ("pw", "$6$rounds=$abc"),
    ("pw", "$6$rounds=abc$def"),
    ("pw", "$6$rounds=-1$abc"),
    ("pw", "$6$rounds= 7_000 $abc"),
    ("pw", "$6$rounds=" + "9" * 5000 + "$abc"),
    ("pw", "$6$rounds=6000$rounds=7000$abc"),
    ("", "$6$abc"),
    ("p\u00e4ssw\u00f6rd \u2603", "$6$abc"),
    (b"pw", "$6$abc"),
    (b"p\xc3\xa4ss", "$6$abc"),
    (b"pw", "xx"),
    # Raised UnicodeDecodeError / UnicodeEncodeError before #229's fix.
    (b"\xff", "$6$abc"),
    (b"\xff", "xx"),
    (b"\xed\xb2\x80", "$6$abc"),
    ("\udcff", "$6$abc"),
    ("p\udc80w", "xx"),
    # Hashed with 6000 rounds, not the default, before #229's fix.
    ("pw", "$6$rounds=6000=1$abc"),
    ("pw", "$6$rounds=6000="),
    ("x" * 4096, "$6$rounds=6000$" + "s" * 4096),
)
SEEDS: tuple[bytes, ...] = tuple(encode_input(w, s) for w, s in SEED_CASES)


def main() -> None:
    """Fuzz crypt() under Atheris, from the seeds unless given files."""
    import atheris  # type: ignore[import-not-found]  # pyright: ignore[reportMissingModuleSource]

    args = list(sys.argv)
    if not any(Path(arg).is_file() for arg in args[1:]):
        seed_dir = tempfile.mkdtemp(prefix="fuzz-crypt-compat-seeds-")
        for index, seed in enumerate(SEEDS):
            _ = (Path(seed_dir) / f"seed-{index:03d}").write_bytes(seed)
        args.append(seed_dir)
    atheris.instrument_all()
    _ = atheris.Setup(args, check)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
