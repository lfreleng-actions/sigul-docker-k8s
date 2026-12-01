#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
#
# Regression test for signing with an expired key (patch 29, #203).
#
# gpg refuses to sign with a key whose primary key, or whose every signing
# subkey, has expired, and gpgme reports only "Unusable secret key". The
# server failed the request with a traceback and the client saw "Unknown
# error". The server now names the key and its expiry date, in UTC ISO
# 8601, and warns when import-key takes a key that has already expired.
#
# The keys are made with gpg's --faked-system-time, so each was created
# on 2020-01-01 and its 1-day expiry passed on 2020-01-02T00:00:00Z. The
# checks run the server's own import, re-protection, expiry check and
# signing code - the calls import-key and the signing requests make - in
# a throwaway GnuPG home, then extend a key's expiry the way the chart
# README describes and sign with it again. One more runs the server's
# real request_handling_child() over a stand-in connection whose signing
# finds the key expired, as when it expires after the check: the client
# still gets the expiry reply, and the log one ERROR line. The last runs
# the client's own read_response() over that reply, which must print the
# message as text, not as "b'...'", and checks a long key name is
# shortened to fit the reply's 255-byte message field, keeping the
# expiry date. A key whose primary has expired but whose signing secret
# the server lacks keeps the error of a missing secret.
#
# Run inside the sigul server image:
#   python3 test/test_server_key_expiry.py

# pyright: reportUnknownMemberType=false, reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false, reportAttributeAccessIssue=false
#
# server_common and server are upstream code this repository only
# patches, and ship no type stubs, so their members are untyped by
# nature.

import importlib
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from types import SimpleNamespace
from typing import Protocol, cast, override

sys.path.insert(0, os.environ.get("SIGUL_LIB", "/usr/share/sigul"))

import errors  # noqa: E402
import server  # noqa: E402
import server_common  # noqa: E402
import utils  # noqa: E402

FAILURES: list[str] = []

PATCHED = hasattr(server_common, "GPGKeyExpiredError")

PASSPHRASE = "key-expiry-import-passphrase"
NEW_PASSPHRASE = "sigul-server-side-passphrase"
CREATED = "20200101T000000!"
EXPIRED_ON = "2020-01-02T00:00:00Z"
EXPIRED_AT = 1577923200

# gpg --with-colons names its fingerprint record this; spelled out, codespell
# reads it as a typo.
FINGERPRINT_RECORD = "f" + "pr:"


class KeyExpired(Protocol):
    """What a check reads of server_common.GPGKeyExpiredError."""

    expired_fingerprint: str

    def describe(self, key_name: str) -> str: ...

    def expiry_date(self) -> str: ...


class Config:
    """The one server configuration field the GnuPG helpers read."""

    def __init__(self, gnupg_home: str) -> None:
        self.gnupg_home: str = gnupg_home


