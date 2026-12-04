#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
#
# Tests for the PKI bootstrap keeping the CA key (pki.retainCAKey,
# #215).
#
# Runs K8S/charts/sigul/files/scripts/pki-bootstrap.sh for real against
# the stand-in for publish-secrets.py that test_pki_bootstrap_clients.py
# defines, with every external command the script calls wrapped to log
# its arguments. Checks:
#   - with the value on, a generating run publishes ca.p12 and
#     ca-p12-password to <release>-ca-key, and the marker records
#     ca-key-retained=true
#   - the kept key is usable: imported into a fresh NSS database, it
#     issues a client certificate for a new name that validates against
#     the published ca.crt, and not against an unrelated CA of the same
#     name
#   - with the value off nothing touches <release>-ca-key, and the
#     marker records ca-key-retained=false
#   - under auto, a completed bootstrap that kept its key is a no-op,
#     and one whose ca-key Secret was emptied is refused, as is a run
#     that cannot read the marker's ca-key-retained, which
#     publish-secrets.py matches reports with an exit status of its own,
#     also when the value it reads does not decode
#   - under auto with the value on, a completed bootstrap that
#     discarded its key, by its marker's ca-key-retained=false or by a
#     marker from before that key, succeeds: it warns that the key
#     cannot be recovered and will be kept from the next rotation,
#     naming pki.mode=force and pki.retainCAKey: false, writes nothing,
#     and does not report the never-filled <release>-ca-key as lost
#     (#218)
#   - under auto with the value off, a completed bootstrap that kept its
#     key succeeds, warns and writes nothing
#   - the scratch directory holds no ca.p12 or password file after a
#     successful run or a failed one
#   - neither the PKCS#12 nor its password reaches the script's output
#     or any child process's arguments
#   - an invalid value fails before the lock is taken
#
# Needs bash, certutil and pk12util; run inside the sigul bridge
# image, which the bootstrap Job also uses:
#   docker run --rm --user 1000:1000 \
#     -v "${PWD}/test:/test:ro" \
#     -v "${PWD}/K8S/charts/sigul/files/scripts:/chart-scripts:ro" \
#     --entrypoint python3 <bridge image> \
#     /test/test_pki_bootstrap_ca_key.py

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_pki_bootstrap_clients import (  # noqa: E402
    CA_PUBLIC,
    FIXED_SECRETS,
    INTERNAL_FQDN,
    MARKER,
    PASSWORDS,
    SCRIPTS,
    SHARED,
    Release,
)

CA_KEY = "sigul-ca-key"
RETAIN = {"RETAIN_CA_KEY": "true", "SECRET_CA_KEY": CA_KEY}
DISCARD = {"RETAIN_CA_KEY": "false"}
# Every external command pki-bootstrap.sh runs.
WRAPPED = [
    "base64",
    "certutil",
    "chmod",
    "date",
    "head",
    "mkdir",
    "paste",
    "pk12util",
    "python3",
    "rm",
    "sort",
    "timeout",
    "tr",
]

MARKERS = ("a marker that says false", "a marker from before the value")

FAILURES: list[str] = []


def check(label: str, ok: bool, detail: str) -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {label}: {detail}")
    if not ok:
        FAILURES.append(label)


class Wrapped:
    """A PATH whose commands log their arguments before running."""

    def __init__(self, root: Path) -> None:
        self.bin: Path = root / "argv-bin"
        self.log: Path = root / "argv.log"
        self.bin.mkdir()
        for name in WRAPPED:
            real = shutil.which(name)
            if real is None:
                raise SystemExit(f"{name} not found")
            shim = self.bin / name
            _ = shim.write_text(
                "#!/bin/bash\n"
                + f"printf '%s ' {name} \"$@\" >> '{self.log}'\n"
                + f"printf '\\n' >> '{self.log}'\n"
                + f'exec {real} "$@"\n'
            )
            shim.chmod(0o755)
        self.path: str = f"{self.bin}:{os.environ.get('PATH', '/usr/bin:/bin')}"

    def argv(self) -> str:
        return self.log.read_text() if self.log.exists() else ""


def run(
    release: Release, wrapped: Wrapped, **extra: str
) -> subprocess.CompletedProcess[str]:
    return release.run(None, PATH=wrapped.path, **extra)


def new_calls(release: Release, before: str) -> str:
    return release.calls()[len(before) :]


