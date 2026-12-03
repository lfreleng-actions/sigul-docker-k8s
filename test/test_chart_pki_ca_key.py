#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
#
# Render tests for keeping the CA key (pki.retainCAKey, #215), which
# is the default (#218).
#
# Renders K8S/charts/sigul with helm and checks:
#   - with no value set, and with pki.retainCAKey=true, the
#     <release>-ca-key Secret is pre-created empty with the protections
#     the other PKI Secrets carry, the Role's Secrets rule names it and
#     no other rule does, and the Job is given the value and the
#     Secret's name; the default renders exactly as the value set true
#   - with pki.retainCAKey=false no such Secret is created, the
#     bootstrap Role does not name it, nothing in the render mentions
#     it, and the Job is not told to keep the key; the render differs
#     from the kept-key one by those alone
#   - no pod spec in the render mounts the Secret or reads it through
#     env or envFrom, with every optional workload enabled
#   - a value that is not a boolean fails the render, naming it
#
# Needs helm and PyYAML on the host:
#   python3 test/test_chart_pki_ca_key.py

# pyright: reportUnknownMemberType=false, reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false, reportAny=false
# pyright: reportExplicitAny=false
#
# Rendered manifests are untyped YAML by nature.

import copy
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import yaml  # pyright: ignore[reportMissingModuleSource]

CHART = Path(__file__).resolve().parent.parent / "K8S/charts/sigul"
RELEASE = "sigul"
CA_KEY = f"{RELEASE}-ca-key"

# Every optional workload and grant, so the pod spec scan covers them.
EVERYTHING = [
    "--set",
    "adminToolbox.enabled=true",
    "--set",
    "pki.forceRestartWorkloads=true",
    "--set",
    "server.lenientUsernameCheck=no",
    "--set",
    "pki.clients[0].name=admin",
    "--set",
    "pki.clients[1].name=opensearch-canary",
]
RETAIN = ["--set", "pki.retainCAKey=true"]
DISCARD = ["--set", "pki.retainCAKey=false"]
# The Job's settings for a kept key; absent, it discards the key.
CA_KEY_ENV = ("RETAIN_CA_KEY", "SECRET_CA_KEY")

# Expected to fail until the chart keeps the CA key by default (#218).
# The run passes only while each of these fails and every other check
# passes, so the list cannot outlive the change that makes them pass.
EXPECTED_FAIL = {
    f"{case}: {what}"
    for case in ("default", "default, every option")
    for what in (
        f"{CA_KEY} is pre-created empty",
        f"{CA_KEY} is protected like the other PKI Secrets",
        f"only the Role's Secrets rule names {CA_KEY}",
        "the Job is given the value and the Secret's name",
    )
} | {"default: renders exactly as pki.retainCAKey=true"}

FAILURES: list[str] = []


def check(label: str, ok: bool, detail: str) -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {label}: {detail}")
    if not ok:
        FAILURES.append(label)


def helm(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["helm", "template", RELEASE, str(CHART), "--namespace", "sigul", *args],
        capture_output=True,
        text=True,
        check=False,
    )


def render(*args: str) -> tuple[str, list[dict[str, Any]]]:
    done = helm(*args)
    if done.returncode != 0:
        raise SystemExit(f"helm template {' '.join(args)} failed:\n{done.stderr}")
    return done.stdout, [d for d in yaml.safe_load_all(done.stdout) if d]


