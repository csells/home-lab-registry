# Permanent thread purge

Status: active, 2026-12-27. **Do not deploy or apply this candidate.** It passed
its own tests on staging, then failed an adversarial review. Production still
runs the release recorded in [plan 0013](0013-local-agent-archive.md) and has
no purge support. [Plan 0018](0018-session-lineage-and-guided-removal.md) replaces its
ownership guesses with recorded links and an approved list.

## Review findings

Each one was reproduced. The checked items below describe what was built, not
proof that the acceptance criteria hold. [Plan 0018](0018-session-lineage-and-guided-removal.md)
carries the work, and nothing is deployed.

| # | Finding | State in the candidate |
| --- | --- | --- |
| 1 | It can delete the only full copy of a session it says it keeps. It also treats a bare session ID as unique, and Goose reuses small numbers. | Fixed. Sessions are listed explicitly, only unique IDs can stand for one, and a last full copy is declared in the review. |
| 2 | It stops halfway if the library has an older tree without its marker, which production does. | Fixed. It checks before changing anything and handles unmarked trees. |
| 3 | It drops the delivery marker of a capture not yet delivered, which then blocks later deliveries. | Fixed. It answers `awaiting_delivery`. |
| 4 | It misses BB child threads. The archive recorded no parent for any thread. | Fixed for threads BB still has. Links for threads deleted earlier are lost. |
| 5 | It misses sessions a thread started from a shell. | Recorded once the hooks are enrolled. Until then the investigating agent looks for them. |
| 6 | It passes snapshots in the older layout as clean. | Fixed. It searches them and rewrites the ones that hold the session ([evidence](0018-session-lineage-and-guided-removal.md#older-backups)). |
| 7 | It does not report several places on the Mac that it never searched. | Fixed. Each place is searched or explained. |
| 8 | An unfamiliar database column can stop every later capture. | Fixed. The database is kept whole and reported. |
| 9 | Deleting by folder is too broad when threads share a workspace. | Fixed. Only listed files go, each checked by hash, apart from the folders BB deletes with a thread. |

## First review

An earlier review of the first candidate failed it in both directions. A
session that reused a purged filename was deleted. A purged session that
moved to a new filename survived. The cause is one design choice: the
candidate permanently blocked filenames. This plan replaces that with
verified ownership.

## Acceptance

For a thread that the owner asked to erase:

1. Every copy the purge can reach is gone, including earlier versions,
   rendered transcripts, search entries, rows in shared databases and
   encrypted snapshots.
2. Every other observation is still present with the same bytes, and can
   be restored from the backup repository alone.
3. The set removed equals the set shown in the approved preview.
4. Both still hold after later captures and after replaying old receipts.
5. Any store that was not erased is named. The operation reports
   `complete` only when no store is blocked or unchecked.

Conversations owned by another thread stay, even when they quote the purged
one. Bytes shared with another owner stay. Uncertain ownership stops the
purge before it changes anything.

## Work

### Prevent loss of unrelated data

- [x] **Identify by content.** Decide ownership from the ID in the path, the
  ID recorded in the file and BB's own metadata. Remove filename
  exclusions. A file whose IDs disagree is unresolved: keep it and
  report it. BB names Pi files with its own ID while Pi records another
  one inside, so treat that pair as an alias and not as a conflict.
- [x] **Remove references, not matching bytes.** Delete exact observations.
  Drop an object only when nothing refers to it.
- [x] **Prove recovery before deleting.** Before any snapshot is forgotten,
  require every location in the new checkpoint to resolve in the
  snapshots that will remain. Restore on an empty root from only the
  repository and the checkpoint, then compare every surviving byte.
- [x] **Survive interruption.** Finish an interrupted index exchange before
  recording a purge. Resolve replacements correctly while two
  generations of them exist.

### Complete the erasure

- [x] **Follow derived copies.** Remove rendered transcripts whose recorded
  source path or source digest belongs to the thread.
- [x] **Include the sessions it started.** Codex sub-agents and reviewers have
  their own IDs, and BB records none of them. Follow the parent named in each
  header, at any depth. Keep forks. This was found during verification: in the
  production archive 4,150 of 4,675 Codex sessions are children of another.
- [x] **Include the thread's own storage.** Remove sessions captured from the
  thread's BB storage or workspace unless another BB thread owns them.
- [x] **Edit shared stores by row.** Remove the thread's rows from Codex
  databases and from the Claude and Codex prompt histories. Prove all
  other rows are unchanged and compact the file. Update the locations of
  other sessions that refer to a rewritten prompt history.
- [x] **Scrub capture reports.** Remove the thread from every coverage list,
  including lost and unclassified members.
- [x] **Account for every store.** Preview and erase the provider files and
  prompt histories on the source machine. List each remaining store as
  erased, absent, kept because it is shared, blocked or unchecked.

### Verify

- [x] Turn each review failure into a test that fails on the old code.
- [x] Exercise the installed candidate on the disposable staging VM with
  isolated copies of real sessions. Compare complete before and after
  inventories. Run two purges that share a snapshot, interrupt at each
  boundary, replay old receipts and run two later captures.
- [x] Update the search skill, the runbook and the staging record.

## Verification

The [qualification drill](../../backup/qualify_thread_purge.py) runs the real
collector, restic, receiver, library and Recoll index on a disposable guest. It
uses 470 observations exported from the archive and Codex databases reduced to
a few real sessions. Expected results come from the exported rows and not from
the purge code. The repository was local, so Drive itself was not exercised.

| Case | Result |
| --- | --- |
| Pi thread with an attachment another thread also has | Exactly 14 observations removed, 456 kept. No trace in any restored snapshot. |
| Killed after each of 5 library steps, and after every backup, forget and prune | Each run finished on retry with the same result. |
| Capture taken before the purge and delivered after it | Delivered without bringing the thread back. |
| Two later captures, with the source moved to another name and its old name reused | The thread stayed out. The unrelated session was kept. |
| Codex threads with children and a grandchild, in two shared databases | Only their rows removed, in every remaining capture. No trace outside the older layout. |
| Second purge over the same snapshots, with a shared Claude history | Only that session's prompts removed. |
| Restore on an empty root from the new backups alone | Same manifest as the live library, every byte verified. |
| Survivors made unresolvable on purpose | Refused before any snapshot was forgotten. |
| Thread in snapshots with the older layout | Reported `partial`, "older capture layout". Now rewritten, see [plan 0018](0018-session-lineage-and-guided-removal.md#older-backups). |

The installed candidate then ran the same purge through the operator, with its
forced-command keys and separate service users. It replaced 3 captures, retired
6 snapshots and kept 143 of 143 other files recoverable. A second operator
purge then removed the 53 observations of a Codex family and kept the other
403. It ended `partial`, because that thread is also in the older layout. A
scan found neither thread anywhere else, and `restic check --read-data` passed.

The source command erased one Pi file and a Codex family of five sessions from
a private copy of a home folder. All 75 of the family's database rows went and
the prompt histories lost only its lines. Codex also refreshed some timestamps,
as it does on any start with that reduced copy. On the live Mac only the
preview ran. It takes about 45 seconds.

The drill found four defects, now fixed. A read-only look at a WAL database
left an extra file in the capture. The recovery check counted snapshots that
were about to be forgotten. Earlier index updates had left a purged path in the
unused space of the locator, which then traveled into the new checkpoint, so
the purge now rebuilds that file. One thread's older snapshots also made every
later purge report `partial`. Each purge now reports only its own blockers.

The candidate was then merged with the newer collector and receiver from
[plan 0016](0016-mac-conversation-coverage.md). That release writes BB event
gaps as the thread ID followed by a description, which the report filter did
not recognize, so a purged ID could have stayed in a manifest. This is fixed.
All five drill parts and the Linux suites passed again on the merged code. The
operator run above used the candidate from before that merge.

## Known limits

- BB has no command to delete an attachment, so those stay `blocked`. They are
  matched by content, which also finds another thread's copy of the same file.
- Provider files on other machines are `unchecked`.
- The time and scratch space for the production repository are not measured.
  Rewriting a backup needs room for one copy of it.

## Out of scope

Snapshots written before the current capture layout were out of scope here.
[Plan 0018](0018-session-lineage-and-guided-removal.md#older-backups) covers them.
Deploying the candidate and purging the production archive follow the usual
promotion approval.
