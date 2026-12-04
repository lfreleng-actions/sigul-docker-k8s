<!--
SPDX-License-Identifier: Apache-2.0
SPDX-FileCopyrightText: 2026 The Linux Foundation
-->

# Sigul Helm Chart

Deploys the Sigul signing infrastructure (bridge + server) on
Kubernetes. One release per tenant/project, each owning a private PKI
trust domain. Design rationale: see `../../docs/EVALUATION.md`.

## Status

**Functionally validated on Docker Desktop Kubernetes (2026-08-17):**
PKI bootstrap Job → Secrets → bridge Ready → server established
connection → admin auth → `new-key` (RSA 4096 GPG) → `sign-data` →
independent `gpg --verify` GOODSIG → server pod deleted/recreated →
key survived on PVC → signing works post-restart. All workloads run
non-root (UID 1000) with `readOnlyRootFilesystem` and all
capabilities dropped, using unmodified upstream images.

Remaining before production (EKS):

1. `pki.externalFQDN` is a placeholder until the production DNS name
   under the project domain is assigned. It must be set **before the
   first bootstrap**: there is no leaf-only re-issue path, so changing
   it later means `pki.mode=force` and a new trust domain.
2. Images are pinned to the `v0.1.6` release (multi-arch,
   Grype-gated, provenance/SBOM attested, public on GHCR with
   anonymous pulls verified).
3. Platform-team confirmations pending (EVALUATION.md §8.1):
   AppProject conventions and NodePool policy. The encrypted
   StorageClass is **resolved** — the platform team provisions
   `sigul-ebs` (gp3, customer-managed KMS key, `Retain`) in OpenTofu,
   and `K8S/argocd/opensearch-sigul.yaml` claims it by name.