def writes(calls: str) -> list[str]:
    """The Secret writes among the stand-in's logged calls."""
    return [line for line in calls.splitlines() if line.startswith("apply ")]


def marker_says(release: Release) -> str:
    return release.value(MARKER, "ca-key-retained").decode()


def scratch_files(release: Release) -> list[str]:
    return sorted(str(p.relative_to(release.work)) for p in release.work.rglob("*"))


def nss(*argv: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv, input=stdin, capture_output=True, text=True, check=False
    )


def new_db(root: Path, tag: str) -> tuple[str, Path]:
    db = root / f"db-{tag}"
    db.mkdir()
    pw = root / f"db-{tag}.pw"
    _ = pw.write_text("test")
    _ = nss("certutil", "-N", "-d", f"sql:{db}", "-f", str(pw))
    return f"sql:{db}", pw


def verify_leaf(root: Path, tag: str, ca_pem: Path, leaf_pem: Path) -> str:
    """certutil -V output for the leaf in a database trusting ca_pem only."""
    db, pw = new_db(root, tag)
    trust = (("trusted-ca", "CT,C,C", ca_pem), ("leaf", ",,", leaf_pem))
    for nick, flags, pem in trust:
        _ = nss(
            "certutil", "-A", "-d", db, "-f", str(pw),
            "-n", nick, "-t", flags, "-a", "-i", str(pem),
        )  # fmt: skip
    # -e: without it certutil -V never checks the signature.
    done = nss(
        "certutil", "-V", "-e", "-d", db, "-f", str(pw), "-n", "leaf", "-u", "C"
    )  # fmt: skip
    return (done.stdout + done.stderr).strip()


def check_key_usable(release: Release) -> None:
    root = release.root / "reissue"
    root.mkdir()
    p12 = root / "ca.p12"
    _ = p12.write_bytes(release.value(CA_KEY, "ca.p12"))
    p12pw = root / "ca.p12pw"
    _ = p12pw.write_bytes(release.value(CA_KEY, "ca-p12-password"))
    ca_pem = root / "ca.crt"
    _ = ca_pem.write_bytes(release.value(CA_PUBLIC, "ca.crt"))
    noise = root / "noise"
    _ = noise.write_bytes(os.urandom(1024))

    db, pw = new_db(root, "issuer")
    imported = nss(
        "pk12util", "-i", str(p12), "-d", db, "-k", str(pw), "-w", str(p12pw)
    )
    keys = nss("certutil", "-K", "-d", db, "-f", str(pw))
    check(
        "ca.p12 imports with its password and carries the sigul-ca key",
        imported.returncode == 0 and "sigul-ca" in keys.stdout,
        f"exit {imported.returncode}, keys {keys.stdout.split()[-1:]}",
    )
    issued = nss(
        "certutil", "-S", "-d", db, "-f", str(pw), "-z", str(noise),
        "-n", "reissued", "-s", "CN=late-joiner", "-c", "sigul-ca",
        "-t", "u,u,u", "-g", "2048", "-Z", "SHA256", "-v", "12",
        "-m", "424242",
        "--keyUsage", "digitalSignature,keyEncipherment",
        "--extKeyUsage", "clientAuth",
    )  # fmt: skip
    leaf_pem = root / "leaf.crt"
    listed = nss("certutil", "-L", "-d", db, "-n", "reissued", "-a")
    _ = leaf_pem.write_text(listed.stdout)
    check(
        "the kept key issues a client certificate for a new name",
        issued.returncode == 0 and "BEGIN CERTIFICATE" in listed.stdout,
        (issued.stdout + issued.stderr).strip()[:160] or f"exit {issued.returncode}",
    )
    verified = verify_leaf(root, "published", ca_pem, leaf_pem)
    check(
        "the new certificate validates against the published ca.crt",
        "certificate is valid" in verified,
        verified.splitlines()[-1] if verified else "no output",
    )

    # A second CA with the very same name, so only the signature can
    # tell them apart.
    other_db, other_pw = new_db(root, "other-ca")
    _ = nss(
        "certutil", "-S", "-d", other_db, "-f", str(other_pw), "-z", str(noise),
        "-n", "other-ca", "-s", f"CN=Sigul CA {INTERNAL_FQDN}", "-x",
        "-t", "CT,C,C", "-g", "2048", "-Z", "SHA256", "-v", "12", "-m", "7",
        "--keyUsage", "certSigning,crlSigning", "-2",
        stdin="y\n-1\nn\n",
    )  # fmt: skip
    other_pem = root / "other-ca.crt"
    _ = other_pem.write_text(
        nss("certutil", "-L", "-d", other_db, "-n", "other-ca", "-a").stdout
    )
    rejected = verify_leaf(root, "unrelated", other_pem, leaf_pem)
    check(
        "the new certificate does not validate against an unrelated CA",
        "BEGIN CERTIFICATE" in other_pem.read_text()
        and "certificate is valid" not in rejected,
        rejected.splitlines()[-1] if rejected else "no output",
    )


