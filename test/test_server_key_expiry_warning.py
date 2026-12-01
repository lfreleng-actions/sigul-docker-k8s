#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
#
# Regression test for the key expiry warning in the server's log
# (patch 30, #205).
#
# Patch 29 refuses to sign with an expired key, but nothing warned of
# the expiry in advance. Patch 30 has the supervising parent check each
# GnuPG key at start and then once a day, in a child of its own, and
# log a WARNING for each key that has expired or expires within the
# key-expiry-warn-days option, or one INFO line with the count of keys
# checked when none is due. 0 turns the check off.
#
# The first checks read the wording an operator sees, and which of a
# primary key and its signing subkey sets the date, with no GnuPG at
# all. The rest make real keys in a GnuPG home configured as the
# server's, list them in a real server database, and run the server's
# own check over them: a key expiring inside the threshold is warned
# of, one outside it is not, an expired one is, nothing due gives the
# one INFO line, and an unreadable keyring or a failing check logs a
# WARNING without raising. The last run the real supervisor wait over a
# forked stand-in for a request child, with the daily interval cut to
# two seconds: the check runs at start and again after the interval,
# the request child's wait is not held up, a failing or crashing check
# leaves the wait serving, and with 0 nothing is checked or logged.
#
# Run inside the sigul server image:
#   python3 test/test_server_key_expiry_warning.py

# pyright: reportUnknownMemberType=false, reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false, reportAttributeAccessIssue=false
# pyright: reportAny=false, reportExplicitAny=false, reportUnknownLambdaType=false
#
# server and server_common are upstream code this repository only
# patches, and ship no type stubs, so their members are untyped by
# nature.

import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, override

sys.path.insert(0, os.environ.get("SIGUL_LIB", "/usr/share/sigul"))

import server  # noqa: E402
import server_common  # noqa: E402

FAILURES: list[str] = []

PATCHED = hasattr(server, "check_key_expiry")

DAY = 24 * 60 * 60
CREATED = "20200101T000000!"
EXPIRED_ON = "2020-01-02T00:00:00Z"
EXPIRED_AT = 1577923200

# gpg --with-colons names its fingerprint record this, and gpgme a subkey's
# fingerprint attribute; spelled out, codespell reads it as a typo.
FINGERPRINT_RECORD = "f" + "pr"


