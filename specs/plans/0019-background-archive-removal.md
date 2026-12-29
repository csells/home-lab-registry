# Background archive removal

Status: active, reconciled 2026-12-28. The queue and delivered-capture
replacement are installed. The [production scan](../research/2026-12-28-archive-qualification.md#controller-releases)
ran out of memory. A bounded scanner passed a component check in staging.
Neither that check nor a queued result establishes erasure.

## Existing encrypted backups

- [ ] Follow both approved removals to independent final results. Check
  receiver receipts, the worker and its locks before interpreting a saved
  result. Reconcile only through the original [case procedure](../../.bb/skills/agent-home-lab-search/references/removing-a-session.md).
  A queue retry must preserve scope. Verify unrelated files and the recovery checkpoint.
- [ ] Exercise a complete large legacy snapshot under the deployed memory
  limit, including Restic, scratch space, interruptions and restart. Measure
  cold and warm passes and confirm the scheduled checkpoint index is reused.
- [ ] Run the [batch and rollover drills](../../backup/qualify_thread_purge.py)
  with mixed outcomes. A blocked case must not prevent an independent success.
  Verify retry after repair, history-only and never-captured cases. Check the
  first applicable live replacement, delivery identity and next incremental run.
- [ ] Verify monitoring distinguishes approved exclusions from genuine gaps
  while reporting new omissions. Preserve the earlier layout checks from
  [plan 0018](0018-session-lineage-and-guided-removal.md).

[Plan 0020](0020-incremental-conversation-exports.md) owns removal by session
identity in the new archive. Existing backups remain covered independently.
