# Local agent archive

Status: active, reconciled 2026-12-29. The compressed library and daily
receipt path have separate recovery obligations from hourly session collection.
See the [release evidence](../research/2026-12-14-archive-release.md),
[measurements](../research/2026-12-28-archive-qualification.md#local-archive-through-december-25)
and [architecture](../architecture/current.md#agent-conversation-archive).
This plan covers operating the existing library and protecting its history.
[Plan 0020](0020-incremental-conversation-exports.md) owns new session exports.
Rebuilding search from retained data remains required. Restoring agent
runtimes is outside the [vision](../vision/agentic-session-backup.md).

## Acceptance criteria

Keep native files, pinned history and relevance order. Separate coverage
of source bytes, locator observations, search results and conversations.
Return real filenames in relevance order. Make the current file directly
usable with ordinary tools on the archive host. Keep the pin for exact
versions. Avoid normalized messages, provider-specific search commands
and mandatory decoding steps. Defer semantic ranking until evidence
shows a retrieval gap.

Routine collection, indexing, consolidation, compaction, retry and reporting
must be unattended. Preserve access to the earlier Drive chain until the
remaining independent recovery checks pass.

## Production follow-up

- [ ] Bring index growth and write cost under control before the index
  volume fills. The [growth study](../research/2026-12-25-archive-index-growth.md)
  found the causes. See the
  [index work below](#index-growth-work).
- [ ] Check automatic alert delivery and recovery during a real incident,
  including mailbox visibility. Staging proved delivery outside Inbox.
  A real incident on December 24 cleared without a manual retry. Whether
  its message reached the mailbox was not checked.
- [ ] Exercise a paired writer and reader rollback with intervening receipts
  on isolated infrastructure before retiring the previous configuration.
  The [full-size reader round trip](../research/2026-12-28-archive-qualification.md#full-size-rollback-with-fresh-changes)
  verified both readers with the sender frozen. Writer rollback remains open.

### Index growth work

Decided December 25 after the [growth study](../research/2026-12-25-archive-index-growth.md).
Native files, pins and original names do not change in either step.

The [December 25 rebuild](../research/2026-12-25-archive-index-growth.md#production)
reduced the index size. Its recurring cost still needs measurement.

- [ ] Record index time, writes and growth for the first daily receipts the
  new writer applies in production. Use these results to decide on append indexing.

- [x] Find text unique to an older revision in the new session archive.
  [Browser and agent queries](../research/2026-12-28-archive-qualification.md#live-collection-on-independent-storage)
  agreed in staging. Keep this check in the daily recovery drill.
- [ ] Verify historical search after rebuilding from daily receipts and
  extract text from PDFs saved beside a session. The
  [text filter](../../backup/searchable_text.py) skips PDFs.

**Index only what was appended.** Evaluate against the deployed text filter.

- [ ] Compare a Tantivy index fed from appended tails with the deployed index.
  It would retire the segment, repacking and consolidation code.
- [x] Give rewritten BB exports an [event identity](../../backup/exporters/bb_event_ledger.py).
  [Replay](../../backup/test_session_edits.py) checks reconstruction after interior
  edits. Measure index writes separately from transferred bytes.
- [ ] Preserve quoted phrases, stemming, provider filters and paging.

Not adopted: Pond, which omits tool output, phrases and BB threads, and cass,
whose license excludes parties acting for Anthropic or OpenAI. The object
store's repeated versions (95 GB for 32 GB of newest copies) are separate work.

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
- [ ] Verify an independent VM can open the production checkpoint and apply only subsequent receipts
  with all source agents offline. Keep temporary decrypted inputs bounded and
  avoid a second permanent plaintext conversation collection. Follow the
  [reconstruction procedure](../../backup/README.md#drive-backed-delivery-and-reconstruction).
- [ ] Discover provider profile overrides and new readable database stores on
  enrolled accounts. Report metadata-only and inaccessible stores separately.
  [Plan 0016](0016-mac-conversation-coverage.md) covers the operator Mac.
- [ ] Measure headroom for index growth and working files during real updates.
  Verify low-space alerts, including exhaustion during publication.
