# Background archive removal

Status: active, reconciled 2026-12-29. The queue and delivered-capture
replacement are installed. The [production scan](../research/2026-12-28-archive-qualification.md#controller-releases)
ran out of memory. A bounded scanner passed a component check in staging.
Neither that check nor a queued result establishes erasure.

## Existing encrypted backups

- [ ] Keep the original two encrypted results unverified unless independent
  final receipts establish completion. The owner redirected removal to the
  new archive. Do not restart the old jobs. Check receiver receipts, the
  worker and its locks before interpreting any saved result. Reconcile only
  through the installed release `4c9ab1c` case tool and its guided
  [removal procedure](../research/2026-12-28-archive-qualification.md#lineage-and-guided-removal).
  Verify unrelated files and the recovery checkpoint.
- [ ] Exercise a complete large legacy snapshot under the deployed memory
  limit, including Restic, scratch space, interruptions and restart. Measure
  cold and warm passes and confirm the scheduled checkpoint index is reused.
- [x] Exercise interruption, delayed delivery, receipt validation and the next
  incremental capture in [isolated batch and rollover drills](../research/2026-12-28-archive-qualification.md#replacing-the-current-capture).
- [ ] Extend the [drills](../../backup/qualify_thread_purge.py) to mixed
  outcomes. A blocked case must not prevent an independent success.
  Verify retry after repair, history-only and never-captured cases. Check the
  first applicable live replacement, delivery identity and next incremental run.
- [ ] Verify monitoring distinguishes approved exclusions from genuine gaps
  while reporting new omissions. Preserve the earlier layout checks from
  [plan 0018](0018-session-lineage-and-guided-removal.md).

[Plan 0020](0020-incremental-conversation-exports.md) owns removal by session
identity in the new archive. Existing backups remain covered independently.
