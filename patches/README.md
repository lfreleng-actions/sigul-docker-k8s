<!--
SPDX-License-Identifier: Apache-2.0
SPDX-FileCopyrightText: 2025 The Linux Foundation
-->

# Sigul Patches

This directory contains patches that fix critical issues in upstream Sigul v1.4
to enable proper operation in containerized environments.

## Purpose

These patches are automatically applied during the Docker image build process
to fix issues that prevent Sigul from working in containers. The
patches remain minimal and focused on critical functionality.

## Patches

### 01-fix-double-tls-handshake-timing.patch

**Status:** CRITICAL - Required for functionality
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Bridge component

**Problem:**
The upstream Sigul bridge accepts the server's TCP connection but delays the
TLS handshake until a client connects. In containerized environments with
variable connection timing, this causes the server-side TLS handshake to
timeout, resulting in `PR_END_OF_FILE_ERROR` / "Unexpected EOF in NSPR" errors.

**Fix:**
Completes the server TLS handshake right after accepting the TCP
connection, before waiting for client connections. This ensures stable
double-TLS communication.

**Impact:**

- Without this patch: All Sigul operations fail with I/O errors
- With this patch: Stable, reliable double-TLS communication

**Code Changes:**

- Adds `server_sock.force_handshake()` right after server accept
- Adds server certificate validation
- Adds error handling for handshake failures

### 02-verbose-auth-logging.patch

**Status:** Optional - controlled by `SIGUL_DEBUG_AUTH` env var
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Bridge and server

**Problem:**
Upstream Sigul is intentionally tight-lipped about authentication
failures (to avoid timing/oracle leaks).  In a containerised
stack that produces silent end-to-end failures with no
daemon-side trace to root-cause from.

**Fix:**
Adds a small `_adbg()` helper and call sites at every auth
checkpoint on the bridge and server.  The `SIGUL_DEBUG_AUTH`
environment variable controls output; when unset, behaviour is
bit-for-bit identical to upstream.

**Impact:**

- With `SIGUL_DEBUG_AUTH=1`: every auth checkpoint emits a
  human-readable `AUTHDBG/*` log line (peer cert CN, declared
  user, password-field presence, sha512_password lookup result,
  crypt(3) compare result).  Log lines carry metadata - no
  secret values are ever printed.
- With `SIGUL_DEBUG_AUTH` unset (the default): no logging,
  no per-request peer-cert lookup, no extra `crypt(3)` calls.

**Code Changes:**

- `bridge.py`: log server/client TCP accepts and post-handshake
  peer cert CN.
- `server.py`: log handler dispatch, request fields, and the
  per-step result of `authenticate_admin`'s password compare.
- Renames a shadowed local variable (`user` -> `user_row`) in
  `authenticate_admin` so the log lines are unambiguous.

### 03-fix-delete-key-gpg-home-cleanup.patch

**Status:** CRITICAL - Required for `sigul delete-key` /
`sigul import-key` round-trip to work.
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Server

**Problem:**
`server_gpg.Context.delete()` uses the legacy
`op_delete(key, allow_secret_bool)` API.  In `python-gpg >= 1.23`
that call is a silent no-op: gpgme deprecated `gpgme_op_delete`,
the python wrapper does not raise, and the secret/public key
material stays in the gnupg-home.

Result: `sigul delete-key` removes the row from the server's
sqlite DB (so `sigul list-keys` no longer reports the key) but
leaves the underlying GPG key material in place.  A follow-up
`sigul import-key` for the same fingerprint fails with
`Error: Invalid import file: Unexpected import file contents`
because gpg reports the key as already-imported.

**Fix:**
Switch to `op_delete_ext(key, mode_flags)` with
`DELETE_ALLOW_SECRET | DELETE_FORCE` flags, the modern API that
actually deletes.

**Impact:**

- Without this patch: `delete-key` is a half-fix that breaks
  every later `import-key` for the same fingerprint, and
  `scripts/run-signing-tests.sh` requires a Phase 0 reset that
  `rm -rf`'s the server gnupg-home before each run.
- With this patch: `delete-key` removes the GPG material as
  expected.  The Phase 0 reset becomes a no-op on a clean stack;
  a follow-up commit can remove it entirely.

### 04-fix-optional-fedora-client-guard.patch

**Status:** CRITICAL on Fedora 44+ - bridge will not start without it
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Bridge

**Problem:**
`bridge.py` imports `fedora.client` (provided by the
`python3-fedora` package, used only for FAS authentication)
behind a `try/except ImportError` and sets `have_fas` accordingly.
Later, however, the privilege-drop block accesses
`fedora.client.baseclient.SESSION_DIR` *unconditionally*.
When the package is absent the unconditional access raises
`NameError: name 'fedora' is not defined`, the surrounding
exception handler logs a misleading
`Error switching to user 1000: name 'fedora' is not defined`,
and the bridge daemon exits before serving any request.

The `python3-fedora` package was retired between Fedora 41 and
Fedora 44; on F44 base images the bridge therefore fails to
start out-of-the-box.

**Fix:**
Guards the FAS session-dir initialisation with `if have_fas:`,
matching the `try/except` import guard at the top of the module.
When FAS is unavailable the bridge skips the FAS-only setup and
continues normal startup.

**Impact:**

- Without this patch on F44+: bridge crashes at startup; nothing
  works.
- With this patch: bridge runs normally with or without
  `python3-fedora` installed.  We do not use FAS authentication,
  so the only effect is that `python3-fedora` is no longer a
  hard dependency of the bridge image.

### 05-fix-optional-rpm-head-signing.patch

**Status:** CRITICAL on Fedora 44+ - server will not start without it
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Server

**Problem:**
`server.py` imports `rpm_head_signing` at module top level.
On Fedora 44 the stock `rpm-head-signing-1.7.4-12.fc44` package
was last rebuilt against the older RPM 4.x ABI and references
`rpmWriteSignature`, a symbol that RPM 6.0.1 (the librpm
shipped on Fedora 44) no longer exports.  The C-extension
therefore fails to load with:

```text
ImportError: insertlib.cpython-314-aarch64-linux-gnu.so:
    undefined symbol: rpmWriteSignature
```

Because the import is at module top level, the whole server
crashes on startup before any client request can be handled.

`rpm_head_signing` is used solely by the optional
`sign-rpms --head-signing` code path.  Standard `sign-rpm` and
`sign-rpms` (without `--head-signing`) do not need it.

**Fix:**
Makes the `rpm_head_signing` imports tolerant of
`ImportError`, captures the failure reason, and raises a
helpful `RPMFileError` later, but solely on actual head-signing
requests.  The error message points operators at the
F44 ABI mismatch and tells them to either rebuild
`rpm-head-signing` against the new librpm or use the standard
(non-head-signing) code path.

**Impact:**

- Without this patch on F44+: server crashes at startup;
  nothing works.
- With this patch: server starts cleanly on a stock F44 host;
  all standard signing operations (those that our test suite
  exercises) work.  `--head-signing` remains unavailable on F44
  until the upstream `rpm-head-signing` package gains support
  for the RPM 6 ABI.

### 06-fix-double-tls-teardown-deadlock.patch

**Status:** CRITICAL - without it the server stops serving after a
connection is torn down, while still appearing healthy
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Server (and any `DoubleTLSClient` user)

**Problem:**
Teardown of a double-TLS connection waits on the peer without any
bound, in two places:

- `_ForwardingBuffer.forward_two_way()` polls with
  `PR_INTERVAL_NO_TIMEOUT`, and `_SplittingBuffer._active` stays true
  until the peer's socket reports EOF.
- `DoubleTLSClient.outer_close()` then calls `os.waitpid(pid, 0)` on
  the forwarding child, also unbounded.

A peer that receives our `FIN` but never sends its own therefore pins
three processes: the forwarding child in `poll()`, the connection owner
in `waitpid()`, and the daemon's main loop in `waitpid()` on that. The
main loop never forks a replacement child, so nothing reconnects to the
bridge and every later request fails with `Unexpected EOF in NSPR`.

Observed in production: the server sat in exactly this state for six
hours after serving one request. The socket to the bridge was in
`FIN-WAIT-2`, the bridge held the other half in `CLOSE-WAIT`, and
`/proc/*/wchan` showed `do_wait`, `do_wait`, `poll_schedule_timeout`.
The process was still present, so a process-existence liveness check
kept passing throughout.

Upstream's own backstop does not cover this. The
`signal.alarm(CHILD_TIMEOUT_SECS)` set in `server.py` is what starts
the teardown in the first place (see the trigger note below), and once
the child is blocked in `waitpid()` nothing else fires: `SigPnd: 0`
after six hours simply means the one-shot alarm had already been
delivered and consumed.

**Fix:**
Bound both waits, and only during teardown of the forwarding child:

- `forward_two_way()` gains an optional `shutdown_linger`. Only
  `DoubleTLSClient.__child()` passes it: there `buf_1` going inactive
  means the pipes are gone and our shutdown has been forwarded, so the
  loop switches to a one-second poll tick and gives the peer
  `_SHUTDOWN_LINGER_SECONDS` (five) to close before abandoning the
  connection. While the local side is still open it blocks
  indefinitely as before, so an idle daemon still waits hours for the
  next request. The linger is short because nothing of value can
  arrive once the local side is gone; it exists so a healthy close
  stays clean.
- The bridge's `bridge_inner_stream()` shares the primitive but does
  not pass a linger. There `buf_1` inactive means only that the client
  has finished its half of the inner session while the server's half
  is still in flight; a linger applied there would abandon live
  requests.
- `outer_close()` reaps through `WNOHANG` up to
  `_CHILD_EXIT_TIMEOUT_SECONDS` (ten), then `SIGKILL`s the forwarding
  child. This bound exceeds the linger plus a tick on purpose: the
  child's own linger is the graceful path, and the kill is the
  fallback for a child stuck somewhere other than the poll loop. The
  child holds no state worth preserving either way.

Preserving the unbounded idle case is the constraint that shapes this
patch: a blanket timeout would be a worse bug than the one it fixes.

**Test:** `test/test_double_tls_teardown.py`, which drives the real
code with a peer that never closes. Against unpatched sigul the first
check reports `STILL BLOCKED`; against patched it returns at the linger
bound, while the idle check confirms indefinite waiting still works
and a bridge-shaped call without a linger keeps waiting too. A further
check forks a real forwarding child and closes it through the real
`outer_close()`, asserting the child exits on its own before the kill
fires; a source check pins that `__child()` is the one caller passing
the linger.

