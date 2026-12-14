# Reconstructing the local agent archive from Drive

## Ownership and scope

The production Backrest plan already collects daily from the three
enrolled sources. The controller checks freshness hourly and checks
for verified receipts every 15 minutes. Live service checks confirmed
successful executions. Keep those jobs and the encrypted originals.
The local writer needs only a restricted delivery route. It has no
Drive or producer credentials. This supersedes the direct writer
experiments as the preferred production design.

The [recovery procedure](../../backup/README.md#drive-backed-delivery-and-reconstruction)
starts from a derived checkpoint and the original Drive snapshots.
The checkpoint includes the index, locator, mapping and acknowledged
receipts. Original source files, prompt aggregates and inputs with no
known session mapping remain in Drive. The receiver materializes the
mapped files and prompt aggregates and retains historical pins locally.
Protect the earlier Drive chain and the checkpoint. A current-only
export would omit history.

## Storage and consolidation

The production search guest and the reserved offline volume each have
112 GiB of provisioned disk. They are separate. The first had about
63 GiB free with the existing search installation. The second had
about 42 GiB usable with prior work retained. The offline inspection
read the filesystem header without mounting or writing it.

The test used transparent Btrfs compression in the disposable review
guest. File extents for the working objects, current manifest, locator,
reference catalog and active indexes used 27,618,144,422 bytes (25.7 GiB).
Objects accounted for 14,956,117,922 bytes. These measurements exclude
the previous uncompressed index copy, unrelated trials and filesystem
metadata. Physical disk usage on a different filesystem can differ.

A private copy of the existing base and one segment ran the normal
automatic maintenance path under concurrent searches. Duration was
3,284 seconds. Xapian checked the replacement. The writer removed 9,626
obsolete locations. All 6,162 selected locations and 6,441 path and pin
pairs survived. Four query totals matched before and after the switch.
Packed index files occupied 11,650,011,273 compressed bytes.

The largest sampled temporary growth was 39,722,950,656 bytes (37.0 GiB).
The disposable filesystem was extended by 2 GiB inside the guest's
existing disk during compaction. The calculation adjusts for that change.
Child processes reported 242,056,832 output blocks of 512 bytes and peak
resident memory of about 820 MiB. Logical writes are distinct from
physical writes on the host.

One diagnostic process exhausted its 1,024-descriptor limit after
repeatedly exhausting Recoll result iterators. Closing queries and
connections and running garbage collection did not release all the
descriptors. Raising that test process's limit allowed its maintenance
work to finish. The search sampler resumed in separate processes, as
used by the normal operator route. There was a gap in sampling. Each
of 232 successful probes found 930 matches. Median elapsed time was
0.25 seconds and the 95th percentile was 0.37 seconds. Do not truncate
queries to Recoll's estimated count. One two-word search estimated
4,315 results and actually yielded 16,690 before filtering.

The combined working set and sampled peak already approach 63 GiB.
Allow additional room for incoming receipts, temporary copies, metadata,
growth and the reserve. Reusing an existing allocation requires a
separate verified migration of its present contents or a measured
alternative. Neither existing disk was changed in these tests.

## Controller limits

The first concurrent recovery reads exhausted controller memory. Its
default temporary directory was memory-backed and advertised more space
than the container had. The recovery sessions and a user manager were
killed. Backrest remained active without a restart. The recurring backup
status report already flagged an overdue unrelated host. Subsequent
delivery and freshness checks succeeded. Recovery now rejects memory-backed
scratch, uses disk-backed batches and verifies each object before linking it.
The retry used a single stream with its own memory budget.

## Placement within the current allocation

A second live check found 72 GiB available inside the archive's existing
128 GiB ZFS reservation. This is pool headroom, distinct from the space
inside its existing ext4 volume. Do not add the two figures. The thin
storage pool also reports unused blocks, but its existing virtual
allocations already exceed its physical capacity. Do not count those
blocks as a new permanent reservation.

The first placement to qualify is a separate compressed filesystem for
`work/config` within the existing archive reservation. Keep the primary
index, segments and maintenance directories together for atomic exchange.
Keep the object store, tree, transfer scratch and locator on the existing
search guest disk. Both sides must be present before starting the
writer. Check both reserves independently. The existing guest can keep
the earlier reader for rollback. The previous archive volume and both
of its historical catalogs must remain intact. Check the old volume's
growth budget, exact mount identities, recovery and maintenance headroom
before allocating a sibling volume. No permanent allocation was made.

A subset replay with a separate filesystem mounted at `work/config`
passed replacement, repacking, deferral, automatic consolidation and
interrupted exchange recovery. Each run used a separate process so
Recoll released the filesystem before unmount. The first harness tried
unmounting before process exit and reported busy mounts. Cleanup after
exit succeeded. A full-size replay on that permanent layout is still due.

## Original checkpoint

The encrypted original checkpoint was 35,798,159,360 bytes. Its trusted
whole-file digest and all 15 member digests matched. Its locator had
57,107 observations. The live search service had added 88 mappings for
those snapshots after checkpoint creation, covering 84 Codex sidecars
and four Goose logs. A read-only comparison produced a private manifest
bound to that specific checkpoint. Reapplying it was idempotent. The
manifest contributes paths and pins, never payloads. A loss of that
manifest and the live locator would leave an old checkpoint incomplete.
Keep it with trusted recovery configuration until a verified encrypted
checkpoint from a permanent source includes the repaired locator.

The original object pass used 29 batches in about 18 minutes. The
additional originals also came from Drive. Full publication verified
57,195 observations, 19,849 logical paths, 19,971 path and digest pairs
and 17,774 distinct objects. Four restricted-reader tests passed. This
stage is a baseline before replaying newer daily receipts.

## Replaying verified daily receipts

The recovery VM reopened the packed index with all 16,126 historical
search entries. The first newer receipt was interrupted after local
publication and before the search switch. The service reported pending
and lag, withheld the acknowledgment and served all prior search hits.
Four restricted queries returned files with matching pins during the
interruption. The first harness shared a buffered stream offset across
a fork and failed on reread. After opening the spool separately in the
child, the interruption, retry and duplicate delivery passed. A repeat
left the acknowledgment unchanged. A production dashboard search and
verified encrypted file read confirmed the fallback was still available.

The next two updates used the restricted SSH receiver. The sender used
a task-scoped operator transport to read from the actual repository.
The existing production service continued on its original route.

| Receipt | Search files | Added locations | Repacked locations | Addition time |
| --- | ---: | ---: | ---: | ---: |
| December 10 | 6,278 | 960 | 0 | 55 s |
| December 11 | 6,323 | 472 | 939 | 221 s |
| December 12 | 6,441 | 167 | 1,364 | 290 s |

Times cover Recoll input work. End-to-end catch-up, including Drive
transfer and the forced interruption, took 97 minutes on the successful
run. The first update replaced the earlier broad search selection with
the current main-stream rules. It preserved all historical observations.
The last update repacked 2.92 GB alongside 1.88 GB of additions.

The recovered and existing reviews had identical digests of the ordered
65,125 observation tuples (path, content hash, length, snapshot and
source member) and all 6,441 searchable paths and pins. There were
21,037 paths, 23,845 path and digest pairs and 21,547 objects including
the prompt aggregate. All 6,162 required posting locations were present.
All search filenames linked to the expected objects, including two
historical versions. The independent audit saw 13 providers and all
705 required streams. Four restricted-reader tests passed. Searches for
`allocator`, `YouTube` and `home lab` returned 930, 2,061 and 3,238
matches respectively. The original encrypted snapshots retain inputs
that did not map to sessions.

The reconstructed working set before consolidation occupied
31,029,662,749 compressed bytes, including 16,055,641,211 bytes for
the index directory. The automatic preflight requested 52,747,304,960
free bytes including a 2 GiB reserve. The 69 GiB test filesystem had
39 GiB available. Maintenance deferred without blocking publication.
The controller monitor reported insufficient scratch independently of
lag behind a newer capture. The allocator declined a request to expand
that VM by 18 GiB. The earlier successful full consolidation ran on the
larger review filesystem with a different segment layout.

## Next scheduled backup and review routing

On December 13 the production collector committed a new snapshot at
22:00 UTC. After its Drive read, a scheduled test on the operator host
ran the candidate sender with the restricted staging receiver. It
delivered the next verified receipt in 19 minutes 55 seconds. A second
pass took about five seconds, sent no capture and preserved all four
acknowledgments. The monitor cleared lag and retained the independent
maintenance warning. This tested the real controller repository through
an operator relay. It did not install the candidate in production.

The fresh guest held 65,783 observations, 21,538 logical paths, 24,412
path and hash pairs and 22,092 objects. All 6,565 searchable paths
resolved to their pins. Two pointed to historical files. All 705 required
streams were current. The new receipt included 11 unmapped inputs.
The original snapshots remain authoritative for these inputs.

The staging skill route switched to the recovered reader, back to the
earlier review and forward again. The top result opened with the correct
digest at each step. Four reader tests and all six client tests passed
on the updated review. The client checked ten searchable providers,
including six absent from the first page, and verified native files,
citations, paging, tied observations, rejected pins and an unindexed
sidecar. The production dashboard route remained unchanged.

The compressed working set grew to 33,683,641,109 bytes (31.4 GiB)
including 17,600,705,784 bytes for the index directory. It added 144
locations and repacked 147. One day's increase is insufficient to
predict long-term growth. On a single filesystem the updated maintenance
preflight required another 57,700,319,232 bytes (53.7 GiB) free.

## Two-filesystem consolidation

A single 72 GiB allocation would leave less than 2 GiB after accounting
for the current 16.4 GiB index directory and a single-filesystem
53.7 GiB maintenance preflight. That excludes metadata and growth.
The candidate now merges and prunes on the data filesystem when the
index has its own mount. It writes the packed result directly beside
the active index, verifies the full set of locations and performs an
atomic exchange. It checks both free-space reserves and removes only
marked scratch on restart.

A full-size replay on two compressed filesystems in the larger disposable
guest used the December 12 imported base and segment. The filesystems
shared a backing disk. The replay exercised the same data as the earlier
single-filesystem trial. It did not rearrange the live review or either
permanent volume. The allocator had no spare disk allocation on the
recovery host.

| Measurement | Result |
| --- | ---: |
| Elapsed | 3,302 s |
| Peak sampled additional merge space | 28,922,404,864 bytes (26.9 GiB) |
| Peak sampled additional index space | 11,650,138,112 bytes (10.9 GiB) |
| Obsolete locations removed | 9,626 |
| Verified searchable locations | 6,162 |
| Verified path and pin pairs | 6,441 |
| Concurrent query checks | 216 of 216 returned 930 matches |
| Median and 95th percentile | 0.286 s and 0.333 s |

The one-shot probe processes ran throughout with no missed checks.
The intermediate merge grew beyond the logical input size of
19,783,647,232 bytes. The preflight alone cannot predict that peak.
The reserve guard therefore remains active throughout the job.

For the December 13 input the split preflight asks for about 27.9 GiB
free on each filesystem, including the 2 GiB test reserve. Check the
actual growth of both volumes, especially the intermediate merge.
The target is the existing search guest for compressed objects and
merge space and a separate compressed index inside the existing archive
reservation. Recheck current usage, allocation and rollback space before
making that change. The older catalogs remain intact. The smaller
single-filesystem review continues to report deferred maintenance,
even though the latest receipt and search are current.

## Restart, mount and notification checks

The recovered review guest restarted with boot-managed data and reader
mounts. The boot ID changed, the expected filesystem UUID returned and
systemd reported no failed units. During the restart the registered
skill read a pinned search hit through the previous review. After the
switch back it read a pinned hit from the recovered 6,565-file index
under the restricted account. Production routing stayed unchanged.

The candidate delivery timer and service ran on a disposable guest
against the second guest's restricted receiver. A temporary operator
relay supplied the live controller inventory. No repository credentials
moved to either guest. A scheduled pass and an interrupted service
restart both completed, retained four acknowledgments and retried
maintenance. The space warning persisted independently of delivery
lag. The temporary relay stopped, the timer was disabled and its
dedicated key was removed at both ends.

The staging monitor detected that space warning and submitted one
labeled test through the registered sender on the controller. A repeat
was suppressed. Exactly one message matched the sender, recipient,
subject and complete plain-text body within a second. The delivered
message ID changed. The message had no Inbox, Spam or Trash label.
This proves mailbox receipt. Inbox visibility and unattended delivery
from the permanent installation remain separate checks.

## Encrypted checkpoint from the permanent service

After the permanent writer acknowledged the December 13 capture, the
operator took a shared writer lock and streamed a consistent SQLite
backup, applied receipt IDs, configuration and matching Xapian files
through the controller. The existing encrypted repository retained the
previous checkpoint and original snapshots. The new checkpoint came
only from the eligible search service. Both review guests stayed
excluded. No stable service software or settings changed.

The backup processed 47,591,168,000 bytes in 1,583 seconds. The tool
reported 45,393,040,841 logical bytes added. These figures do not
measure physical Drive storage. The production delivery timer continued
to succeed during the stream. The controller used one bounded recovery
process at a time with disk-backed scratch.

A new, empty recovery tree on the standby guest used only the encrypted
checkpoint and Drive snapshots. The previous review tree on that guest
was outside the recovery path. The checkpoint stream passed the
generation check, per-member checksums, file readback and SQLite
integrity check. The receiver put the index on a 56 GiB compressed
filesystem and the locator and native files on a second compressed
filesystem. The controller delivered 21,848 unique originals in 41
batches. Each original was verified by digest before linking. The
receiver reconstructed prompt slices from their original aggregates.

Xapian passed its structural check. The receiver recovered the four
applied receipts and adopted the most recent one. Moving from the
older broad index to the main-stream rules added 628 posting locations
in one segment. The service reused the existing base. The complete
manifest and ordered searchable path and hash digests matched the
previously verified December 13 cut. Only after that comparison did the
operator check all 88 earlier mappings against the restored rows.

| Independent check | Result |
| --- | ---: |
| Observations | 65,783 |
| Logical paths | 21,538 |
| Path and digest pairs | 24,412 |
| Verified objects including prompt sources | 22,092 |
| Providers | 13 |
| Searchable paths with verified pins | 6,565 |
| Distinct active posting locations | 6,286 |
| Restricted reader tests | 4 passed |

The operator stopped the isolated index mount and then the isolated
data mount, restoring service between tests. Each outage blocked
status, health, maintenance and the checkpoint command. Both underlying
directories remained empty. Restoring the index mount brought up its
data dependency and returned the same four acknowledgments. Recurring
production delivery and freshness checks succeeded. Backrest remained
active with no restarts and the memory-kill counter did not increase.

## Consolidation after independent recovery

The newest restored base was more fragmented than the one from the
earlier rehearsal. Before packing, maintenance required 49,753,923,584
free bytes per volume. The 56 GiB index volume had 31,551,897,600
available. The receiver reported deferred maintenance and search
remained usable. An offline pack preserved document IDs and reduced
index filesystem usage from 24.8 to 12.7 GiB. It took 1,282 seconds.
The post-pack audit still matched the original report. Allow room
for both copies during this operation.

The two staging filesystems shared the disposable guest's underlying
disk with the earlier rollback tree. The allocator granted a temporary
16 GiB extension to that guest for the test. After reclaiming unused
blocks, the receiver retried maintenance with 49.3 GiB free on data
and 41.5 GiB on the index. The preflight required 21.6 GiB free on
each volume, including the 2 GiB reserve.

| Measurement | Result |
| --- | ---: |
| Elapsed | 2,675 s |
| Sampled additional data space | 30,464,348,160 bytes (28.4 GiB) |
| Sampled additional index space | 12,356,214,784 bytes (11.5 GiB) |
| Peak additional underlying disk usage | 44,085,665,792 bytes (41.1 GiB) |
| Obsolete posting locations removed | 9,875 |
| Matching searches | 176 of 176 returned 1,008 hits |
| Median and 95th percentile | 0.287 s and 0.342 s |
| Longest probe, first query | 2.304 s |
| Final index filesystem usage | 12,459,106,304 bytes (11.6 GiB) |

The receiver merged one segment and retained all 6,286 live locations
and 6,565 search pins. The independent history and search digests
matched again. The next maintenance call did no work and the receiver
reported no problems. A second reboot test used the split layout.
Both volume identities matched, the boot ID changed and systemd was
running with no failed units. The earlier review tree remained intact.
The skill then switched to this recovered and consolidated reader.
The post-boot audit matched. All six client tests passed against the
new route, including ranked native reads, sidecars, pagination and
rejected pins. The writer and exporter suites passed 64 tests.

The permanent search guest still had 59.6 GiB free with its original
index retained. The measured December 13 compressed data excluding the
index was about 15.0 GiB. Together with the 28.4 GiB merge peak and
2 GiB test reserve that leaves about 14 GiB for filesystem overhead,
incoming receipts, system use and growth. The data needs a compressed
filesystem. Do not apply these estimates directly to uncompressed ext4.
The 56 GiB test index size fits the previously observed 72 GiB of
reservation headroom. Recheck independent space on the backing store
and the older catalogs before allocating. The loop-backed staging
measurements do not establish a permanent growth rate.
