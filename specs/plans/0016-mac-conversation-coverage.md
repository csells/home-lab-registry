# Mac conversation coverage

Status: active, opened 2026-12-28 UTC. Release `f77cbe0` has run in production
since 03:21 UTC that day. It replaced the capture release `70d8dcc` and the
reader `5863f6d`.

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
- [x] Rehearse the whole path on a disposable guest: SSH capture, encrypted
  snapshot, commit, freshness check, delivery to a copy of the production
  library and index, search, pinned read, an ordinary second run and rollback.

### 3. Independent review

- [x] Review the code for silent loss, by a reviewer who had not written it.
- [x] Fix the blocking findings with a regression test for each.
- [x] Review the fixes. Three more passes found further faults. All that block
  an install are fixed.

### 4. CI

- [x] Pass the full workflow on `5da1944`, including the macOS job. Its first
  attempt was cancelled because no runner picked it up.
- [x] Pass the full workflow on `f77cbe0`, including the macOS job.

### 5. Production

- [x] Prepare the install and rollback scripts. The Mac and reader rollbacks
  were rehearsed. The controller rollback was not.
- [x] Install the exporters, controller, monitor, receiver and policies together.
- [x] Verify a capture through the Backrest plan and its hooks, delivery by the
  regular timer, search for the custom store and a pinned read.
- [x] Record the release and its rollback in the registry and in
  [the architecture](../architecture/current.md#agent-conversation-archive).
- [x] Remove the staging guest, its copies of the archive and its keys.
- [ ] Verify the next captures started by the daily schedule.
- [ ] Release the held predecessor after several good daily receipts.

### Production results

| Step | Result |
| --- | --- |
| First capture, three sources | Committed in 20 minutes, no gaps |
| First delivery | 68 minutes on the regular timer, health clean |
| Second capture, two sources | Committed in 14 minutes, no gaps. Delivered in 21 minutes, health clean. |
| Custom Goose store | 32 sessions and 15,381 messages, all found by search. All 3,921 files read back with matching digests. |

Reading back from Drive took most of the delivery. Each small file is a separate
request, and one Goose session holds 3,404 saved tool outputs. The whole folder
is sent again when that session changes.

One of the three sources was retired between the first and second captures,
because its guest was decommissioned. The controller stopped expecting it and
the receiver did not, so the receiver refused the capture. The next attempt
passed after its list was corrected. The 1,321 files of the retired source are
still in search. The [archive guide](../../backup/README.md) now lists every
place to change.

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
| BB prunes and trims its own stored events after each turn. | Every active thread would have raised a false alarm on every capture. | Compare the events that BB keeps, and the full text of messages. |
| Archiving a Codex thread moves its transcript to another captured folder. | Each archived thread would have been reported as lost. | The same conversation under another captured path counts as present. |
| A deleted BB thread could not be marked as reviewed. | One deletion would have warned for good. | A reviewed list on the controller's BB source. |
| Receiver health ignored the reviewed legacy counts. | The alert would have stayed open. | Only a higher count warns. |
| A pattern for temporary credential names backtracked. | One unusual file name could have hung every capture. | A linear pattern, with a timing test. |

Results on December 28 UTC, from the production checkpoint: no file that
production captures was dropped, coverage had no problems, and all 573 BB
threads verified. The Mac has one live Goose store. The other databases of that
name are test and restore copies. The capture took 53 seconds and sent 4.6 GB,
mostly the Codex databases. The BB export took 257 seconds and sent 5.0 GB,
because every thread is sent once to gain its event pin.

The full rehearsal used a verified copy of the production library (31,430
objects) and its live index:

| Step | Result |
| --- | --- |
| First capture of both sources | 388 seconds, then 125 seconds to store, restore and verify |
| First delivery | Accepted on the first attempt in 292 seconds, health clean |
| Custom Goose store | 32 sessions and 15,381 messages, equal to the source. All 3,921 files read back with matching digests. |
| Messages in changed BB threads, before and after | 6,989 compared, none lost or changed |
| Ordinary second run | 38 files and 9 threads, no warnings, delivered in 82 seconds |
| Rollback of the reader | The earlier 10,773 entries, index and pinned reads returned |
| Growth from the first delivery | 0.4 GB in the compressed library, 1.3 GB in the index |

The rehearsal covered the Mac's two sources. The other host's source has the
same exporter as before and was left out.

## Known limits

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
