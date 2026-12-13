# Local agent archive

Status: active in disposable staging, reconciled 2026-12-13 UTC. The
[architecture](../architecture/current.md#agent-conversation-archive)
distinguishes the stable encrypted reader from the local candidate.
[Staging evidence](../research/2026-12-12-local-archive.md) covers the
original migration, native search, comparative evaluations, fleet
updates, failure drills and storage measurements. The disposable archive
remains excluded from the backup schedule.

## Acceptance criteria

Keep native files, pinned history and relevance order. Separate coverage
of source bytes, locator observations, search results and conversations.
Defer semantic ranking until evidence shows a retrieval gap.

The [segmented review](../research/2026-12-12-local-archive.md#segmented-index-updates)
verified one live refresh, replay, interrupted publication, relocation
and local recovery. The [scheduled capture](../research/2026-12-12-local-archive.md#scheduled-capture-and-complete-recovery)
used operator-assisted delivery. Keep the stable reader and earlier
Drive chain available until independent recovery is proven.

## Remaining work

- [ ] Measure several successive segmented updates and consolidation on
  the intended filesystem. Include writes to retain unchanged members
  of partially replaced segments. Track open descriptors, memory, disk
  growth and query time. Compare top results before and after consolidation
  to quantify the influence of hidden base postings on relevance.
- [ ] Measure read latency, capture cost, peak temporary space, ordinary
  daily growth and index regrowth on the intended storage before sizing
  production. Two 61-minute staged refreshes issued at least 270 GB and
  246 GB of guest writes for 1.89 GB and 1.58 GB of input respectively.
  A 162 MB update filled a compressed 22 GiB scratch volume during
  pruning. Repeat the complete change set on permanent storage before
  choosing a reserve or tuning the writer. Preserve space for both
  generations during compaction.
- [ ] Schedule compaction only when measurements justify the scratch space.
  Keep block sharing optional. The [storage drill](../research/2026-12-12-local-archive.md#compressed-client-and-block-sharing)
  saved another 4.04 GiB. Measure the impact on later captures,
  fragmentation and recovery before considering a recurring job.
- [ ] Verify active hooks, continuity across compaction, worker launch,
  changing journal and final seal under actual producer accounts. Keep
  the warnings until these inputs exist. Qualify Copilot and Pi worker
  folder discovery with live sessions when available.
- [ ] Finish producer qualification. Check cross-machine moves, aliases,
  missing or inaccessible inputs and capture from hooks alone. Verify
  recurring collection with dedicated permanent source credentials.
  The staging run used temporary launchd and systemd jobs with an
  operator-side handoff. Verify operation across logout and restart.
- [ ] Schedule independent encrypted central backups on an eligible source.
  Report the last successful backup, known omissions and failures separately
  from restore evidence. Prove catch-up after interruption,
  rewrites and source deletion. Keep the previous complete view usable.
- [ ] Measure cold and warm latency, throughput and memory on permanent
  storage. Check daily changes under normal contention and unattended
  alert delivery from the installed timer on capture failure, stale
  protection and low space.
- [ ] Verify off-host recovery of history, metadata and working files on a
  fresh VM. Validate index reuse or independent reconstruction after loss.
  Compare historical pins, raw sources, search and the next update with
  the original offline.
  Verify the original Drive recovery path and capture pipeline remain
  available for rollback. After review and approved promotion, reconcile
  intervening captures, verify stable operation and remove dedicated staging.
  Retire superseded delivery and restore-on-read jobs only after cutover
  evidence, including a scheduled backup and restore, is recorded.

- [ ] Retest unprompted routing with both skills available on new questions
  as the skill evolves. The [three full answers](../research/2026-12-12-local-archive.md#full-answers-with-both-skills)
  verified the cited examples. Continue to check source bias and mirrors.

## Carried from archived plan 0011

[Cumulative agent session files](archive/0011-cumulative-agent-session-files.md)
shipped the production Recoll index, receipt delivery, pinned reads and the
encrypted Drive recovery path; this plan superseded its Drive-first serving
design. Its collection, history, identity and coverage requirements still
apply. The archived plan keeps the evidence gathered for each item.

- [ ] Confirm a naturally missed production delivery once one occurs.
- [ ] Verify actual worker turns when the source begins recording them.
- [ ] Retain historical T3 evidence. A new T3 exchange or attachment can only
  be qualified if a live successor is enrolled. Verify new non-default profiles
  against an active source. Check inventory drift and freshness alerts on the
  scheduled path.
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
