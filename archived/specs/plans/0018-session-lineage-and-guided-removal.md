# Session lineage and guided removal

Status: active, reconciled 2026-12-29. Release `4c9ab1c` introduced
[guided removal](../research/2026-12-28-archive-qualification.md#lineage-and-guided-removal).
The [background worker](0019-background-archive-removal.md) handles encrypted
history separately. A successful library removal leaves those checks open.

## Lineage

Only provider, BB or recorded launch evidence establishes a relationship.
A quoted ID is a lead. Check inherited IDs against start times because a
long-lived process can pass stale context to an unrelated session.

- [ ] **Agents with no hook.** Pi, Goose, Gemini and others started from a shell
  leave no launch record. The marker reaches them, but nothing writes it down.
  Find a supported start event for each one in use on the lab, or report its
  sessions as "starter unknown".
- [ ] **Enroll the recorder** on each machine that runs Claude or Codex.
  Confirm delivery and distinguish an unknown starter from a root.
- [ ] **Verify link coverage for every provider.** The [owner index](../../backup/thread_purge.py)
  stores links alongside session members and the [reader](../../backup/session_context.py)
  queries them without walking files. [Family navigation](../research/2026-12-28-archive-qualification.md#live-collection-on-independent-storage)
  worked in staging. Compare the published links with native and recorded
  launch evidence for each provider.

## Carried from archived plans

[Plan 0017](archive/0017-thread-purge.md#acceptance) requires exact approved
scope, erasure of every reachable copy, recoverable unrelated observations
with identical bytes, replay safety and explicit accounting for every store.
Retain its [review findings](archive/0017-thread-purge.md#review-findings)
as regression cases. The [evidence](../research/2026-12-28-archive-qualification.md#older-backups)
covers isolated copies and older layouts.

- [ ] Verify ownership and removal of BB attachments. Preserve shared copies
  and report blocked or uncertain ones. Check provider files on other machines,
  including disconnected machines after reconnect. Do not infer ownership
  from a filename, identical bytes or a mention.
- [ ] Repeat the [survivor and interruption checks](archive/0017-thread-purge.md#verify)
  for the approved workflow, including a delayed receipt and two later captures.
  Account for lost pre-enrollment links and deleted BB parents explicitly.
  Measure scratch use with [plan 0019](0019-background-archive-removal.md).

## Production checks

- [ ] **First production removal.** Verify the encrypted history result and
  recovery checkpoint independently of the library result.
- [ ] **Time a backup removal.** The original synchronous scan held both writer
  locks for over seven hours. Measure the first queued pass and the cost of
  subsequent passes with the new index. Snapshot age alone cannot establish
  which sessions a backup holds.
- [ ] **Unlisted files in older backups.** The manifest shows only files the
  library indexed. Other files, and backups it never indexed, have not been
  seen. If one has no clear owner, that backup is reported and kept.
- [ ] **BB's own deletion.** Staging used a stand-in for `bb thread delete`. BB
  also leaves deleted text in unused space in its database until it reuses it.
- [ ] **Google Drive and production scale.** The [full-size family drill](../research/2026-12-28-archive-qualification.md#full-size-family-removal)
  covered a disposable session library. Verify older encrypted backups on
  Drive separately. The largest older backup holds about 13 GB of indexed
  files, and rewriting it needs that much scratch space.
- [ ] **More agent trials**, scoring both misses and wrongful claims. One trial
  shows the procedure can be followed, not how often agents get it right. It did
  not include sessions started from a shell or files on another machine.