4. Known behavior: clients hitting the bridge during the server↔bridge
   reconnect window (a few seconds after a server restart) get
   `Unexpected EOF in NSPR`; retry succeeds. CI clients should use
   retries (sigul's own `retry-attempts` or workflow-level).

Operational notes discovered during validation (encoded in the
templates as comments):

- **Never point tcpSocket/nc probes at the bridge** - accepted bare
  connections break its serial accept loop (44333 handshake errors,
  44334 backlog exhaustion). All probes are exec-based, and make no
  connections.
- **The bridge's liveness is its heartbeat**, not its process. A
  frozen or wedged bridge keeps both its process and its listening
  sockets, so checks on those passed indefinitely while signing was
  down (#33). Patch 15 makes the daemon keep
  `/run/sigul_bridge.heartbeat` fresh only while its main loop is
  making progress; liveness restarts it once that is over 30 s old, and
  readiness and the NLB's `/healthz` require it too. The health
  sidecar's own probes use `/alive` so that a wedged bridge does not
  also restart the healthy sidecar.
- The server needs a generous `startupProbe` - first boot includes
  bridge-wait + DB schema + admin creation before `sigul_server`
  exists for liveness to find.
- `lenient-username-check: yes` (the default) matches the CI stack:
  cert + password auth, with one shared client certificate that may
  claim any user. Setting `pki.clients` issues one certificate per
  Sigul user and requires `server.lenientUsernameCheck: "no"`, so the
  server rejects any request whose user differs from its
  certificate's CN - see [Per-client
  certificates](#per-client-certificates).
- `server.persistence.volumePermissions.enabled` exists for storage
  that does not establish ownership itself: local-path/hostpath
  provisioners, and EFS on a direct mount **with root access
  preserved** (root-squashed mounts leave it in `Init:Error`). Keep
  it disabled with the
  EBS CSI driver, which applies `fsGroup` on its own; enabling it
  caps the namespace at `baseline` PodSecurity — see [Volume
  permissions and Pod Security
  Standards](#volume-permissions-and-pod-security-standards) for
  which case applies where.
  It leaves the volume root at mode `2775` —
  exactly what `fsGroup` expects — because a tighter mode keeps the
  root permanently mismatched, so `fsGroupChangePolicy:
  OnRootMismatch` relabels the volume on every mount and re-opens the
  GnuPG home to the group; sigul then refuses to start.
- `pki.mode: force` regenerates the trust domain. Every component
  must then be restarted (each rebuilds its NSS database from the new
  Secrets at pod start) - a partial restart creates a split trust
  domain. The obligation is recorded on the marker
  (`rotation-required`) and cleared only once the rollout has
  actually been triggered, so it survives an interrupted run, a
  failed rollout, or a manual one the operator has not performed yet;
  a later sync picks it up. By default the rollout is **manual**: the
  Job logs the commands, including the patch that clears the flag.
  Restart the bridge first, then **delete** the server pod rather
  than `kubectl rollout restart` its StatefulSet:

  ```sh
  kubectl -n <namespace> rollout restart deployment \
    -l app.kubernetes.io/instance=<release>
  kubectl -n <namespace> delete pod \
    -l app.kubernetes.io/instance=<release>,app.kubernetes.io/component=server
  ```

  The StatefulSet's `podManagementPolicy: OrderedReady` never
  replaces a pod that is not Ready, and a server still holding the
  old trust domain never becomes Ready against a rotated bridge (see
  [Troubleshooting](#troubleshooting)). A deleted pod is recreated on
  the new Secrets whatever its state. Set
  `pki.forceRestartWorkloads: true` to automate the same sequence,
  accepting that the bootstrap ServiceAccount then holds patch on the
  bridge and toolbox Deployments (= pod-template modification) and
  delete on the server's one pod. The admin credential is not
  rotated - it lives in a separate Secret because the server database
  retains the original hash.
- Secret verification checks the **key contract**, not just that the
  object holds data: a partial restore leaving `passwords` without
  `server-nss-password` would otherwise pass and strand the workloads
  on a missing `secretKeyRef` long after the Job reported success.
- Set `networkPolicy.apiServerCIDRs` in production so the bootstrap
  Job's egress is limited to the API endpoint rather than any
  HTTPS destination. The example Argo CD Application carries a
  placeholder value rather than leaving it unset, so an unreviewed
  copy fails loudly instead of silently keeping open egress.
- The marker Secret records `state: in-progress` before generation
  and `state: complete` after, so the Job can tell a crashed first
  attempt (safe to redo) from a completed bootstrap. In `auto` mode
  it refuses to run when PKI Secrets are populated but the marker is
  empty: silently regenerating there would leave the running pods on
  the old trust domain and invalidate every issued client bundle.
  Recover by re-sealing the marker (the Job logs the `kubectl patch`
  command) or, to rebuild deliberately, re-run with `pki.mode=force`.
- Bootstrap runs are serialised by a Lease
  (`<release>-pki-lock`). Under Argo CD the hook lifecycle already
  prevents overlap, but plain Helm can leave two revisioned bootstrap
  Jobs alive at once, and interleaved writes to the CA/P12/password
  Secrets would produce a mixed trust domain. The loser exits and its
  Job backoff retries once the holder has finished.

  The chart renders that Lease (`templates/lease.yaml`) **and the Job
  creates it itself when it is absent**. Both paths are needed:
  `coordination.k8s.io/Lease` sits in Argo CD's *core* exclusion list,
  which is compiled in and cannot be re-enabled through
  `resource.inclusions`, so under Argo CD the rendered Lease is
  silently dropped — the Application reports `Synced` while the lock
  was never created. The Job creates it on `404`, already held, so
  acquisition stays a single atomic step. Under plain Helm the
  template is what creates it and the Job takes the ordinary
  compare-and-set path: Helm submits an unrecognised kind after `Job`,
  so the Job re-polls a `404` briefly before creating anything, and
  stamps Helm's own ownership metadata on the Lease if it does.

  That metadata rescues the *next* install, not the one in flight.
  Helm fixes its adoption set before it creates anything, so a Lease
  that appears after that preflight still fails the install in
  progress with `AlreadyExists`. Reaching it takes a fresh install
  whose own create is delayed past the wait window, and it costs a
  retry rather than the trust domain: the lock itself is correct and
  the bootstrap proceeds, and because the object carries matching
  ownership annotations the retry adopts it instead of conflicting
  again. Retry with `helm upgrade --install`, or `helm uninstall` the
  failed release first — a plain `helm install` refuses a name that
  is still in use.
- The Job is an Argo CD **Sync hook** (wave -1) but a plain,
  revisioned Job under Helm - deliberately not a Helm hook, which
  would drag its ConfigMap, RBAC and pre-created Secrets into the
  hook lifecycle. Under Helm the workloads are therefore created
  alongside it, so the Job marks `rotation-required` on the marker
  before publishing anything; a run interrupted after a pod consumed
  its output is recovered with a coordinated restart.

## Architecture

- **PKI bootstrap Job** (Argo sync-wave -1): generates CA + component
  certs with `certutil` (Sigul's native mechanics, unchanged) in a
  memory-backed scratch dir, and publishes Secrets via the API,
  keeping the CA private key in a Secret of its own (or discarding it
  with the pod, with `pki.retainCAKey: false`). Idempotent via a marker
  Secret (`pki.mode: auto|force|skip`). Issues either one shared
  client certificate or, with `pki.clients`, one `clientAuth`
  certificate per Sigul user (`CN=<name>`), each in its own Secret.
- **Bridge** (wave 1): Deployment, stateless — NSS DB rebuilt from
  Secrets each start. ClusterIP Service (44333 + 44334) plus an
  internet-facing NLB (44334 only, L4 passthrough; double-TLS forbids
  TLS termination).
- **Server** (wave 2): StatefulSet, single replica, PVC at
  `/var/lib/sigul` holding GnuPG home + SQLite DB (fixes the compose
  stack's DB-path defect). No Service — egress-only to the bridge.
- **NetworkPolicies**: default-deny; bridge 44334 open (mutual TLS is
  the gate), 44333 restricted to the server pod.
- **Admin toolbox** (optional, disabled): in-cluster client pod for
  key ceremonies, so admin credentials never leave the cluster.

## Secret contract

Produced by the bootstrap Job, consumed by workloads:

| Secret | Keys | Consumers |
| --- | --- | --- |
| `<release>-ca-public` | `ca.crt`, `bridge.crt` | all initContainers |
| `<release>-bridge-p12` | `bridge.p12` | bridge |
| `<release>-server-p12` | `server.p12` | server |
| `<release>-client-p12` | `client.p12` | toolbox; CI bundles (1) |
| `<release>-client-<name>-p12` | `client.p12` | toolbox; bundles (2) |
| `<release>-passwords` | NSS + P12 passwords (PKI-coupled) | all |
| `<release>-admin` | `admin-password` (created once) | server, toolbox |
| `<release>-ca-key` | `ca.p12`, `ca-p12-password` | none (3) |
| `<release>-pki-complete` | `state` + metadata | Job idempotency marker |

(1) Only when `pki.clients` is empty. (2) One Secret per `pki.clients`
entry; the toolbox mounts the `server.adminUser` entry's Secret, and
each other entry's Secret backs that client's bundle. (3) Unless
`pki.retainCAKey` is false; only the bootstrap Job's Role names it, and
no pod mounts it. A release that bootstrapped with the key discarded
leaves it empty until its next rotation. See
[Keeping the CA key](#keeping-the-ca-key).

The chart pre-creates every Secret in this table that the values
select, empty and with the same protections (`helm.sh/resource-policy:
keep`, Argo CD `Prune=false,Delete=false`), and the bootstrap Role's
`resourceNames` list exactly those - it holds no `create` on Secrets.

**Argo CD:** the Job writes `/data` of these Secrets after the chart
created them empty, so the Application must ignore that field or a
sync blanks them. The example in `K8S/argocd/` ignores `/data` on
every Secret, which covers the per-client Secrets and the CA key's
too. An Application that lists the PKI Secrets by name must add each
`<release>-client-<name>-p12` to its `ignoreDifferences` before
setting `pki.clients`, and `<release>-ca-key` before the release's
first bootstrap or next rotation keeps the key.

## Volume permissions and Pod Security Standards

Every workload the chart ships runs unprivileged (UID 1000,
`readOnlyRootFilesystem`, all capabilities dropped) and satisfies
`restricted` PodSecurity — with one opt-in exception.

`server.persistence.volumePermissions.enabled: true` adds a
`volume-permissions` initContainer that runs as UID 0 and adds
`CHOWN`, `FOWNER` and `DAC_OVERRIDE`. All three are on `baseline`'s
capability allow-list, and `baseline` places no constraint on
`runAsUser`, so the pod is admitted at that level. `restricted`
forbids UID 0 and permits adding `NET_BIND_SERVICE` only, so it
rejects the pod whatever the capability list says.

Enabling this therefore caps the namespace at `baseline`:

| Namespace enforces | `volumePermissions: false` | `volumePermissions: true` |
| --- | --- | --- |
| `privileged` | admitted | admitted |
| `baseline` | admitted | admitted |
| `restricted` | admitted | **rejected** |

The capability list is minimal, and deliberately excludes
`DAC_READ_SEARCH`. `CAP_DAC_OVERRIDE` already bypasses read, write
and execute checks, and for a directory the execute bit *is* the
search bit — so it covers everything the recursive `chown` needs to
walk, including the mode-`700` GnuPG home left by an earlier run.
`DAC_READ_SEARCH` adds nothing there, and it is the one capability in
the original list that `baseline` rejects. Earlier revisions of this
chart included it, and a `baseline` namespace refused the pod:

```text
create Pod sigul-server-0 in StatefulSet sigul-server failed error:
pods "sigul-server-0" is forbidden: violates PodSecurity
"baseline:latest": non-default capabilities (container
"volume-permissions" must not include "DAC_READ_SEARCH" in
securityContext.capabilities.add)
```

If you see that, you are on an older chart. Do not re-add the
capability to a newer one — it costs the whole `baseline` profile and
buys nothing.

Which path applies:

1. **Production (EKS with the EBS CSI driver)** — leave
   `volumePermissions.enabled: false`, the default. The EBS CSI driver
   applies `fsGroup` to the volume itself, so the initContainer has
   nothing to do and the namespace can enforce `restricted`, as
   `K8S/argocd/opensearch-sigul.yaml` does. The platform-managed
   `sigul-ebs` class targets this path, and so does the chart-created
   class by default — though `storageClass.provisioner` can point the
   latter at another driver, including a self-managed EBS CSI
   deployment (`ebs.csi.aws.com`), which behaves the same way here.
   Any driver that does **not** apply `fsGroup` puts you in the EFS
   case below regardless of the provisioner named.

   EFS is **not** equivalent. Its CSI driver does not perform
   `fsGroup` ownership management, so leaving `volumePermissions`
   disabled will not give the server a writable volume. Something
   has to make the volume's root directory owned by UID/GID `1000`
   before the server starts, and which options exist depends on how
   the filesystem is reached:

   - **Direct mount, root access preserved** — EFS does not squash
     root by default, so `volumePermissions` works here: the
     initContainer chowns the volume as it would any other. It costs
     the `restricted` profile, as above.
   - **Direct mount, `elasticfilesystem:ClientRootAccess` withheld**
     — root is mapped to the anonymous UID, so the initContainer's
     `chown` fails with `Operation not permitted`. Its command is
     `chown … && chmod …`, so the container exits non-zero and the
     pod stays in `Init:Error` — that failing initContainer is the
     symptom to troubleshoot, not a silently unwritable volume.
     There is no access point to configure here either, so the
     directory has to be given the right ownership out-of-band, from
     a client that does hold root access.
   - **Access point** — set its `PosixUser` to `1000`/`1000`, and
     leave `volumePermissions` disabled: the access point enforces
     that identity, so a `chown` cannot take effect anyway. Note
     that `CreationInfo` (`OwnerUid`/`OwnerGid`/`Permissions`)
     applies **only** when EFS creates the root path. Point the
     access point at a path that does not exist yet; against an
     existing directory EFS keeps whatever ownership it already has,
     and the server still cannot write.
2. **Local development (k3d/k3s local-path, Docker Desktop
   hostpath)** — these provisioners ignore `fsGroup`, so the
   initContainer is required and the namespace must not enforce
   `restricted`. An unlabelled namespace is unrestricted, so nothing
   extra is needed unless a cluster-wide default applies it.

PodSecurity is an admission check, so a rejected pod is never created
rather than created and failing. Recovery needs no reinstall: the
StatefulSet controller keeps retrying the create with backoff, so
relabelling the namespace is enough and the pod appears on the next
attempt. Labelling first is still preferable — it avoids a burst of
admission failures in the event log.

See the [Pod Security Standards][pss] for the full profile
definitions.

[pss]: https://kubernetes.io/docs/concepts/security/pod-security-standards/

### Mutating webhooks can break `restricted` from outside the chart

A namespace enforcing `restricted` admits only what the *final* pod
spec contains, and a mutating webhook runs before admission. A webhook
that injects a container which does not itself set
`allowPrivilegeEscalation: false` and `capabilities.drop: ["ALL"]`
therefore makes every pod in the namespace unschedulable, however
correct the chart's own containers are.

The OpenTelemetry Operator does exactly this:

```text
FailedCreate  Error creating: pods "…-bridge-686f4c9c94-9qw27" is
forbidden: violates PodSecurity "restricted:latest":
allowPrivilegeEscalation != false (container
"opentelemetry-auto-instrumentation-java" must set
securityContext.allowPrivilegeEscalation=false)
```

The symptom is worth recognising, because it points away from the
cause: the error names a container the chart never declares, and it
surfaces as `FailedCreate` on the ReplicaSet rather than as a pod that
starts and fails, so `kubectl logs` has nothing to show.

Every pod this chart creates therefore carries
`instrumentation.opentelemetry.io/inject-{java,python,dotnet,nodejs}:
"false"` by default. That is also the right posture independently of
admission: these pods hold the CA private key and the GnuPG home, and a
signing service is a poor place to run an unaudited sidecar and a
language agent. The annotations are inert on clusters running no such
operator.

Set `telemetry.disableAutoInstrumentation: false` to allow injection,
and use `podAnnotations` for any other keys — including the operator's
other languages (`inject-go`, `inject-sdk`, `inject-nginx`,
`inject-apache-httpd`) should a cluster enable them.

## Node isolation

Every workload exposes `nodeSelector`, `tolerations` and `affinity`.
The bridge and the server carry their own (`bridge.*`, `server.*`);
the bootstrap Job and the admin toolbox follow the server by default
via `pki.scheduling` and `adminToolbox.scheduling`.

Pinning the key material to a dedicated node pool takes all three,
because a taint only repels:

1. **Taint the pool** — keeps every other workload off it.
2. **Tolerate the taint** — *permits* the Sigul pod to land there.
3. **Select the pool** with `nodeSelector` or `affinity` — *keeps* it
   there.

Step 3 is the one to not skip. A pod with a toleration and nothing
else is free to schedule anywhere, so omitting it buys the cost of a
dedicated pool with none of the isolation, and nothing reports a
problem.

```yaml
server:
  tolerations:
    - key: sigul.linuxfoundation.org/dedicated
      operator: Equal
      value: keys
      effect: NoSchedule
  nodeSelector:
    sigul.linuxfoundation.org/pool: keys
```

That is the whole configuration: the bootstrap Job and the toolbox
inherit both fields, and the bridge stays where it is. Leaving the
bridge on general-purpose nodes is deliberate — it is the
internet-facing component, and it holds no signing keys.

The inheritance default exists because the bootstrap Job is the pod
that generates the CA private key and every leaf key. A Job with no
toleration cannot schedule onto a tainted pool at all, so an
independently-configured Job would be excluded from the isolation by
construction — the most sensitive workload in the chart running on the
shared nodes. Set `pki.scheduling.inheritServer: false` to place it
yourself; the three fields then apply as a set rather than merging
with the server's, and leaving them empty schedules it anywhere.

Node isolation bounds what a **neighbouring tenant's workload** can
reach. It does nothing against cluster-admin, a compromised
kubelet, or anyone who can `exec` into this namespace — the same
boundary that applies to storage encryption (EVALUATION.md §5.2). Pair
it with the namespace-level controls in EVALUATION.md §5.3.

On the target EKS cluster the pool would be a Karpenter NodePool, so
whether a tenant may create one is a governance question for the
platform team (EVALUATION.md §8.1 Q1), not a chart setting.

## Admin toolbox

Set `adminToolbox.enabled: true` for key ceremonies and user
provisioning, then disable it again. In `--batch` mode sigul reads
credentials from stdin as NUL-terminated values - it never reads them
from the environment - so the admin password must be piped in:

```sh
kubectl exec -it deploy/<release>-admin-toolbox -- bash

printf '%s\0' "$SIGUL_ADMIN_PASSWORD" \
  | sigul --batch -c /etc/sigul/client.conf list-users
```

Commands taking a further secret expect the values in order, admin
password first:

```sh
printf '%s\0%s\0' "$SIGUL_ADMIN_PASSWORD" "$KEY_PASSPHRASE" \
  | sigul --batch -c /etc/sigul/client.conf new-key \
      --key-admin admin <key-name>
```

Signing commands take only the key passphrase:

```sh
printf '%s\0' "$KEY_PASSPHRASE" \
  | sigul --batch -c /etc/sigul/client.conf sign-text \
      -o <output> <key-name> <file>
```

With `pki.clients` set, the toolbox authenticates with
`server.adminUser`'s own certificate
(`<release>-client-<adminUser>-p12`).

## Per-client certificates

By default every client - the toolbox and each CI bundle - shares one
certificate, `CN=sigul-client.<externalFQDN>`, and the server's
lenient check lets it claim any user. Anyone holding a bundle can then
act as any user whose password they learn, and one leaked bundle
means reissuing every client's.

`pki.clients` names the Sigul users that get a certificate of their
own:

```yaml
server:
  lenientUsernameCheck: "no"
pki:
  clients:
    - name: admin              # must include server.adminUser
    - name: opensearch-canary
    - name: opensearch-jenkins
```

Each name gets a `clientAuth`-only certificate with `CN=<name>`, in
`<release>-client-<name>-p12` (key `client.p12`, friendly name
`sigul-client-cert`, the same bundle format as before). No shared
client certificate is issued. Under strict checking the server rejects
any request whose user differs from its certificate's CN (`Cert CN and
user differ`), so a bundle only ever acts as its own user, and the
user's password or key passphrase is still required on top.

Rendering fails for a name that is not a lower-case Sigul user name
(letters, digits, `.` and `-`, each `.`-separated part starting and
ending alphanumeric, at most 63 characters), a duplicate, a list
without `server.adminUser`, or `server.lenientUsernameCheck` other
than `"no"`. The part rule keeps every derived Secret name a valid
Kubernetes name: `ci..bot`, `ci.-bot` and `ci-.bot` are refused.

A certificate does not create the user. Create each one, and grant its
key access, from the toolbox as usual:

```sh
printf '%s\0%s\0' "$SIGUL_ADMIN_PASSWORD" "$USER_PASSWORD" \
  | sigul --batch -c /etc/sigul/client.conf new-user --with-password <name>
printf '%s\0%s\0' "$KEY_PASSPHRASE" "$USER_KEY_PASSPHRASE" \
  | sigul --batch -c /etc/sigul/client.conf grant-key-access <key> <name>
```

**Admin checks with `-u` stop working.** Under strict checking the
toolbox's certificate is the admin's, so `sigul -u <user> ...` from
the toolbox is rejected like any other impersonation. Verify a user's
access with that user's own bundle instead.

### Adopting `pki.clients` on an existing installation

Even the CA key [`pki.retainCAKey`](#keeping-the-ca-key) keeps has
no re-issue mode to use it yet, so the list is fixed at bootstrap:
adopting it, like any
change to it, regenerates the whole trust domain and invalidates every
client bundle issued so far.
Keys, users and grants live on the server's volume and are untouched.

1. Under Argo CD, add each `<release>-client-<name>-p12` to the
   Application's `ignoreDifferences` if it lists Secrets by name (see
   [Secret contract](#secret-contract)).
2. Set `pki.clients`, `server.lenientUsernameCheck: "no"` and
   `pki.mode: force`, and sync. Either set
   `pki.forceRestartWorkloads: true` or perform the coordinated
   restart the Job logs - every component must restart onto the new
   trust domain. The same sync replaces the server pod, which may
   start on the old Secrets before the Job publishes the new ones, so
   restart the bridge first and then delete the server pod, as in
   [Status](#status); a `rollout restart` of the StatefulSet does not
   replace a server pod that is not Ready.
3. Set `pki.mode` back to `auto` once the Job has completed, so a
   later sync does not rotate again.
4. Create the Sigul user for any name that does not have one yet, from
   the toolbox, and grant its key access.
5. Build each client's new bundle with `make-bundle.sh` (below) and
   replace the old ones.
6. Delete the old shared `<release>-client-p12`. Nothing mounts it any
   more, but its deletion protection keeps it in the cluster, still
   holding a certificate the new CA did not sign.

`test/k8s_pki_clients.sh` runs this sequence on a kind cluster.

### Adding or removing a client

Add or remove the entry and rotate as above (`pki.mode: force`, the
coordinated restart, back to `auto`), then hand every client its new
bundle. The bootstrap marker records the set of clients it issued
(`client-identities`), and under `auto` the Job refuses any other
set, naming the one requested, rather than reuse a Secret left from an earlier
trust domain. The same applies to returning to the shared
certificate by emptying `pki.clients`.

A removed client's Secret stays in the cluster, protected like the
others; delete it by hand.

**To cut off one client at once**, without waiting for a rotation,
remove its server-side identity from the toolbox - revoke its key
access first, as the server refuses to delete a user that still holds
any:

```sh
printf '%s\0' "$SIGUL_ADMIN_PASSWORD" \
  | sigul --batch -c /etc/sigul/client.conf \
      revoke-key-access --password <key> <name>
printf '%s\0' "$SIGUL_ADMIN_PASSWORD" \
  | sigul --batch -c /etc/sigul/client.conf delete-user <name>
```

Its certificate still validates, but under strict checking it can
only claim its own user, which no longer exists, so the bundle can do
nothing. Remove the entry at the next planned rotation.

## Keeping the CA key

The bootstrap Job keeps the CA private key by default
(`pki.retainCAKey: true`), so that a later re-issue mode can issue a
leaf certificate without regenerating the whole trust domain.

The chart pre-creates `<release>-ca-key`, empty and protected like the
other PKI Secrets, and adds it to the bootstrap Role's
`resourceNames`. Whenever the Job generates a trust domain it exports
the CA certificate and key to a PKCS#12 under a random password of its
own, and publishes both to that Secret:

| Key | Content |
| --- | --- |
| `ca.p12` | the `sigul-ca` certificate and private key |
| `ca-p12-password` | the PKCS#12 password |

The marker records `ca-key-retained` with the choice the generating
run made. The value must be a boolean: `true` or `false`, unquoted.

**Opting out.** `pki.retainCAKey: false` discards the key with the
bootstrap pod, as earlier chart versions did by default, and renders
neither the Secret nor its Role grant:

```yaml
pki:
  retainCAKey: false
```

No leaf certificate can then be issued again without regenerating the
whole trust domain (`pki.mode: force`), which invalidates every client
bundle.

**This step does not yet re-issue anything.** It stores the key so
that a later re-issue mode can add a client or replace a leaf
certificate without a full rotation (EVALUATION.md 4.2, Option B).
Until that exists, changing `pki.clients` or `pki.externalFQDN` still
needs `pki.mode: force`.

**Who can read it.** No pod mounts or reads the Secret; the bootstrap
Job's Role is the only chart RBAC that names it. But anyone who can
read Secrets in the namespace can read it, and with it sign a client
certificate the bridge and server accept. Keep it only where
namespace Secret access is limited to the people who may already
read the other PKI Secrets, and keep the toolbox and CI identities
out of that group; otherwise opt out.

**Backups are yours.** The chart does not back the Secret up. Losing
it leaves the release as if it had opted out: a full rotation for any
certificate change. A backup of it is a backup of the CA.

**Upgrading a release that bootstrapped earlier.** A release
bootstrapped by a chart version that discarded the key by default has
no key to keep: the CA that signed its live certificates cannot be
recovered. Upgrading it with the value unset changes nothing until its
next rotation. The chart pre-creates `<release>-ca-key`, and the
bootstrap Job's `auto` run succeeds, writes nothing, leaves the Secret
empty and the marker recording the key as discarded, and logs a
warning on every sync:

```text
[pki-bootstrap] WARNING: pki.retainCAKey is true, but this trust domain's CA key
[pki-bootstrap] was discarded when it was bootstrapped, and cannot be recovered.
```

The next `pki.mode: force` rotation keeps the key, and breaks existing
client bundles as every rotation does. To keep it sooner, rotate as in
[Adopting `pki.clients`](#adopting-pkiclients-on-an-existing-installation):
set `pki.mode: force`, sync, restart every component onto the new
trust domain, set `pki.mode` back to `auto`, and hand every client its
new bundle. To silence the warning instead, set
`pki.retainCAKey: false`.

Under Argo CD, an Application that lists the PKI Secrets by name in
`ignoreDifferences` must add `<release>-ca-key` before that rotation,
or a sync empties the kept key; the example in `K8S/argocd/` ignores
`/data` on every Secret.

**Turning it off.** Setting the value back to `false` stops the chart
naming the Secret, so the Job can no longer reach it, but the Secret
and its key stay in the cluster, protected from deletion like the
others. An `auto` run warns about it on every sync until it is gone.
Delete it by hand, and record that on the marker:

```sh
kubectl -n <namespace> delete secret <release>-ca-key
kubectl -n <namespace> patch secret <release>-pki-complete \
  --type merge -p '{"stringData":{"ca-key-retained":"false"}}'
```

A `force` run with the value off warns the same way: the Secret then
holds the superseded CA's key, which nothing trusts any more.

**Argo CD:** an Application that lists the PKI Secrets by name in
`ignoreDifferences` must add `<release>-ca-key` before the release's
first bootstrap, or before the rotation that first keeps the key; the
example in `K8S/argocd/` ignores `/data` on every Secret.

## Producing the CI client bundle

The GitHub Action consumes a client's `client.conf` and a
GPG-encrypted tar.xz of its NSS database. `files/toolbox/make-bundle.sh`
builds both from the release's Secrets in one command, from a
workstation with `kubectl` access to the namespace and NSS's
`certutil` and `pk12util`, `gpg`, `xz` and (for `--format action`)
`jq`:

```sh
bash files/toolbox/make-bundle.sh \
  --release <release> --namespace <ns> --client <name> \
  --bridge <bridge-fqdn> --key-passphrase-file <file> --out <dir>
```

Required options:

- `--release`: prefix of the release's Secrets (the chart's fullname)
- `--namespace`: namespace holding the release
- `--client`: Sigul user the bundle authenticates as, in
  `server.adminUser`'s grammar; only a `pki.clients` name has a
  Secret of its own, any other uses the shared certificate
- `--bridge`: `bridge-hostname` the client dials
- `--out`: output directory, created mode 0700 if absent

Optional:

- `--server-hostname`: must equal the server certificate's CN;
  default `sigul-server.<release>-bridge.<ns>.svc.cluster.local`
- `--bridge-port`: the bridge's client port; default `44334`
- `--nss-dir`: where the consumer's database lives; default
  `/home/jenkins/sigul`
- `--key-passphrase-file`: its first line, less a trailing carriage
  return, encrypts the bundle; prompted for when absent
- `--format`: `files` (default) or `action` (below)
- `--context`: `kubectl` context; default the current one
- `--secrets-dir`: read the Secrets' keys from files instead (below)
- `--shared-cert`: with `--secrets-dir`, `client.p12` is the shared
  certificate (below)

The passphrase is the client's key passphrase, the action's
`sigul-pass`; it is read from the file's first line or prompted for,
never taken as an argument. Outputs:

- `client.conf` (the action's `sigul-conf`), holding the NSS password
- `sigul-pki.asc` (`sigul-pki`), the encrypted bundle
- with `--format action`, also `sigul-credentials.b64`: the base64 of
  the single-line JSON document below (shown wrapped), which
  `lfreleng-actions/sigul-sign-action`'s `live-signing` workflow takes
  as `SIGUL_CREDENTIALS`

```text
{"version":1,"config":"<base64 client.conf>",
 "password":"<passphrase>","pki":"<base64 sigul-pki.asc>"}
```

The archive's top directory is the last component of `--nss-dir`, so
a consumer that unpacks it in the parent directory gets the database
where `client.conf` names it. global-jjb's layout is the default;
this repository's action unpacks `.sigul/` in its work directory, so
pass `--nss-dir <work directory>/.sigul` for it. The script prints the
NSS password once. Everything it writes holds the client's private
key or a password: store each output in the consumer's secret store,
then delete the directory. The script refuses to overwrite outputs,
and creates each one exclusively, so two runs sharing `--out` cannot
mix their files: the loser fails and removes what it wrote.

It refuses, naming the check that failed:

- an empty Secret, one the chart pre-created that the bootstrap Job
  has not populated
- a database lacking `sigul-ca` (`CT,C,C`), `sigul-bridge-cert`
  (`P,P,P`) or `sigul-client-cert`, or holding the CA's private key
- with `pki.clients`, a client certificate whose CN is not `--client`:
  strict checking would reject every request
- with `--shared-cert`, a certificate other than the shared one:
  a `sigul-client.*` CN issued for `serverAuth` as well as
  `clientAuth`, which tells it from a `pki.clients` certificate whose
  client name happens to start `sigul-client.`
- a bundle that does not decrypt and unpack to the same database

**From the admin toolbox**, which has the tools but no `kubectl`, the
chart mounts the script at `/scripts/make-bundle.sh`. Copy the four
Secret keys into a directory there - `client.p12`, `ca.crt`,
`bridge.crt` and `p12-password`, decoded - and pass
`--secrets-dir <dir>`. The certificate's CN must then equal
`--client`; for the shared `<release>-client-p12` (no `pki.clients`),
add `--shared-cert` instead. Write the directory and `--out` under
`/workspace`.

What the script does, by hand: with `pki.clients` the client's Secret
is `<release>-client-<name>-p12`, otherwise the shared
`<release>-client-p12`, and under the shared certificate any
`user-name` works through lenient checking. Under `umask 077`:

```sh
kubectl get secret <release>-client-<name>-p12 \
  -o jsonpath='{.data.client\.p12}' | base64 -d > client.p12
kubectl get secret <release>-ca-public \
  -o jsonpath='{.data.ca\.crt}' | base64 -d > ca.crt
kubectl get secret <release>-ca-public \
  -o jsonpath='{.data.bridge\.crt}' | base64 -d > bridge.crt
kubectl get secret <release>-passwords \
  -o jsonpath='{.data.p12-password}' | base64 -d > p12.pw
printf '%s' "$NSS_PASSWORD" > nss.pw    # fresh and random
mkdir sigul
certutil -N -d sql:sigul -f nss.pw
certutil -A -d sql:sigul -f nss.pw -n sigul-ca -t CT,C,C -a -i ca.crt
certutil -A -d sql:sigul -f nss.pw -n sigul-bridge-cert -t P,P,P -a -i bridge.crt
pk12util -i client.p12 -d sql:sigul -k nss.pw -w p12.pw
COPYFILE_DISABLE=1 tar --no-xattrs -cJf sigul.tar.xz sigul
gpg --batch --pinentry-mode loopback --passphrase-file <file> \
  --symmetric --cipher-algo AES256 --armor -o sigul-pki.asc sigul.tar.xz
```

`COPYFILE_DISABLE=1` and `--no-xattrs` stop macOS's bsdtar adding
`._` AppleDouble members and extended-attribute headers that a Linux
consumer would unpack beside the database; GNU tar accepts both.

`client.conf` is `files/conf/client.conf.template` with
`user-name: <name>` - under strict checking it must equal the
certificate's CN - and the bridge, server name, `nss-dir` and NSS
password filled in (EVALUATION.md §9 Phase 4).

## Key expiry

### Checking expiry

`list-keys` gives key names only. `files/toolbox/key-expiry.sh`, which
the admin toolbox mounts at `/scripts/key-expiry.sh`, reports when
each signing key expires. It runs `list-keys` and then
`get-public-key` for each key as the admin, and reads each public
key's expiry with `gpg` in a throwaway home. It needs no access to the
server's key volume and reads no private key.

```sh
kubectl exec -it deploy/<release>-admin-toolbox -- \
  bash /scripts/key-expiry.sh --warn-days 30
```

The admin password comes from `SIGUL_ADMIN_PASSWORD`, which the
toolbox sets, and reaches `sigul` on stdin as the other toolbox
commands' passwords do. With that variable unset or empty, the script
prompts on a terminal, or else reads the password from stdin up to the
first NUL or newline. The script never prints the password and puts
nothing secret on a command line.

It prints one line per signing-capable key or subkey, the expired and
the due first, each group by expiry, then a summary on stderr:

<!-- markdownlint-disable MD013 -->

```text
EXPIRED key=old-release primary=3E21C652237F6BD826834AF1B99F4395C7E780A5 signing=3E21C652237F6BD826834AF1B99F4395C7E780A5 expires=2026-02-10T00:00:00Z days=-60
DUE key=release primary=31166058BF4A09B9897638742D3E15F57A9064F6 signing=CAE259C15E1063977DCF2B016CCFDCE7E36B8B3B expires=2026-04-21T12:00:00Z days=10
OK key=nightly primary=3D27E6E6D6A388E0C57F45A4CC553C19DC20A89B signing=3D27E6E6D6A388E0C57F45A4CC553C19DC20A89B expires=2026-10-28T00:00:00Z days=200
OK key=archive primary=3F858C7A6C2A9356A08A984628C10DC0C17FDDB9 signing=3F858C7A6C2A9356A08A984628C10DC0C17FDDB9 expires=never days=never
key-expiry.sh: 4 key(s), 4 signing (sub)key(s), 2 expired or due within 30 day(s)
```

<!-- markdownlint-enable MD013 -->

- `primary` is the key's primary fingerprint, and `signing` that of the
  primary or subkey able to sign. A key with a signing subkey lists
  the subkey; a key with several lists each one.
- `expires` is the expiry in UTC, ISO 8601, or `never`. A subkey
  cannot sign once its primary key expires, so a subkey's `expires` is
  the earlier of its own expiry and its primary's. `days` counts whole
  days left, rounded down, and is zero or negative once the key has
  expired.
- `EXPIRED`: the key has expired. `DUE`: it expires within
  `--warn-days`, default `30`. `OK`: it expires later, or never.
- A key with no signing-capable key prints one `NOSIGN` line with
  `signing=none` and does not affect the exit status.

Options: `-c`/`--config` names the Sigul client configuration (default
`/etc/sigul/client.conf`), `--warn-days` sets the threshold, and
`--now <unix time>` judges expiry as of another time, to ask what will
be due by a given date. `--help` describes each one.

Exit status:

- `0`: no signing key or subkey has expired or expires within
  `--warn-days`
- `1`: at least one has; those are the `EXPIRED` and `DUE` lines
- `2`: the report could not be produced: a bad option, a failed
  `sigul` command (a wrong admin password, say) or a public key `gpg`
  cannot read

### Log warning

The server checks its own keys too, at start and then once a day, and
logs one `WARNING` line for each GnuPG key that has expired or expires
within `server.keyExpiryWarnDays` days, default `30`. A key counts as
expired by the same rule the server uses to refuse it (see the next
section); when its primary key and its signing subkey both fall due, the
line gives the earlier date, when signing stops. When no key is due, one
`INFO` line gives the count checked:

<!-- markdownlint-disable MD013 -->

```text
WARNING: Key release (31166058BF4A09B9897638742D3E15F57A9064F6) expires on 2026-04-21T12:00:00Z (signing subkey CAE259C15E1063977DCF2B016CCFDCE7E36B8B3B); extend its expiry before then
WARNING: Key old-release (3E21C652237F6BD826834AF1B99F4395C7E780A5) expired on 2026-02-10T00:00:00Z; it cannot sign until its expiry is extended
INFO: Key expiry check: 4 key(s) checked, none expires within 30 day(s)
```

<!-- markdownlint-enable MD013 -->

A key the check cannot read, or a check that fails, logs a
`WARNING` saying why, and no `INFO` line; the check
runs again a day later. The check runs beside the server's wait for
requests and delays none. Set `server.keyExpiryWarnDays` to `0` to turn
it off; the render refuses anything but an integer from 0 to 3650.

### Signing with an expired key

GnuPG cannot sign with a key once its primary key has expired, or once
every signing subkey whose secret the server holds has. The server
checks this before each GnuPG signing request (`sign-text`,
`sign-data`, `sign-git-tag`, `sign-ostree`, `sign-container`,
`sign-rpm` and `sign-rpms`) and refuses it with an error that names
the key and its expiry in UTC, ISO 8601:

<!-- markdownlint-disable MD013 -->

```text
Error: The signing key has expired: key release expired on 2026-04-21T12:00:00Z (signing subkey CAE259C15E1063977DCF2B016CCFDCE7E36B8B3B); extend its expiry to sign with it
```

The server logs one `ERROR` line for the refusal, with no traceback,
and goes on serving other requests:

```text
ERROR: Refused to sign with key release expired on 2026-04-21T12:00:00Z (signing subkey CAE259C15E1063977DCF2B016CCFDCE7E36B8B3B)
```

A wrong passphrase or a missing secret key fails with its own error,
never this one, as does a key none of whose secrets on the server can
sign. `import-key` still accepts a key that has already expired, and
the server logs a `WARNING` for it:

```text
WARNING: Imported key release expired on 2026-04-21T12:00:00Z (signing subkey CAE259C15E1063977DCF2B016CCFDCE7E36B8B3B); it cannot sign until its expiry is extended
```

<!-- markdownlint-enable MD013 -->

### Extending a key

Moving a key's expiry changes its public key alone; the secret the
server holds stays as it is. Extend the key where its primary secret
lives, offline for a subkey-only key, then import the updated public
key into the server's keyring. The next request signs with it, with no
restart:

```sh
gpg --quick-set-expire <primary-fingerprint> 1y <subkey-fingerprint>
gpg --armor --export <primary-fingerprint> \
  | kubectl exec -i statefulset/<release>-server -c server -- \
      gpg --homedir /var/lib/sigul/server/gnupg --batch --import
```

Leave out `<subkey-fingerprint>` to extend the primary key itself.
`get-public-key` then returns the extended key, which users of the key
need to verify new signatures.

## Large files

Two values bound how large a file the server signs. Each must be a
positive integer, written as plain digits in a values file or given
with `--set`; anything else fails the render.

- `server.maxFilePayloadSize`, in bytes, default `1073741824` (1 GiB),
  at most `9007199254740991`. The largest file the server accepts for a
  file-backed request: `import-key`, `sign-text`, `sign-data`,
  `decrypt`, `sign-git-tag`, `sign-ostree`, `sign-pe` and
  `sign-container`. It becomes `max-file-payload-size` in
  `server.conf`.
- `server.requestTimeoutSeconds`, default `3600`, at most `2147483647`.
  How long the server gives one request from the arrival of its first
  bytes: the upload, hashing and signing together. A request still
  running then is killed, and the server logs
  `Request timed out after <n> s and was killed`. It becomes
  `request-timeout` in `server.conf`, an option `patches/25` adds to
  Sigul. A server image built without that patch ignores it and keeps
  the hour, and so does the `v0.1.6` image `values.yaml` pins as its
  development baseline.

To accept files of up to 4 GiB and give a request two hours:

```yaml
server:
  maxFilePayloadSize: 4294967296
  requestTimeoutSeconds: 7200
```

### Limits these values do not move

Raising the two values removes two refusals. It does not make a file of
any size signable, because other limits stay where they are, and none
of them is a chart value:

- **The bridge's idle deadline.** The bridge drops a request when no
  byte crosses it for 120 s (`_REQUEST_IDLE_SECONDS`, `patches/11`).
  That includes the time the server spends hashing and signing after
  the upload ends, when nothing crosses the bridge until the reply.
- **The bridge's throughput floor.** Once a client has had 60 s, the
  bridge drops it for moving less than 4 KiB/s while the bridge waits
  on it (`patches/18`).
- **The server's scratch space and memory.** The server writes each
  upload to `/tmp`, an `emptyDir` on the node's ephemeral storage with
  no size limit, so a large file competes with everything else on that
  disk. The server container's memory limit is `1Gi`
  (`server.resources.limits.memory`).
- **One request at a time.** The service handles a single request at a
  time, so a large file holds up every other request, health checks
  included, until it finishes.

Which of these binds first for a given size has not been measured.
The soak signs 64 MiB, in 8 to 22 s, and the kind test below signs
4 MiB under a raised limit; nothing larger runs in CI. Measure before
relying on a size above 1 GiB:

```sh
PKI_TEST_LARGE_FILE_BYTES=2147483648 bash test/k8s_pki_clients.sh
```

signs a 2 GiB file through the chart with the limit raised above it.
It prints the time taken; when the upload's own file in the server's
`/tmp` first held the whole file, and the time from then to the
signature, which approximates the interval the bridge's idle deadline
bounds, with the bounds on it that the samples of `/tmp` set; the server
log's timestamps for the request; the server's `memory.peak`,
`memory.stat` and `memory.events`; its peak use of `/tmp`; and the free
disk on the host and the node. When the signing fails it reports those
times as the failure's, not a signature's. It keeps the daemons' logs
even when it passes. The `Sigul Build/Test` workflow runs the same from
its `large_file_bytes` input, with a longer time limit, and uploads
those logs.

### A file over the limit

The server reads a payload's size before the payload. For a file over
`server.maxFilePayloadSize` it logs `Invalid request: Payload too
large` in `/var/log/sigul_server.log`, stores none of the payload, and
replies with the reason (`patches/26`). The bridge relays that reply
while the upload is still under way, and the client stops sending and
exits with status 1, printing the file's size and the limit:

<!-- markdownlint-disable MD013 -->

```text
Error: The payload is larger than the server accepts: payload of 5242881 bytes, limit 5242880 bytes
```

<!-- markdownlint-enable MD013 -->

That takes a fraction of a second whatever the file's size. The same
refusal used to take as long as the client needed to read the whole
file, 37 s for one 2 GiB over the limit, and end in `ERROR: I/O error:
Unexpected EOF in NSPR`, or in another `I/O error:` where a write
failed before the upload ended.

The message needs all three images at `patches/26`. A client built
without it still fails with the I/O error against this chart, and a
client with it fails with an I/O error against an older bridge and
server: no slower than before, and with the reason in the server's
log alone.

The kind test requires that message from the client, with a non-zero
status, within 60 s, half the bridge's idle deadline, so that a client
which only fails when the bridge gives up on it does not pass. It also
requires the log line and that the next request is served.

## Uninstall and reinstall

The race below is specific to plain Helm; under Argo CD there is no
`helm install` to lose it. Teardown differs by plane too — see
[Step 1](#step-1-remove-the-deployment).

Always uninstall with `--wait`:

```sh
helm -n <namespace> uninstall <release> --wait
```

Without it, `helm uninstall` returns once the API server has accepted
the delete requests, not once the objects are gone. An install issued
immediately afterwards races the terminating objects:

```text
Error: INSTALLATION FAILED: services "sigul-bridge" not found
```

The window is inside `helm install` itself. It preflights every
rendered resource with a `GET`, and any object that already exists
carrying this release's `meta.helm.sh/release-name` and
`release-namespace` annotations is *adopted* rather than treated as a
conflict. A still-terminating bridge Service is visible to that
lookup, so it is adopted. Because the adoption set is non-empty, Helm
then takes its update path instead of a plain create, and that path
re-reads each target to compute a three-way merge patch. By the time
it re-reads the Service, the delete has completed — hence `not
found`.

So the failure is not about `helm.sh/resource-policy: keep`, despite
the kept Secrets being adopted by the same mechanism: they are still
there when Helm re-reads them. The object that disappears mid-install
is the ordinary Service that the uninstall was still deleting.
`--wait` closes the window by not returning until it is gone; a
`sleep` only makes it less likely.

A reinstall is a **resume, not a clean slate**. Three kinds of state
outlive the release on purpose:

- The PKI and admin Secrets carry `helm.sh/resource-policy: keep`
  (see [Secret contract](#secret-contract)). Losing them is
  unrecoverable — the admin password hash lives in the server
  database, and every issued client bundle is bound to the CA. Helm
  re-adopts them on install because the ownership annotations still
  name the same release and namespace.
- The server PVC comes from a `volumeClaimTemplate`, which Helm never
  tracked, so it survives with the GnuPG home and SQLite database
  intact.
- The bootstrap lock Lease (`<release>-pki-lock`) carries
  `helm.sh/resource-policy: keep`, and Argo CD never managed it at all
  — `coordination.k8s.io/Lease` is in Argo's compiled-in core
  exclusion list — so it outlives the release on **both** planes. It
  holds no key material, and a reinstall adopts it and re-acquires it
  normally, so leaving it costs nothing; step 2 removes it anyway
  rather than leave an object nobody expects.

The bootstrap Job therefore finds a sealed marker and skips
generation, which is what makes signing keys survive a reinstall.

Tearing a tenant down for real means clearing **every** layer that
holds the material — the release, the Secrets, the claim, and,
depending on the StorageClass in use, a retained volume and the
storage behind it. Stopping part-way leaves signing keys readable,
and on metered storage still costing money. Take a backup first,
because nothing else can rebuild any of it.

Work through the sections below in order, and do not stop at the
first code block that looks like a complete teardown. Select by label
rather than by name — object names come from `sigul.fullname`, so a
release `foo` owns `foo-sigul-server` and its claim is
`data-foo-sigul-server-0`, and `nameOverride` / `fullnameOverride`
move them again.

### Step 1: remove the deployment

First, while the pod still exists, record which node it is on:

```sh
kubectl -n <namespace> get pod \
  -l app.kubernetes.io/instance=<release>,app.kubernetes.io/component=server \
  -o custom-columns=POD:.metadata.name,NODE:.spec.nodeName
```

A `hostPath` PV need not carry `nodeAffinity`, and when it does not,
the pod's `spec.nodeName` is the only record of which node holds the
data. Step 4 needs it, and this step destroys it.

The rest of this step differs by management plane. Get it right
before going
further: steps 2 onward destroy the trust domain, and running them
against a tenant that is still up leaves the bridge and server
running with no PKI and no way to rebuild it.

**Plain Helm:**

```sh
helm -n <namespace> uninstall <release> --wait
```

**Argo CD:** there is no Helm release to uninstall. Argo renders the
chart and applies the manifests itself, so `helm uninstall` fails —
there is no release for it to find, whatever is actually running.
Delete the owning Application instead — and note that Argo
cascades to managed resources only when the Application carries the
resources finalizer, which `K8S/argocd/opensearch-sigul.yaml` does
not. Deleting it as-is orphans the workloads rather than removing
them:

Prefer the CLI, which sets the finalizer correctly for you:

```sh
# Cascade is the default
argocd app delete <app-name>
```

Without the `argocd` CLI, set the finalizer by hand — but read the
current list first. A merge patch **replaces** `metadata.finalizers`
wholesale, so applying one blindly drops any other controller's
finalizer and skips the cleanup it was there to perform:

```sh
kubectl -n <argocd-namespace> get application <app-name> \
  -o jsonpath='{.metadata.finalizers}{"\n"}'
```

If that prints an empty list the patch below is safe as written;
otherwise add `resources-finalizer.argocd.argoproj.io` to the entries
already present and patch with the full list.

```sh
kubectl -n <argocd-namespace> patch application <app-name> \
  --type merge \
  -p '{"metadata":{"finalizers":["resources-finalizer.argocd.argoproj.io"]}}'
kubectl -n <argocd-namespace> delete application <app-name>
```

`<release>` is the Application's `spec.source.helm.releaseName` and
`<namespace>` its `spec.destination.namespace` — not the Application
name, which lives in the Argo CD namespace instead.

The cascade will **not** take the Secrets with it: they carry
`argocd.argoproj.io/sync-options: Prune=false,Delete=false`, the
Argo-side counterpart of `helm.sh/resource-policy: keep`. That is why
step 2 exists on both planes.

**Then, on either plane, confirm the pods have gone.** Neither tool's
own wait covers them, and step 2 destroys the trust domain — so this
is the check that stops it running against a live server. Look
before waiting:

```sh
kubectl -n <namespace> get pod -l app.kubernetes.io/instance=<release>
```

- **`No resources found`** — they have already exited. Go to step 2.
  Do not run the `wait` below: with nothing to match it exits
  non-zero with `error: no matching resources found`, which looks
  like a failure but is the state you want.

  If you expected pods here, check `<release>` before concluding the
  teardown worked — an empty list also means a wrong selector.
- **Anything listed** — wait for it:

  ```sh
  kubectl -n <namespace> wait --for=delete pod \
    -l app.kubernetes.io/instance=<release> --timeout=300s
  ```

Both waits stop one level too high, for the same reason: they track
the objects the tool manages, and a StatefulSet's pods are created by
the StatefulSet controller, not by the tool.

- `helm uninstall --wait` waits only on resources rendered in the
  release, and uninstall's propagation defaults to `background`, so
  the StatefulSet delete returns immediately and its pod is collected
  asynchronously. (`--cascade foreground` makes Helm wait on the
  dependents, but the explicit check above is worth keeping either
  way.)
- Argo's finalizer defaults to *foreground* propagation, so the
  Application stays `Terminating` until its managed resources are
  gone — which again means the StatefulSet object, not the pod.

Until `sigul-server` actually exits it holds the signing volume
mounted and the keys open.

### Step 2: Secrets, claim and lock

Record what backs the claim **before** deleting it. Under a `Delete`
policy the PV disappears along with the PVC, taking the only pointer
to the underlying storage with it — and, as step 4 notes, the PV
vanishing does not always mean the data did:

```sh
kubectl -n <namespace> get pvc \
  -l app.kubernetes.io/instance=<release>,app.kubernetes.io/component=server \
  -o custom-columns=PVC:.metadata.name,PV:.spec.volumeName
```

Expect one row, but do not assume it. The delete below is by label
and takes every match, and a past `nameOverride`/`fullnameOverride`
change leaves the old StatefulSet's claim behind carrying the same
instance and component labels. Save **each** PV listed, not just the
first — any you skip is deleted unrecorded:

```sh
kubectl get pv <pv-name> -o yaml > <pv-name>.yaml
```

**On EFS, the PV is not enough.** A dynamically provisioned volume
handle looks like `fs-0abc…::fsap-0def…`, and the directory it maps
to lives on the *access point* — `RootDirectory.Path` is not in the
PV at all. `DeleteVolume` removes the access point, so once the claim
is gone that path is unrecoverable. Take it now, for each PV saved
above, using the `fsap-` id from its `spec.csi.volumeHandle`:

```sh
aws efs describe-access-points --access-point-id <fsap-...> \
  --query 'AccessPoints[0].RootDirectory.Path' --output text
```

Then remove them:

```sh
kubectl -n <namespace> delete secret \
  -l app.kubernetes.io/instance=<release>

kubectl -n <namespace> delete pvc \
  -l app.kubernetes.io/instance=<release>,app.kubernetes.io/component=server
```

The bootstrap lock Lease survives both planes (see above), so clear
it here too. Step 1 already confirmed every pod has exited, which is
exactly the precondition this needs: removing a Lease that a live
bootstrap runner still holds would let a second runner start
alongside it. Do not run this while a `pki-bootstrap` pod exists.

```sh
kubectl -n <namespace> delete lease \
  -l app.kubernetes.io/instance=<release>
```

### Step 3: retained PersistentVolume

Whether anything survived step 2 depends on the StorageClass, which
the chart does not pin:

- **`storageClass.create: true`** — the chart's own class, which sets
  `reclaimPolicy: Retain`. The PV is left `Released` and the volume
  is intact.
- **`server.persistence.storageClassName` set** — that class's
  reclaim policy governs, and the chart has no say in it. On
  `project-shared` EKS that names `sigul-ebs`, which OpenTofu defines
  as `Retain`, so the volume survives there; treat that as a fact
  about that one class rather than about named classes generally.
- **Neither, which is the default** — the cluster default class
  governs, and its policy is often `Delete`.

Only the first is guaranteed by the chart, and it is opt-in —
`storageClass.create` defaults to `false`, so a stock install lands on
the cluster default class. Check rather than assume. `Released` PVs
keep their `claimRef`, which is what ties one to a tenant; on a shared
cluster there will be other tenants' volumes in the same list:

```sh
kubectl get pv \
  -o custom-columns=\
PV:.metadata.name,\
STATUS:.status.phase,\
RECLAIM:.spec.persistentVolumeReclaimPolicy,\
NS:.spec.claimRef.namespace,\
CLAIM:.spec.claimRef.name
```

Find the row whose `NS`/`CLAIM` match a claim deleted in step 2, then
branch on its `RECLAIM` value — not on the row simply being there. A
`Delete`-policy PV does not vanish the instant the claim goes; it
sits `Released`/`Terminating` while the provisioner removes the
backing storage.

If step 2 recorded more than one claim, work through steps 3 and 4
once **per pair**. They can differ: a volume left over from an
earlier `fullnameOverride` may sit on a different StorageClass, so
one can be `Delete` and already gone while another is `Retain` and
still holding signing keys.

- **No matching row** — a `Delete` class has already finished and
  released the volume. Kubernetes is done, but that does not by
  itself prove the *data* was erased: some drivers delete their
  handle and leave the contents. Check the YAML saved in step 2
  against the last item in step 4 before considering this closed.

- **`RECLAIM: Delete`** — cleanup is in progress. Leave it alone: the
  provisioner reads the PV to find out what to delete, so removing
  the object by hand can strand the volume permanently — the opposite
  of what this procedure is for. Wait for it instead:

  ```sh
  kubectl wait --for=delete pv/<pv-name> --timeout=300s
  ```

  Once it is gone, Kubernetes has released the volume — but check the
  `Delete`-policy note at the end of step 4 before treating the
  teardown as finished, because some drivers delete their handle and
  leave the data. If the PV is still there after the timeout, the
  provisioner is failing — check its logs rather than forcing the
  delete.

- **`RECLAIM: Retain`** — nothing will clean this up for you, so it
  is yours to remove. Step 2 already saved its definition, and step 4
  reads that file: for a `local` or `hostPath` volume it is the only
  record of the directory and the node holding it, so confirm you
  have it before removing the object — otherwise the signing keys are
  stranded on a disk you can no longer locate.

  ```sh
  kubectl delete pv <pv-name>
  ```

  Then continue to step 4.

### Step 4: backing storage

For a `Retain` volume found in step 3, and for the `Delete` case
called out at the end of this section. `Retain` means the underlying
storage outlives the PV object, and deleting the PV does not delete
it — the GnuPG home and SQLite database are still there.

Read the volume source from the YAML saved in step 2 and follow the
branch that matches. There is no universal identifier here, so the
wrong branch will appear to succeed while leaving the keys in place.

- **`spec.csi` with `driver: ebs.csi.eks.amazonaws.com`** (or
  `ebs.csi.aws.com`) — what the chart-created class provisions.
  `spec.csi.volumeHandle` is the EBS volume ID:

  ```sh
  aws ec2 delete-volume --volume-id <vol-...>

  # Confirm rather than assume; expect InvalidVolume.NotFound
  aws ec2 describe-volumes --volume-ids <vol-...>
  ```

- **`spec.csi` with any other driver** — EFS, Ceph RBD, Longhorn and
  so on. `spec.csi.volumeHandle` identifies the object inside that
  system, not an EC2 volume, so use that provider's own deletion
  procedure.

- **`spec.local` or `spec.hostPath`, with no `spec.csi` at all** —
  what the local-path and hostpath provisioners produce, including
  the development configuration in `values-local-smoke.yaml`. These
  PVs have no CSI driver or handle; the data is a plain directory on
  one node. Take the path from `spec.local.path` or
  `spec.hostPath.path`, and the node from `spec.nodeAffinity` — or,
  when the PV carries none, the node recorded in step 1. Erase the
  directory there, however node access is normally obtained:

  ```sh
  # kubectl debug mounts the node's filesystem under /host
  kubectl debug node/<node> -it --image=busybox \
    -- rm -rf /host/<path>
  ```

Do not stop at `kubectl delete pv` in any of these cases: the keys
remain readable to anyone who can reach the storage until this step
completes, and on a metered backend it keeps accruing cost.

**`Delete`-policy volumes are not automatically exempt.** A driver's
`DeleteVolume` removes *its* object, which is not always the data.
The AWS EFS CSI driver is the case to know about here: it deletes the
access point but leaves the root directory and its contents, because
`deleteAccessPointRootDir` defaults to `false`. A `Delete`-policy EFS
volume therefore disappears from `kubectl get pv` with the signing
keys still on the filesystem. If the YAML saved in step 2 names
`efs.csi.aws.com`, mount the filesystem and delete the root directory
recorded in step 2 — or confirm the driver was deployed with
`deleteAccessPointRootDir=true`. EBS and the local drivers do erase
their storage on delete.

## Troubleshooting

### Server never Ready after a rotation

**Symptom:** after `pki.mode: force`, or adopting `pki.clients`, the
server pod stays `0/1` Ready, `helm upgrade --wait` times out on
`StatefulSet/<release>-server`, and the server's log repeats
`SEC_ERROR_BAD_SIGNATURE: Peer's certificate has an invalid
signature` on every connection to the bridge. The StatefulSet's
`currentRevision` differs from its `updateRevision`, and the server
pod predates the bootstrap Job's run.

**Cause:** the server pod imported the old trust domain at start,
and the bridge has since restarted onto the new one. The server's
NSS database is built only by its init containers, so restarting the
container in place changes nothing, and under
`podManagementPolicy: OrderedReady` the StatefulSet controller does
not replace a pod that is not Ready.

**Remedy:** delete the server pod; the StatefulSet recreates it on
the published Secrets:

```sh
kubectl -n <namespace> delete pod <release>-server-0
```

With `pki.forceRestartWorkloads: true` the bootstrap Job does this
itself. Clear `rotation-required` on the marker afterwards if the
Job's manual instructions asked you to.

## Quick validation

```sh
helm lint .
helm template sigul . --namespace opensearch-sigul
```

The per-client certificate, CA key and large-file limit tests, from
the repository root:

```sh
python3 test/test_chart_pki_clients.py      # helm + PyYAML
python3 test/test_chart_pki_ca_key.py       # helm + PyYAML
python3 test/test_chart_large_file_limits.py  # helm + PyYAML
python3 test/test_pki_bootstrap_clients.py  # certutil + pk12util
python3 test/test_pki_bootstrap_ca_key.py   # certutil + pk12util
python3 test/test_make_bundle.py            # certutil, gpg, xz + jq
python3 test/test_key_expiry.py             # gpg + GNU date
python3 test/test_k8s_pki_diagnostics.py    # bash; the kind test's diagnostics
bash test/k8s_pki_clients.sh                # kind, images built locally
```