class Logged(logging.Handler):
    """Keeps what server_common logs, so a check can read a warning."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[tuple[int, str]] = []

    @override
    def emit(self, record: logging.LogRecord) -> None:
        self.records.append((record.levelno, record.getMessage()))


def check(label: str, ok: bool, detail: str) -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {label}: {detail}", flush=True)
    if not ok:
        FAILURES.append(label)


def kill_agent(home: str) -> None:
    _ = subprocess.run(["gpgconf", "--homedir", home, "--kill", "all"], check=False)


class KeyMaker:
    """A GnuPG home that makes one key, created on 2020-01-01."""

    def __init__(self, work: str) -> None:
        self.work: str = work
        self.home: str = tempfile.mkdtemp(prefix="m", dir="/tmp")
        with open(
            os.path.join(self.home, "gpg-agent.conf"), "w", encoding="utf-8"
        ) as f:
            _ = f.write("allow-loopback-pinentry\n")
        self.base: list[str] = [
            "gpg",
            "--homedir",
            self.home,
            "--batch",
            "--pinentry-mode",
            "loopback",
            "--passphrase",
            PASSPHRASE,
        ]
        self.primary: str = ""

    def gpg(self, *args: str, faked: bool = True) -> None:
        when = ["--faked-system-time", CREATED] if faked else []
        _ = subprocess.run([*self.base, *when, *args], capture_output=True, check=True)

    def fingerprints(self) -> list[str]:
        """The primary key's fingerprint, then each subkey's."""
        listing = subprocess.run(
            ["gpg", "--homedir", self.home, "--list-keys", "--with-colons"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        return [
            line.split(":")[9]
            for line in listing.splitlines()
            if line.startswith(FINGERPRINT_RECORD)
        ]

    def make(
        self, usage: str, expire: str, subkeys: tuple[tuple[str, str], ...]
    ) -> None:
        user = "Key Expiry Test (THROWAWAY) <expiry@example.invalid>"
        self.gpg("--quick-gen-key", user, "rsa2048", usage, expire)
        self.primary = self.fingerprints()[0]
        for sub_usage, sub_expire in subkeys:
            self.gpg("--quick-add-key", self.primary, "rsa2048", sub_usage, sub_expire)

    def export(self, subkeys_only: bool = False) -> str:
        """Write the secret key to a new file; return its path."""
        output_fd, output = tempfile.mkstemp(
            prefix="key-", suffix=".asc", dir=self.work
        )
        os.close(output_fd)
        if subkeys_only:
            what = [
                "--export-secret-subkeys",
                *(f + "!" for f in self.fingerprints()[1:]),
            ]
        else:
            what = ["--export-secret-keys", self.primary]
        self.gpg("--yes", "--armor", "--output", output, *what)
        return output

    def public_key(self) -> bytes:
        return subprocess.run(
            ["gpg", "--homedir", self.home, "--armor", "--export", self.primary],
            capture_output=True,
            check=True,
        ).stdout

    def close(self) -> None:
        kill_agent(self.home)
        shutil.rmtree(self.home, ignore_errors=True)


def server_home() -> Config:
    """A fresh GnuPG home configured the way the server configures its own."""
    home = tempfile.mkdtemp(prefix="s", dir="/tmp")
    os.rmdir(home)  # generate_gpg_config creates it, mode 0700
    config = Config(home)
    server_common.gpg_modify_environ(config)
    return config


def stop(config: Config) -> None:
    kill_agent(config.gnupg_home)
    shutil.rmtree(config.gnupg_home, ignore_errors=True)


def import_key(config: Config, path: str) -> str:
    """Import and re-protect as import_gnupg_key does; return the fingerprint."""
    with open(path, "rb") as key_file:
        fingerprint = server_common.gpg_import_key(config, key_file)
    server_common.gpg_change_password(config, fingerprint, PASSPHRASE, NEW_PASSPHRASE)
    return fingerprint


def sign(
    config: Config,
    fingerprint: str,
    passphrase: str = NEW_PASSPHRASE,
    signer: str = "gpg_detached_signature",
) -> Exception | None:
    """Sign a payload with one of the server's signing calls.

    Return the exception raised, or None.
    """
    work = tempfile.mkdtemp(prefix="v", dir="/tmp")
    try:
        cleartext = os.path.join(work, "payload")
        with open(cleartext, "wb") as handle:
            _ = handle.write(b"sigul key expiry test payload\n")
        with (
            open(cleartext, "rb") as source,
            open(os.path.join(work, "out"), "wb") as sink,
        ):
            if signer == "gpg_clearsign":
                server_common.gpg_clearsign(
                    config, sink, source, fingerprint, passphrase
                )
            elif signer == "gpg_signature":
                server_common.gpg_signature(
                    config, sink, source, fingerprint, passphrase, False
                )
            else:
                server_common.gpg_detached_signature(
                    config, sink, source, fingerprint, passphrase, False
                )
    except Exception as error:
        return error
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return None


def describe(error: Exception | None) -> str:
    return f"{type(error).__name__}: {error}" if error else "signed"


def expect_expired(
    label: str, error: Exception | None, key_name: str, expired_fpr: str
) -> None:
    """Check error is the expiry of expired_fpr, named for key_name."""
    if not isinstance(error, server_common.GPGKeyExpiredError):
        check(label, False, describe(error))
        return
    # server_common is untyped, so the isinstance check narrows nothing
    expired = cast(KeyExpired, cast(object, error))
    text = expired.describe(key_name)
    ok = (
        expired.expired_fingerprint == expired_fpr
        and expired.expiry_date() == EXPIRED_ON
        and key_name in text
        and EXPIRED_ON in text
    )
    check(label, ok, text)


def test_import_warns(config: Config, maker: KeyMaker, path: str) -> str:
    """Import an expired key; check the warning names it and its expiry."""
    fingerprint = import_key(config, path)
    logged = Logged()
    logging.getLogger().addHandler(logged)
    try:
        server_common.gpg_warn_expired_import(config, "expired-key", fingerprint)
    finally:
        logging.getLogger().removeHandler(logged)
    warnings = [m for level, m in logged.records if level == logging.WARNING]
    check(
        "importing an expired key succeeds and logs a warning naming it",
        fingerprint == maker.primary
        and len(warnings) == 1
        and "expired-key" in warnings[0]
        and EXPIRED_ON in warnings[0],
        "; ".join(warnings) or "no warning",
    )
    return fingerprint


def test_expired_subkey(work: str) -> None:
    maker = KeyMaker(work)
    config = server_home()
    try:
        maker.make("cert", "never", (("sign", "1d"),))
        subkey = maker.fingerprints()[1]
        fingerprint = test_import_warns(config, maker, maker.export())
        for signer in ("gpg_detached_signature", "gpg_signature", "gpg_clearsign"):
            expect_expired(
                f"{signer} names the expired signing subkey",
                sign(config, fingerprint, signer=signer),
                fingerprint,
                subkey,
            )
        try:
            server_common.gpg_check_signing_key(config, fingerprint)
            error = None
        except Exception as raised:
            error = raised
        expect_expired(
            "the check before signing names the expired subkey",
            error,
            "expired-key",
            subkey,
        )
        # Extend the subkey and hand the server the public key alone, as
        # the chart README describes: the secret is unchanged
        maker.gpg("--quick-set-expire", maker.primary, "1y", subkey, faked=False)
        imported = subprocess.run(
            ["gpg", "--homedir", config.gnupg_home, "--batch", "--import"],
            input=maker.public_key(),
            capture_output=True,
            check=False,
        )
        error = sign(config, fingerprint)
        check(
            "after its expiry is extended, the key signs again",
            imported.returncode == 0 and error is None,
            f"import exit {imported.returncode}, {describe(error)}",
        )
    finally:
        stop(config)
        maker.close()


def test_expired_primary(work: str) -> None:
    maker = KeyMaker(work)
    config = server_home()
    try:
        maker.make("sign,cert", "1d", ())
        fingerprint = test_import_warns(config, maker, maker.export())
        expect_expired(
            "an expired primary key is named",
            sign(config, fingerprint),
            fingerprint,
            fingerprint,
        )
    finally:
        stop(config)
        maker.close()


def test_subkey_only(work: str) -> None:
    maker = KeyMaker(work)
    config = server_home()
    try:
        maker.make("cert", "never", (("sign", "1d"),))
        subkey = maker.fingerprints()[1]
        fingerprint = import_key(config, maker.export(subkeys_only=True))
        expect_expired(
            "a subkey-only key's expired signing subkey is named",
            sign(config, fingerprint),
            fingerprint,
            subkey,
        )
    finally:
        stop(config)
        maker.close()


def test_not_expired(work: str) -> None:
    maker = KeyMaker(work)
    config = server_home()
    try:
        # One signing subkey has expired, the other never does: gpg signs
        # with the valid one, so this is not an expiry
        maker.make("cert", "never", (("sign", "1d"), ("sign", "never")))
        fingerprint = import_key(config, maker.export())
        expiry = server_common.gpg_signing_key_expiry(config, fingerprint)
        error = sign(config, fingerprint)
        check(
            "a key with a valid signing subkey left still signs",
            expiry is None and error is None,
            f"expiry {expiry}, {describe(error)}",
        )
        error = sign(config, fingerprint, passphrase="not-the-passphrase")
        check(
            "a wrong passphrase is not reported as an expiry",
            error is not None
            and not isinstance(error, server_common.GPGKeyExpiredError),
            describe(error),
        )
        missing = "0" * 40
        expiry = server_common.gpg_signing_key_expiry(config, missing)
        error = sign(config, missing)
        check(
            "a missing key is not reported as an expiry",
            expiry is None
            and error is not None
            and not isinstance(error, server_common.GPGKeyExpiredError),
            f"expiry {expiry}, {describe(error)}",
        )
    finally:
        stop(config)
        maker.close()


def test_no_signing_secret(work: str) -> None:
    """An expired key whose signing secret the server lacks is not an expiry.

    Extending such a key would not let it sign, so it keeps the error of a
    missing secret.
    """
    maker = KeyMaker(work)
    config = server_home()
    try:
        # The primary key signs and has expired, but only the encryption
        # subkey's secret reaches the server. import-key's re-protection
        # refuses such a key, so it is imported without it.
        maker.make("sign,cert", "1d", (("encr", "never"),))
        with open(maker.export(subkeys_only=True), "rb") as key_file:
            fingerprint = server_common.gpg_import_key(config, key_file)
        expiry = server_common.gpg_signing_key_expiry(config, fingerprint)
        error = sign(config, fingerprint, passphrase=PASSPHRASE)
        check(
            "an expired key with no signing secret is not reported as an expiry",
            fingerprint == maker.primary
            and expiry is None
            and error is not None
            and not isinstance(error, server_common.GPGKeyExpiredError),
            f"expiry {expiry}, {describe(error)}",
        )
    finally:
        stop(config)
        maker.close()


class LateExpiryConnection:
    """A request connection whose signing finds the key expired.

    The handler raises GPGKeyExpiredError, as the signing call does when
    the key expires after refuse_expired_key checked it. send_error
    records the reply, then ends the request as the real one does.
    """

    replies: list[tuple[int, str | None]] = []

    def __init__(self, _config: object) -> None:
        pass

    def read_request(self) -> SimpleNamespace:
        def handler(_db: object, _conn: object) -> None:
            raise server_common.GPGKeyExpiredError("A" * 40, "B" * 40, EXPIRED_AT)

        return SimpleNamespace(handler=handler)

    def send_error(
        self, code: int, message: str | None = None, log_it: bool = True
    ) -> None:
        del log_it
        LateExpiryConnection.replies.append((code, message))
        raise server.RequestHandled()

    def close(self) -> None:
        pass


class KeyQuery:
    """db.query(Key).filter_by(fingerprint=...).first(), for one key."""

    def query(self, _model: object) -> "KeyQuery":
        return self

    def filter_by(self, fingerprint: str) -> SimpleNamespace:
        name = "late-key" if fingerprint == "A" * 40 else None
        return SimpleNamespace(
            first=lambda: None if name is None else SimpleNamespace(name=name)
        )


def test_late_expiry() -> None:
    """A key that expires after the check is refused, not dropped."""
    saved = (server.ServersConnection, server.server_common.db_open)
    server.ServersConnection = LateExpiryConnection

    def open_db(_config: object) -> KeyQuery:
        return KeyQuery()

    server.server_common.db_open = open_db
    logged = Logged()
    logging.getLogger().addHandler(logged)
    try:
        config = SimpleNamespace(daemon_uid=None, daemon_gid=None)
        status = server.request_handling_child(config)
    finally:
        logging.getLogger().removeHandler(logged)
        server.ServersConnection, server.server_common.db_open = saved
    replies = LateExpiryConnection.replies
    message = (replies[0][1] or "") if replies else ""
    errors_logged = [m for level, m in logged.records if level >= logging.ERROR]
    check(
        "a key that expires after the check gets the expiry reply, not a"
        + " dropped connection",
        status == server._CHILD_OK
        and [code for code, _ in replies] == [errors.KEY_EXPIRED]
        and "late-key" in message
        and EXPIRED_ON in message,
        f"exit {status}, replies {replies}",
    )
    check(
        "... and the server logs it as one ERROR line, with no traceback",
        len(errors_logged) == 1
        and "late-key" in errors_logged[0]
        and EXPIRED_ON in errors_logged[0],
        "; ".join(errors_logged) or "nothing logged",
    )


def sent_message(key_name: str) -> str:
    """The message send_key_expired() replies with for key_name."""
    sent: list[str] = []

    def send_error(_code: int, message: str, log_it: bool = True) -> None:
        del log_it
        sent.append(message)
        raise server.RequestHandled()

    error = server_common.GPGKeyExpiredError("A" * 40, "B" * 40, EXPIRED_AT)
    try:
        server.send_key_expired(SimpleNamespace(send_error=send_error), key_name, error)
    except server.RequestHandled:
        pass
    return sent[0] if sent else ""


def test_client_message() -> None:
    """What the client prints of the expiry reply.

    The reply's message travels as a field of bytes. The client's own
    read_response() reads a KEY_EXPIRED reply carrying the message
    send_key_expired() sends, as the kind test's client does, and must
    print it as text, not as the repr of its bytes.
    """
    client = vars(importlib.import_module("client"))
    connection_type = cast(type, client["ClientsConnection"])
    client_error = cast(type[Exception], client["ClientError"])
    message = sent_message("expiring-key")
    unread = [
        utils.u32_pack(errors.KEY_EXPIRED) + utils.format_fields({"message": message})
    ]

    def read(size: int) -> bytes:
        data, unread[0] = unread[0][:size], unread[0][size:]
        return data

    # The two methods of the reply header reader read_response() uses.
    reader = SimpleNamespace(read=read, verify_64B_hmac_authenticator=lambda: True)
    header_reader = "_ClientsConnection__reply_header_reader"
    connection = cast(object, object.__new__(connection_type))
    setattr(connection, header_reader, reader)
    read_response = cast(
        "Callable[[object], None]", vars(connection_type)["read_response"]
    )
    try:
        read_response(connection)
        said = "(no error raised)"
    except client_error as e:
        said = str(e)
    wanted = (
        f"Error: The signing key has expired: key expiring-key expired on {EXPIRED_ON}"
        + f" (signing subkey {'B' * 40}); extend its expiry to sign with it"
    )
    check("the client prints the expiry message as text", said == wanted, repr(said))

    long_message = sent_message("k" * 255)
    try:
        _ = utils.format_fields({"message": long_message})
        fits = len(long_message.encode("utf-8")) <= 255
    except ValueError:
        fits = False
    check(
        "a key name of 255 bytes is shortened, keeping the expiry date,"
        + " to fit the reply's message field",
        fits
        and long_message.startswith("key " + "k" * 100)
        and f"k... expired on {EXPIRED_ON}" in long_message
        and long_message.endswith("; extend its expiry to sign with it"),
        f"{len(long_message.encode('utf-8'))} bytes: {long_message!r}",
    )


def main() -> int:
    logging.basicConfig()
    print("Server expired signing key regression tests")
    print(f"server_common: {'PATCHED' if PATCHED else 'UNPATCHED'}")
    print()
    if not PATCHED:
        check(
            "server_common reports an expired signing key",
            False,
            "GPGKeyExpiredError is missing; patch 29 is not applied",
        )
    else:
        work = tempfile.mkdtemp(prefix="w", dir="/tmp")
        try:
            test_expired_subkey(work)
            test_expired_primary(work)
            test_subkey_only(work)
            test_not_expired(work)
            test_no_signing_secret(work)
            test_late_expiry()
            test_client_message()
        finally:
            shutil.rmtree(work, ignore_errors=True)
    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILED: {FAILURES}")
        return 1
    print("an expired signing key is named with its expiry date")
    return 0


if __name__ == "__main__":
    sys.exit(main())
