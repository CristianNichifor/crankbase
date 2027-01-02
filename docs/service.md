# Loopback service experiments

Use trusted Linux loopback clients and a dedicated directory for each
writer. The experimental endpoints have no authentication or encryption.
Each binary opens the existing `store` directory under its working directory.
The benchmark launches release executables with the pinned compiler's
listener helper and an IPv4 loopback grant. Untrusted users on the same
host may also be able to connect. Keep these tests isolated.

## Durable requests

All integers use little-endian byte order. A connection can pipeline
requests. The writer holds its exclusive lock for the session, recovers
the published prefix once and buffers at most one request and one reply
per peer. A fragmented request keeps its original deadline. Processing
and storage calls are synchronous. A 30-second peer deadline cannot bound
a blocked filesystem call.

| Server | Request | Successful reply |
| --- | --- | --- |
| [Row](../engine/row/server.crk) | Three u64 words containing magic 0x31524243, unique key and value | Two u64 words containing original sequence and durable group high watermark |
| [Hybrid explicit](../engine/hybrid/server.crk) | One 12,020-byte [CBH1](hybrid.md) request with one 1,500-column row and increasing batch ID | One u64 committed row count |
| Hybrid automatic | CBA1, width 1500, flags zero, one row, ID zero, then 1,500 u64 values. The first cell is an immutable insertion token. | Two u64 words containing assigned sequence and durable group high watermark |

Row permits eight peers and 128 unique inserts. Reopening requires one
insert per frame, sequential IDs and distinct keys. Hybrid permits 64
peers and 256 total rows. Its first successful request selects the wire
mode for that session. Automatic assignment requires an empty history
or one single-row batch per sequence starting at one with distinct tokens.
The committed WAL uses CBH1. Keep stores dedicated to one mode, including
across restarts.

