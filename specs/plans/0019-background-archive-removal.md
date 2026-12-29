# Background archive removal

[Guided removal](0018-session-lineage-and-guided-removal.md) originally held
the operator, delivery and capture locks during a full encrypted history scan.
A dirty baseline could invalidate hours of work.

The [controller](../../backup/README.md#how-the-archive-steps-behave) returns
after the receiver has removed the approved observations and the controller
has installed the exclusions and queued the work. A single worker checks the
latest capture first, reuses verified scans and rewrites each shared backup
once per batch. The complete flag still requires verification of the backups
and every other place in the review.

## Verification

Run [the batch drill](../../backup/qualify_thread_purge.py) with
`--part batch SUBSET CODEX` on a disposable guest. Use real archive rows
for two reviewed threads with two shared captures, a surviving thread, native
files and an older layout. The drill rejects mismatched approvals and a second
worker, acquires both writer locks during discovery, interrupts a replacement
and restores the surviving library from the encrypted repository alone.

On the disposable guest, two approvals shared two rewrites. The worker checked
one of six snapshots in 4.21 seconds. The drill restored five files in one batch,
reused 15 scan results after interruption and verified all 11 surviving
observations. The full drill took 81 seconds.

## Production

Release `947cdd1` went live on December 28, 2026 for the Mac case tool,
history controller and scheduled checkpoint index. The existing receiver
protocol, delivery writer and capture hooks stayed in place. The operator
read a case while a separate review ran. The controller verified the
repository identity and receiver connection. The timer skipped its first
run while the previous release still held the locks. The disposable guest,
its disks, credentials and registry record were retired.

## Open

Verify the first scheduled checkpoint index and queued cleanup at full scale.
Measure production-scale cold and warm scan time separately. The small
repository verifies correctness and request counts. It cannot predict remote
throughput or how much data the first unindexed pass must read.
