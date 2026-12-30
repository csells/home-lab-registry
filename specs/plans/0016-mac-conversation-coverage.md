# Mac conversation coverage

Status: active, reconciled 2026-12-29. Release `f77cbe0` added discovery
of custom stores. The [rollout](../research/2026-12-28-archive-qualification.md#mac-coverage-rollout)
verified two captures and all 3,921 files in the custom Goose store.
The [interrupted upload drill](../research/2026-12-28-archive-qualification.md#interrupted-upload-and-turn-coverage)
also verified recovery of 32 Goose sessions in isolation. Later changes to the
controller and reader are in [the architecture](../architecture/current.md#agent-conversation-archive).

## Remaining checks

Capture every agent conversation on the operator Mac and report gaps.
Verify consecutive **scheduled** captures through delivery, search and
pinned readback. Check the [original acceptance criteria](#acceptance-criteria)
on that path. Distinguish intentional removals from newly missing sources.
Rehearse the controller rollback and release the held predecessor only
after several good daily receipts.
Check the same source inventory against [hourly collection](0020-incremental-conversation-exports.md#hourly-collection-on-the-archive-vm)
separately. Two operator-started production rounds matched the census for
both enrolled sources. Scheduled evidence remains open.

## Acceptance criteria

- Everything production captures today is still captured.
- The custom Goose store and its attachments are captured, delivered, found by
  search and read back with matching bytes.
- A missed, deferred or lost conversation raises a warning. A known and
  reviewed one does not, and never hides the next one.
- The first run after the change reuses the current checkpoint, and the
  receiver accepts it without a rebuild.
- Credentials are not exported. Source stores are not modified.

## Known limits

These observations describe the [December rollout](../research/2026-12-28-archive-qualification.md#production-results).
Recheck them against [the session export design](0020-incremental-conversation-exports.md).
Keep each visible until the relevant source and receiver have been verified.

- Codex prompt history (`.codex/history.jsonl`) is archived but not searchable.
  Its sessions are searchable through their rollouts.
- `goose_databases` cannot be combined with this scan and is refused. Production
  does not use that setting.
- A thread that leaves the Codex projection database is not reported. Its
  rollout file is tracked separately. On December 28 every projected thread had
  a captured rollout.
- Applying an older receipt after a newer one discards the older one's
  unclassified names. The feed delivers in time order.
- Forty-eight Codex sessions from one private workspace appear twice in search,
  under the earlier name and the new profile name.
- A reviewed file that returns and is lost again stays reviewed.
- A changing count, such as missing attachments, sends another email.