def check_secrecy(
    release: Release, wrapped: Wrapped, outputs: list[subprocess.CompletedProcess[str]]
) -> None:
    password = release.value(CA_KEY, "ca-p12-password").decode()
    encoded = release.data(CA_KEY).get("ca.p12", "")
    seen = "".join(o.stdout + o.stderr for o in outputs)
    argv = wrapped.argv() + release.calls()
    check(
        "the child processes were seen",
        "pk12util" in argv and "certutil" in argv and "python3" in argv,
        f"{len(argv.splitlines())} argument lines",
    )
    check(
        "the ca.p12 password reaches no output and no command line",
        bool(password) and password not in seen and password not in argv,
        "absent" if password else "no password published",
    )
    check(
        "the PKCS#12 reaches no output and no command line",
        bool(encoded) and encoded[:64] not in seen and encoded[:64] not in argv,
        "absent" if encoded else "no ca.p12 published",
    )
    passwords = release.data(PASSWORDS)
    check(
        f"the ca.p12 password is not a leaf password and not in {PASSWORDS}",
        "ca-p12-password" not in passwords
        and all(release.value(PASSWORDS, k).decode() != password for k in passwords),
        f"{PASSWORDS} keys {sorted(passwords)}",
    )


def test_retained(tmp: Path) -> None:
    release = Release(tmp / "retained", FIXED_SECRETS + [SHARED, CA_KEY])
    wrapped = Wrapped(release.root)
    done = run(release, wrapped, **RETAIN)
    check(
        "a new installation with the value on succeeds",
        done.returncode == 0,
        f"exit {done.returncode}" + (f"\n{done.stderr}" if done.returncode else ""),
    )
    check(
        f"it publishes ca.p12 and ca-p12-password to {CA_KEY}",
        sorted(release.data(CA_KEY)) == ["ca-p12-password", "ca.p12"]
        and bool(release.value(CA_KEY, "ca.p12"))
        and bool(release.value(CA_KEY, "ca-p12-password")),
        f"keys {sorted(release.data(CA_KEY))}",
    )
    check(
        "the marker records ca-key-retained=true",
        marker_says(release) == "true",
        f"ca-key-retained={marker_says(release)!r}",
    )
    check(
        "the scratch directory is empty after a successful run",
        scratch_files(release) == [],
        f"{scratch_files(release)}",
    )
    if done.returncode == 0 and release.data(CA_KEY):
        check_key_usable(release)
        check_secrecy(release, wrapped, [done])

    before = release.calls()
    again = run(release, wrapped, **RETAIN)
    check(
        "a second auto run with the key kept is a no-op",
        again.returncode == 0
        and "already bootstrapped" in again.stdout
        and not writes(new_calls(release, before)),
        f"exit {again.returncode}",
    )

    before = release.calls()
    off = run(release, wrapped, **DISCARD)
    check(
        "auto with the value off over a kept key succeeds and warns",
        off.returncode == 0
        and "WARNING" in off.stdout + off.stderr
        and CA_KEY in off.stdout + off.stderr,
        f"exit {off.returncode}",
    )
    check(
        "auto with the value off over a kept key writes nothing",
        not writes(new_calls(release, before))
        and bool(release.data(CA_KEY))
        and marker_says(release) == "true",
        f"writes {writes(new_calls(release, before))}",
    )

    kept = release.data(CA_KEY)
    for label, data in (
        ("emptied", {}),
        ("missing its password", {"ca.p12": kept.get("ca.p12", "")}),
    ):
        _ = (release.store / f"{CA_KEY}.json").write_text(json.dumps(data))
        refused = run(release, wrapped, **RETAIN)
        # The message wraps, so match it with its whitespace collapsed.
        stderr = " ".join(refused.stderr.split())
        check(
            f"auto with a kept key whose Secret was {label} is refused",
            refused.returncode != 0
            and "missing required keys" in stderr
            and CA_KEY in stderr,
            f"exit {refused.returncode}",
        )
    # A marker read that fails must not be taken for "not kept", which
    # would leave the emptied Secret out of the completeness check.
    _ = (release.store / f"{CA_KEY}.json").write_text("{}")
    unread = run(
        release, wrapped, STUB_UNREADABLE=f"{MARKER}:ca-key-retained", **RETAIN
    )
    stderr = " ".join(unread.stderr.split())
    check(
        "auto that cannot read ca-key-retained is refused",
        unread.returncode != 0
        and "Could not read 'ca-key-retained'" in stderr
        and "already bootstrapped" not in unread.stdout,
        f"exit {unread.returncode}",
    )
    _ = (release.store / f"{CA_KEY}.json").write_text(json.dumps(kept))

    rotated = run(release, wrapped, PKI_MODE="force", **DISCARD)
    check(
        "force with the value off records ca-key-retained=false",
        rotated.returncode == 0 and marker_says(release) == "false",
        f"exit {rotated.returncode}, ca-key-retained={marker_says(release)!r}",
    )
    check(
        f"and warns that {CA_KEY} holds the superseded CA's key",
        "WARNING" in rotated.stdout + rotated.stderr
        and CA_KEY in rotated.stdout + rotated.stderr,
        "warned" if "WARNING" in rotated.stdout + rotated.stderr else "no warning",
    )