`scripts/run-lifecycle-tests.sh` phase 4 then reproduces the
production deadlock on the live stack: it freezes the bridge so it
cannot close, and fires the server child's hourly alarm early. Against
v2.2.4 the child is still wedged in `waitpid()` thirty seconds later
and the next request fails with `Unexpected EOF in NSPR`; against the
patched images it abandons the connection within the linger, a
replacement connects, and the next request succeeds.

**Trigger, for the record:** `server.py` arms `signal.alarm(3600)` in
every forked child at fork time, whether or not a request ever
arrives. An idle child therefore tears its connection down after an
hour. With an unpatched bridge that teardown is never answered (see
07), and with an unpatched server it never completes. Production
served one request and then wedged while idle, which this explains
without any network fault.

### 07-fix-bridge-server-socket-lifecycle.patch

**Status:** CRITICAL - without it the bridge leaks a socket per failed
server handshake and hands dead server connections to clients
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Bridge

**Problem:**
`bridge_one_request()` accepts one server connection, then blocks in a
bare `client_listen_sock.accept()` until a client arrives. Two defects
follow from that shape:

- The server socket is closed only inside the client-wait block. A
  server that fails its outer TLS handshake, or presents no
  certificate, is accepted, rejected and then never closed. Each such
  attempt leaks one socket, left in `CLOSE-WAIT` with the peer's final
  bytes unread, for the life of the bridge process. Anything that can
  reach the server port - a scanner, a misconfigured peer, a
  crash-looping server - can grow this without bound.
- While waiting for a client the bridge has no knowledge of the server
  socket. A server that dies during that wait, which in production can
  last hours, is only discovered when a client finally connects and is
  paired with the corpse; that client fails with `Unexpected EOF`. The
  server's `FIN` also sits unread, so the bridge never closes its half.
  This is the other side of patch 06: an unpatched server's teardown
  waits forever on exactly that missing close.

Observed in production: the bridge held three `CLOSE-WAIT` sockets on
the server port, one with 98 unread bytes, alongside
`Unexpected EOF on outer stream` and `_InnerBridgingBuffer: data
dropped` in its log, while the server sat in the patch 06 deadlock.

**Fix:**

- Replace the bare `accept()` with `_wait_for_client_or_server_loss()`,
  an NSPR poll on both `client_listen_sock` and `server_sock`. A server
  that has completed its handshake sends nothing until a client
  arrives, so any readiness on its socket means it has closed or
  failed. The bridge logs, discards it and returns to waiting for a
  fresh server instead of pairing the next client with a dead one.
- Close both sockets in a `finally` that covers every exit path of
  `bridge_one_request()`, including the handshake and certificate
  failures the old structure skipped.

The poll stays unbounded: the bridge must still wait indefinitely for
the next client, exactly as before. Only what it notices while waiting
changes.

**Test:** `scripts/run-lifecycle-tests.sh`, run against the compose
stack after the signing tests. It asserts on socket and process
tables, not log text: five bogus TLS handshakes on the server port
must leave no new `CLOSE-WAIT` sockets, and a server restart while the
bridge waits for a client must leave none either, with the first
request after the restart succeeding. Against unpatched sigul the
handshake phase leaks one socket per attempt.

### 08-fix-server-reap-orphaned-children.patch

**Status:** CRITICAL - without it the server accumulates one zombie
process per gpg helper it spawns, until the container's pid limit
stops it forking at all
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Server

**Problem:**
The server's main loop forks one child per connection and waits for
it with `os.waitpid(child_pid, 0)` - that child, and only that child.
In a container the server is PID 1, so every process orphaned anywhere
beneath it is reparented to it, and nothing else will ever wait for
those. The gpg helpers spawned while signing are orphaned that way by
design: gpgme double-forks so that it need not wait for them. Each one
therefore stays a zombie for the life of the daemon.

Measured by the soak harness: roughly ten zombies per signing request
(`gpg`, `gpgconf`, and a `python3` per request), 7,423 after
twenty-eight minutes of load. The local Kubernetes pod reports
`pids.max` of 11,965; at that point `fork()` fails and the server
stops serving until the pod is restarted. Each zombie also holds
around 7 KB of kernel memory, which shows as steady RSS growth.
Control-plane requests (`list-users`, `list-keys`) do not spawn gpg
and leave nothing behind.

**Fix:**
Replace the targeted wait with a loop over `os.waitpid(-1, 0)` that
reaps whatever exits until the request child itself is returned. The
main loop is blocked in that wait for the whole life of each child,
so orphans are reaped as they die rather than accumulating. Only the
request child's status is inspected; the others are logged at debug
level.

This only helps when the server is PID 1. Under the Helm chart it is.
Under Compose `scripts/entrypoint-server.sh` used `su`, which stayed
resident as the daemon's parent and reaped nothing; it now drops
privileges with `setpriv` so the daemon is PID 1 there too, matching
the chart. The environment is passed through as `su` passed it, with
`HOME`, `USER`, `LOGNAME` and `SHELL` set from the passwd entry.

**Test:** the soak harness's `sigul-server: no zombie processes` and
`RSS trend` invariants, previously marked expected-fail against
issue #14.

### 09-fix-bridge-handshake-deadline.patch

**Status:** CRITICAL - without it one silent connection stops all
signing for as long as it stays open
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Bridge

**Problem:**
The bridge accepts a peer and calls `force_handshake()` on it with no
deadline. It serves one client at a time, so a peer that connects and
then sends nothing holds the only slot there is until it goes away: a
port scanner, a load balancer or health check that opens a bare TCP
connection, a client suspended between `connect()` and its
ClientHello, or a NAT that drops the client's packets after the SYN.
The same applies on the server port while the bridge waits for a
server. NSPR sockets do not honour `socket.setdefaulttimeout()`, so
the daemon's one-hour default gave no protection either.

Measured by the soak harness: two silent connections to the client
port, **0 requests served in 60 s**; service resumed only when they
closed.

**Fix:**
Both handshakes go through `_handshake_with_deadline()`, a wall-clock
bound of five seconds on the whole handshake. NSS's own
`force_handshake_timeout()` is not enough: it limits each individual
read, so a peer trickling one byte a second passes it indefinitely -
measured, an honest request behind such a peer was still waiting at
sixty seconds. Instead the socket is switched to non-blocking, the
handshake is driven a step at a time, and between steps the socket is
polled with the remaining time; blocking mode is restored on every
path. A real Sigul peer completes the handshake in well under a second
even across a WAN, and the clock starts at `accept()`, so time queued
in the listen backlog does not count. On expiry the bridge raises
`PR_IO_TIMEOUT_ERROR`, logs a plain `Peer stopped responding ...;
dropping it` warning naming both this deadline and patch 11's, and,
through the patch 07 cleanup, closes the
peer and returns to its accept loop. When
the dropped peer was a client, the paired server connection is closed
with it and the server reconnects within a second, as for any other
rejected client.

**Test:** with two silent connections parked on the client port, an
honest `list-users` is now served after nine seconds (two deadlines)
rather than never; behind a one-byte-a-second slow-loris it is served
after two; a silent connection parked on the server port delays a
restarted server's pairing by one deadline rather than forever. The
soak harness's `client_connect_and_hang` fault, previously marked
expected-fail against issue #11, passes.

### 10-fix-bridge-listen-backlog.patch

**Status:** IMPORTANT - without it a burst of concurrent clients is
partly refused, and the `sigul` CLI does not retry
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Bridge

**Problem:**
`create_listen_sock()` calls `listen()` with the python-nss default
backlog of five. The bridge accepts one connection at a time, and
only between requests, so everything that arrives while it is busy
waits in that queue. Six CI jobs signing together overflow it: the
kernel drops the excess SYNs, the clients' kernels retry with
exponential backoff, and after a few retries `connect()` fails
outright with nothing to tell the client it was merely early.

Measured: twelve concurrent `list-users` clients against the default
produced seven `TcpExtListenDrops`; the clients survived only because
the kernel's SYN retries happened to fit inside the CLI's timeout.

**Fix:**
`listen(128)` on both listening sockets. Nothing about the workload
changes - the bridge still serves one client at a time - except that
a burst waits its turn instead of being turned away. Twelve and thirty
concurrent clients against the patched bridge: zero drops, all served,
in six and eight seconds respectively.

A large backlog does mean that connections which will never complete
a handshake now queue rather than being dropped. With patch 09 alone
each cost one handshake deadline when its turn came - the soak
harness's `client_backlog_flood` fault measured twenty of them
stalling an honest client for twenty deadlines. Patch 13 takes
handshakes off the accept loop's critical path, and that fault now
passes.

### 11-fix-bridge-request-idle-deadline.patch

**Status:** CRITICAL - without it a client that goes silent
mid-request holds the bridge's single slot for as long as it likes
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Bridge (and `double_tls.OuterBuffer` /
`forward_two_way`, which gain optional deadlines the server and client
do not use)

**Problem:**
Once a client has completed its handshake and the bridge is relaying
its request, every read and write on either peer blocks with no
deadline: `OuterBuffer` for the headers and payloads, `forward_two_way`
for the inner stream. A client suspended mid-upload, a CI runner
paused by its scheduler, or a peer behind a NAT that has dropped the
flow all look exactly like a slow peer. The bridge serves one client
at a time, so everyone else waits until the frozen client is killed -
the soak harness measured a real `sign-data` frozen at 6 MB into a
384 MB upload blocking all signing for the whole window. The server's
one-hour alarm was the only bound.

**Fix:**
`OuterBuffer` takes an optional `idle_timeout`, applied to each receive
and send; `forward_two_way` takes one too and raises
`IdleTimeoutError` when a full period passes with no event on any
descriptor. Only the bridge passes them, at 120 seconds: a peer that
moves no bytes at all for two minutes mid-request has stopped. On
expiry the bridge logs the drop plainly and, through the patch 07
cleanup, closes both peers and returns to its accept loop; the server
reconnects within a second. No legitimate Sigul operation goes two
minutes without a byte crossing the bridge - the largest signing
operations either stream or finish in seconds - and the full signing
suite passes unchanged against the patched bridge.

The server and client code paths are untouched: the defaults keep
their previous unbounded behaviour.

As shipped, only the `OuterBuffer` half of this worked: the
`forward_two_way` deadline was reset by phantom events on every
timeout and never fired. Patch 12 fixes the poll results it relies on.