def secrets(docs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {d["metadata"]["name"]: d for d in docs if d["kind"] == "Secret"}


def role_rules(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    role = next(
        d
        for d in docs
        if d["kind"] == "Role" and d["metadata"]["name"].endswith("-pki-bootstrap")
    )
    return list(role["rules"])


def job_env(docs: list[dict[str, Any]]) -> dict[str, str]:
    job = next(
        d
        for d in docs
        if d["kind"] == "Job" and "pki-bootstrap" in d["metadata"]["name"]
    )
    container = job["spec"]["template"]["spec"]["containers"][0]
    return {e["name"]: e.get("value", "") for e in container["env"]}


def pod_specs(node: Any) -> Iterator[dict[str, Any]]:
    """Yield every pod spec in a manifest: any map with containers."""
    if isinstance(node, dict):
        if "containers" in node:
            yield node
        for value in node.values():
            yield from pod_specs(value)
    elif isinstance(node, list):
        for value in node:
            yield from pod_specs(value)


def secret_references(spec: dict[str, Any]) -> set[str]:
    """Names of the Secrets a pod spec mounts or reads into env."""
    names: set[str] = set()
    for volume in spec.get("volumes", []):
        names.add(volume.get("secret", {}).get("secretName", ""))
        for source in volume.get("projected", {}).get("sources", []):
            names.add(source.get("secret", {}).get("name", ""))
    for container in spec.get("initContainers", []) + spec["containers"]:
        for source in container.get("envFrom", []):
            names.add(source.get("secretRef", {}).get("name", ""))
        for env in container.get("env", []):
            ref = env.get("valueFrom", {}).get("secretKeyRef", {})
            names.add(ref.get("name", ""))
    names.discard("")
    return names


def without_ca_key(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The render with the CA key Secret, its Role grant and the Job's settings taken out."""
    kept: list[dict[str, Any]] = []
    for doc in copy.deepcopy(docs):
        if doc["kind"] == "Secret" and doc["metadata"]["name"] == CA_KEY:
            continue
        for rule in doc.get("rules", []) if doc["kind"] == "Role" else []:
            if "resourceNames" in rule:
                rule["resourceNames"] = [
                    n for n in rule["resourceNames"] if n != CA_KEY
                ]
        for spec in pod_specs(doc):
            for container in spec["containers"]:
                if "env" in container:
                    container["env"] = [
                        e for e in container["env"] if e["name"] not in CA_KEY_ENV
                    ]
        kept.append(doc)
    return kept


def test_discarded_render() -> None:
    for label, args in (
        ("opted out", DISCARD),
        ("opted out, every option", DISCARD + EVERYTHING),
    ):
        text, docs = render(*args)
        check(
            f"{label}: no {CA_KEY} Secret is created",
            CA_KEY not in secrets(docs),
            f"Secrets {sorted(secrets(docs))}",
        )
        check(
            f"{label}: nothing in the render names {CA_KEY}",
            CA_KEY not in text,
            f"{text.count(CA_KEY)} mention(s)",
        )
        env = job_env(docs)
        check(
            f"{label}: the Job is not told to keep the CA key",
            not any(name in env for name in CA_KEY_ENV),
            f"RETAIN_CA_KEY={env.get('RETAIN_CA_KEY')!r}, "
            + f"SECRET_CA_KEY={env.get('SECRET_CA_KEY')!r}",
        )
    for label, args in (("", []), (", every option", EVERYTHING)):
        _, off = render(*DISCARD, *args)
        _, on = render(*RETAIN, *args)
        check(
            f"opted out{label}: differs from the kept-key render by the CA key alone",
            off == without_ca_key(on),
            "match" if off == without_ca_key(on) else "differs",
        )


def test_retained_render() -> None:
    explicit, _ = render(*RETAIN)
    default, _ = render()
    check(
        "default: renders exactly as pki.retainCAKey=true",
        explicit == default,
        "identical" if explicit == default else "differs",
    )
    for label, args in (
        ("default", []),
        ("default, every option", EVERYTHING),
        ("retained", RETAIN),
        ("retained, every option", RETAIN + EVERYTHING),
    ):
        _, docs = render(*args)
        rendered = secrets(docs)
        secret = rendered.get(CA_KEY, {})
        notes = secret.get("metadata", {}).get("annotations", {})
        check(
            f"{label}: {CA_KEY} is pre-created empty",
            bool(secret)
            and secret.get("type") == "Opaque"
            and not secret.get("data")
            and not secret.get("stringData"),
            f"present {bool(secret)}",
        )
        check(
            f"{label}: {CA_KEY} is protected like the other PKI Secrets",
            notes.get("helm.sh/resource-policy") == "keep"
            and notes.get("argocd.argoproj.io/sync-options")
            == "Prune=false,Delete=false"
            and notes.get("argocd.argoproj.io/sync-wave") == "-2",
            f"annotations {notes}",
        )

        rules = role_rules(docs)
        naming = [r for r in rules if CA_KEY in r.get("resourceNames", [])]
        check(
            f"{label}: only the Role's Secrets rule names {CA_KEY}",
            len(naming) == 1
            and naming[0].get("resources") == ["secrets"]
            and sorted(naming[0].get("verbs", [])) == ["get", "patch"],
            f"rules naming it {naming}",
        )
        secret_rules = [r for r in rules if "secrets" in r.get("resources", [])]
        reachable = {n for r in secret_rules for n in r.get("resourceNames", [])}
        check(
            f"{label}: the Role still reaches exactly the Secrets the chart creates",
            reachable == set(rendered),
            f"{sorted(reachable ^ set(rendered)) or 'match'}",
        )

        env = job_env(docs)
        check(
            f"{label}: the Job is given the value and the Secret's name",
            env.get("RETAIN_CA_KEY") == "true" and env.get("SECRET_CA_KEY") == CA_KEY,
            f"RETAIN_CA_KEY={env.get('RETAIN_CA_KEY')!r}, "
            + f"SECRET_CA_KEY={env.get('SECRET_CA_KEY')!r}",
        )

        readers = sorted(
            f"{d['kind']}/{d['metadata']['name']}"
            for d in docs
            for spec in pod_specs(d)
            if CA_KEY in secret_references(spec)
        )
        specs = sum(1 for d in docs for _ in pod_specs(d))
        check(
            f"{label}: no pod spec mounts or reads {CA_KEY}",
            not readers and specs > 0,
            f"{specs} pod specs, readers {readers}",
        )


def test_rejected_values() -> None:
    cases = [
        ("the string 'true'", ["--set-string", "pki.retainCAKey=true"], '"true"'),
        ("the word 'yes'", ["--set", "pki.retainCAKey=yes"], '"yes"'),
        ("the number 1", ["--set", "pki.retainCAKey=1"], '"1"'),
    ]
    for label, args, shown in cases:
        done = helm(*args)
        check(
            f"{label} fails the render, naming pki.retainCAKey",
            done.returncode != 0
            and "pki.retainCAKey" in done.stderr
            and shown in done.stderr,
            done.stderr.strip().splitlines()[0][:160] if done.stderr else "rendered",
        )


def main() -> int:
    print("Chart render tests for keeping the CA key")
    print(f"chart: {CHART}")
    print()
    test_retained_render()
    test_discarded_render()
    test_rejected_values()
    print()
    unexpected = [f for f in FAILURES if f not in EXPECTED_FAIL]
    passing = sorted(EXPECTED_FAIL - set(FAILURES))
    if unexpected or passing:
        print(f"{len(unexpected)} FAILED: {unexpected}")
        print(f"{len(passing)} UNEXPECTED PASS (remove from EXPECTED_FAIL): {passing}")
        return 1
    if EXPECTED_FAIL:
        print(f"{len(EXPECTED_FAIL)} failed, as expected until #218 lands")
        return 0
    if FAILURES:
        print(f"{len(FAILURES)} FAILED: {FAILURES}")
        return 1
    print("the chart keeps the CA key, by default, in a Secret no pod reads")
    return 0


if __name__ == "__main__":
    sys.exit(main())
