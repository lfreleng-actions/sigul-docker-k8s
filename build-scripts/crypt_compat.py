#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2025 The Linux Foundation

"""
Compatibility shim for the crypt module (removed in Python 3.13).

This module provides a drop-in replacement for the standard library crypt module
that was deprecated in Python 3.11 and removed in Python 3.13.

The server and bridge images install it as the ``crypt`` module of their
Python 3.15 interpreter, so it targets Python 3.13+ only and provides just
``crypt()``, the function Sigul calls.  It uses passlib to provide
SHA-512 password hashing compatible with the original crypt.crypt() function.
"""

try:
    from passlib.hash import sha512_crypt
except ImportError as exc:
    raise ImportError(
        "passlib is required for crypt module compatibility in "
        + "Python 3.13+. Install it with: pip install passlib"
    ) from exc


def crypt(word: str | bytes, salt: str) -> str:
    """
    Hash a password using SHA-512 crypt.

    Args:
        word: The password to hash (str or bytes)
        salt: The salt string.  Real callers will pass an
              ``$6$...`` SHA-512 crypt salt; legacy code may
              also pass a non-crypt placeholder (Sigul, for
              example, intentionally calls
              ``crypt(password, 'xx')`` as a timing-attack
              guard when the user does not exist).

    Returns:
        The hashed password string in crypt format, or - for
        placeholder/invalid salts, and for a password or salt
        the SHA-512 backend refuses - a deterministic non-crypt
        string that will never equal a real crypt result and
        will never equal the salt itself.  This mirrors the
        POSIX ``crypt(3)`` contract that some libcs implement
        (return non-matching garbage rather than raising).
    """
    # passlib checks a password's length before it encodes a str, so a
    # str is measured in characters and bytes in bytes.  Hand it a str
    # wherever the password has a UTF-8 form, as before, so a password
    # it accepted still hashes.  Fall back to bytes only where there is
    # none: bytes that are not UTF-8 go as given, and a str holding a
    # lone surrogate, which passlib's strict UTF-8 encode would raise
    # on, is encoded with surrogatepass.  Neither may raise.
    secret: str | bytes
    if isinstance(word, bytes):
        try:
            secret = word.decode("utf-8")
        except UnicodeDecodeError:
            secret = word
    else:
        try:
            _ = word.encode("utf-8")
            secret = word
        except UnicodeEncodeError:
            secret = word.encode("utf-8", "surrogatepass")

    # Tolerate non-SHA-512 salts the way POSIX crypt(3) does.
    # Sigul's authenticate_admin uses crypt(password, 'xx') as a
    # constant-time placeholder when the user lookup misses;
    # raising here would crash the request handler with a
    # ValueError and the parent server would exit on the next
    # waitpid() with 'Child died with status 512'.  Return a
    # value that:
    #   * is deterministic,
    #   * is not equal to the input salt (so the caller's
    #     ``crypt(pw, x) != x`` check fires and auth_fail runs),
    #   * does not look like a valid crypt hash.
    # NOTE: this fast-path does NOT preserve the timing parity
    # the upstream timing-attack guard relies on - it returns
    # immediately rather than performing equivalent work to the
    # SHA-512 path.  Re-implementing parity here would require
    # invoking sha512_crypt with a synthesised salt and is not
    # worth the complexity for a placeholder-salt code path.
    if not salt.startswith("$6$"):
        return "!" + salt + "!invalid-crypt-salt"

    # Extract salt and optional rounds
    # Format: $6$salt or $6$rounds=N$salt
    parts = salt.split("$")
    if len(parts) < 3:
        return "!" + salt + "!invalid-crypt-salt"

    # Check if rounds are specified
    if parts[2].startswith("rounds="):
        # N is the whole field, so "rounds=6000=1" is not a number.
        rounds_str = parts[2][len("rounds=") :]
        try:
            rounds = int(rounds_str)
        except ValueError:
            rounds = 5000  # default
        salt_value = parts[3] if len(parts) > 3 else ""
    else:
        rounds = 5000  # default rounds
        salt_value = parts[2]

    # Use passlib to generate the hash
    # passlib's sha512_crypt.hash() returns the full crypt string.
    # types-passlib leaves the handler mixins' using() unannotated,
    # so the chain below stays Unknown to the type checker;
    # suppressed here rather than repo-wide.
    # passlib raises ValueError for input it refuses: a password with a
    # NUL byte or longer than 4096 (characters for a str, bytes for
    # bytes), rounds outside 1000-999999999, or a salt over 16
    # characters or outside [./0-9A-Za-z].  Such input can
    # match no stored hash, so return non-matching garbage, as above,
    # rather than crash the request handler.
    try:
        return sha512_crypt.using(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            rounds=rounds, salt=salt_value
        ).hash(secret)
    except ValueError:
        return "!" + salt + "!invalid-crypt-salt"