**Test:** a real client frozen 6 MB into an upload; an honest
`list-users` retried every thirty seconds is refused four times and
served at 122 seconds, where before it was never served. The soak
harness's `client_handshake_then_hang` and `client_stop_mid_sign`
faults now recover within the window.

### 12-fix-nspr-poll-timeout-flags.patch

**Status:** CRITICAL - without it every timed poll in `double_tls`
sees phantom events, and the patch 11 inner-stream deadline never fires
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** `double_tls` (used by bridge, server and client)

**Problem:**
`nss.io.Socket.poll()` returns `PR_Poll()`'s `out_flags` without
looking at its return value, and NSPR only fills those in when at
least one descriptor is ready. When the call times out instead, each
`out_flags` still holds the scratch bits NSPR wrote while translating
the request for the system `poll()`: `0x1` for a READ interest and
`0x8` for a WRITE interest - which read back as `PR_POLL_READ` and
`PR_POLL_ERR`. So after a timeout every descriptor looks readable, and
every one we wanted to write looks failed.

Upstream Sigul never noticed because it never polled with a timeout:
every call passed `PR_INTERVAL_NO_TIMEOUT`. Patches 06 and 11
introduced timed polls, and the effects were: the `forward_two_way`
idle deadline was reset on every timeout ("something happened") and
never fired, so a client frozen during the inner-TLS phase still held
the bridge's slot; and a buffer with data queued for a destination
that was merely full saw `PR_POLL_ERR` and dropped the data. Measured
in the bridge image: two idle sockets bridged with `idle_timeout=2`,
no `IdleTimeoutError` in 6 seconds; polling an idle socket for WRITE
with a full send buffer returned `[1, 8]`.

**Fix:**
A new `double_tls.poll_sockets()` wraps `nss.io.Socket.poll()` with a
sentinel: one end of an idle loopback pair, polled for READ alongside
the real descriptors. It has nothing to read, so it reports readable
only when the whole call timed out and the scratch bits were never
overwritten; in that case every result is forced to `0`. `_nspr_poll`
uses it, so `forward_two_way` and everything built on it are
corrected without further change; patch 13's admission loop uses it
directly. One sentinel pair per process, recreated after `fork()`.

**Test:** `test/test_nspr_poll_timeout.py`, run in the bridge image in
CI. Against the unpatched module it reports `[1, 1]` and `[1, 8]` for
idle READ and blocked WRITE interests and the idle deadline never
fires; patched, `[0, 0]`, real events still reported unchanged, the
deadline fires at 2.0 s idle and 5.0 s when fed traffic for the first
3 s.

### 13-fix-bridge-concurrent-client-admission.patch

**Status:** CRITICAL - without it a burst of connections that never
speak stalls honest clients for one handshake deadline each
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Bridge

**Problem:**
The bridge pairs one client with one server at a time, and before
this patch it also *accepted* clients one at a time: `accept()`, then
the whole TLS handshake, on the accept loop's critical path. Patch 09
bounded each handshake at five seconds, and patch 10 let a burst of
connections queue instead of being SYN-dropped, but together they
meant twenty connections that never send a ClientHello - a port scan,
load-balancer health checks, clients suspended between `connect()` and
their hello - cost an honest client behind them twenty deadlines: a
hundred seconds. Every rejected client also cost a server reconnect,
because the server connection was closed with it. The soak harness's
`client_backlog_flood` fault measured exactly this and was marked
expected-fail against issue #13.

