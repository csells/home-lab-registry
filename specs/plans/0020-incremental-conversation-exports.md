# 0020 Incremental conversation exports

Status: active, reconciled 2026-12-29. The [hourly controller](../architecture/current.md#hourly-collection-on-the-archive-vm) passed a scoped review. Fleet coverage, continuity and off-host recovery remain open.

## Hourly collection on the archive VM

Use a single persistent hourly timer on the indexed archive VM. Keep the
workstation an ordinary producer. Verify independent encrypted recovery
of incremental revisions through a restore on another machine.

- [ ] Discover machines and service producers from the registry each round.
  Invoke only enrolled exporters through pinned, restricted routes. Compare
  full profile inventories with receipts. Keep the three accepted gaps visible
  and fail scoped health on additional gaps. Replace workstation census
  relays with independently authenticated checks from the archive VM.
- [ ] Pull incremental changes into the local receiver. Preserve its checkpoints,
  exclusions and writer lock. Continue past offline machines and retry next hour.
  Observe consecutive hourly triggers and one catch-up after downtime. Require a final receipt before worker teardown.
- [ ] At cutover drain the workstation sender first, preserve its configuration
  and the receiver state, verify a single controller and two successful rounds.
  For rollback drain the VM timer before restoring the old sender against the
  latest checkpoints. Keep the same exclusions in both directions.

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
| Freshness | Poll hourly. Allow 15 minutes from observation to searchable receipt. Expire evidence after 75 minutes. Keep separate observation, receipt and search times. Mark absent evidence unknown. |
| Search | Match text and effective settings on the same turn across export boundaries. Compare all populated metadata, exact pins, declared relationships and mirror identities with native evidence. Require zero incorrect attributions, including negative queries. Check browser and agent results after a cold rebuild. |
| Ownership | Index session to revision, object, attachment and replica at ingestion. A reviewed removal must read zero unrelated conversation payloads. Account for shared objects separately. |
| Removal | Require confirmation of the exact list. Hide approved content immediately and verify erasure of reachable session-addressable copies within five minutes. Keep unverified or offline locations open. Verify neighbors, replay, reconnect and rebuild. |
| Reliability | Interrupt each handoff. Require no duplicates or lost changes, no provider databases or credentials in the export, bounded memory under the deployed limit and explicit status for partial work. |

## Field verification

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

- [ ] Detect database rows omitted before the exporter builds its manifest.
  Compare independently across all active adapters, including a live Goose
  edit. Report unassigned records and unexpected schema changes.
- [ ] Exercise live creation, append, rename, late edit, truncation, compaction
  and new attachments. Retain conservative edit checks until a trustworthy
  change signal and reconciliation agree. Measure inventory and prefix reads
  as well as new payload and indexing costs as unrelated history grows.
- [ ] Prove final capture before temporary worker teardown. Physical
  logout and disconnect remain explicitly unverified. Preserve access to
  the active sender during staging.
- [ ] Extend ownership lookup to every revision, shared attachment, replica,
  queued transfer and temporary copy. Verify confirmed removal with zero
  unrelated payload reads, survivor checks, delayed replay, offline reconnect
  and another rebuild. Recheck approval on changed scope.

[Plan 0013](0013-local-agent-archive.md) covers existing search operations,
[0016](0016-mac-conversation-coverage.md) covers Mac gaps,
[0018](0018-session-lineage-and-guided-removal.md) covers ownership and
[0019](0019-background-archive-removal.md) covers existing encrypted copies.
The new design must locate sessions independently of legacy backup scans.
