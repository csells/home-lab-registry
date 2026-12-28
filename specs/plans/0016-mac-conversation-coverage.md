# Mac conversation coverage

Status: active, opened 2026-12-28 UTC. The code in `backup/` is a candidate.
Production still runs the capture release `70d8dcc` and the reader `5863f6d`.

## Goal

Capture every agent conversation on the operator Mac, and say so when one is
missed. Production selects files by a fixed list of paths. A Goose store in a
custom location matched none of them, so its conversations are not archived.

## Acceptance criteria

- Everything production captures today is still captured.
- The custom Goose store and its attachments are captured, delivered, found by
  search and read back with matching bytes.
- A missed, deferred or lost conversation raises a warning. A known and
  reviewed one does not, and never hides the next one.
- The first run after the change reuses the current checkpoint, and the
  receiver accepts it without a rebuild.
- Credentials are not exported. Source stores are not modified.

## Work

### 1. Enroll what should exist

- [x] Inventory the Mac by file name, independently of the scanner.
- [x] Pin each live store and list the required profiles in the private policy.
- [x] List the BB threads and providers for the server source.
- [x] Review the files that are captured but are not conversations.

### 2. Run on the real Mac data

- [x] Capture from the current production checkpoint with the enrolled policy.
- [x] Compare the selection with what production captures.
- [x] Apply the result to a copy of the production catalog.
- [ ] Rehearse the whole path on a disposable guest: SSH capture, encrypted
  snapshot, commit, freshness check, delivery to a copy of the production
  library and index, search, pinned read, an ordinary second run and rollback.

### 3. Independent review

- [x] Review the code for silent loss, by a reviewer who had not written it.
- [x] Fix the blocking findings with a regression test for each.
- [ ] Review the fixes.

### 4. CI

- [ ] Pass the full workflow, including the macOS job. It was cancelled on the
  previous commit because no runner picked it up.

### 5. Production

- [ ] Install the exporters, controller, monitor, receiver and policies together
  after the staged candidate is approved.
- [ ] Verify a scheduled capture, its delivery, search for the custom store, a
  pinned read, and the next quiet run.
- [ ] Record the release and its rollback in the registry and in
  [the architecture](../architecture/current.md#agent-conversation-archive).

## Findings

The earlier candidate passed staging on synthetic conversations. The review and
the first run on real data found faults that those tests could not show.

| Finding | Effect | Resolution |
| --- | --- | --- |
| A filter for credentials also rejected folder names containing words such as `test`, `backup` or `auth`. Claude names each project folder after its path. | 86 files that production captures would have been dropped without a warning. | Only credential names are filtered inside a session folder. Everything the filter skips is reported. |
| Known files that are not conversations counted as gaps for good. | 926 standing warnings on the first run, and one email covers all gaps. | A reviewed list in the policy. A renamed transcript is identified by its first record. |
| One open gap silenced the alert for every later one. | A lost store would not have been reported. | Each gap has a mark. A new mark sends a new alert. |
| The receiver compared full import paths. The first captures were imported from other directories. | 3,626 conversations would have looked missing, and the first delivery would have been refused. | Match the producer's file name together with the content digest. |
| The receiver looked only at the newest record of a file. | One unchanged conversation, imported again under another name, would have refused the delivery. | Any record of the current version counts. |
| A replaced store kept its old pin. | A reviewed replacement could never clear. | The enrolled pin wins. |
| A linked profile beside a known store was taken for an alias. | Its sessions would have been missed quietly. | Only a link to a captured profile is an alias. |
| Transcript files in a format no rule selects were ignored. | A client that changes its format would go quiet. | They are reported as unmatched. |

Results on December 28 UTC, from the production checkpoint: no file that
production captures was dropped, coverage had no problems, and all 573 BB
threads verified. The Mac has one live Goose store. The other databases of that
name are test and restore copies. The capture took 53 seconds and sent 4.6 GB,
mostly the Codex databases. The BB export took 257 seconds and sent 5.0 GB,
because every thread is sent once to gain its event pin. In the copy of the
catalog, 12,008 declared members had no gap beyond those in the delivery that
production was still applying.

## Known limits

- Codex prompt history (`.codex/history.jsonl`) is archived but not searchable.
  Its sessions are searchable through their rollouts.
- A policy that uses `goose_databases` together with this scan would report its
  standard store as moved. Production does not use that setting.
- A thread that leaves the Codex projection database is not reported. Its
  rollout file is tracked separately.
- Applying an older receipt after a newer one discards the older one's
  unclassified names. The feed delivers in time order.
