# 0020 Incremental conversation exports

Status: active, reconciled 2026-12-28. Only the Codex pilot has exercised
the new export, turn search and indexed removal preview together. The pilot
is isolated from production. Existing file capture for other providers
does not establish any of the gates below.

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
| BB | Export changed events and metadata independently. Preserve edits, attachments, parent and lifecycle links. Match provider mirrors once and verify real BB deletion. |
| Codex | Bound reads on busy stores and growing rollouts, test concurrent edits and attachment rows, and verify profiles beyond the pilot. |
| Claude Code | Split shared histories, retain subagents and saved tool output, and check settings and launch links across compaction. |
| Goose | Split shared records by owner and reuse unchanged assets when a session changes. Check custom stores and IDs reused across stores. |
| Pi and temporary workers | Distinguish native, bridge and worker identities. Verify journal continuity, final capture before teardown and parent attribution. |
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

## Remaining acceptance and rollout

- [ ] Compare native changes with received and indexed content independently.
  Reject an omitted change or equal-count substitution. Report unassigned
  records and unexpected schema changes. Verify a mixed raw capture with policy
  and a BB family with a retained mirror, the two outstanding test inputs.
- [ ] Exercise live creation, append, rename, late edit, truncation, compaction
  and new attachments. Retain conservative edit checks until a trustworthy
  change signal and reconciliation agree. Measure inventory and prefix reads
  as well as new payload and indexing costs as unrelated history grows.
- [ ] Verify scheduled observation-to-search latency. Interrupt collection,
  publication and delivery. Prove catch-up after logout, reboot and teardown.
- [ ] Compare browser and agent queries after a cold rebuild. Include a real
  mid-session model or effort change, negative queries, unique historical text,
  attachment text, exact pins, family navigation and a cross-machine mirror
  alongside a fork. Expose gaps and unindexable content to both clients.
- [ ] Extend ownership lookup to every revision, shared attachment, replica,
  queued transfer and temporary copy. Verify confirmed removal with zero
  unrelated payload reads, survivor checks, delayed replay, offline reconnect
  and another rebuild. Recheck approval on changed scope.
- [ ] Exercise migration and rollback on mixed sources in a disposable guest.
  Preserve prior pins, exclusions, producer, receiver and checkpoint. Check
  the first scheduled receipts for freshness, transfer size and removal cost.

[Plan 0013](0013-local-agent-archive.md) covers existing search operations,
[0016](0016-mac-conversation-coverage.md) covers Mac gaps,
[0018](0018-session-lineage-and-guided-removal.md) covers ownership and
[0019](0019-background-archive-removal.md) covers existing encrypted copies.
The new design must locate sessions independently of legacy backup scans.