class Logged(logging.Handler):
    """Keeps what the server logs in this process."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[tuple[int, str]] = []

    @override
    def emit(self, record: logging.LogRecord) -> None:
        self.records.append((record.levelno, record.getMessage()))

    def at(self, level: int) -> list[str]:
        return [message for lvl, message in self.records if lvl == level]


def check(label: str, ok: bool, detail: str) -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {label}: {detail}", flush=True)
    if not ok:
        FAILURES.append(label)


def logged(run: Callable[[], object]) -> Logged:
    """Run run(), keeping what it logs."""
    handler = Logged()
    logging.getLogger().addHandler(handler)
    try:
        _ = run()
    finally:
        logging.getLogger().removeHandler(handler)
    return handler


def iso(timestamp: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(timestamp))


class Server:
    """A GnuPG home and database set up as the server's own."""

    def __init__(self, work: str) -> None:
        home = tempfile.mkdtemp(prefix="s", dir="/tmp")
        os.rmdir(home)  # generate_gpg_config creates it, mode 0700
        self.config: Any = SimpleNamespace(
            gnupg_home=home,
            database_path=os.path.join(work, "server.sqlite"),
            key_expiry_warn_days=30,
            daemon_uid=None,
            daemon_gid=None,
        )
        server_common.gpg_modify_environ(self.config)
        server_common.db_create(self.config)
        # Each key, by name: its fingerprint, then its signing
        # (sub)key's fingerprint and expiry, as gpg lists them.
        self.keys: dict[str, tuple[str, str, int]] = {}

    def gpg(self, *args: str) -> str:
        return subprocess.run(
            [
                "gpg",
                "--homedir",
                self.config.gnupg_home,
                "--batch",
                "--pinentry-mode",
                "loopback",
                "--passphrase",
                "",
                *args,
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    def expiries(self) -> list[tuple[str, str, int]]:
        """Each (sub)key as (type, fingerprint, expiry) in listing order."""
        found: list[tuple[str, str, int]] = []
        record = ("", 0)
        for line in self.gpg("--list-keys", "--with-colons").splitlines():
            fields = line.split(":")
            if fields[0] in ("pub", "sub"):
                record = (fields[0], int(fields[6] or 0))
            elif fields[0] == FINGERPRINT_RECORD and record[0]:
                found.append((record[0], fields[9], record[1]))
                record = ("", 0)
        return found

    def make(
        self, name: str, expire: str, subkey: str = "", faked: bool = False
    ) -> None:
        """Make key name; with subkey, a signing subkey expiring then."""
        before = {fingerprint for _, fingerprint, _ in self.expiries()}
        when = ["--faked-system-time", CREATED] if faked else []
        user = f"{name} (THROWAWAY) <{name}@example.invalid>"
        usage = "cert" if subkey else "sign,cert"
        _ = self.gpg(*when, "--quick-gen-key", user, "ed25519", usage, expire)
        primary = next(
            fingerprint
            for kind, fingerprint, _ in self.expiries()
            if kind == "pub" and fingerprint not in before
        )
        if subkey:
            _ = self.gpg(*when, "--quick-add-key", primary, "ed25519", "sign", subkey)
        made = [
            (fingerprint, exp)
            for _, fingerprint, exp in self.expiries()
            if fingerprint not in before
        ]
        signing, expires = made[-1]
        self.keys[name] = (primary, signing, expires)

    def list_keys(self, *names: str) -> None:
        """Make names, and one key that is not GnuPG's, the database's keys."""
        db = server_common.db_open(self.config)
        try:
            _ = db.query(server_common.Key).delete()
            for name in names:
                db.add(
                    server_common.Key(
                        name, server_common.KeyTypeEnum.gnupg, self.keys[name][0]
                    )
                )
            db.add(
                server_common.Key("not-gnupg", server_common.KeyTypeEnum.RSA, "0" * 40)
            )
            db.commit()
        finally:
            db.close()

    def warning(self, name: str, now: float) -> str:
        """The WARNING line wanted for key name."""
        primary, signing, expires = self.keys[name]
        when = iso(expires)
        if signing != primary:
            when += f" (signing subkey {signing})"
        if expires <= now:
            return (
                f"Key {name} ({primary}) expired on {when}; it cannot sign until"
                + " its expiry is extended"
            )
        return (
            f"Key {name} ({primary}) expires on {when}; extend its expiry before then"
        )

    def close(self) -> None:
        _ = subprocess.run(
            ["gpgconf", "--homedir", self.config.gnupg_home, "--kill", "all"],
            check=False,
        )
        shutil.rmtree(self.config.gnupg_home, ignore_errors=True)


def test_wording() -> None:
    """The lines an operator reads, with no GnuPG and no cluster."""
    primary, subkey, now = "A" * 40, "B" * 40, 1700000000
    expired = server.key_expiry_warning("release", primary, (primary, EXPIRED_AT), now)
    check(
        "an expired key's WARNING names it, its fingerprint and the date",
        expired
        == f"Key release ({primary}) expired on {EXPIRED_ON}; it cannot sign"
        + " until its expiry is extended",
        expired,
    )
    expiring = server.key_expiry_warning(
        "release", primary, (subkey, now + 10 * DAY), now
    )
    check(
        "an expiring subkey's WARNING names the key, both fingerprints and the date",
        expiring
        == f"Key release ({primary}) expires on 2023-11-24T22:13:20Z (signing"
        + f" subkey {subkey}); extend its expiry before then",
        expiring,
    )


def subkey(fingerprint: str, expires: int, can_sign: bool, now: int) -> SimpleNamespace:
    """A gpgme (sub)key, as get_key lists it with its secrets, at now."""
    return SimpleNamespace(
        **{FINGERPRINT_RECORD: fingerprint},
        expires=expires,
        expired=0 < expires <= now,
        can_sign=can_sign,
        secret=True,
        revoked=False,
    )


def test_signing_deadline() -> None:
    """The (sub)key that stops signing first sets the date, with no GnuPG."""
    primary, signing, now = "A" * 40, "B" * 40, 1700000000
    deadline = now + 30 * DAY

    def expiry(primary_expires: int, signing_expires: int, at: int | None) -> object:
        key = SimpleNamespace(
            subkeys=[
                subkey(primary, primary_expires, False, now),
                subkey(signing, signing_expires, True, now),
            ]
        )
        return server_common.gpg_key_signing_expiry(key, at)

    found = expiry(now + 20 * DAY, now + 10 * DAY, deadline)
    check(
        "a signing subkey due before its primary key sets the date",
        found == (signing, now + 10 * DAY),
        f"{found}",
    )
    found = expiry(now + 20 * DAY, now - DAY, deadline)
    check(
        "an expired signing subkey is reported over a primary key due later",
        found == (signing, now - DAY),
        f"{found}",
    )
    found = expiry(now + 10 * DAY, now + 20 * DAY, deadline)
    check(
        "a primary key due before its signing subkey sets the date",
        found == (primary, now + 10 * DAY),
        f"{found}",
    )
    found = expiry(now - DAY, now - 2 * DAY, None)
    check(
        "with no deadline, an expired primary key is reported, as patch 29 does",
        found == (primary, now - DAY),
        f"{found}",
    )


def test_check(keys: Server) -> None:
    keys.list_keys("soon", "soon-subkey", "primary-later", "later", "expired")
    now = time.time()
    found = logged(lambda: server.check_key_expiry(keys.config, now))
    warnings = sorted(found.at(logging.WARNING))
    wanted = sorted(
        keys.warning(name, now)
        for name in ("soon", "soon-subkey", "primary-later", "expired")
    )
    check(
        "keys expiring within 30 days, or expired, each get one WARNING",
        warnings == wanted,
        f"{warnings}",
    )
    check(
        "a key expiring after 30 days gets none, nor does a key not GnuPG's",
        not any(w.startswith(("Key later (", "Key not-gnupg (")) for w in warnings),
        f"{warnings}",
    )
    check(
        "with a key due, no INFO line says none is",
        not found.at(logging.INFO),
        f"{found.at(logging.INFO)}",
    )
    keys.config.key_expiry_warn_days = 5
    try:
        found = logged(lambda: server.check_key_expiry(keys.config, now))
    finally:
        keys.config.key_expiry_warn_days = 30
    check(
        "with 5 days, keys expiring in 10 are outside the threshold",
        found.at(logging.WARNING) == [keys.warning("expired", now)],
        f"{found.at(logging.WARNING)}",
    )


def test_nothing_due(keys: Server) -> None:
    keys.list_keys("later")
    found = logged(lambda: server.check_key_expiry(keys.config))
    check(
        "nothing due gives one INFO line with the count of keys checked",
        found.at(logging.INFO)
        == ["Key expiry check: 1 key(s) checked, none expires within 30 day(s)"]
        and not found.at(logging.WARNING),
        f"{found.records}",
    )


def test_unreadable_keyring(keys: Server) -> None:
    keys.list_keys("later")
    os.chmod(keys.config.gnupg_home, 0)
    try:
        found = logged(lambda: server.check_key_expiry(keys.config))
    except Exception as e:
        check("an unreadable keyring does not raise", False, repr(e))
        return
    finally:
        os.chmod(keys.config.gnupg_home, 0o700)
    warnings = found.at(logging.WARNING)
    primary = keys.keys["later"][0]
    check(
        "an unreadable keyring logs a WARNING naming the key, and no INFO",
        len(warnings) == 1
        and warnings[0].startswith(
            f"Key expiry check cannot read key later ({primary})"
        )
        and not found.at(logging.INFO),
        f"{found.records}",
    )


def test_failed_check(keys: Server) -> None:
    def unreadable(_config: object) -> object:
        raise OSError("unable to open database file")

    saved = server.server_common.db_open
    server.server_common.db_open = unreadable
    status: list[int] = []
    try:
        found = logged(lambda: status.append(server._run_key_expiry_check(keys.config)))
    finally:
        _ = signal.alarm(0)
        server.server_common.db_open = saved
    check(
        "a check that fails logs a WARNING and exits cleanly",
        status == [0]
        and found.at(logging.WARNING)
        == [
            "Key expiry check failed: unable to open database file; it runs"
            + f" again in {server.KEY_EXPIRY_CHECK_INTERVAL_SECONDS} s"
        ],
        f"exit {status}, {found.records}",
    )


def supervise(keys: Server, log: str, seconds: float) -> tuple[int, float, str]:
    """Run the real wait on a stand-in request child, checks on.

    Return its wait status, how long the wait took and what the parent
    and its check children logged, once the last check has ended.
    """
    with open(log, "w", encoding="utf-8"):
        pass
    handler = logging.FileHandler(log)
    handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    logging.getLogger().addHandler(handler)
    try:
        server._start_key_expiry_checks(keys.config)
        child = os.fork()
        if child == 0:
            time.sleep(seconds)
            os._exit(0)
        start = time.monotonic()
        status = server._wait_for_child_reaping_orphans(child)
        took = time.monotonic() - start
        if server._key_expiry_pid is not None:
            _ = os.waitpid(server._key_expiry_pid, 0)
            server._key_expiry_pid = None
    finally:
        server._key_expiry_config = None
        logging.getLogger().removeHandler(handler)
        handler.close()
    with open(log, encoding="utf-8") as f:
        return status, took, f.read()


def served(status: int, took: float, seconds: float) -> bool:
    """Whether the wait returned the child's clean exit, without delay."""
    return os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0 and took < seconds + 1.5


def test_parent_loop(keys: Server, work: str) -> None:
    log = os.path.join(work, "server.log")
    keys.list_keys("later")
    server.KEY_EXPIRY_CHECK_INTERVAL_SECONDS = 2
    status, took, text = supervise(keys, log, 5.0)
    infos = [line for line in text.splitlines() if line.startswith("INFO: Key expiry")]
    check(
        "the check runs at start and again after the interval, beside the wait",
        len(infos) >= 2 and served(status, took, 5.0),
        f"{len(infos)} INFO lines, status {status}, wait {took:.2f}s for a 5.0s child",
    )

    os.chmod(keys.config.gnupg_home, 0)
    try:
        status, took, text = supervise(keys, log, 3.0)
    finally:
        os.chmod(keys.config.gnupg_home, 0o700)
    check(
        "with the keyring unreadable, each check warns and the wait still serves",
        "WARNING: Key expiry check cannot read key later" in text
        and served(status, took, 3.0),
        f"status {status}, wait {took:.2f}s, log {text.splitlines()}",
    )

    saved = server.check_key_expiry

    def crash(_config: object, _now: object = None) -> None:
        os.kill(os.getpid(), signal.SIGKILL)

    server.check_key_expiry = crash
    try:
        status, took, text = supervise(keys, log, 3.0)
    finally:
        server.check_key_expiry = saved
    check(
        "a check that dies is logged as a WARNING and the wait still serves",
        "WARNING: Key expiry check died with status 9" in text
        and served(status, took, 3.0),
        f"status {status}, wait {took:.2f}s, log {text.splitlines()}",
    )

    keys.config.key_expiry_warn_days = 0
    keys.list_keys("soon", "expired")
    try:
        status, took, text = supervise(keys, log, 3.0)
    finally:
        keys.config.key_expiry_warn_days = 30
    check(
        "with 0 days, nothing is checked or logged, even with keys due",
        "Key " not in text and served(status, took, 3.0),
        f"status {status}, wait {took:.2f}s, log {text.splitlines()}",
    )


def main() -> int:
    logging.basicConfig()
    logging.getLogger().setLevel(logging.INFO)
    print("Server key expiry warning regression tests")
    print(f"server: {'PATCHED' if PATCHED else 'UNPATCHED'}")
    print()
    if not PATCHED:
        check(
            "the server warns of expiring keys in its log",
            False,
            "check_key_expiry is missing; patch 30 is not applied",
        )
    else:
        work = tempfile.mkdtemp(prefix="w", dir="/tmp")
        keys = Server(work)
        try:
            keys.make("soon", "10d")
            keys.make("soon-subkey", "never", subkey="10d")
            keys.make("primary-later", "20d", subkey="10d")
            keys.make("later", "1y")
            keys.make("expired", "1d", faked=True)
            test_wording()
            test_signing_deadline()
            test_check(keys)
            test_nothing_due(keys)
            test_unreadable_keyring(keys)
            test_failed_check(keys)
            test_parent_loop(keys, work)
        finally:
            keys.close()
            shutil.rmtree(work, ignore_errors=True)
    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILED: {FAILURES}")
        return 1
    print("the server warns in its log of keys that expire")
    return 0


if __name__ == "__main__":
    sys.exit(main())