**Fix:**
A `ClientAdmission` object owns the client listening socket for the
life of the daemon. While the bridge is waiting for a client it polls
the server socket, the listening socket and every pending client
together (through patch 12's `poll_sockets()`), accepts everything
queued, drives each pending handshake one non-blocking step whenever
its socket is readable, and returns the first to complete - in
blocking mode, as everything downstream expects. Peers that fail
their handshake are logged and dropped without ending the wait, so
the server connection is never touched by a client that was never
going to be served. Silent peers are shed at the deadline, which is
charged only for time the bridge spends attending to them: a client
accepted just as another wins the slot is not charged for the request
it then waits behind, so a busy bridge does not drop honest clients.
The pending set is capped at 256; beyond that the bridge stops
accepting until it drains and arrivals wait in the kernel backlog as
before. The server-side handshake is unchanged.

The bridge remains single-threaded and still serves one request at a
time. Only admission is concurrent.

**Test:** with twenty silent connections parked on the client port, an
honest `list-users` is served in 0.67 s (previously ~100 s); all
twenty are dropped together at the deadline. Thirty concurrent honest
clients under continuous slow-loris, garbage, RST and half-close
pressure: 30/30 served in 16 s, zero server reconnects, zero leaked
descriptors after 1,500 rejected peers. `test/test_bridge_client_admission.py`,
run in the bridge image in CI, drives the class directly against a
real TLS listener. The soak harness's `client_backlog_flood` fault
passes and its expected-fail marker is removed.

### 14-fix-bridge-quiet-peer-disconnect.patch

**Status:** COSMETIC - the bridge behaves correctly either way; this
is about what its log tells whoever reads it
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Bridge

**Problem:**
A peer that connects to the server port and hangs up without speaking
was logged as `ERROR: Server TLS handshake failed`, re-raised, and
logged a second time by the generic NSPR handler with a full
traceback. Health checks, port scanners and load balancers do exactly
this, so every start of the stack put a red error and a stack trace at
the top of the bridge log - the first thing anyone reads during an
incident, and unrelated to any incident. Seen on every Compose deploy
and on the OpenSearch production deployment.

The immediate source was the server's own entrypoint, which probed the
bridge with `nc -z` before starting the daemon; that is fixed
separately, outside the patch series. But the bridge is internet-facing
on its client port and will always meet peers that connect and leave,
so it should not call that a failure of its own.

**Fix:**
`PR_END_OF_FILE_ERROR` and `PR_CONNECT_RESET_ERROR` during the
server-side handshake are reported as `INFO: Server went away during
its TLS handshake; waiting for it to reconnect`, and the request is
abandoned without an exception, so no traceback is produced. The
bridge returns to its accept loop exactly as before - only the log
changes. Every other failure keeps exactly the handling it already
had: a protocol violation is still logged at `ERROR` and re-raised,
which produces the traceback from the handler above, while a
handshake that runs out of time (patch 09) or a peer whose
certificate has expired are reported as plain warnings, deliberately
and unchanged by this patch.

This matches what the client side already does through patch 13's
`ClientAdmission`, which reports the same event as `INFO: Client
<addr> went away during its TLS handshake`. The two sides now describe
the same thing the same way.

**Test:** a clean deploy reaches `Server authenticated` with zero
`ERROR` or `Traceback` lines in the bridge log, where before it always
carried one of each. With the server stopped, `nc -z` against the
server port produces one `INFO` line and no traceback, and the bridge
pairs normally when the server returns. The full signing suite passes
unchanged (41/41).

### 15-fix-bridge-liveness-heartbeat.patch

**Status:** CRITICAL - without it a wedged bridge is never detected
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Bridge; the chart's bridge probes depend on it

**Problem:**
Nothing could tell a wedged bridge from a healthy one. Every health
check the chart ran - startup, readiness, liveness, and the sidecar's
`/healthz` behind the NLB - tested a live process or a listening
socket, and a frozen or stuck daemon keeps both. Frozen on a kind
cluster, the bridge stayed `Ready` with no restarts for as long as it
stayed frozen, the NLB kept routing to it, and every request hung: a
total signing outage reported as healthy, with nothing that would ever
recover it (#33).

State cannot answer the question; only progress can. But the obvious
heartbeat - touch a file from the main loop - would have been worse
than none. The main loop blocks legitimately, for long periods: it
waited for the server with no timeout at all, waited for a client with
none when nothing was pending, and patch 11 lets a single receive or
send run for 120 s. A heartbeat beaten only between those would have
let liveness kill a healthy bridge whenever its server restarted - so
that a restart of one daemon cascaded into a restart of the other - or
whenever a client paused mid-request.

**Fix:**
The main loop reports progress on every wakeup of every wait, naming
the longest that wait may now legitimately block. A publisher thread
rewrites `/run/sigul_bridge.heartbeat` every five seconds, but only
while the main loop is inside its own declared bound plus five seconds'
slack. The heartbeat therefore goes stale when:

- the whole process is frozen, since the thread is part of it; or
- the main loop overruns its bound - stuck in a syscall, deadlocked,
  or looping without waiting - with the thread still running, which a
  heartbeat beaten unconditionally from a thread would never notice.

The publisher logs `Main loop overdue; heartbeat withheld` once, then
once a minute, rather than on every missed beat.

The two waits that could block forever are bounded: the server accept
and the idle client wait now come round every ten seconds, so an idle
bridge with no server still beats. The request relay (`double_tls`)
reports through a `progress_hook` that is `None` by default, so the
server and client, which share that module, are unaffected. The
request handlers' own phases - where RPM signing talks to Koji - hold
a thirty-minute *lease*, since those calls report nothing; generous
for a large batch, finite so that a call that never returns is
caught. A lease exists because reporting alone is last-writer-wins: a
phase that allowed thirty minutes and then did a routine 120 s read
would otherwise have its allowance cut to 120 s, and a slow Koji call
after the read would restart a healthy bridge. The batch handler runs
I/O and Koji in worker threads at the same time, where no single
deadline could be right. Reports inside a lease may extend the
deadline but never shorten it, and the lease ends with its block
however the block ends.

The heartbeat is removed at startup: `/run` is an `emptyDir` that
outlives a container restart, and a predecessor's heartbeat would
otherwise be read as the new daemon's.

The chart change that uses it is outside the patch series: liveness
fails once the heartbeat is more than 30 s old (six missed beats) on
three checks ten seconds apart; readiness requires it fresh as well as
the port listening; and `/healthz`, which the NLB checks, reports it
too, so a wedged bridge stops receiving outside traffic. The sidecar's
own probes move to a new `/alive`, because probing it with `/healthz`
would restart the healthy sidecar whenever the bridge wedged.

**Test:** on kind, with the bridge frozen from its node: readiness
fails at 52 s and liveness replaces it at 88 s, where before it was
never replaced; the sidecar is not restarted, and the next request
succeeds in 1 s. The soak's `proc_wedge_bridge` fault moves from XFAIL
to XPASS. With no server connected for 90 s, and with a real client
frozen mid-upload for 150 s - past the 120 s idle deadline, which the
bridge then enforces itself - the heartbeat stays under 5 s old and
the bridge is not restarted. A main loop that declares a 10 s wait and
hangs is withheld 15 s later. The Compose `pr` soak passes: 11/11
faults, 430/430 cooldown requests, 11/11 regression checks.

### 16-fix-double-tls-id-leak.patch

**Status:** HIGH - the bridge's memory grows for as long as it runs
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Bridge chiefly; the server and client share the module

**Problem:**
The soak harness found the bridge's memory growing steadily with
use (#32). Measured one request type at a time, it grew by the same
~5.2 kB per request for `list-users`, a 1 MB signature and a 64 MB
one alike, so the cost was per connection rather than per byte. A
`tracemalloc` diff across 300 requests put all of it in per-request
code, and a referrer walk of the live daemon found that request's
objects - both outer buffers, both inner bridging buffers, the
sockets - still reachable from one module-level dict.

That dict is `double_tls.__ids`. The module's debug helper `_id()`
gives each object a short label for debug output, and remembers the
label by keeping the object as a key, forever. Its only callers are
arguments to `_debug()`, which is a no-op, but Python evaluates
arguments whether or not the call does anything, so every request
labelled its buffers and sockets and the table pinned them, and with
them everything they refer to. The descriptors themselves were closed,
so nothing but memory showed it.

**Fix:**
`_id()` derives the label from `id()` and stores nothing. A label
stays stable for as long as its object lives, which is all debug
output needs.

This is the first of two leaks behind the growth. The second is in
`python-nss-ng`, not in Sigul: every `NSPRError` raised from C was
kept alive by a missing reference release, together with its
traceback, every frame on it and their locals. The non-blocking
handshakes raise `PR_WOULD_BLOCK_ERROR` as ordinary control flow,
several times per request. Fixing this patch alone left ~1 kB per
request, and fixing both leaves the bridge flat. The binding is fixed
at source in python-nss-ng 1.3.2, which the images pin; it is not
patched here.

**Test:** `test/test_bridge_memory.py` labels 1000 objects the way the
bridge labels its buffers: without the patch all 1000 stay alive, with
it none do. Against the Compose stack, bridge memory over 300 requests
went from +5.2 kB per request to +0.3 kB with this patch, and to +0.0
with both fixes. The `tracemalloc` delta over 300 signing requests
fell from 1.46 MB to 2.4 kB.

### 17-fix-bridge-lease-exit-deadline.patch

**Status:** MEDIUM - a wedge straight after a long phase is caught late
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Bridge

**Problem:**
Patch 15's lease ended by keeping the later of the idle slice and the
last deadline reported. But the last report was made *inside* the lease,
for a wait the phase had finished: a phase ending on a 120 s read left
120 s of heartbeat behind it. A bridge that wedged straight after such a
phase kept a fresh heartbeat for that long, and liveness replaced it
about two minutes late (#38).

**Fix:**
A lease ends by resetting the ordinary deadline to the idle slice.
Leases are taken on the main loop around whole handler phases, so when
one ends no wait outside it is still running; any other lease still
counts through its own deadline.

**Test:** `test/test_bridge_heartbeat.py` reports a long wait inside a
lease, leaves it, stops reporting, and requires the heartbeat withheld
within the idle bound. Without the patch it is still fresh 2.4 s later
(scaled timings); with it, it goes stale. The existing lease checks -
that a short report inside a lease does not cut it short, and that a
lease ends with its block - still pass.

### 18-fix-bridge-client-throughput-floor.patch

**Status:** HIGH - one slow client can hold signing for everyone
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Bridge (`double_tls.OuterBuffer`, used with a floor only
there)

**Problem:**
The bridge serves one request at a time. Patch 11's idle deadline sheds
a client that goes silent, but it resets on any activity, so a client
that trickles is never shed: at a byte a minute it holds the only slot
forever, and every other signing request queues behind it (#31).

**Fix:**
`OuterBuffer` takes an optional throughput floor. It measures bytes
moved against time spent inside its own receives and sends - waiting on
that peer - and never while its caller is elsewhere. The rate is judged
over the most recent window of that waiting, once there has been that
much: a rolling window, not a running average, so that a fast start
cannot buy a slow finish - a 64 MiB burst would otherwise cover hours
of trickle. Bytes are kept by when their transfer completed on that
clock of waiting, in slices a sixtieth of the window long, so they leave
the window one window after they arrive however long the waits around
them. A peer that completed too few bytes within the window raises
`SlowPeerError`, a kind of `IdleTimeoutError`, so the bridge logs it and
drops both peers as it does an idle one.

The bridge gives only the client's buffer a floor: 4 KiB/s after 60 s.
Time the bridge spends waiting on the server - signing, GPG, Koji - is
never charged to the client, so no slow server-side operation can trip
it. The floor is a sixteenth of the slowest link the soak throttles
clients to, and far below any real CI network.

The inner stream does not pass through those buffers: the bridge relays
it on the raw sockets, where only patch 11's idle deadline applied, so a
client could trickle through it instead. It carries only the inner TLS
handshake and a few small fields - the client reads its passphrases
before connecting, and the server closes the stream before it signs
anything - and ends in well under a second. `forward_two_way` takes a
`phase_timeout`, and the bridge bounds the inner stream as a whole by
the 120 s it allows one silence, raising `SlowPeerError` past it.

It deliberately does not shed a client that is slow but reasonable. The
soak's `net_bandwidth_squeeze` throttles a client to 64 KB/s, at which a
64 MiB upload takes about seventeen minutes, and still stalls everyone
behind it; only admitting other clients alongside it would change that.

**Test:** `test/test_bridge_slow_client.py` drives a real `OuterBuffer`
over a fake socket. A client trickling its upload or its reply, and one
trickling after a fast 2 MB start, is shed once its window is spent; a
burst stops counting one window after it, even when the next transfer
waits almost a whole window. Driven through `bridge_inner_stream` over
real sockets, a client trickling through the inner stream is shed at
its bound, while an ordinary exchange, and a slow one inside the bound,
finish. A
fast client, one reading its reply quickly, a slow client inside its
window, one idle while its caller waits elsewhere, and a buffer given no
floor are all kept.

### 19-fix-server-liveness-heartbeat.patch

**Status:** HIGH - a wedged server is replaced late, reported Ready
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Server; the chart's server probes depend on it

**Problem:**
The server's probes checked for an established connection to the
bridge, which a frozen server keeps. Frozen, it stayed `Ready` for about
four minutes and liveness replaced it after about five and a half,
against a bound of three (#33). The bridge had the same blind spot until
patch 15 gave it a heartbeat, but that design does not carry over: the
server forks for every request, and a publisher thread in a forking
process risks a child inheriting a lock nobody will release.

**Fix:**
The supervising parent, which forks each request child and waits for
it, now waits a second at a time with `waitpid(WNOHANG)` - still reaping
orphans, as patch 08 requires - and rewrites
`/run/sigul_server.heartbeat` between slices. Each slice is a `poll()`
on a pidfd for the child, so it ends the moment the child exits: the
next request child is forked only once the wait returns, and a fixed
one-second sleep added 0.6 s to the median request (0.40 s to 1.01 s,
measured end to end). Where no pidfd can be had, the slice is a plain
sleep. The heartbeat is withheld while:

- the request child is stopped (`/proc/<pid>/stat` state `T`); a frozen
  container stops the parent as well, and goes stale regardless;
- a request child has held no ESTABLISHED connection to the bridge for
  fifty seconds. That is the double-TLS teardown wedge patch 06 fixes -
  a blocked child, a parent waiting on it, nothing reconnecting - for
  which the old connection probe was the backstop, restarting the
  server within two minutes. The fifty seconds leave the rest of those
  two minutes to the heartbeat's thirty-second staleness and three
  liveness failures ten seconds apart: 111 s at worst.

A child waiting for a request is connected and asleep, which is normal
however long it lasts. The parent's sleeps between reconnection
attempts beat too, so a bridge outage does not cascade into a server
restart. The heartbeat is removed at startup, as the bridge's is.

The chart change that uses it is outside the patch series. Liveness
reads the heartbeat's age (`-5 ≤ age ≤ 30`, three failures ten seconds
apart), readiness requires a fresh heartbeat as well as the connection,
and startup requires the heartbeat to exist.

**Test:** `test/test_server_heartbeat.py` runs the real supervisor
functions over real forked children. The heartbeat stays fresh while a
child waits, while a child holds its bridge connection, and while the
parent sleeps between reconnections. It goes stale while a child is
stopped, and once a child has held no connection past the bound. Exit
statuses still come back, orphans are still reaped, a child's exit ends
the wait within a fraction of a slice, and the wait still works where
no pidfd can be had.

### 20-fix-server-request-alarm.patch

**Status:** HIGH - legitimate requests fail at random, and silently
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Server

**Problem:**
Each request child arms `signal.alarm(CHILD_TIMEOUT_SECS)`, an hour, as
a backstop against a request that never ends. It was armed at fork,
before the child had a request, and a child can wait most of that hour
for the bridge to hand it one. A request arriving late in an idle
child's hour got only what was left: on a quiet server one lasting *d*
seconds was cut off with probability of about *d*/3600. With the alarm
cut to 90 s for a test, a request reaching a 75 s old child was killed
21 s in (#48). The kill was silent. `sigalarm_handler` raises
`SystemExit(_CHILD_TIMEOUT)`, which `request_handling_child` catches
and turns into `_CHILD_OK`: the parent's timeout branch was never
reached, the server logged nothing, and the client saw only `Unexpected
EOF in NSPR`.

**Fix:**
The fork-time alarm stays, as the bound on a child that never gets a
request; that child is still replaced hourly, quietly, as before.
`read_request` now arms the alarm again as the request's first bytes
arrive, so every request has the full hour from its arrival. The alarm
handler records whether a request was in progress, and
`_run_request_child`, which now holds the child's alarm setup, reports
a timeout during a request as `_CHILD_TIMEOUT` with a warning naming how
long it ran, whatever became of the exception on its way out. The
parent's existing timeout branch then logs it too.

**Test:** `test/test_server_request_alarm.py` runs the real
`request_handling_child` and `read_request` in a forked child over a
fake bridge connection, with the alarm scaled to two seconds. A request
arriving after most of the budget went on waiting still finishes; one
overrunning its budget is killed on time and reported as a timeout, in
the exit status and the log; an idle child is replaced on its bound
without a report. Without the patch the first is cut off and the second
exits 0 with nothing logged.

### 21-fix-subkey-only-import.patch

**Status:** CRITICAL - a subkey-only key cannot be imported, and the
attempt stops the server
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Server

**Problem:**
A key exported with `gpg --export-secret-subkeys` carries its primary
secret as a `gnu-dummy` stub: the shape in which a project hands over a
signing key while keeping its primary key offline (#96). After the GnuPG
import, `import_gnupg_key` re-protects the key under the server's own
passphrase through `gpg --edit-key` `passwd`. GnuPG cannot re-protect a
primary secret it does not have, so the session ends in
`FAILURE gpg-exit 33554433` even though it re-protected the subkey. That
status reached `_ChangePasswordResponder.callback`, which has no case for
it, raised `NotImplementedError`, and the server exited. A wrong import
passphrase ends the same way, for a complete key too: GnuPG 2.4 reports it
with that `FAILURE`, not `BAD_PASSPHRASE`, so one mistyped passphrase
stopped the server. Deleting the half-imported key then left the
subkey's secret behind, because gpgme does not remove the secrets of a
key whose primary secret is a stub. Every retry was refused with
`Unexpected import file contents` until someone removed the file by hand.

**Fix:**
The responder records `FAILURE` instead of raising. `gpg_change_password`
accepts it only when the key's primary secret is absent and a signing
subkey's secret is present. Even then it proves the result for every secret
the key holds, signing or not: each must accept the new passphrase and
refuse the old one. A key left partly on its old passphrase is therefore
refused. Each proof copies that one secret into a throwaway home and asks a
fresh agent `PASSWD --verify`, which changes nothing. The server's own agent
can keep the key unlocked after the edit session and accept whatever
passphrase is offered, so it cannot do this check. Anything else,
including a wrong import passphrase on any key, is a `GPGError`, which
`import_gnupg_key` already reports to the client as
`IMPORT_PASSPHRASE_ERROR`. `gpg_delete_key` also
removes, through the agent's `DELETE_KEY`, any secret the key had that
gpgme left behind. Complete-key imports with the right passphrase are
unchanged.

**Test:** `test/test_server_subkey_import.py` runs the server's own
import, re-protection and deletion code against the fixtures in
`test/fixtures` (see its README). A subkey-only key imports; afterwards
only the server-side passphrase unlocks it; its signatures come from the
subkey and verify against the key; deleting it leaves no secret; and it
imports again. A generated key with signing and encryption secrets has
both re-protected, and the same key with only its signing secret
re-protected is refused. A wrong passphrase is a clean `GPGError` for both
kinds of key. Without the patch, the failing paths raise
`NotImplementedError`. `scripts/run-signing-tests.sh` case 1.10 does the
same through client, bridge and server, and checks the server is still
running afterwards.

### 22-fix-server-child-crash.patch

**Status:** CRITICAL - one failing request stops signing for every client
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Server

**Problem:**
The server forks one child per request. When a child died abnormally (an
unhandled exception, an unknown exit status, or a signal such as an OOM
kill), the parent logged `Child died with status N` and left its main
loop, so `sigul_server` exited. Any defect in any request handler, reached
by any authenticated client, became an outage for every project on the
server, until something restarted it. In the compose stack nothing did
(`restart: "no"`). On Kubernetes the liveness probe restarted the pod only
once the heartbeat had gone stale (patch 19). An import that hit #96 took
the server down this way (#97).

**Fix:**
A child that dies abnormally now fails only its own request: the parent
logs it as before, then forks the next child. If `MAX_CHILD_DEATHS` (5)
children die within `CHILD_DEATH_WINDOW_SECONDS` (60), the request path
itself is broken. The server then exits as it used to, so its supervisor
restarts it rather than having it fork failing children forever. Five
deaths a minute is far beyond what one bad request or an occasional OOM
kill produces, and soon enough to restart a pod that cannot serve.

**Test:** `test/test_server_child_crash.py` drives the rule the main loop
applies: one death keeps serving, five within the window exit, older deaths
expire, and a steady trickle never exits. Phase 6 of
`scripts/run-lifecycle-tests.sh` kills the idle request child on the
running stack with `SIGKILL`. The same server process must fork a
replacement and serve the next request. Without the patch the container
exits and every later request fails.

### 23-fix-client-connect-once.patch

**Status:** CRITICAL - a load-balanced bridge fails most connections
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Client (and the server's connection to the bridge)

**Problem:**
`DoubleTLSClient` resolves the bridge name, then calls `connect()` on
one socket for every address returned, without stopping at the first
success. On a connected socket the next call fails with
`PR_IS_CONNECTED_ERROR`, and a socket that failed to connect is not
reusable. Only the first error is reported, so the order of the DNS answer
decided the outcome. A bridge name with a single address worked. A
load-balanced one did not: `sigul-bridge.opensearch.org` resolves to
three NLB addresses, which NSPR returns as nine entries, and the released
client failed against it with `PR_IS_CONNECTED_ERROR` ... `NSPR
connection reset`. The same loop is in upstream 1.4 and in the legacy
0.207 client. That is why Jenkins pins every bridge to one address with a
hosts entry, which goes stale when a load balancer's addresses change.

**Fix:**
Each distinct address gets a fresh socket, configured as before
(certificate options, client authentication and the expected host name),
and the first that connects is kept. If none does, the first error is
reported, as before, so a bridge that refuses everything still fails
with `Connection refused`. The server dials the bridge through the same
code, but by one in-cluster address, so nothing changes for it.

**Test:** Phase 7 of `scripts/run-lifecycle-tests.sh` gives the bridge's
name a second, refusing address: a decoy container sharing the bridge's
network alias, which Docker's DNS returns alongside the bridge in
rotating order. Eight requests must all succeed. Without the patch about
half fail; with it all do. Against the production OpenSearch bridge,
unpinned, the released client fails and the patched one fetches the
key.

### 24-fix-bridge-deferred-reply.patch

**Status:** HIGH - a fast server rejection reaches the client as an I/O
error
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Bridge

**Problem:**
The bridge relays the inner TLS stream with one `_InnerBridgingBuffer`
per direction. Each parses the framed stream it reads from its peer,
forwards the inner chunks, and defers any outer chunks it meets for that
peer's `OuterBuffer` to hand out once the inner phase ends.
`bridge_inner_stream` handed each side's deferred data to the other
peer's buffer: the server's went to the client's buffer, and the
client's to the server's. A server that rejects a request as soon as it
has read the inner fields replies within a millisecond of its inner
EOF, so both arrive in one read. The bridge then looked for the reply on
the server's socket, met the server's EOF instead (`Unexpected EOF on
outer stream`), and dropped both peers. The client reported
`I/O error: EOFError()` in place of `Error: Authentication failed`
(#123). The same parser also consumed the outer stream's end marker when
it arrived in that read, so a buffer that should have reported EOF read
the socket and waited for the idle deadline instead.

Strict user checking (`server.lenientUsernameCheck: "no"`, which
`pki.clients` requires) makes this reachable in production: a
certificate/user mismatch is the first check the server makes. A request
that checks a password or signs takes far longer, which is why the fault
went unseen before. Upstream `master` carries the same two lines.

**Fix:**
Each buffer's deferred outer data goes back to the buffer of the peer it
read from: `buf_1` read the client, `buf_2` the server. The
`_InnerBridgingBuffer` records an outer EOF it reads during the inner
phase instead of dropping it, and `OuterBuffer.add_outer_data` takes it
as a flag, so `read()` raises `EOFError` once the deferred data is
consumed rather than reading the socket. A reply that arrives after the
inner phase is read from the socket exactly as before.

**Test:** `test/test_bridge_fast_reply.py`, run in the bridge image in
CI, drives `bridge_inner_stream` over real NSPR loopback sockets,
queuing each peer's bytes before the relay starts so they come back in
one read and nothing depends on timing. A reply arriving with the
server's inner EOF is read from the server's buffer and leaves nothing
on the client's; an outer EOF arriving with the reply is reported at
once; the mirror case lands the client's outer data on the client's
buffer; and a reply arriving after the inner phase is read as before.
Without the patch the first three fail - the first with the production
message - and with it all pass.
`test/k8s_pki_clients.sh` (`expect_cn_rejection`) checks the whole path
on kind and still requires `Authentication failed` from the client.

### 25-feat-server-request-timeout.patch

**Status:** Optional - changes nothing until `request-timeout` is set
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Server

**Problem:**
A request child may spend `CHILD_TIMEOUT_SECS`, an hour, on a request,
timed from its arrival (patch 20). The hour was a constant in
`server.py`, not a `server.conf` option, so nothing an operator could
set gave a request longer. A file that takes more than an hour to
upload, hash and sign could not be signed at all.

**Fix:**
A `[server]` option, `request-timeout`, in seconds, sets the bound
`read_request` arms as a request's first bytes arrive. It defaults to
`CHILD_TIMEOUT_SECS`, so a `server.conf` without it behaves as before.
The value must be a whole number from 1 to 2147483647, the largest
`signal.alarm()` accepts. Anything else - nothing, zero, a negative
number, a fraction, a word - stops the server as it reads its
configuration, with `Error reading configuration: request-timeout must
be a whole number of seconds from 1 to 2147483647, not '<value>'` on
standard error and exit status 1. Zero would otherwise disarm the alarm
and leave a request unbounded, and a value too large would be refused
only later, in every request child.

**The idle bound keeps its hour.** The alarm armed at fork bounds a
child that is still waiting for a request, and stays at
`CHILD_TIMEOUT_SECS` whatever `request-timeout` says. The two bound
different things. The idle bound replaces a child whose connection to
the bridge has gone unused for an hour; how long a signature may take
has no bearing on how often that should happen. Following the option
would make an operator who raises it for large files keep idle
connections for as long, and one who lowers it to fail slow requests
early replace an idle child, and reconnect to the bridge, that often.
The wait for a request is not charged to `request-timeout` either: a
child may wait longer than the option allows a request and still serve
one in full.

**Impact:**

- Without `request-timeout` in `server.conf`: identical to patch 20.
- With it: a request is killed, logged and reported as a timeout that
  many seconds after it arrives.

The option moves this bound and no other. The bridge still drops a
request when no byte crosses it for 120 s (patch 11) or when the client
falls below its throughput floor (patch 18), whatever the server
allows. The chart sets the option from `server.requestTimeoutSeconds`;
its README, "Large files", lists the limits that stay where they are.

**Test:** `test/test_server_request_timeout.py`, run in the server image
in CI, reads real `server.conf` files through `ServerConfiguration`: one
without the option gives 3600, a set value is read, and each refused
value is rejected by name, by `main()` too, which exits 1 with the
message. It then runs the real `request_handling_child` and
`read_request` in a forked child over a fake bridge connection, as
`test/test_server_request_alarm.py` does, with the idle bound and
`request-timeout` scaled to different numbers of seconds so each check
tells them apart: a request overrunning `request-timeout` is killed on
time and reported as a timeout though the idle bound is four times
longer; one outlasting the idle bound finishes within a raised
`request-timeout`; an idle child is replaced on the idle bound; and a
child that waited longer than `request-timeout` still serves its
request. Without the patch all but three checks fail.
`test/test_server_request_alarm.py` passes unchanged.

### 26-fix-payload-limit-refusal.patch

**Status:** HIGH - a file over the server's limit fails like a network
fault
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Server, bridge and client

**Problem:**
The server reads a payload's size before the payload, and for one over
`max-file-payload-size` or `max-memory-payload-size` raises
`InvalidRequestError('Payload too large')`. That is logged and the
request child ends. No reply was sent. Reproduced with real processes
(#160), the rest went like this:

- The bridge went on copying the upload to a server that had stopped
  reading, until the server's connection closed under it, up to 5 s
  later, and then dropped both peers.
- The client writes its payload to a local forwarding child, which
  discards what it can no longer send. So the client read the whole
  file to the end, into nothing, and only then opened its inner TLS
  session, which ended at once: `ERROR: I/O error: Unexpected EOF in
  NSPR`. A file 2 GiB over the limit took 26 s to fail on a test
  machine and 37 s on kind, all of it spent reading the file.
- Which I/O error the client reports is a matter of timing. Its
  writes go to that child over a loopback socket, and one that fails
  before the upload ends stops the client there, with `I/O error:
  BrokenPipeError(...)` or `I/O error: ConnectionResetError(...)`.
  None of them names the limit.

**Fix:**
The server answers, the bridge relays the answer whenever it comes, and
the client looks for it.

- **Server.** `read_request` logs the refusal as before, ends the
  inner session it will never open and sends a complete error reply: a
  new code, `errors.PAYLOAD_TOO_LARGE`, a `message` field holding the
  payload's size and the limit, and an empty payload. It then discards
  what still arrives until the bridge closes, and ends as before. The
  log line comes first because that wait can outlast a short
  `request-timeout`, whose alarm ends the request where it stands.
- **Bridge.** While it copies a request payload, the bridge waits on
  the client and the server together, and receives from the client
  what has arrived and no more. It still sends the server 4096 bytes
  at a time, however small the client's frames. A server that sends
  anything is refusing the request: the bridge stops copying, relays
  the reply,
  ends both of the client's streams behind it and reads from the
  client until it closes, for 5 s at most
  (`_EARLY_REPLY_LINGER_SECONDS`), so that the reply is not lost to a
  reset. Neither wait depends on the client: one that has stopped
  sending, between frames, inside one or inside a TLS record, gets
  the reply at once and holds the bridge's one slot no longer than
  those 5 s. What the
  client sends during them is dropped 64 KiB at a time, whatever
  frame it announces, and none of it is kept: a frame may announce
  2 GiB, and the bridge has 512 MiB.

  In both waits the poll is the only wait, and the receive that
  follows it takes what has arrived and returns. A receive with a
  timeout takes the whole timeout again for each read of a TLS
  record, so a record sent a byte at a time would hold it, deaf to
  the server, for as long as the bytes kept coming. The copy
  therefore counts the 120 s idle deadline itself, from the last data
  the client's TLS session delivered, and judges the client's
  throughput floor after every poll, on the time the poll took. The
  bytes of an unfinished record move neither.

  A payload short enough to be copied before the refusal arrives
  needs nothing new in the bridge: the reply is a well-formed one,
  and is relayed after the inner phase as any reply is.
- **Client.** While it sends a request's payload from a file, the
  client checks before each 4 KiB whether anything has arrived, and
  when its inner session ends before it began it reads the outer
  stream. A reply found either way is reported like any error reply,
  with exit status 1:

  <!-- markdownlint-disable MD013 -->

  ```text
  Error: The payload is larger than the server accepts: payload of 5242881 bytes, limit 5242880 bytes
  ```

  <!-- markdownlint-enable MD013 -->

  The refusal takes a fraction of a second whatever the file's size.

**Why this approach.** Each constraint in #160 ruled something out:

- *The client cannot read while it writes.* It can: the forwarding
  child relays the bridge's data to the client whatever the client is
  doing, so a `poll()` on that pipe between writes sees a reply. The
  test shows the client receiving one mid-upload and after it. It is
  `poll()` because `select()` refuses a descriptor numbered 1024 or
  above, which a client started with many files open would have.
- *Read and discard the payload, then reply in the ordinary way.* This
  needs no client change and authenticates the reply, but holds the
  only signing slot, and the bridge, for the whole upload, and makes a
  refusal as slow as the upload over the network, slower than the
  local read it costs today. Rejected. What the server discards now is
  bounded by time, not size: it stops when the bridge closes, which a
  patched bridge does at once, or when the server's forwarding child
  gives up on the bridge after 5 s (`_SHUTDOWN_LINGER_SECONDS`), as
  long as the teardown before this patch waited for the same peer.
  Nothing discarded is written to `/tmp` or kept in memory:
  `read_request` refuses before `mkstemp()`, and the test watches the
  directory.
- *Close at once after replying.* Closing over unread payload resets
  the pipe under the server's forwarding child, which can then exit
  before it has forwarded the reply (`(child) NSPR error: Connection
  reset` in the server's debug log). Over 900 refusals of payloads of
  about 100 kB that lost the reply 80 times; with the bounded discard
  it lost none of 900, nor of a further 1600.
- *Check the limit before uploading.* The protocol has no place to ask.
  An older bridge drops a request with an op or a field it does not
  know, and an older server answers nothing before the payload, so a
  query would cost every upload a second connection and a fallback.
  The refusal reaches the client a fraction of a second into the
  upload, which serves.

**The reply is not authenticated.** A reply carries two HMACs whose
keys the client sends in the inner session, after the payload. A
refused request never gets there, so the two authenticators are zero
and the client does not check them. It uses the reply for its error
message and nothing else: a reply that arrives early is always a
failure, whatever its code. Of the `message` field it prints printable
ASCII alone, and every other byte, the backslash included, as `\xNN`:
a forged message cannot break the line, drive a terminal or pass for
other output in a CI log. The outer TLS session still authenticates
the bridge, which could already fail any request, so a forged refusal
gains nothing a dropped connection did not. `UNKNOWN_VERSION`, upstream's
one other reply sent before the inner session, is unauthenticated too.

**Older peers.** The images update together; external clients may lag.
The test runs each pairing below against a copy of the code with this
patch taken out again.

- An older client with a patched bridge and server fails as before,
  with an I/O error, and no later: it never looks for the reply.
  A file 2 GiB over the limit took 23.8 s, and 25.0 s against an older
  bridge and server, each ending in `Unexpected EOF in NSPR` on a
  test machine. The test takes any `I/O error:` from it, since which
  one it is depends on timing, and compares the two times.
- A patched client with an older bridge and server gets no reply, and
  fails with an I/O error as before. It now stops when the connection
  closes, about 5 s in, instead of reading the file to the end, and
  says how far it got: `I/O error: EOFError('Connection closed after
  125485056 of 536936448 payload bytes')`.
- A patched server behind an older bridge reaches a patched client
  only for a payload short enough to be copied before the refusal.
- A patched bridge with an older server drops both peers as soon as
  the server closes, instead of when its next write fails.

**Impact:**

- A request within the limits: a poll of both peers before each
  receive in the bridge and one `poll()` per 4 KiB in the client. A
  64 MiB upload took 5.26 s with the patch and 5.14 s without, each
  the mean of six.
- `OuterBuffer.read()` now assembles each frame a receive at a time,
  so that the bridge's two new waits can share its state. It returns
  what it did, and waits as long as it did.
- A client that goes silent during its upload is still dropped after
  the 120 s idle deadline. The bridge now logs that as `Request
  abandoned: Nothing from either peer for 120 s; dropping both peers`,
  where it logged `Peer stopped responding`.
- A client that sends a TLS record a byte at a time during its upload
  used to start the idle deadline again with every byte, and met the
  throughput floor only once the record was whole. It now meets
  whichever comes first, and its refusal is not held up meanwhile. A
  client whose one record takes over 120 s to arrive is dropped where
  it was served before; the floor of 4 KiB/s sheds it sooner in any
  case. The bridge's other reads of a client, its request header
  among them, wait inside a receive as they did (`patches/11`,
  `patches/18`): #160 leaves the idle deadline itself to #158.
- Subrequest payloads (`sign-rpms`) are sent while their replies
  arrive, so the client's check covers a request's primary payload
  only.
- Other refusals are unchanged and still end in an I/O error: the
  bridge's own payload limits, `Unexpected payload`, and a `sign-rpm`
  payload the bridge fetches from Koji, which it sends to the server
  without this check.
- The bridge logs `The server replied before the request payload
  ended; dropping the rest of it` and the usual `Request error:` line.

**Test:** `test/test_payload_limit_refusal.py`, run in the server image
in CI, starts the real bridge and server daemons on loopback over a
throwaway NSS database and runs the real client against them. A file
one byte over the limit, refused after the bridge has forwarded all of
it, and one 2 GiB over, refused mid-upload, must each fail with the
message above; the second within 10 s, with the bridge logging one
early reply. The server's temporary directory must not change across
the two refusals, and must change for the accepted payload that follows,
which is answered in the ordinary way. A client that announces a file
over the limit and then sends nothing must not keep the bridge from
relaying the refusal, nor from serving the next client within 20 s,
and must report the limit once it looks. The bridge's buffer, driven
over loopback sockets, must do the same for a client that stops inside
a frame, must drop a 64 MiB frame a refused client announces with the
test's peak memory rising by less than 16 MiB. Over TLS, with a
record arriving a byte at a time, its bounded wait must end on time,
and its copy of a payload must return for the server's reply at once,
give up at the idle deadline and hold the client to the throughput
floor. The
client's reading of a refusal, driven directly, must print a message
holding a line break, a terminal escape and a right-to-left override
as printable ASCII. Four more parts are driven directly. The bridge's
copy of a payload sent in 5000 frames of one byte must reach the
server as one frame of 4096 bytes and one of 904. The client's two
waits on its pipe must work on descriptor 1024. The server's
refusal must be in its log when the request alarm goes off in the wait
that follows the reply. And `max-memory-payload-size` must be the
limit a refusal names for a payload the server keeps in memory, with
one at that limit read. The server keeps a payload in memory only for
an operation it does not know, and the bridge, which knows the same
operations, turns any other away itself (`Unknown op value`). No
client can reach that limit through the bridge, so no daemon case
does: the check gives `read_request` what a bridge that knew one more
operation would forward.

For the older peers the test takes this patch out of a copy of the
code with `patch --reverse`, after the patches applied after it, newest
first, whose context can sit on lines this one adds; so CI mounts
`patches/` beside `test/`.
An older client against the patched bridge and server, and a patched
client against an older bridge and server, must each fail a file one
byte over the limit and one 2 GiB over with an I/O error, the second
no more than 10 s later than an older client against older peers,
which the test times in the same run; and the bridge must serve the
next request.

Which path a refusal takes is a race, so the test runs each component
through a launcher of its own that imports the real module and orders
one step: the server holds a refusal until the bridge has forwarded the
payload, and the silent client waits before its first write.

Without the patch sixteen checks fail, the first two requests with an
I/O error in place of the refusal. `test/k8s_pki_clients.sh` requires
the refusal's message from the client on kind.

### 27-log-subkey-import-refusal.patch

**Status:** Diagnostic - changes no decision
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Server

**Problem:**
Patch 21 refuses an import whose passphrase edit ended in `FAILURE`
unless the key passes its check. One such refusal in CI, of a generated
key with a signing and an encryption secret, could not be explained
afterwards (#187). The server logged at most `GPG passphrase change
failed: gpg-exit 33554433`, and two of the three refusals logged
nothing. That line also appears in every run of the test, from the
wrong passphrase on a complete key, so its presence did not show which
case had logged it. Nothing said which secret was refused, or what the
check had seen.

**Fix:**
Each refusal logs what it rested on. No check changes, and no
passphrase or key material reaches the log; a keygrip names a secret
and is not secret.

- Every refusal logs the listing the check read, taken before the edit
  session, beside one taken at that moment. Each line gives every
  subkey's keygrip, whether its secret is listed, whether it can sign,
  and whether its key file is in the home. A stale or early listing
  shows as two lines that disagree.
- A secret that does not accept the new passphrase, or still accepts
  the old one, is named by keygrip, with whether it can sign and how
  many secrets the key holds.
- A verifying agent that answered neither "unlocked" nor "bad
  passphrase" logs `Could not verify a passphrase`, with
  `gpg-connect-agent`'s exit status, its `ERR` lines and its
  diagnostics. That tells a check that could not be made from a secret
  left on the wrong passphrase.
- Every refusal also logs how long the edit session took and which
  passphrase answered each prompt, in order.

That line is there for one cause found while looking, and not
confirmed as the one CI met. `generate_gpg_config` sets
`max-cache-ttl 1`, and gpg-agent applies that to the two nonces under
which GnuPG carries the old and new passphrase from one secret of a key
to the next. Hold GnuPG for about a second between the two secrets and
the nonces have expired: the agent asks again, the responder answers
the request for the old passphrase with the new one, and the second
secret stays on the old passphrase. Patch 21 then refuses the key, as
it should. In the log that reads as three prompts answered `old, new,
new`, and a second secret that does not accept the new passphrase,
with no `Could not verify` line. Three prompts on an import that
succeeds are harmless: there only the new passphrase's nonce had
expired.

**Test:** `test/test_server_subkey_import.py` checks that the refusal
of a key with one secret left on the old passphrase names that secret
in the log. It also prints each result as it happens, and the message
of each refused import, so the server's log lines stay beside the case
they belong to.

### 28-fix-passphrase-change-each-secret.patch

**Status:** HIGH - a valid key with two secrets can fail to import on a
busy server
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Server

**Problem:**
`gpg_change_password` drives `gpg --edit-key` `passwd`, and gpg calls
the agent's `PASSWD` once for each secret the key holds. After the
first, gpg-agent keeps the old and new passphrases under cache nonces,
and gpg passes those back for the next secret, so normally nothing more
is asked. Those entries expire with `max-cache-ttl`, which
`generate_gpg_config` sets to 1 s. If gpg reaches the next secret later
than that, the agent asks for its old passphrase again, with a
`GET_HIDDEN passphrase.enter` like the first. `_ChangePasswordResponder`
set `want_new_passphrase` once the first old passphrase was accepted and
never cleared it, so it answered that prompt with the new passphrase.
The agent refused it and left the secret on the old passphrase. For a
subkey-only key, patch 21's check then refused the half-protected key;
for a complete key, `gpg_change_password` raised `Changing the key
passphrase failed`. Either way the client got `IMPORT_PASSPHRASE_ERROR`
for a valid key. The usual case is a signing key with an encryption
subkey, and a slow or busy runner was enough to hit it (#189). This is
the cause patch 27's log describes but could not confirm: there it
reads as prompts answered `old, new, new`.

**Fix:**
The responder tracks which passphrase the next `GET_HIDDEN` asks for in
a new `awaiting_new` flag. It answers with the new passphrase only
straight after the old one was accepted (`GOT_IT`) or on
`NEED_PASSPHRASE_SYM`, and with the old one otherwise, so each secret's
old-passphrase prompt gets the old passphrase. `want_new_passphrase`
keeps its meaning for the state check in `gpg_change_password`: the
session reached a new-passphrase prompt. The same stalled session now
logs `old, new, old, new` in patch 27's prompt list. The other statuses,
patch 21's `FAILURE` handling, patch 27's logging and
`_check_subkey_only_rewrap` are unchanged. The
agent's cache settings stay as they are: they keep it from caching
signing passphrases, and the fault was in the responder.

That leaves one prompt the responder cannot read. The agent reads the
cached old passphrase before it decrypts the next secret and the cached
new one after, so if the cache expires in between, it asks for the new
passphrase alone. GnuPG relays the agent's `PASSPHRASE` and
`NEW_PASSPHRASE` requests as the same `GET_HIDDEN passphrase.enter`, so
the responder answers it with the old passphrase. The secret stays on
the old passphrase, and the session still succeeds, so a complete key
imports with one secret the new passphrase does not unlock (#190). Patch
27's list reads `old, new, old` for it. A third prompt can only come
from a secret after the first, so after a session that answered more
than two, `gpg_change_password` checks each secret present. It
re-protects any secret the old passphrase still unlocks through
`gpg-connect-agent` `PASSWD`, which answers the two requests by name,
and logs a warning naming it. If the old passphrase still unlocks that
secret afterwards, the import is refused. Then each secret present must
accept the new passphrase, or the import is refused: a probe that fails
to reach the agent also reads as "not unlocked", so the old-passphrase
probe alone never clears a secret.

The same prompt can also fail the session. Once the responder has
answered a new-passphrase-only prompt with the old passphrase, it
expects the new passphrase next. On a key with three or more secrets,
it then answers the next secret's old-passphrase prompt with the new
passphrase, which the agent refuses, and gpg ends the session in
`FAILURE`. The re-protection step repairs that secret like any other.
A complete key whose session failed is then accepted with a warning,
but only when the check has verified at least one secret and every
secret it checked accepts the new passphrase and not the old one. A
subkey-only key whose session failed still goes through patch 21's
check, as before. The
passphrases reach the agent through files in a private temporary
directory, removed afterwards, as patch 21's check already does.

**Test:** `test/test_server_subkey_import.py` pauses gpg between
secrets in step with the agent, so the agent's cache expires before gpg
reaches the next secret, on any runner and without retries. When the
responder answers the secret's new-passphrase prompt, the test stops the
agent (`SIGSTOP`), so it cannot finish that secret yet. Once gpg has
sent the answer (`GOT_IT`) and sleeps waiting on the agent, the test
stops gpg and resumes the agent. It then waits for the agent to rewrite
the secret's key file, sleeps 2.5 s and resumes gpg. A check counts only
when the next secret asks for a passphrase after the pause. A generated
subkey-only key with signing and encryption secrets, and a generated
complete key with a primary signing secret and an encryption subkey,
must each come out with both secrets unlocked by the new passphrase and
not by the old one. Without the patch both checks fail, with the
encryption secret left on its old passphrase.

The test also covers the re-protection step without racing the agent
for the moment its cached new passphrase alone expires, which lasts a
fraction of a second and depends on the runner. It re-protects a third
generated complete key with gpg paused as above, and answers the
session's fourth prompt, the second secret's new passphrase, with the
old passphrase. That leaves the second secret where a session answering
a new-passphrase-only prompt leaves it: on the old passphrase, with the
session succeeding. Both secrets must come out on the new passphrase.
Without the re-protection step the check fails with the encryption
secret on the old passphrase and no error.

A fourth generated complete key has three secrets: a primary signing
secret, an encryption subkey and a signing subkey. The test pauses gpg
after the first and second secrets, and sets the responder to take the
fourth prompt as an old-passphrase prompt, as it does after answering a
new-passphrase-only prompt. The responder then answers the third
secret's old-passphrase prompt with the new passphrase, and the session
fails. All three secrets must come out on the new passphrase, with no
error. Without the acceptance of a repaired complete key, the import is
refused with `GPGError`.

### 29-fix-report-expired-signing-key.patch

**Status:** MEDIUM - a key that has expired fails every signing request
without saying why
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Server, client

**Problem:**
GnuPG refuses to sign with a key whose primary key, or whose every
signing subkey, has expired: the binding signature no longer holds,
although the secret is present. gpgme reported that as `No secret key`
or `Unusable secret key`. For `sign-text`, `sign-data`, `sign-git-tag`,
`sign-ostree` and `sign-container` the request child died on the
unhandled `GPGMEError`, the server logged `Unexpected exception` with a
traceback, and the client saw only `I/O error: EOFError()`. `sign-rpm`
and `sign-rpms` failed inside `rpmsign` with `Unknown error`. This
happens the moment the expiry passes, to a key that signed until then,
and `import-key` accepted a key that had already expired without a word
(#203).

**Fix:**
`server_common.gpg_signing_key_expiry` reads the key's validity from
gpgme's secret-key listing, not from GnuPG's error text. The key has
expired only if the server holds the secret of a signing-capable
(sub)key that is not revoked, and its primary key has expired or every
such (sub)key has; it then returns the expired (sub)key's fingerprint
and expiry. A missing key or secret is not an expiry, nor is a key
whose secrets present cannot sign, as extending it would not let it
sign. Each of the seven GnuPG signing requests above checks the key
after its key-type check, through `refuse_expired_key`. An expired key
gets the new error code `KEY_EXPIRED` (18), with a message such as
`key NAME expired on 2026-01-02T00:00:00Z (signing subkey FINGERPRINT); extend
its expiry to sign with it`, and the server logs one `ERROR` line,
`Refused to sign with key NAME expired on ...`, with no traceback. The
request child exits as for any refused request. The client prints:

<!-- markdownlint-disable MD013 -->

```text
Error: The signing key has expired: key NAME expired on 2026-01-02T00:00:00Z (signing subkey FINGERPRINT); extend its expiry to sign with it
```

<!-- markdownlint-enable MD013 -->

`sign-pe` and `sign-certificate` use NSS or X.509 keys and are
unchanged. A reply field holds 255 bytes at most, so for a key name
long enough to pass it the server shortens the name alone, ending it in
`...`, and the message keeps the expiry date; the log line keeps the
name whole.

Upstream's client printed an error reply's `message` field as the repr
of its bytes, `b'key NAME expired on ...'`, so this patch also gives
`client.py` a `printable_message` helper. It prints the field as text,
printable ASCII alone with anything else as a `\xNN` escape, as patch
26's early refusal already did. The reply to a request, a `sign-rpms`
subreply and patch 26's early refusal all print through it. A client
without this patch prints
`Error: Error 18: b'key NAME expired on ...'`.

`gpg_signature`, `gpg_clearsign` and `gpg_detached_signature` also turn
a signing failure into `GPGKeyExpiredError` when the key turns out to
have expired, and `request_handling_child` refuses the request for it
through the same `send_key_expired` as the check, so a key that expires
between the check and the signature gets the same reply and log line.
In `sign-rpms --head-signing` the signing runs in a worker thread, so
such a key fails that RPM's subrequest as `Unknown error`, as before.
Any other failure, a wrong passphrase among them, keeps its own
exception. `import-key` still accepts a key that has already expired,
and logs a `WARNING` naming the key and its expiry.

Moving the expiry needs no new secret: importing the key's updated
public key into the server's keyring is enough, and the next request
signs. The chart README's "Key expiry" section describes it.

**Test:** `test/test_server_key_expiry.py` makes keys with gpg's
`--faked-system-time`, so each was created on 2020-01-01 and expired on
2020-01-02T00:00:00Z, and runs the server's own import, re-protection,
expiry check and signing code. A complete key with an expired signing
subkey imports with the warning; `gpg_detached_signature`,
`gpg_signature`, `gpg_clearsign` and the check before signing raise
`GPGKeyExpiredError` naming the subkey and the date. Once its public
key, extended, is imported, it signs. An expired primary key and a
subkey-only key with an expired subkey are named too. A key with one
expired and one valid signing subkey signs; a wrong passphrase and a
missing key raise other errors, and so does an expired primary key whose
only secret held is an encryption subkey's. The server's own
`request_handling_child`, over a stand-in connection whose signing
raises `GPGKeyExpiredError`, sends the `KEY_EXPIRED` reply naming the
key and logs one `ERROR` line. The client's own `read_response`, fed
the `KEY_EXPIRED` reply `send_key_expired` builds, must print the
message as text, with no `b'` prefix, and the message for a key name of
255 bytes must fit its field with the name shortened and the expiry
date kept; with the server side of this patch
alone, both checks fail. Without the patch the test fails at
once, as `GPGKeyExpiredError` is missing. `test/k8s_pki_clients.sh`
imports a subkey-only key whose signing subkey expires three minutes
after it is made and signs with it. Once the subkey has expired, the
client's error must name the key and its expiry, the server must log
the refusal as its one `ERROR` line with no traceback, and the next
request must be served. After the extended public key is imported into
the server's keyring, the key must sign again.

### 30-feat-server-key-expiry-warning.patch

**Status:** LOW - a signing key's coming expiry went unreported until a
release failed on it
**Upstream Status:** Local fork (upstream Sigul is unmaintained; see below)
**Affects:** Server

**Problem:**
Patch 29 names an expired key when a request fails on it, but nothing
warned of the expiry in advance, so the first sign of it was a failed
release (#205).

**Fix:**
The server checks each GnuPG key in its database at start, then once a
day, and logs one `WARNING` line for each key that has expired or will
within the new `[server]` option `key-expiry-warn-days`, default 30:

<!-- markdownlint-disable MD013 -->

```text
Key NAME (FINGERPRINT) expires on 2026-01-02T00:00:00Z (signing subkey FINGERPRINT); extend its expiry before then
Key NAME (FINGERPRINT) expired on 2026-01-02T00:00:00Z; it cannot sign until its expiry is extended
```

<!-- markdownlint-enable MD013 -->

The signing subkey part appears only when a subkey, not the primary
key, sets the date. When no key is due, one `INFO` line gives the count
of keys checked, `Key expiry check: N key(s) checked, none expires
within 30 day(s)`. 0 turns the check off; a value that is not an integer
from 0 to 3650 stops the server at start, as patch 25's `request-timeout`
does. The chart sets it from `server.keyExpiryWarnDays`.

A key counts as due by the rule patch 29 uses to refuse it, applied at
the deadline: its primary key, or every signing subkey whose secret the
server holds, has expired by then. When both have, the warning gives
the earlier date, as signing stops then: a certify-only primary key due
in 20 days with a signing subkey due in 10 is reported for day 10, and
one whose signing subkey has already expired is reported as expired.
`gpg_key_signing_expiry` holds that rule, with an optional deadline;
the request-time refusal passes none and is unchanged.
`gpg_signing_key_expiry` keeps its behaviour, and the new
`gpg_signing_key_expiry_by` raises on a key it cannot read rather than
passing it over. Such a key gets a `WARNING`,
`Key expiry check cannot read key NAME (FINGERPRINT): ...`, and no
`INFO` line follows.

The supervising parent starts the check from the loop that beats patch
19's heartbeat, in a child process of its own, as it forks each request
child, so gpgme never runs in the parent. It never waits for the check:
its wait for the request child reaps it, or its next slice does. The
check child drops to the daemon's user, as a request child does, and
gets ten minutes before an alarm ends it. Any failure of the check logs
a `WARNING`, `Key expiry check failed: ...` or `Key expiry check died
with status N`, and the check runs again a day later.

**Test:** `test/test_server_key_expiry_warning.py` checks the wording of
both lines with no GnuPG at all, and, over stand-in keys, that the
primary key or signing subkey that stops signing first sets the date
(the subkey when due or expired before the primary key, the primary key
when due first) while no deadline still reports an expired primary key.
It then makes keys in a GnuPG home set up as the server's, expiring in
10 days, through a subkey in 10 days, through a subkey in 10 days under
a primary key due in 20, in a year, and on 2020-01-02 through
`--faked-system-time`, lists them in a real server database beside a key
that is not GnuPG's, and runs `check_key_expiry`. The expired key and
the three 10-day keys, the last for its subkey's date, get their
`WARNING`; the one-year key and the non-GnuPG key get none; with 5 days
only the expired key does; with only the one-year key, the `INFO` line
gives the count. An unreadable keyring and a database that cannot open
each log a `WARNING` without raising. Last, it runs the supervisor's own
`_wait_for_child_reaping_orphans` over a forked stand-in for a request
child, with the interval cut to two seconds: the check runs at start and
again after the interval, and the wait returns the child's status
without delay, also when each check warns or the check child is killed;
with 0 nothing is checked or logged. Without the patch the test fails at
once, as `check_key_expiry` is missing.
`test/test_chart_large_file_limits.py` checks that the chart value
reaches `server.conf` and that it refuses anything but an integer from 0
to 3650.

## Applying Patches

The Docker build process automatically applies these patches:

1. `Dockerfile.{client,bridge,server}` copies this directory to `/tmp/patches/`
2. `build-scripts/install-sigul.sh` clones Sigul v1.4 from upstream (Pagure)
3. The script applies all `*.patch` files in alphanumeric order
4. Sigul is then built and installed with the fixes included

## Upstream status

At the time of writing, upstream Sigul on
[`pagure.io/sigul`](https://pagure.io/sigul) is effectively
unmaintained:

- The most recent commit is the v1.4 release tag, dated roughly a
  year ago.
- Open issues and pull requests have been sitting untouched.
- Pagure itself is scheduled to be decommissioned around mid-2026
  (Flock 2026); Fedora-hosted projects are being asked to migrate
  to `forge.fedoraproject.org`.

In practice this means the patches in this directory are a
**permanent local fork**, not a staging area for upstream
submission.  We carry them indefinitely, and any new fix should be
added here rather than waiting on an upstream release.  When
Pagure goes away we will need to re-host the v1.4 source tarball
that `build-scripts/install-sigul.sh` clones; the patch series itself
is self-contained and will continue to apply against any preserved
copy of v1.4.

## Adding a patch

1. **Keep the patch minimal** — one logical change per file; fix the
   bug, do not refactor surrounding code.
2. **Use the `NN-short-description.patch` filename convention** so
   patches apply in a stable order under
   `build-scripts/install-sigul.sh`.
3. **Include an explanatory header in the patch file itself** that
   describes the bug being fixed and why the chosen fix is the
   right shape; the existing patches use a `# SPDX…` block plus a
   prose explanation above the `diff --git` lines.
4. **Add a corresponding entry to this README** under `## Patches`,
   following the `Status / Affects / Problem / Fix / Impact`
   structure.  Mark the entry CRITICAL if the stack will not start
   without it.
5. **Verify the whole series still applies cleanly:** with the
   bundled Sigul v1.4 source available locally,

   ```bash
   cd .build-context/sigul
   for p in ../../patches/*.patch; do
       git apply --check "$p" || { echo "$p failed"; break; }
   done
   ```

   should print no errors.

## Verifying a single patch in isolation

```bash
# Local copy of upstream v1.4 (or any preserved mirror once Pagure
# is decommissioned)
cd /tmp
git clone --depth 1 --branch v1.4 https://pagure.io/sigul.git
cd sigul
patch -p1 < /path/to/sigul-docker/patches/01-fix-double-tls-handshake-timing.patch
echo $?  # Should be 0
```