def test_discarded(tmp: Path) -> None:
    release = Release(tmp / "discarded", FIXED_SECRETS + [SHARED])
    wrapped = Wrapped(release.root)
    done = run(release, wrapped)
    check(
        "a new installation with the value off succeeds",
        done.returncode == 0,
        f"exit {done.returncode}" + (f"\n{done.stderr}" if done.returncode else ""),
    )
    check(
        f"with the value off nothing touches {CA_KEY}",
        CA_KEY not in release.calls() and not release.data(CA_KEY),
        "untouched" if CA_KEY not in release.calls() else "touched",
    )
    check(
        "the marker records ca-key-retained=false",
        marker_says(release) == "false",
        f"ca-key-retained={marker_says(release)!r}",
    )

    # The chart pre-creates the Secret, empty, once the value is on.
    release.create(CA_KEY)
    for label in MARKERS:
        if "before" in label:
            marker = release.data(MARKER)
            _ = marker.pop("ca-key-retained", None)
            _ = (release.store / f"{MARKER}.json").write_text(json.dumps(marker))
        recorded = release.data(MARKER)
        before = release.calls()
        kept = run(release, wrapped, **RETAIN)
        # The message wraps, so match it with its whitespace collapsed.
        said = " ".join((kept.stdout + kept.stderr).split())
        check(
            f"auto with the value on over {label} succeeds",
            kept.returncode == 0 and "already bootstrapped" in kept.stdout,
            f"exit {kept.returncode}" + (f"\n{kept.stderr}" if kept.returncode else ""),
        )
        check(
            f"auto with the value on over {label} warns, naming pki.mode=force and the opt-out",
            "WARNING" in said
            and "cannot be recovered" in said
            and "pki.mode=force" in said
            and "pki.retainCAKey: false" in said,
            "warned" if "WARNING" in said else "no warning",
        )
        counted = re.search(r"PKI Secrets (\d+)/(\d+) complete", said)
        check(
            f"auto with the value on over {label} does not report {CA_KEY} as lost",
            "missing required keys" not in said
            and counted is not None
            and counted[1] == counted[2],
            counted[0] if counted else said[:160],
        )
        check(
            f"the run over {label} writes nothing",
            not writes(new_calls(release, before))
            and not release.data(CA_KEY)
            and release.data(MARKER) == recorded,
            f"writes {writes(new_calls(release, before))}",
        )

    adopted = run(release, wrapped, PKI_MODE="force", **RETAIN)
    check(
        "force with the value on adopts a kept key",
        adopted.returncode == 0
        and marker_says(release) == "true"
        and sorted(release.data(CA_KEY)) == ["ca-p12-password", "ca.p12"],
        f"exit {adopted.returncode}, ca-key-retained={marker_says(release)!r}",
    )


