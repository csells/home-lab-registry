# Local agent archive

Status: active, reconciled 2026-12-25 UTC. Production has run since
2026-12-14 UTC, on release `5863f6d` from December 25 and `f77cbe0` since December 28. Release `78151bc`
applied [eight daily receipts](#production-observations-through-december-25).
The [production evidence](../research/2026-12-14-archive-release.md) and
[architecture](../architecture/current.md#agent-conversation-archive)
describe the local production reader and its encrypted recovery path.
[Staging evidence](../research/2026-12-12-local-archive.md) covers the
original migration, native search, comparative evaluations, fleet
updates, failure drills and storage measurements. Disposable guests
were excluded from the backup schedule.

## Acceptance criteria

Keep native files, pinned history and relevance order. Separate coverage
of source bytes, locator observations, search results and conversations.
Return real filenames in relevance order. Make the current file directly
usable with ordinary tools on the archive host. Keep the pin for exact
versions. Avoid normalized messages, provider-specific search commands
and mandatory decoding steps. Defer semantic ranking until evidence
shows a retrieval gap.

The [segmented review](../research/2026-12-12-local-archive.md#segmented-index-updates)
verified one live refresh, replay, interrupted publication, relocation
and local recovery. A [successive replay](../research/2026-12-12-local-archive.md#successive-updates-and-consolidation)
measured six updates, a retry and physical consolidation on private
subsets of the real local captures. [Automatic maintenance](../research/2026-12-12-local-archive.md#automatic-index-maintenance)
runs inside the scheduled index step. A [recurring staging timer](../research/2026-12-12-local-archive.md#recurring-maintenance-and-alerts)
verified deferral, failure detection, automatic retry and idle behavior.
The [imported-base drill](../research/2026-12-12-local-archive.md#concurrent-reads-on-the-imported-base)
verified publication under concurrent searches. The [unrestricted local
replay](../research/2026-12-12-local-archive.md#unrestricted-local-replay)
covered all eight local captures on temporary ext4 storage and isolated
the effect of hidden postings on relevance. Routine collection, indexing,
consolidation, compaction, retry and reporting must be unattended.
The [scheduled capture](../research/2026-12-12-local-archive.md#scheduled-capture-and-complete-recovery)
used operator-assisted delivery. Keep the stable reader and earlier
Drive chain available until independent recovery is proven.

## High-priority reliability work

The [compressed staging checks](../research/2026-12-13-archive-reliability.md)
cover the changes below. The search client uses the existing index and
returns a filename agents can inspect directly with ordinary tools.

- [x] Retry previously deferred files even if their digest returns to
  the last good value. Retry a whole SQLite group together and verify
  the next quiet run sends nothing.
- [x] Preserve safe failure diagnostics for capture, indexing, maintenance
  and notification. Log the failed step and error class without session
  contents, source paths or credentials.
- [x] Remove owned, abandoned capture and index scratch under the writer
  lock before checking the reserve. Exercise hard stops, automatic retry
  and continued access to published pins.
- [x] Recover local prompt-only sessions during repacking. Restore with
  the original offline, update a sibling twice and verify search and pins.
- [x] Report newly active alert categories even during an existing incident.
  Deduplicate continuing problems and preserve uncertain SMTP outcomes.
- [x] Keep prompt history searchable while the native stream is empty.
  Prefer the native file as soon as it has content.
- [x] Check direct file access from ranked results on the compressed
  review, including a historical pin after a rewrite.

## Unattended operation and recovery

### Decision on December 13

Keep the permanent daily Backrest collector, enrolled producer identities,
encrypted versioned Google Drive repository, hourly freshness checks and
existing receipt delivery timer. Drive remains authoritative. The local
library is a reconstructible copy. There must be one receipt writer and
no additional producer schedule or second backup of session content.
The earlier local-first collection and full-export drills remain useful
experiments. They are superseded as production requirements.

- [x] Confirm the controller collects unattended, checks freshness and
  delivers verified receipts to search.
- [x] Extend that receiver to retain native objects, publish the readable
  tree, maintain incremental search and acknowledge only after both views
  succeed. Check interruptions, duplicates, rewrites, catch-up and pins.
- [x] Restore the original encrypted checkpoint, trusted supplemental
  mapping and Drive originals on a fresh excluded guest. Verify history,
  prompt content, search, pins and daily catch-up through December 13.
  Unmapped originals stay in Drive.
- [x] Check the existing reservation and both disks. Measure consolidation,
  temporary growth and query latency on a compressed copy. See the
  [Drive drill and placement evidence](../research/2026-12-13-drive-reconstruction.md).
- [x] Split temporary consolidation work across two filesystems. The
  [full-size rehearsal](../research/2026-12-13-drive-reconstruction.md#two-filesystem-consolidation)
  preserved every pin through an atomic exchange under concurrent reads.
- [x] Verify [automatic consolidation after independent recovery](../research/2026-12-13-drive-reconstruction.md#consolidation-after-independent-recovery).
  The 56 GiB index volume needed an offline pack. The receiver then
  removed 9,875 obsolete locations, preserved all pins and cleared the
  space warning. All 176 concurrent search checks passed.
- [x] Install separate compressed volumes. Verify both UUIDs after a
  permanent service restart. Retain the previous index and older catalogs.
- [x] Save a new encrypted index-only checkpoint from the permanent
  search service. Restore using only that checkpoint and the retained
  Drive originals. Verify all 88 historical mappings independently after
  recovery. Keep the legacy checkpoint and correction for rollback.
  [Recovery evidence](../research/2026-12-13-drive-reconstruction.md#encrypted-checkpoint-from-the-permanent-service)
  includes the full history and search comparison.
- [x] Exercise the installed delivery timer, restart, restricted receiver,
  reader rollback, boot mounts and notification on disposable infrastructure.
  Verify both missing mount cases. The [staging alert](../research/2026-12-13-drive-reconstruction.md#restart-mount-and-notification-checks)
  reached the verified mailbox without the Inbox label.
- [x] Verify delivery of the next scheduled backup and a quiet repeat
  via the isolated operator transport. Check distinct lag and scratch
  alerts, restricted file access and rollback of the staged skill route.
- [x] Switch the dashboard and primary operator to the permanent reader
  after matching all pins and checking the previous encrypted route.
  The four applied receipts matched the controller at cutover.
- [x] Verify pinned reads from the permanent service under concurrent
  load. [Production verification](../research/2026-12-14-archive-release.md#serving-and-delivery)
  covered the dashboard, restricted shell and providers beyond page one.
- [x] Verify the [installed timers and rollback artifacts](../research/2026-12-14-archive-release.md#recurring-jobs-and-rollback).
  Read back a production index checkpoint and both configuration backups.
  Confirm scheduled delivery and freshness resume after verification.

### Production follow-up

- [x] Check the next new daily receipt on the permanent volumes. Measure
  data growth and index regrowth, verify the new pins and confirm a
  quiet repeat. Preserve the last working rollback configuration.
  See the [observations](#production-observations-through-december-25).
- [ ] Bring index growth and write cost under control before the index
  volume fills. The [growth study](../research/2026-12-25-archive-index-growth.md)
  found the causes. The work is split into the
  [two steps below](#index-growth-work).
- [ ] Check automatic alert delivery and recovery during a real incident,
  including mailbox visibility. Staging proved delivery outside Inbox.
  A real incident on December 24 cleared without a manual retry. Whether
  its message reached the mailbox was not checked.
- [ ] Exercise a paired writer and reader rollback with intervening receipts
  on isolated infrastructure before retiring the previous configuration.

### Index growth work

Decided December 25 after the [growth study](../research/2026-12-25-archive-index-growth.md).
Native files, pins and original names do not change in either step.

**Step 1: index the text, on the current engine.**

The requirement is that anything can be found. Past queries are not the
measure, so they do not decide what may be left out.

- [x] Index every distinct name and value once per file, including
  identifiers, numbers, times and whole digests. Leave out only encoded
  images and ciphertext, recognized by content. Keep phrase search.
- [x] Index the full output and text attachments that agents save beside a
  session. They were never searchable.
- [x] Compact each new segment before publishing it.
- [x] Rebuild the existing index under the same rules while searches
  continue, with recovery from interruption.
- [x] Verify on staging with the production index and a real daily receipt:
  size, writes and time. Find random phrases, identifiers, numbers, digests,
  times and field names drawn from random archived files.

Qualified on staging and deployed December 25 with one rebuild.
[Results](../research/2026-12-25-archive-index-growth.md#production).

- [ ] Record index time, writes and growth for the first daily receipts the
  new writer applies in production. Step 2 is decided on these.

- [ ] Make text that survives only in an older revision searchable. Codex
  and Claude files only grow, so their newest copy holds everything. A
  rewritten BB export can drop text: 19 of 20 older copies checked held
  some that the current one lacks, 1.7% of their text in total. PDFs saved
  beside a session also need text extraction.

**Step 2: index only what was appended.** Decide after step 1 has run
in production, using its measured daily writes and time.

- [ ] Compare a Tantivy index fed from appended tails with the step 1 index.
  It would retire the segment, repacking and consolidation code.
- [ ] Give rewritten BB exports an event identity. Codex and Claude
  files were pure appends in all 31 cases checked.
- [ ] Preserve quoted phrases, stemming, provider filters and paging.

Not adopted: Pond, which omits tool output, phrases and BB threads, and cass,
whose license excludes parties acting for Anthropic or OpenAI. The object
store's repeated versions (95 GB for 32 GB of newest copies) are separate work.

### Production observations through December 25

Read on 2026-12-25 UTC from the applied receipts, the two volumes, the
service record and the operator client. Dates are the capture date in the
controller's time zone. Index writes come from the receiver's block count.

| Receipt | Added | Repacked | Index time | Index writes |
| --- | ---: | ---: | ---: | ---: |
| December 14 | 2.7 GB | 0 | 6 min | 60 GB |
| December 15 | 3.2 GB | 0.3 GB | 9 min | 84 GB |
| December 19 | 6.8 GB | 0.3 GB | 58 min | 271 GB |
| December 20 | 5.4 GB | 2.4 GB | 41 min | 215 GB |
| December 21 | 8.0 GB | 0.7 GB | 118 min | 348 GB |
| December 22 | 7.4 GB | 1.8 GB | 90 min | 315 GB |
| December 23 | 3.4 GB | 6.0 GB | 78 min | 338 GB |

- Indexed files grew from 6,565 to 7,381. The December 24 receipt was still
  being indexed at the time of the check.
- No receipt was applied for December 16, 17 or 18. The cause is not established.
- The data volume went from 15.2 to 35.3 GiB used, with 14.3 GiB available.
  The index volume went from 11.6 to 46.6 GiB used, with 7.2 GiB available
  while the December 24 segment was being built. Three segments and 27 hidden
  base locations are far below both maintenance triggers, so nothing has
  been consolidated.
- Files from sessions of December 18 and 19 were found by search and read
  back by pin with matching sizes and digests.
- After the December 23 receipt, later deliveries on December 24 succeeded
  with the same applied snapshot and nothing pending.
- On December 24 the archive guest came back from a restart on another
  address and lost its delivery route. After the address was reserved and
  restored, the scheduled delivery and freshness check succeeded unattended.
  That day's midnight index checkpoint failed and had not yet been repeated.

### Further qualification

- [ ] Evaluate an automatic trigger based on hidden input bytes alongside
  location and segment counts. The unrestricted replay left 41.8% of
  original input bytes obsolete without reaching either count trigger.
  Compare changes in ranking, maintenance frequency and writes using
  the same real capture sequence. Avoid repeated folds of hot streams.
- [ ] Repeat the [capture replay](../../backup/qualify_segment_replay.py)
  on the intended filesystem. Verify a complete consolidation of the
  imported base there. Include repacking, writes per byte reclaimed,
  descriptors, memory, peak disk growth and latency under contention.
- [ ] Measure capture cost, peak temporary space, ordinary daily growth
  and index regrowth on permanent storage. The initial allocation used
  the full-size rehearsal. Check it against live changes before resizing.
  Two 61-minute staged refreshes issued at least 270 GB and
  246 GB of guest writes for 1.89 GB and 1.58 GB of input respectively.
  A 162 MB update filled a compressed 22 GiB scratch volume during
  pruning. Repeat the complete change set on permanent storage before
  choosing a reserve or tuning the writer. Preserve space for both
  generations during compaction.
- [ ] Qualify the automatic maintenance triggers against daily traffic
  and permanent storage. Verify recovery and alert delivery through the
  permanent recurring service with its own credentials. The staging drill
  used an operator relay for one verified deferral email and checked the
  distinct failure alert locally. Check whether separating frequently
  changing streams reduces repeated copying of unchanged files without
  opening too many indexes.
  Keep block sharing optional. The [storage drill](../research/2026-12-12-local-archive.md#compressed-client-and-block-sharing)
  saved another 4.04 GiB. Measure the impact on later captures,
  fragmentation and recovery before considering a recurring job.
- [ ] Verify active hooks, continuity across compaction, worker launch,
  changing journal and final seal under actual producer accounts. Keep
  the warnings until these inputs exist. Qualify Copilot and Pi worker
  folder discovery with live sessions when available.
- [ ] Finish producer qualification. Check cross-machine moves, aliases,
  missing or inaccessible inputs and capture from hooks alone. Keep
  the existing producer credentials on the controller. Check the
  delivery path across logout and restart. Alert on missing receipts,
  delayed application and omitted sources separately from restore evidence.
- [ ] Measure cold and warm latency, throughput and memory on permanent
  storage. Check daily changes under normal contention and unattended
  alert delivery from the installed timer on capture failure, stale
  protection and low space.
- [ ] Retain the previous Drive read path until a subsequent scheduled
  backup and restore verify the new production cut. Keep the original
  snapshots and their source coverage independently recoverable.

- [x] Retest routing on the compressed review with both skills visible.
  [Four fresh agents](../research/2026-12-13-compressed-archive-agents.md)
  used the index and native files. One consulted additional sources.
  All 11 archive references passed independent checks.
- [x] Distinguish a review with only imported data from a stale local
  index. Show the import cutoff and return a null comparison until the
  first local capture.
- [ ] If native parsing failures persist, add short examples for the
  observed record variants. Use new questions to check evidence unique
  to other providers, mirrored requests and outside lookups when
  evaluating a change to retrieval or coverage.

## Carried from archived plan 0011

[Cumulative agent session files](archive/0011-cumulative-agent-session-files.md)
shipped the production Recoll index, receipt delivery, pinned reads and the
encrypted Drive recovery path; this plan superseded its Drive-first serving
design. Its collection, history, identity and coverage requirements still
apply. The archived plan keeps the evidence gathered for each item.

- [ ] Confirm a naturally missed production delivery once one occurs.
  Deliveries resumed unattended after the December 24 outage, but no new
  receipt was waiting then. December 16 to 18 have no receipt; establish
  whether those days were captured and are covered by the December 19 one.
- [ ] Verify actual worker turns when the source begins recording them.
- [ ] Retain historical T3 evidence. A new T3 exchange or attachment can only
  be qualified if a live successor is enrolled. Verify new non-default profiles
  against an active source. Check inventory drift and freshness alerts on the
  scheduled path.
- [ ] Verify retention through a real provider compaction, interrupted capture
  and missed upload on the production CLI, BB and executing worker paths. Check
  each worker role and monitor acknowledged journal positions and source free
  space.
- [x] Verify the retained corpus on permanent search storage. The
  [production audit](../research/2026-12-14-archive-release.md#data-and-recovery)
  matched the history and search digests at cutover.
- [ ] Qualify daily catch-up. Reconcile raw-only receipts, database-derived transcripts,
  historical aliases, binary attachments and unsupported inputs with the
  admitted manifest. Measure index size, exact-version retrieval and query
  latency at full scale.
- [ ] Discover newly verified daily Drive receipts from the live inventory.
  Persist the receipt, member and content-hash checkpoints. Process missed
  receipts in order on restart. Index only new or changed latest members,
  reuse postings for identical bytes and prune superseded postings after a
  successful publication. The segmented writer hides retired base postings
  until consolidation. Verify physical pruning and the cost of repacking
  surviving members against this requirement. Preserve earlier pins and
  sessions deleted at the source. Checkpoint partial receipts separately and retry gaps without
  rescanning all prior raw manifests. Alert on delay, failed import, omissions,
  and low space. Exercise a real daily change, a repeated receipt, a missed
  run, and interruption during publication. Measure added and removed postings.
  Preserve the 16 identified historical inputs still dependent on the
  earlier Drive chain. Include them in the recovery scope before retiring
  that path. Preserve the [67 local raw-only observations](../research/2026-12-12-local-archive.md#raw-inputs-outside-session-search)
  when testing recovery.
  The isolated full-disk drill passed in staging. Verify alert delivery
  and recovery on the scheduled path.
- [x] Keep recoverable, consistent encrypted checkpoints of the derived index
  and locator off-host through the existing backup pipeline. The controller
  verified the production checkpoint and an isolated guest recovered the
  same cut from a prior checkpoint and encrypted originals.
- [ ] Verify an independent VM can open the production checkpoint and apply only subsequent receipts
  with all source agents offline. Keep temporary decrypted inputs bounded and
  avoid a second permanent plaintext conversation collection. Follow the
  [reconstruction procedure](../../backup/README.md#drive-backed-delivery-and-reconstruction).
- [ ] Discover provider profile overrides and new readable database stores on
  enrolled accounts. Report metadata-only and inaccessible stores separately.
  [Plan 0016](0016-mac-conversation-coverage.md) covers the operator Mac.
- [ ] Measure headroom for index growth and working files during real updates.
  Verify low-space alerts, including exhaustion during publication.
- [x] Retire the dedicated review resources after production verification.
  [Retirement checks](../research/2026-12-14-archive-release.md#staging-retirement)
  confirmed both leases released, disks removed, records retired and
  production reads working without the review credentials.
