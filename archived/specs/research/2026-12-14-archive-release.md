# Local archive production verification

On December 14 UTC the operator deployed archive release `78151bc` from
main. The [earlier reconstruction](2026-12-13-drive-reconstruction.md#encrypted-checkpoint-from-the-permanent-service)
verified the data from encrypted Drive originals and a derived index
checkpoint. The production installation reused the consolidated index,
preserving its posting locations. The registry platform remained on its
existing release. The dashboard changed only its external archive adapter
and private command routes.

## Data and recovery

The controller wrote the pre-change configuration to encrypted Drive and
read it back byte for byte. The permanent guest received only the verified
library and search state. A writer lock and SQLite checkpoint protected
the transfer. No disposable machine was enrolled in backup. The previous
reader, index and historical offline catalogs were preserved.

The guest boot ID changed during verification. Both filesystem UUIDs
matched, systemd was running and SQLite integrity passed. The full
[offline audit](../../backup/restore_drive.py) recomputed the manifest
and searchable path and digest comparison, checked the links and hashed
the objects. Counts and both digests matched the verified cut.

| Production measurement | Result |
| --- | ---: |
| Observations | 65,783 |
| Paths | 21,538 |
| Distinct path and digest pairs | 24,412 |
| Objects including original prompt sources | 22,092 |
| Indexed paths | 6,565 |
| Providers in the retained history | 13 |
| Data volume used / available | 15.2 / 34.0 GiB |
| Index volume used / available | 11.6 / 42.5 GiB |

The data filesystem uses a preallocated 51 GiB backing file with discard
disabled. The guest root retained about 8.6 GiB free with the previous
index. The separate 56 GiB index volume fits the existing reservation.
Monitor the root, both compressed volumes and their backing stores
separately. The rehearsal used up to 28.4 GiB of additional data space.
One release cannot establish the long-term growth rate.

## Serving and delivery

The operator verified a pinned download on the original dashboard route
before switching. The new dashboard and operator both returned 1,008
matches for the same query and agreed on the first three paths and pins.
The previous broader selection returned 1,633 matches. The history audit
verified that selection changes preserved the underlying files.
The restricted reader opened the ranked filename and verified its digest.
All six [client tests](../../backup/qualify_archive_client.py) passed in
production. They checked ten searchable providers, including eight
outside the first page, plus pagination, citations, rejected pins, an
unindexed sidecar, native roles and tied observations.

The existing daily Backrest plan and enrolled producers remained in
place. The new receiver acknowledged the same four receipts as the
previous reader. Its health report matched the committed snapshot.
The installed delivery service and freshness check succeeded with their
permanent credentials. The controller serializes repository-intensive
jobs. The reader remains available while a checkpoint runs.

During the checkpoint, three simultaneous clients each ran three searches
and downloaded the first result by pin. All nine downloads matched their
hashes. Search took a median 676 ms and reading the file took a median
669 ms, including SSH startup. The sample measures these queries during
readback. Cold start and sustained throughput remain open.

The last applied receipt was from December 13 at 22:00 UTC. The current
classification report counted eight unclassified inputs on the native
Mac source, three on the other native source and none on the BB source.
The [plan](../plans/0013-local-agent-archive.md#production-follow-up)
keeps the next new receipt, growth and incident checks open.

## Recurring jobs and rollback

The controller runs delivery every 15 minutes, checks freshness hourly
and schedules a verified index checkpoint at local midnight. All three
timers were enabled. At cutover an immediate run of the checkpoint
service saved a new generation and verified all 20 members from Drive.
The generation still matched the live writer after readback. Upload and
verification together took 45 minutes 42 seconds. The earlier independent
restore used a different checkpoint at the same receipt boundary.

The controller initially spent time reclaiming memory under a 208 MiB
soft limit. The installed service uses a 320 MiB ceiling without that
soft threshold. Future runs have a dedicated cache and disk-backed
temporary directory. Backrest stayed active and the controller recorded
no new out-of-memory kills during cutover.

After readback the scheduled delivery finished, the queued freshness
probe passed and a second delivery completed without a new receipt.
The controller verified a byte-for-byte readback of the installed
configuration from encrypted Drive. The private registry records both
configuration snapshots and the recovery instructions. The previous
reader remains available for rollback. Restore both sides together
with only one receipt writer active.

## Staging retirement

After verifying production, the operator released both remaining archive
leases. Neither guest configuration nor its boot and cloud-init volumes
remained on the hypervisors. The registry records were retired. The
operator removed the temporary keys, review commands and redundant
deployment key copies. A fresh production query still returned a ranked
file with a matching digest. The dashboard read the file by pin and
agreed with the operator on the first three results.
