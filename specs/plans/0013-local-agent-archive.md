# Local agent archive

Status: active in disposable staging, reconciled 2026-12-12. The
[architecture](../architecture/current.md#agent-conversation-archive)
distinguishes the stable encrypted reader from the local candidate.
[Staging evidence](../research/2026-12-12-local-archive.md) covers the
original migration, native search, comparative evaluations, three fleet
updates, failure drills and storage measurements. The disposable archive
remains excluded from the backup schedule.

## Migration and acceptance

Keep native files, pinned history and relevance order. Separate coverage
of source bytes, locator observations, search results and conversations.
Defer semantic ranking until evidence shows a retrieval gap.
Preserve the existing reader and encrypted recovery chain throughout.

- [ ] Run the archive skill end to end against the compacted, compressed
  tree. Test it alongside the BB CLI skill with unconstrained questions,
  including evidence unique to other providers and mirrored conversations.
- [ ] Measure repeated database exports and storage growth. Compare
  lossless ways to reuse unchanged data without changing native reads.
- [ ] Measure read latency, capture cost, peak temporary space, ordinary
  daily growth and index regrowth on the intended storage before sizing
  production. Preserve space for both generations during compaction.
- [ ] Validate checkpoint recovery and rollback of a compacted copy.
  Schedule compaction only when measurements justify the scratch space.
  Keep block deduplication optional. Its additional modeled saving is
  5.65 GiB across the entire archive before overhead.
- [ ] Finish producer qualification. Check cross-machine moves, aliases,
  missing or inaccessible inputs and capture from hooks alone. Verify
  recurring collection with dedicated permanent source credentials.
- [ ] Improve cross-provider evidence and reporting of unparsed sessions,
  outside lookups and coverage limits. Test discovery when the relevant
  evidence is distributed across providers and revisions. Compare original
  requests across mirrors and include evidence unique to one provider.
- [ ] Schedule independent encrypted central backups on an eligible source.
  Report the last successful backup, known omissions and failures separately
  from restore evidence. Prove catch-up after interruption,
  rewrites and source deletion. Keep the previous complete view usable.
- [ ] Measure cold and warm latency, throughput and memory on permanent
  storage. Check daily changes under normal contention and alert delivery
  on capture failure, stale protection and low space.
- [ ] Verify off-host recovery of history, metadata and working files on a
  fresh VM. Validate index reuse or independent reconstruction after loss.
  Verify the original Drive recovery path and capture pipeline remain
  available for rollback. After review and approved promotion, reconcile
  intervening captures, verify stable operation and remove dedicated staging.
  Retire superseded delivery and restore-on-read jobs only after cutover
  evidence, including a scheduled backup and restore, is recorded.

## Carried from archived plan 0011

[Cumulative agent session files](archive/0011-cumulative-agent-session-files.md)
shipped the production Recoll index, receipt delivery, pinned reads and the
encrypted Drive recovery path; this plan superseded its Drive-first serving
design. Its collection, history, identity and coverage requirements still
apply. The archived plan keeps the evidence gathered for each item.

- [ ] Confirm a naturally missed production delivery once one occurs.
- [ ] Verify actual worker turns when the source begins recording them.
- [ ] Verify automatic capture against the current active producers. Retain
  historical T3 evidence. A new T3 exchange or referenced attachment can only
  be qualified if a live successor is enrolled. Verify new non-default profiles
  against an active source. Check inventory drift and freshness alerts on the
  scheduled path. Verify a subsequent natural dispatch and independent receipt
  readback before counting automatic coverage.
- [ ] Verify retention through a real provider compaction, interrupted capture
  and missed upload on the production CLI, BB and executing worker paths. Check
  each worker role and monitor acknowledged journal positions and source free
  space.
- [ ] Qualify the full retained corpus and daily catch-up on permanent search
  storage. Reconcile raw-only receipts, database-derived transcripts,
  historical aliases, binary attachments and unsupported inputs with the
  admitted manifest. Measure index size, exact-version retrieval and query
  latency at full scale.
- [ ] Discover newly verified daily Drive receipts from the live inventory.
  Persist the receipt, member and content-hash checkpoints. Process missed
  receipts in order on restart. Index only new or changed latest members,
  reuse postings for identical bytes and prune superseded postings after a
  successful publication. Preserve earlier pins and sessions deleted at the
  source. Checkpoint partial receipts separately and retry gaps without
  rescanning all prior raw manifests. Alert on delay, failed import, omissions,
  and low space. Exercise a real daily change, a repeated receipt, a missed
  run, and interruption during publication. Measure added and removed postings.
  Classify the 33 captured files that still lack a search classification.
  The isolated full-disk drill passed in staging. Verify alert delivery and recovery on the scheduled path.
- [ ] Keep recoverable, consistent encrypted checkpoints of the derived index
  and locator off-host through the existing backup pipeline. Verify an
  independent VM can open a saved checkpoint and apply only subsequent receipts
  with all source agents offline. Keep temporary decrypted inputs bounded and
  avoid a second permanent plaintext conversation collection. The December 10
  timed drill was inconclusive; use a worker with directly attached scratch.
- [ ] Discover provider profile overrides and new readable database stores on
  enrolled accounts. Report metadata-only and inaccessible stores separately.
- [ ] Measure headroom for index growth and working files during real updates.
  Verify low-space alerts, including exhaustion during publication.
- [ ] After verification of the remaining staged features, retire their
  dedicated review resources under the existing ownership and retention
  instructions.
