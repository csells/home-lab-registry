# 0020 Incremental conversation exports

Status: active, reconciled 2026-12-29. The private replacement uses
session members, exact revisions, a searchable metadata index and per-library
removal receipts. The [replacement measurements](../research/2026-12-28-archive-qualification.md#private-replacement)
separate the historical import from the seven-provider change tests.
The import only establishes coverage of the published source generation.
The [live collection trials](../research/2026-12-28-archive-qualification.md#scheduled-collection-and-removal-drills-december-29)
matched both enrolled sources in two incremental cycles. Three unverified
machines remain visible. The [combined rehearsal](../research/2026-12-28-archive-qualification.md#combined-rehearsal)
placed frozen historical and live inputs in one machine namespace.
The [scheduled handoff](../research/2026-12-28-archive-qualification.md#scheduled-handoff-to-the-combined-archive)
then updated that namespace from two producers. The original review
libraries remain available for comparison and rollback.
A [separate copy](../research/2026-12-28-archive-qualification.md#independent-copy-after-live-changes)
contains the full object inventory and both producer checkpoints. The
[cold build](../research/2026-12-28-archive-qualification.md#independent-index-build)
and its independent content audit passed. The [full-size removal](../research/2026-12-28-archive-qualification.md#full-size-family-removal)
passed in a disposable snapshot. The [registered reader](../research/2026-12-28-archive-qualification.md#private-reader-round-trip)
passed a full-size switch and rollback against the frozen catalogs.
The [next live round](../research/2026-12-28-archive-qualification.md#reachable-fleet-after-the-census-correction)
matched eight profile groups. A failed native upload resumed without
repeating the BB collection. The [rollback after live changes](../research/2026-12-28-archive-qualification.md#full-size-rollback-with-fresh-changes)
preserved both producers' receipts and all exclusions in both directions.
The [latest live comparison](../research/2026-12-28-archive-qualification.md#shorter-bb-reads-and-renewed-replica-checks)
matched all 31 changed members on both readers and checked 21 native
changes against the producer. Collection stayed frozen after that pass.
Recompute freshness before relying on the 15-minute target again.

The [vision](../vision/agentic-session-backup.md) covers every agent on every
eligible machine. Export conversations for durable browsing and search.
Keep runtime databases, credentials and caches out. Preserve enough to rebuild
the index and open an exact revision after losing the original machine.
See the [implementation](../architecture/current.md#incremental-session-exports-in-staging),
[first review](../research/2026-12-28-agentic-session-backup-review.md) and
[follow-up measurements](../research/2026-12-28-archive-qualification.md#incremental-codex-pilot).

## Provider work

Start with an independent census of machines, profiles and stores. Track
each source through discovery, export, durable receipt, indexing and removal.
Keep unsupported or unreachable sources visible with a reason and next check.
Use the [existing mappings](../../backup/exporters/session_tree.py) as leads.
A path match alone cannot establish support.

| Source | Work still required |
| --- | --- |
| BB | Bound reads within a single large conversation and avoid rescanning unrelated rows on busy stores. Limit indexing to changed events. Verify sustained appends, live metadata changes, late edits and attachment replacement. Match provider mirrors once and verify real BB deletion. |
| Codex | Bound reads on busy stores and growing rollouts, test concurrent edits and attachment rows, and verify profiles beyond the pilot. |
| Claude Code | Check prompt log read costs on real appends. Verify nested subagents, compaction summaries, saved tool output, settings and launch links across compaction. |
| Goose | Bound raw message and asset reads on changed stores. Prove reuse during a live edit. Check custom stores and IDs reused across stores. |
| Pi and temporary workers | Verify effective settings across real branch changes. Distinguish native, bridge and worker identities. Verify journal continuity, final capture before teardown and parent attribution. |
| Copilot, Spork, VS Code chat, Gemini, Continue and other discovered agents | Verify each active producer against native records. Add missing adapters, preserve unknown metadata explicitly and distinguish mirrors from forks. |
| Retired sources including T3 | Preserve retained sessions and pins. Verify new inputs only against an enrolled successor. |

Apply the same gates to each active provider and to mixed receipts.
For each session retain machine, account or profile, application, native IDs,
title, working directory, project, dates, role, provider, model, reasoning
effort, goals, typed relationships, messages, tool calls, results and
attachments where present. Preserve changes to settings at the turn where
they took effect. Keep credentials and unrelated runtime state out of exports.

## Acceptance criteria for the session archive

The session and its retained revisions are the durable unit. The source agent
owns its runtime. Search must work after that runtime disappears. Choose the
simplest export and index that meet the following gates. Compatibility with
historical backup layouts does not constrain the new design.

| Gate | Evidence required before claiming fleet readiness |
| --- | --- |
| Coverage | Reconcile every eligible machine, profile and provider store against independent discovery. Record idle, unreachable, unsupported and excluded sources separately. Capture temporary workers before teardown. |
| Changes | Send zero unchanged conversation payload on idle runs. Measure source reads, inventory traffic, changed payload, new stored bytes and index work separately for an append, rename, correction and attachment. Repeat as unrelated history grows. |
| Freshness | Make an observed change searchable within 15 minutes. Record observation, durable receipt and searchable times separately. Mark absent evidence unknown. |
| Search | Match text and effective settings on the same turn across export boundaries. Compare all populated metadata, exact pins, declared relationships and mirror identities with native evidence. Require zero incorrect attributions, including negative queries. Check browser and agent results after a cold rebuild. |
| Ownership | Index session to revision, object, attachment and replica at ingestion. A reviewed removal must read zero unrelated conversation payloads. Account for shared objects separately. |
| Removal | Require confirmation of the exact list. Hide approved content immediately and verify erasure of reachable session-addressable copies within five minutes. Keep unverified or offline locations open. Verify neighbors, replay, reconnect and rebuild. |
| Reliability | Interrupt each handoff. Require no duplicates or lost changes, no provider databases or credentials in the export, bounded memory under the deployed limit and explicit status for partial work. |

## Next verification targets

1. Keep three inaccessible machines visible as gaps while validating the
   reachable fleet. Reconcile eligible VMs and temporary workers through
   their final receipt independently of machine records.
2. Measure live BB and Goose changes on large stores, including a rename,
   late correction and one changed attachment. Check the periodic read cost
   and distinguish verified idle sources from unreachable producers.
3. Check the owner-confirmation flow on the installed operators and
   reconcile every retained copy. Keep the physical disruption and worker
   teardown checks unverified until a suitable real source is available.

## Remaining acceptance and rollout

- [x] Reject equal-count substitutions in the combined migration. Exercise
  a disposable BB family with and without its retained native mirror,
  monitor reads of survivors, and recheck those survivors after rebuilding.
- [x] Verify a cross-machine Goose copy and divergent records in the browser.
  Preserve BB and native locations in grouped search. Confirm historical-only
  text, attachment text, settings changes and negative queries in staging.
- [x] Compare [working directories and native forks](../research/2026-12-28-archive-qualification.md#working-directories-and-native-forks)
  on the private catalog copy. Check both fork directions and profile scope.
- [x] Upgrade the frozen staging catalogs after the independent comparison.
  Verify the same metadata and pinned results through both reader selections,
  including [Pi and Claude Code tool calls](../research/2026-12-28-archive-qualification.md#assistant-messages-containing-only-tool-calls)
  with no accompanying text.
- [x] Compare changed native files, rollout ranges and structured histories
  in the measured round with the published bytes, ownership and search
  entries. Reject a shortened comparison, swapped pins and changed earlier rows.
- [x] Rehash all discovered profile files through the captured boundaries
  on both readers. Flag unacknowledged older files and distinguish new tails.
- [ ] Detect database rows omitted before the exporter builds its manifest.
  Compare independently across all active adapters, including a live Goose
  edit. Report unassigned records and unexpected schema changes.
- [ ] Exercise live creation, append, rename, late edit, truncation, compaction
  and new attachments. Retain conservative edit checks until a trustworthy
  change signal and reconciliation agree. Measure inventory and prefix reads
  as well as new payload and indexing costs as unrelated history grows.
- [x] Replay [interior BB edits](../research/2026-12-28-archive-qualification.md#bb-edits-inside-an-event-history)
  against real successive revisions. Verify both pins and reject corrupt
  reuse. Include the block inventory in transfer measurements.
- [x] Measure scheduled observation-to-search latency on the reachable
  cohort before and after a receiver reboot. Verify scoped and whole-fleet
  results separately. Reject changes to the receipt or its source proof.
- [x] Interrupt an [actual SSH upload](../research/2026-12-28-archive-qualification.md#interrupted-upload-and-turn-coverage)
  before its last frame. Verify checkpoint, catch-up and idle retry against
  the source rows and published search index.
- [x] Lose the acknowledgement after publication. Confirm that the next
  connection sends zero payload and creates no duplicate observation.
- [ ] Prove final capture before temporary worker teardown. Physical
  logout and disconnect remain explicitly unverified. Preserve access to
  the active sender during staging.
- [x] Compare browser and agent queries after a cold rebuild for a real
  mid-session settings change, negative queries, historical-only text,
  attachment text, exact pins, family navigation and cross-machine mirrors.
  Verify that divergent sessions remain separate and show turn coverage.
- [x] Compare an explicit native fork in both clients alongside an
  independent mirror. Check displayed non-text object counts and streams
  with unavailable turn settings against the agent's search response.
- [ ] Extend ownership lookup to every revision, shared attachment, replica,
  queued transfer and temporary copy. Verify confirmed removal with zero
  unrelated payload reads, survivor checks, delayed replay, offline reconnect
  and another rebuild. Recheck approval on changed scope.
- [x] Exercise the full-size batched bootstrap, reader rollback and scheduled
  handoff in a disposable guest. Preserve prior pins and exclusions. Compare
  the combined inventory before and after receiving incremental changes.
- [x] On a disposable family, exercise a cold verification cache and
  interruption after browse withdrawal. Check that the retry preserves
  retained bytes, rejects changed review evidence and reads no unrelated
  payload. [Staging results](../research/2026-12-28-archive-qualification.md#removal-with-a-cold-verification-cache)
- [x] Repeat the full-size migration with independent storage. Check
  physical headroom on the shared host and time confirmed removal on
  a snapshot. Verify all remaining pins, links, exclusions and postings
  and confirm snapshot cleanup.
- [x] Recover staging after pool exhaustion. Verify the original inventory,
  the registered reader and the archive volume with a read-only scrub.
  Recheck host capacity after trim and reject stale measurements.
- [x] Switch the registered reader and verify rollback after later receipts
  without losing changes or reversing exclusions. Exercise both sockets
  and reconcile drift before switching back.

[Plan 0013](0013-local-agent-archive.md) covers existing search operations,
[0016](0016-mac-conversation-coverage.md) covers Mac gaps,
[0018](0018-session-lineage-and-guided-removal.md) covers ownership and
[0019](0019-background-archive-removal.md) covers existing encrypted copies.
The new design must locate sessions independently of legacy backup scans.