Row and automatic Hybrid coalesce new inserts from the same readiness
turn. Explicit Hybrid publishes each new batch individually. Acknowledgements
follow WAL sync, manifest replacement and directory sync. Retrying identical
content returns the original identity where applicable and the current
durable high watermark. A conflict, malformed request or capacity refusal
closes the affected connection. These two insert endpoints have no explicit busy response. The separate [versioned endpoint](hybrid.md#bounded-versioned-updates) returns a capacity response.
Disconnection can also mean a lost acknowledgement. Retry the original
bytes after resolving the writer's status. On an uncertain publication
the whole writer stops. Establish exclusive ownership and confirm the old
process has exited before removing any stale marker.

## Reading the Linux stress receipt

The chunk benchmark runs [service.py](../benchmarks/service.py) and
includes `service.json` in the [verified evidence](ci.md#verify-a-linux-run).
The smoke profile shortens scheduled reads, flush size and stress repetitions.
The same native binaries are required. The workflow records their SHA-256
values, heap limits, host and CPU assignments. The two test-only WAL gates
and the checkpoint gate are linked separately from release binaries.

| Question | Workload and interpretation |
| --- | --- |
| How does one writer handle updates? | One [CVM1 control store](hybrid.md#bounded-versioned-updates) per trial. Each client owns a key, inserts once and updates every 10 ms. The chunk profile schedules 4,096, 8,192 and 65,536 writes with 16, 32 and 64 clients. No store resets occur within a trial. Capacity and retry probes follow the final run. |
| Can writers keep up? | 16, 32 and 64 persistent TCP clients each schedule a wide insert every 4 ms. A fourth mode schedules all 256 immediately on 64 connections. Four independent stores per mode produce 1,024 samples. Report achieved replies/s including drain, observed group sizes, p50 below 1.5 ms and p99 below 6 ms. These are short append-only runs. |
| Where does pressure appear? | Count outstanding scheduled arrivals, send lag and sampled client TCP output queue bytes. Sample server RSS and Linux high-water RSS during each run. Verify every reply, both committed files, overflow refusal and a retry on another peer. Client socket metrics cannot reveal the server's whole queue. |
| Do checkpoints interfere? | Compare matched schedules with and without checkpoints. Measure loopback wide writes and fresh whole-prefix reads on the same growing tail. Separately measure selective queries on a pinned Column generation during adjacent 255-row checkpoints and during an indexed 65,536-row bulk publication. A p99 increase of 15% or more misses the target. The last trial consumes generated input in another store. |
| What survives interruption? | A test-only write wrapper stops a process partway through a group or during overlapping WAL and checkpoint writes. SIGKILL, reap, verify the prefix and retry with a release server. The two-second target covers kill through the first new durable reply, including test marker cleanup. Detection and operator response are excluded. |

Scheduled latency starts at the original arrival time. Late sends retain
their original slots. Raw timestamps support replay of nearest-rank
percentiles and noncumulative histogram buckets, whose numeric keys are
inclusive upper bounds in nanoseconds. The last bucket is overflow.
The driver and TCP server use separate Linux CPUs where available.
The driver prefers three distinct reported cores. With two physical
cores it prefers a sibling of the driver for background processes.
The receipt records available CPUs, sibling sets and the placement plan.
For every sustained, timing and cap trial the harness reads each live
server and driver thread's Linux CPU mask after connecting and before
timing. Replay checks these masks against the plan. No background export
runs during the 16, 32 or 64 peer write trials. Pinning cannot reserve a
physical core against other host workloads.
When cores are shared, contention can delay scheduled sends.
The separate historical Row pipe trial uses ordinary host scheduling.
No shared-host result establishes a production latency guarantee.

After the 64-client run a separate query trial streams the actual version
history into an indexed PAX segment. A pinned Column snapshot serves a
query every 5 ms while the archive runs, followed by the same number of
queries without publication. The verifier derives the segment SHA-256
from the assigned sequence of every key and version, and compares a full
reopen with an independent sum. The loader uses batch 1 in an empty store.
This trial includes replay and transposition. It keeps all historical rows.

A 10.24-second offered window measures one bounded history. It cannot
establish long-running stability, same-key contention or linear scaling.
The current store cannot sustain updates across unlimited generations.
A complete rotation test needs immutable page retirement, retained retry
identities, recovery during a generation switch and a common visibility
rule for hot and cold rows. The benchmark keeps the WAL intact and reports
each bounded epoch separately in the raw receipt.

## Commit costs and background work

The CVM1 control writer drains ready requests and publishes at the end of
the readiness turn. It has no linger timer. Separate builds limit each
group to 8 or 16 requests and compare against the regular 64-request cap.
A full subgroup publishes immediately. Replies can still wait for the
rest of that turn. Smaller groups can increase sync work per request.

After successful publication, Hybrid attempts one nonblocking write per
ready peer in the same turn. Short writes retain the cursor and use
writable events to deliver the remainder. The deferred control waits for
a writable event before the first send. Each socket still needs its own
send. A Linux test wrapper forces EAGAIN and three-byte sends, records
which cases actually ran and checks that retries produce exact replies.

CBU1 staging validates the received slice, copies a complete frame into
the preallocated WAL group, assigns its sequence and saves an independent
latest-key copy. The latter supports exact retries after the group buffer
is reused. This path still copies payload bytes.

The timing probe records complete request receipt through staging as
`queue_wait_ns`, then reports preparation, WAL writes, WAL sync and
publication separately. Publication includes manifest replacement and
directory sync. Nested measurements isolate per-request staging, the
batch digest within preparation and manifest replacement within publication.
The commit distribution uses one sum per durable group from preparation
through directory sync. The 1 ms goal applies to that median. Compare
client p50 against 1.5 ms using the uninstrumented control. Socket backlog and reply delivery are outside the probe.
Compare the instrumented build with its paired release control before
interpreting the split. Percentiles use requests for queueing and commits
for shared work. Shares weight shared work by group size.

The history trial repeats the same prefix five times in fresh destinations.
First both pipeline processes share the TCP server CPU. Then they move
to the worker CPU. The next two runs introduce 32-row WAL reads and
32-row transposition in turn. The final run uses the paced exporter.
All five stores must match byte for byte. The order is fixed, so cache
and host conditions can differ between trials.

The experimental pipeline uses separate OS processes with a bounded pipe.
At 1,500 columns the sliced loader stages 384,000 input bytes and retains
one 3,072,000-byte output page. Both passes of the paced exporter charge
a common 256 MiB/s logical WAL budget with no catch-up bursts. This limits
input admission. It does not cap physical writes or schedule individual
device operations. The separate checkpoint comparison spaces launches by
at least 40 ms and reports missed slots, overlap and completed work.
Neither experiment retires live versions or switches foreground snapshots.

## TCP cadence and journal trials

The Linux chunk receipt adds 54 short trials. Clients keep TCP_NODELAY
enabled. Two test executables wrap accept4, check the inherited default
and read back the chosen setting on every accepted socket. A third arm
runs the release writer. Compare the two wrapped builds at the same
peer count and spacing to isolate the option. Each pair uses opposite
orders. The protocol and release runtime remain unchanged.

Inter-arrival spacing determines offered load. It does not impose a
latency floor. The driver records the scheduled time, first successful
send attempt and complete reply separately. It waits for readiness or the
next deadline. The server asks for at most 30 seconds in its readiness
loop. Neither loop sleeps for 10 ms after every request. A reply observed
just after a subsequent send may also reflect driver scheduling.

The isolated CBJ1 experiment creates a new JOURNAL and syncs its directory
entry once before timing. A little-endian group holds a 24-byte header,
1–64 assigned CBU1 records and a 16-byte footer. The header stores CBJ1,
CRC32C over the next two u64 fields, first sequence and count. The footer
stores END1, CRC32C over the header and records, and the final sequence.
The read-only scanner checks sequence continuity, versions per key and a
65,536-record ceiling. It reports incomplete trailing bytes and refuses
invalid complete groups. It never repairs or truncates the file.

The trial feeds sixteen groups of 32 records. Both modes seal and sync
each group. One also replaces and syncs a 64-byte marker before replying.
This marker is a timing control. The scanner deliberately ignores it.
Each receipt checks the exact file hashes and recovery output against
independently generated records. A separate paired trial compares the
existing FNV-1a digest and portable CRC32C on the same payloads. SHA-256
protects evidence integrity separately.

The CBJ2 experiment retains the 24-byte header structure with CBJ2 magic
and the CRC32C over first sequence and count. The 20-byte footer holds
END2, seed-zero XXH64 over the header and records, and the final sequence.
Each reader accepts exactly one version. A complete foreign header fails
even if the remaining group is incomplete. Group overhead is 40 bytes for
CBJ1 and 44 bytes for CBJ2. The receipt measures both formats with and
without a marker, then reverses the order.

Linux test builds also stop inside a partial second append before SIGKILL
or inject EIO at its sync. Each test checks the first acknowledgement,
absence of a second, exact bytes and scanner output in both marker modes.
After EIO a complete second group can remain visible in the page cache.
These eight combinations are separate from the event-trace fault total.

## Persistent CBJ2 writer

The default bounded [CBJ2 update service](../engine/hybrid/updates.crk) accepts CBU1
updates from up to 64 peers. Use a dedicated empty store. Both writers take
the same VERSIONS.WRITER lock and refuse the other format. There is no
migration. After a crash, confirm the writer has exited before removing
a stale lock. Keep offline tools out of the active store.

On open, the writer validates and replays complete groups, rebuilds the
latest values, then syncs the journal and directory. Each new group needs
one journal sync before replies. An uncertain append closes the session.
A complete group may survive a lost reply. Retry the identical latest
version to recover its sequence. Torn or corrupt tails prevent startup.
There is no automatic repair. Loss of an entire final group can leave a
valid shorter file. The first offline rotation preserves checkpoint ancestry. A separate
durable high watermark for the active tail remains open.

The optional [journal_data](../engine/hybrid/journal_data.crk) build
uses Crank's `fs.sync_data` after appending a nonempty group to an
established journal. On Linux this requests `fdatasync`, covering the
file contents and metadata needed to retrieve them. A reported lack
of support falls back to full `fs.sync`. An actual error stops the
writer before any group reply. Both entry points perform a full file
and directory sync on open, including after an uncertain append. The
default writer keeps full file sync on each append. The journal bytes,
retry rules, rotation and directory barriers are unchanged.

[Linux checks](../benchmarks/test_journal_data.py) trace both writers,
rebuild the groups observed with 64 clients, and exercise interrupted
calls, unsupported operations, sync failures and exact retries. This
experiment establishes call ordering and recovery in those tests.
The ordinary CBJ2 throughput receipts still use full sync.

The [hosted sync control](../benchmarks/cbj2_rates.py) compares native
release binaries in full, data, data, full order. Each fresh store
receives 64 setup inserts and 512 measured updates on one persistent
connection. Waiting for each ACK before sending the next frame fixes
commit order and group size. The four journal files must match the
independently reconstructed SHA-256 before and after the opposite
writer reopens each file and retries the latest version of every key.
An offline scan must also recover every group without trailing bytes.

The receipt records both executable hashes, CPU masks, raw round-trip
times and repeated percentile summaries. Each sample begins immediately
before sending the frame and ends after reading its ACK. Timing includes
networking, scheduling and storage. This closed-loop trial measures the
two release policies at one outstanding request. Use the scheduled
64-peer trials for queueing and batch size under load. Only the separate
instrumented tests trace individual barrier calls.

The paired chunk trial uses fresh stores and 4,096 scheduled updates per
run in CVM1, CBJ2, CBJ2, CVM1 order. Verify all 64 latest retries after
restart and compare reconstructed file hashes. These short trials exclude
restart and do not estimate sustained capacity.

The full chunk trial schedules 1,024 waves of 64 updates on one CBJ2 writer.
It tests capacity and exact retries before and after restart, then runs the
[offline checkpoint](hybrid.md#cbj2-checkpoint-and-rotation) in that store.
Replay independently rebuilds each journal group, the PAX bytes, all column
checksums and the successor journal. Rotation timing includes command startup
and excludes the earlier write window. The next update must receive LSN
65,537. Both before that update and after a further restart, all 64 latest
retries must return their original assigned sequences and the current high
watermark. After restart, the sealed and successor CBI1 exports must match
the complete sequence of scheduled updates in commit order. The smoke trial uses 1,280 writes and checks the same transition.

## Sustained write stalls

A second 64-peer CVM1 run captures Linux monotonic timestamps around
fsync and epoll_wait. The [wrapper](../benchmarks/stall_trace.c) reserves
20 MiB of virtual trace space outside the tracked heap and adds system
calls. Use the plain build for release measurements. Replay checks the
event digest and startup sequence, then one WAL, one manifest and two
directory syncs per published group.

The receipt aligns each reply gap over 100 ms with full syscall durations,
clipped sync overlap and process context switch deltas between observed
samples. A long gap between epoll returns includes processing outside
epoll. Zero wake gap can mean fewer than two returns. Switches alone
cannot identify CPU steal. A scheduled request can wait in the client,
socket buffers or server. Submitted means the final byte reached the
local TCP stack.

In the [earlier dev run](https://github.com/CristianNichifor/crankbase/actions/runs/53034932628),
12,480 scheduled requests awaited replies immediately before the 405 ms
gap ended. Of these, 9,536 had been submitted. The final wave brought
outstanding requests to 10,082. Queues can persist across many reply
gaps. This run lacked syscall instrumentation.

## Bounded peer admission

The admission and pressure experiments retain CVM1 stores. Their peer
counts and latency results apply only to those specific executables.

The optional [pressure writer](../engine/hybrid/pressure.crk) returns
Busy (0, 0) before staging when frame assembly exceeds 15 ms from first
observed readiness. A publication longer than 15 ms triggers a 15 ms
cooldown for new admissions. Retry the identical version after backoff.
Staged requests still await publication. This policy includes delays
between fragments, excludes unseen socket queue time and cannot interrupt
a blocking sync. It gives no end-to-end latency guarantee.

The optional [admission writer](../engine/hybrid/admission.crk) accepts up
to 4,096 loopback peers. The standard writers retain their 64-peer limit.
The larger service multiplexes 64 input slots across peers. Each slot
holds one 12,020-byte CBU1 frame. A shared discard buffer adds one more
frame, for 781,300 input bytes total. Per-peer state includes a header
and a 16-byte outbound reply. The writer also retains its WAL assembly
and latest-key buffers. The socket count and active request capacity are
different limits.

When no slot is free at the first fragment, the server validates the
header and drains one fixed-size frame into discard space. A valid header
earns the pair (0, 0) for temporary Busy. The request never reaches the
writer. The same peer can retry the same version with bounded backoff.
A retry may refer to a previously committed request. A full history has a
separate reply with zero sequence and a nonzero high watermark. Invalid
headers close that peer. The transport drops stalled and idle peers after
30 seconds and never renews a partial input's deadline on each fragment.
This cannot interrupt a blocking sync or bound a query's execution time.
A Busy reply can wait for an in-progress publication.

The Linux admission trial configures TCP_NODELAY and SO_KEEPALIVE on
the granted listener. A test-only accept wrapper checks inheritance on
every peer. It does not set the options. Other launchers need their own
verification. The default pinned runtime and ordinary writer trials keep
their existing settings. Each socket is written separately. The comparison
starts a fresh process for each limit of 256, 1,024 and 4,096 connections.
It checks all sockets before and after 64 fragmented frames occupy the
pool. Every remaining peer attempts the same update sequentially during
saturation. The final sweep checks every original socket and exactly one
new committed version. This measures open connections and bounded refusal,
not thousands of simultaneous commits. CI reports the process high water
against 6 and 8 MiB. Kernel socket buffers and driver memory are separate.
The chunk run needs a hard file descriptor limit of at least 4,160.
The driver temporarily raises a lower soft limit and then restores it.

### Online intake experiment

The separate `intake16.crk`, `intake32.crk` and `intake64.crk` writers
use the [online CBJ2 store](hybrid.md#online-cbj2-generations). All allow
64 loopback sockets. They reserve 16, 32 or 64 input frames, respectively
192,320, 384,640 or 769,280 bytes. Each has one additional 12,020-byte
discard frame. The WAL batch, latest versions, live response, peer state
and kernel queues are separate costs.

One reservation covers one CBU1 or CBL1 request from first readable event
through publication. Fragments can consume the entire pool. When a new
event arrives, the writer releases expired reservations and drains the
remaining refused bytes to preserve framing. It refuses unsubmitted work
older than 10 ms and applies 10 ms of backpressure after a slow publishing
turn. An admitted write always waits for its durability barrier. A blocked
writer cannot send Busy during a sync. This age budget excludes time in
the socket before the first event and provides no wall-clock latency bound.

For CBU1, Busy is the little-endian u64 pair `(2^64 - 1, high_lsn)`.
A zero sequence still means storage capacity exhausted. For CBL1, Busy
remains `(65, high_lsn)` without a body. Retry the identical request after
backoff and keep each key's updates in order. Other entry points preserve
their own response conventions.

## Checksum comparison

The checksum trial uses eight distinct 384,640-byte inputs and rotates
four implementations through each timing position twice. FNV-1a 64 is
the CVM1 control digest. Portable slicing-by-eight CRC32C runs
both with a fresh 8 KiB table and with a borrowed table initialized once
before timing. Seed-zero XXH64 processes four 64-bit lanes per stripe.
The reference implementation checks every result. Neither checksum speed
nor hash width alone establishes the right integrity policy. The versioned journal
trial includes both CRC32C and XXH64.

## Tenant routing and idle memory

The separate [CBT1 server](../engine/hybrid/tenants.crk) is a read-only
fixture for trusted loopback clients. It has no authentication. A numeric
tenant ID selects a directory and does not authorize access. Keep the
fixture root separate from user data. The service accepts up to eight
peers. Its memory test uses one connection throughout.

Each request contains CBT1, a little-endian u16 tenant ID from 1 through
1,024 and a little-endian u16 column from 0 through 1,499. The server
constructs the directory name from the validated ID. It checks a
one-row manifest, the committed WAL prefix, the checkpoint and a fixture
owner tag in the first cell. It closes the store handles on each call.
A failed check closes that peer. The five little-endian u64 reply words
report ID, column, value, number of pinned manifests and occupied bytes.
Each first successful read pins the exact manifest. A change to a pinned
manifest requires restarting this experiment.

The router reserves 65,536 bytes for 1,024 manifests and a single
24,108-byte workspace for the WAL row and checkpoint. The benchmark
constructs distinct fixtures outside the server, samples before any
visits, visits the first column in ascending order and reads the last
column in reverse. Each sample follows 50 ms without a pending query.
Replay verifies all responses, pinned occupancy and a constant descriptor
count. Linux status and smaps_rollup use different accounting methods.
Report the observations directly. Dividing RSS by tenant count cannot
establish an incremental cost, especially with a preallocated table.

### Optional CBT2 read admission

The [guarded listener](../engine/hybrid/tenants_guarded.crk) is a
separate trusted loopback experiment. It shares the single-row fixture,
manifest pins, eight peer slots and read workspace with the CBT1
implementation. It also reserves one quota record per possible route.
The native layout uses 48 bytes per record, 49,152 bytes for 1,024
routes. CBT1 occupancy measurements apply only to CBT1. Neither listener
authenticates clients. Anyone who can reach CBT2 can submit any route
and generation and consume its budget. Do not expose either listener
to untrusted clients or offer CBT1 as a fallback for guarded stores.

A trusted host publishes a [rule](../engine/hybrid/tenant_rule.crk)
by atomically replacing ROUTE.1 through ROUTE.1024 beside the tenant
directories. Each file contains seven little-endian u64 words in order.

| Word | Meaning |
| --- | --- |
| 0 | Magic 0x31525443 (CTR1) |
| 1 | Tenant ID matching the file name |
| 2 | Nonzero policy generation |
| 3 and 4 | Allowed columns in the half-open interval [first, limit), with 0 ≤ first ≤ limit ≤ 1,500 |
| 5 | Maximum admitted store reads in this generation. Zero revokes access |
| 6 | FNV-1a 64 checksum of the preceding 48 bytes for accidental corruption detection |

Send a 16-byte request containing CBT2, little-endian u16 tenant ID,
u16 column and u64 expected policy generation. Invalid magic, ID or
column closes the connection. The five little-endian u64 reply words
give status, requested ID, column, requested generation and value.
Only status 0 carries a value. Other responses zero that word and
keep the connection open. No reply includes global occupancy.

| Status | Meaning | Retry |
| --- | --- | --- |
| 0 | Read succeeded | A repeated request spends another permit |
| 1 | Denied, stale or invalid policy | Obtain the current allowed generation from the host |
| 2 | Budget exhausted | Wait for a higher policy generation |
| 3 | Store unavailable or validation failed | Fix the store before retrying |

All peers share one budget per route, including reconnects. A request
must pass the policy check before opening the tenant directory. Each
admission spends one permit even if storage fails or the client leaves.
A blocked or partial socket send resumes the same reply without a second
charge. After storage validation the listener rechecks the policy before
pinning a manifest and constructing the reply. A reply already past this
check can finish after revocation.

Missing or damaged rules, generation rollback and different rules at
the same generation block the route until the listener sees a valid
higher generation. Quota renewal cannot replace a pinned manifest.
Restart clears both budgets and remembered generations. This is a
process-local I/O guard. It cannot enforce durable billing, prevent
exhaustion of peer slots or limit policy-file reads.

[Native checks](../benchmarks/test_tenants_guarded.py) exercise
fragmented requests, shared quotas, malformed rules, swapped stores,
same-connection retries and independent routes. [Linux test gates](../benchmarks/tenant_gate.c)
fail on forbidden store opens, pause a checkpoint read during policy
replacement and force a blocked send followed by a short write.

## Paired client and server latency

A single driver schedules waves on 16, 32 and 64 persistent sockets.
The 10 ms interval is the offered cadence. Each client measurement starts
at its scheduled arrival, so queueing delays remain visible. Each release
run has a separate Linux probe on a fresh CBJ2 store. The probe timestamps
successful socket operations and journal syncs with the monotonic clock.
Its fixed trace and socket scratch space sit outside the Crank heap.
Reported CPU masks and sibling sets describe the placement available
inside the runner. Affinity cannot reserve a CPU from other workloads.

Server time spans the first successful receive return through the last
successful reply send return. It includes frame assembly and publication.
Time in a socket before that first read belongs to the send-to-read
interval. The ACK interval begins at the final send call and overlaps the
server interval. The receipt counts one sync per durable group and matches
trace identities to client replies. Compare distributions separately.

## Online rotation trial

The chunk profile uses the [online writer](hybrid.md#online-cbj2-generations)
in a distinct store. Keep all sockets connected for two independently
scheduled windows of 65,536 writes. Hold a reader at the first boundary,
start a separate exporter on the worker CPU and schedule the second
window. Sample exporter liveness at reply counts. These observations
cannot establish continuous CPU or I/O activity. The two switch samples
include creating and syncing the successor and publishing the active
pointer after the preceding group has synced. They exclude PAX export.

Verify the old and new sealed snapshots, write LSN 131,073, finish export,
then reopen after journal reclamation and retry all 64 latest versions.
The verifier reconstructs the indexed segment bytes from the schedule,
checks group lengths and captured seals against both manifests and the
active pointer, and checks the remaining journal and retry bytes. Two
switches on one runner do not establish a tail latency guarantee.

Keep the first journal pinned through the second publication. Verify
that the second journal disappears and compare the live response at
131,073 before and after restart, including its 63 unchanged keys.

For the interference diagnostic, link the same immutable first journal
into eleven fresh stores. Warm each instrumented writer with the same
retry and schedule 65,536 new updates. At each client count run a fresh
writer-only control first. The other writers each run alongside one
exporter. Keep the ten-millisecond wave interval at all three counts.

| TCP clients | Offered writes/s | Waves | Nominal window | Policies after the control |
| ---: | ---: | ---: | ---: | --- |
| 64 | 6,400 | 1,024 | 10.24 s | Six rotated policies |
| 16 | 1,600 | 4,096 | 40.96 s | Paced with 1 MiB syncs |
| 32 | 3,200 | 2,048 | 20.48 s | Paced with 1 MiB syncs |

Nominal duration is wave count times period. The last wave falls one
period before the end. Drain time extends the measured window when
replies lag. Slot `i` targets key `i % 64` on socket `i % clients`. With
16 clients each socket cycles over four keys. With 32 it alternates
between two. All trials therefore touch the same keys in the same version
order per key. Longer windows give the exporter more time to finish during
writes, though only the measured interval establishes overlap.

Rotate the six policies to the left by `(GITHUB_RUN_NUMBER - 1) % 6`. The
initial order is unpaced, paced, then paced with 1, 2, 4 and 8 MiB syncs.
All paced variants use the same 96 MiB/s payload budget. The 750 MiB
payload has 749, 374, 187 and 93 intermediate syncs respectively. The
verifier checks each offset excluding the 80-byte header. The mandatory
final file sync covers the last 1, 2, 2 or 6 MiB without an extra sync
when the payload ends exactly on an interval boundary.

Record the workflow number, using 1 locally when absent. Reruns of a
workflow number retain the order. The verifier checks that order and
the actual writer trace lifetimes.

Reconstruct the first journal from its original ACK order and seals.
Require its SHA-256 to match the captured input and each control's
retained first journal after restart. Each export must reproduce the
same checkpoint files. Reconstruct each successor from its own ACKs and
captured seals. After each trial restart an uninstrumented writer, retry
the latest version of all 64 keys, check the exact original sequences and
high LSN 131,072 and compare the live view with the reply history. Verify
the resulting files contain no additional writes. Replay older receipts
from the engine revision recorded in that receipt.

Compare scheduled client p99 over each full foreground trial to the
writer-only p99 at that client count. Report the change and test two
targets using integer nanoseconds before rounding for display. The first
requires p99 below 15 ms. The second requires p99 below 115% of the
control. A miss remains visible and does not invalidate a correct trace.
These observations include driver delay. The control always runs first,
and the exporter may finish before or after the final reply. Check the
reported overlap before interpreting a change. One window cannot establish
a sustainable export rate or latency guarantee.

The Linux diagnostic binaries wrap successful writes and syncs, storing
timestamps outside the Crank heap. Their RSS includes touched trace pages.
The report separates journal, switch and export calls. It bounds overlap
when short writes share one trace entry. A long gap between replies can
include client scheduling, blocked storage and other work. One ordered
series cannot distinguish those causes or eliminate cache and host effects.

### Export barrier progress

The verifier derives the backlog from each raw request schedule. A request
is due at its scheduled time and submitted when the driver has handed the
entire frame to TCP. Both intervals end when the full reply arrives. At
equal timestamps the peaks count simultaneous arrivals and completions
together. Each export file sync reports the state immediately before entry
and return, counting replies in the half-open interval between them.
The report distinguishes the segment, index and manifest barriers after
checking their order and file lengths. Directory syncs remain part of the
aggregate export sync table.

For example, the [merged control](https://github.com/CristianNichifor/crankbase/actions/runs/53057526523)
recorded 19,327 due requests awaiting replies at the end of the unpaced
segment sync. Only 9,407 had been fully submitted. A server admission
limit alone cannot directly bound the number awaiting submission.

## Busy retries during injected journal stalls

The Linux chunk profile pairs intake caps of 16, 32 and 64 with synthetic
5, 50 and 500 ms delays. Each run opens a fresh store and 64 TCP peers.
A linker wrapper sleeps just before the first nonempty journal sync.
The writer cannot send even a Busy reply while blocked inside that call.
The wrapper reports monotonic timestamps before the delay, at sync entry
and at successful completion, together with the growing journal length.

Four waves of 64 logical updates arrive 10 ms apart. Each peer owns one
key. The next version waits for the prior version's ACK. Each Busy reply
retries the same bytes after deterministic jitter from 0.5 to under 16 ms.
A 128-attempt ceiling and a 15-second drain deadline fail the run on
exhaustion. Latency starts at the original scheduled arrival. Goodput
excludes retries and includes drain time. The cap bounds reservations in
the writer. It cannot bound the backlog of scheduled work in the client.

Replay checks every reply, retry delay and assigned sequence against the
traced sync groups. An independent encoder rebuilds the complete journal,
including checksums, and the initial ACTIVE pointer. Outside the timed
window a final update to key zero loses its ACK through a send-side
disconnect. Restart the unwrapped writer and repeat that exact operation.
Verify the original sequence, all 64 recovered values and unchanged file
hashes. This tests a lost reply and orderly restart. Separate fault tests
cover writer crashes.