def test_failed_run(tmp: Path) -> None:
    # Without the pre-created Secret the publish of the CA key fails,
    # after ca.p12 and its password were written to the scratch.
    release = Release(tmp / "failed", FIXED_SECRETS + [SHARED])
    wrapped = Wrapped(release.root)
    done = run(release, wrapped, **RETAIN)
    check(
        "a run that cannot publish the CA key fails",
        done.returncode != 0 and "pk12util -o" in wrapped.argv(),
        f"exit {done.returncode}",
    )
    check(
        "the scratch directory is empty after a failed run",
        scratch_files(release) == [],
        f"{scratch_files(release)}",
    )
    check(
        "a failed run does not complete the marker",
        release.value(MARKER, "state") == b"in-progress",
        f"state={release.value(MARKER, 'state')!r}",
    )


def test_rejected_inputs(tmp: Path) -> None:
    cases = [
        ("RETAIN_CA_KEY=yes", {"RETAIN_CA_KEY": "yes"}, "RETAIN_CA_KEY"),
        (
            "RETAIN_CA_KEY without its Secret",
            {"RETAIN_CA_KEY": "true"},
            "SECRET_CA_KEY",
        ),
    ]
    for n, (label, extra, message) in enumerate(cases):
        release = Release(tmp / f"reject-{n}", FIXED_SECRETS + [SHARED, CA_KEY])
        done = release.run(None, **extra)
        check(
            f"{label} fails before the lock is taken",
            done.returncode != 0 and message in done.stderr and release.calls() == "",
            f"exit {done.returncode}, calls {release.calls().split()[:2]}",
        )


def test_matches_unreadable(tmp: Path) -> None:
    # With no API server to ask, publish-secrets.py matches must not
    # answer 1, which callers read as "differs".
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp)}
    done = subprocess.run(
        [
            "python3",
            str(SCRIPTS / "publish-secrets.py"),
            "matches",
            MARKER,
            "ca-key-retained",
            "true",
        ],
        env=env,
        cwd=SCRIPTS,
        capture_output=True,
        text=True,
        check=False,
    )
    check(
        "publish-secrets.py matches exits 3 when it cannot read the Secret",
        done.returncode == 3 and "cannot read Secret" in done.stderr,
        f"exit {done.returncode}",
    )
    # A Secret the API server returns, but whose value does not decode,
    # is no answer either: valid Secret data that is not UTF-8, and data
    # that is not base64 at all.
    for label, encoded in (("non-UTF-8", "/w=="), ("non-base64", "a")):
        done = subprocess.run(
            [
                "python3",
                "-c",
                MATCHES_AGAINST_STUB_API,
                json.dumps({"ca-key-retained": encoded}),
                MARKER,
                "ca-key-retained",
                "true",
            ],
            env=env,
            cwd=SCRIPTS,
            capture_output=True,
            text=True,
            check=False,
        )
        check(
            f"publish-secrets.py matches exits 3 on a {label} value",
            done.returncode == 3 and "cannot read Secret" in done.stderr,
            f"exit {done.returncode}: {done.stderr.strip()[-200:]}",
        )


# Runs publish-secrets.py matches with k8s_api.get_secret answering 200
# and the data map given as JSON in argv[1].
MATCHES_AGAINST_STUB_API = """
import json, runpy, sys
import k8s_api

data = json.loads(sys.argv[1])


class Response:
    status_code = 200

    def raise_for_status(self):
        pass

    def json(self):
        return {"data": data}


k8s_api.get_secret = lambda name: Response()
sys.argv = ["publish-secrets.py", "matches"] + sys.argv[2:]
runpy.run_path("publish-secrets.py", run_name="__main__")
"""


def main() -> int:
    print("PKI bootstrap CA key retention tests")
    print(f"script: {SCRIPTS / 'pki-bootstrap.sh'}")
    print()
    with tempfile.TemporaryDirectory() as tmp:
        test_retained(Path(tmp))
        test_discarded(Path(tmp))
        test_failed_run(Path(tmp))
        test_rejected_inputs(Path(tmp))
        test_matches_unreadable(Path(tmp))
    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILED: {FAILURES}")
        return 1
    print("the bootstrap keeps a usable CA key only where asked to")
    return 0


if __name__ == "__main__":
    sys.exit(main())
