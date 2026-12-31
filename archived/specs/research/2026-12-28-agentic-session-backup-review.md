# Adversarial Review: Agentic session backup

This review describes the first pilot. [Later checks](2026-12-28-archive-qualification.md#follow-up-after-the-adversarial-review)
retested the findings on the revised Codex subset. Code links identify the
modules involved. The findings below describe their earlier behavior.

## Decision

**Do not ship this as the lab-wide archive. Continue the isolated Codex pilot.**
The pilot can build a searchable library from session exports alone. It drops
known reasoning effort, loses usable family links at the reader boundary and
misses queries that combine metadata with message text. Its acceptance check
also passed after the only change disappeared. Fix that check first. Keep
permanent removal open until each managed copy has independent evidence of
erasure.

## Claim Ledger

The claims are acceptance tests derived from the [vision][V] and plans
[0013][A], [0016][M], [0018][L], [0019][P] and [0020][E]. The pilot plan
explicitly limits its results to a subset. Confidence refers to the verdict.
A blocking gap prevents a fleet-wide claim. Narrow passes still require the
listed evidence before generalization.

| ID | Claim | Source | Status | Confidence | Actual proven scope | Blocking? | Closure evidence |
|---|---|---|---|---|---|---|---|
| C-001 | Newly observed sessions enter the library | [0020 §2][E] | ESTABLISHED NARROWLY | High | One real session omitted from the prior inventory produced four matching members | No | Observe live creation on each producer |
| C-002 | Later changes reach the export | [0020 §2][E] | ESTABLISHED NARROWLY | High | A title change and an appended rollout fragment | No | Exercise live edits, compaction and late attachments |
| C-003 | Unchanged members stay local | [0020 §2][E] | ESTABLISHED NARROWLY | High | Idle member payload was empty, inventory remained | No | Count all traffic on a mixed run |
| C-004 | Busy-source work scales with the change | [Capture changes][D] | FALSIFIED | High | A 573-byte append emitted 1,324,587 bytes | Yes | Measure one append as unrelated history grows |
| C-005 | Replay avoids duplicate indexing | [0020 §2–3][E] | ESTABLISHED NARROWLY | Medium | Repeat input and receipt, no crash injected | No | Interrupt each handoff and compare final postings |
| C-006 | Search can be rebuilt from session exports alone | [Find the conversation][V] | ESTABLISHED NARROWLY | High | Isolated Codex library, 15,847 files, zero source databases | No | Rebuild a mixed library from cold storage |
| C-007 | Recorded provider and model survive export | [Capture changes][D] | ESTABLISHED NARROWLY | High | All populated thread-level values matched | No | Compare per-turn changes across producers |
| C-008 | Known effort survives as structured metadata | [Capture changes][D] | FALSIFIED | High | 0 of 4,638 populated values exported | Yes | Compare every populated value and unknown |
| C-009 | Exported lineage drives family traversal and review | [0018][L], [Search][S] | FALSIFIED | High | Reader recovered 0 of 891 exported edges | Yes | Compare both directions with the source graph |
| C-010 | All eligible content and unique revisions are searchable | [Search][S], [0013][A] | UNPROVEN | Medium | Superseded files browsable, unique older text untested | Yes | Search text unique to each retained revision and attachment |
| C-011 | A query can combine metadata and transcript terms | [Search][S] | FALSIFIED | High | 0 of 10 split-file conjunctions matched | Yes | Positive and negative session and turn joins |
| C-012 | Every machine and producer is accounted for | [Coverage][F], [0016][M] | UNPROVEN | High | No reconciled registry-to-receipt inventory | Yes | Account for every source including short-lived workers |
| C-013 | Mirrors collapse without conflating independent sessions | [Capture changes][D] | UNPROVEN | Medium | Single-provider sample cannot establish identity across machines | Yes | Compare a mirror, a fork and independent same-title sessions |
| C-014 | Removal requires owner confirmation of the exact list | [0018][L] | ESTABLISHED NARROWLY | High | Wrong sender, thread, phrase and stale list rejected in tests | No | Check multi-part messages and resumed approvals |
| C-015 | Every approved copy can be permanently removed | [Removal][R], [0019][P] | UNPROVEN | High | Live absence and queued work, no final encrypted proof | Yes | Independent before/after membership and completed case receipts |
| C-016 | Deletion survives replay and preserves unrelated work | [Removal][R], [0020 §3][E] | UNPROVEN | High | File ownership checks only | Yes | Reconnect an offline source, replay old data and verify neighbors |
| C-017 | The deployed cleanup pass fits its resource limits | [0019][P], [Removal][R] | CONTRADICTED | High | One production pass terminated under memory pressure | Yes | Finish the largest legacy pass within budget and retry safely |
| C-018 | Qualification detects a missing source change | [0020 §2–3][E] | FALSIFIED | High | Both checks accepted an omitted rename | Yes | Independent source comparison must reject the omission |

Coverage: 18 load-bearing claims → Verification: 7 verified / 5 unconfirmed / 6 contradicted / 0 unchecked (7 + 5 + 6 + 0 = 18); Attribution: 18 supported / 0 uncited / 0 source-mismatched / 0 attribution-unconfirmed (18 + 0 + 0 + 0 = 18); artifact discloses its unverified or unsupported claims: yes.

All seven passes are narrow. Attribution counts traceable requirements, not
evidence of implementation. Plan 0020 discloses outstanding acceptance work.

## Findings (ranked, most decision-relevant first)

### [CONFIRMED] An omitted change passes both acceptance checks

- **Claim(s):** C-018, C-002, C-005
- **Severity:** blocker
- **Refutation / check:** In a private staging copy, use two actual title exports. Remove the sole rename from the second payload and its `files` and `revisions` entries. Run both commands below against a fresh library for each variant.
- **Observed:** Both commands exited 0 for intact input and for the omitted change. Both exited 1 when the manifest still declared the missing bytes.
- **Evidence / oracle / provenance:** The original pair supplies an independent known difference. [Export verification](../../backup/exporters/session_files.py) and [reader qualification](../../backup/qualify_codex_sessions.py) check declared members. The reader also looks up one identifier from a metadata file.
- **Counter-check / uncertainty:** The declared-but-missing control rules out unconditional success. The test demonstrates a blind spot in qualification. It does not demonstrate spontaneous data loss by the producer.
- **Impact:** A green run can publish a stale conversation without detecting the missing update.
- **Next action / closure evidence:** Derive the expected IDs, revisions and changed fields from consistent source reads. Require failure on omission or substitution even with equal member counts, and success on intact replay.

```sh
python3 backup/exporters/session_files.py --verify "$DELTA"
python3 backup/qualify_codex_sessions.py --work "$FRESH" --machine "$LABEL" "$FIRST" "$DELTA"
```

### [CONFIRMED] The removal reader cannot see the exported family graph

- **Claim(s):** C-009, C-015, C-016
- **Severity:** blocker
- **Refutation / check:** Compare every pair from `SELECT child_thread_id, parent_thread_id FROM thread_spawn_edges` with exported parents, then run `session_links.links` on metadata and `thread_purge.recorded_links` on all 15,847 exported files.
- **Observed:** All 891 edges spanning 118 parents survived export. Both readers returned zero edges from this export-only library.
- **Evidence / oracle / provenance:** The native table is the reference. The [writer](../../backup/exporters/codex_sessions.py) emits parents in metadata. The [removal reader](../../backup/thread_purge.py) skips that file before [checking descendants](../../backup/thread_purge.py).
- **Counter-check / uncertainty:** A different native mix produced 18 launch links and one copy link. A live source may still supply evidence. This test establishes a gap when the export is the surviving source. It does not establish a mistaken live deletion.
- **Impact:** A family review can omit known descendants once the original machine disappears.
- **Next action / closure evidence:** Use the same typed graph for browse, search and removal discovery. Compare exact edge sets and inverse navigation after an export-only rebuild. A newly discovered child must trigger review before it can enter deletion scope.

### [CONFIRMED] Known reasoning effort disappears from session metadata

- **Claim(s):** C-007, C-008
- **Severity:** blocker
- **Refutation / check:** Join native `threads` to exported metadata by ID. Compare `model_provider`, `model` and `reasoning_effort` field by field, retaining nulls.
- **Observed:** All 4,651 provider values and 4,647 populated models matched. Four models were null. The exporter omitted every one of 4,638 known effort settings spanning six values.
- **Evidence / oracle / provenance:** Native SQLite rows and per-session JSON were compared independently. The [metadata selection](../../backup/exporters/codex_sessions.py) omits effort. All 4,651 metadata files were represented in search.
- **Counter-check / uncertainty:** Eleven of 20 sampled rollouts contained an effort key. Incidental text cannot establish the effective setting for a given turn. Thread-level parity alone would still leave mid-session changes untested.
- **Impact:** A search by reasoning effort cannot reliably find the work even with complete file indexing.
- **Next action / closure evidence:** Preserve known settings and their origin at session and turn level. Compare all six values, unknowns and a real mid-session change, then check filtered search after rebuilding.

### [CONFIRMED] A session matching both terms disappears from search

- **Claim(s):** C-010, C-011
- **Severity:** blocker
- **Refutation / check:** In ID order take the first ten eligible sessions with 10–100 kB projections and distinct metadata and message terms. Scope collection search to each current folder. Compare the terms alone, together, with explicit AND and with OR.
- **Observed:** Both terms separately found the expected files in 10 of 10 cases. Neither form of conjunction returned a hit in any case. OR and same-file AND passed all ten. Nine metadata terms came from provider and one from working directory.
- **Evidence / oracle / provenance:** Independent term presence in staged members supplied the expected session IDs. [Collection search](../../backup/archive_index.py) joins file hits by location. Its [provider filter](../../backup/archive_index.py) uses a folder name.
- **Counter-check / uncertainty:** An impossible provider narrowed results. Unsupported model, effort, machine and parent parameters left the same first 200 hits. These probes test the requested experience, outside the advertised filter set. An older title remained browsable and its text survived in a newer file. Eleven candidate missing terms also survived a rollout change. Unique earlier text remains unproven.
- **Impact:** Even accurate file-level indexing cannot answer the example question in the vision.
- **Next action / closure evidence:** Join typed metadata, turns and revisions by stable identity. Pass the ten conjunctions, reject unrelated sessions with one term each, and return exact matching turns and historical revisions through both clients.

### [CONFIRMED] Encrypted cleanup exceeded the deployed worker's memory budget

- **Claim(s):** C-015, C-017
- **Severity:** blocker
- **Refutation / check:** Compare the service result, memory peaks, worker lock, timer, committed receipt, receiver health and process I/O. Distinguish a previous queue result from the active pass.
- **Observed:** The production journal recorded an out-of-memory kill at 19:31 PT on December 28. Peak memory was 498.8 MiB and peak swap was 465.3 MiB. The timer retried at 19:32. At 19:52 the retry had streamed about 7.01 GB of a 12.87 GB older snapshot. Neither case had final proof.
- **Evidence / oracle / provenance:** The service manager recorded signal 9 and `oom-kill`. The capture succeeded and the receiver matched the committed snapshot. The sole freshness discrepancy matched a reviewed removal. The retry held the worker lock and its child advanced 53 MB in five seconds.
- **Counter-check / uncertainty:** Progress on one snapshot gives no overall percentage. The failure applies to the deployed worker. The candidate changes [scan memory use](../../backup/purge_scan.py) and [filtering](../../backup/exporters/purge_filter.py). A bounded component test cannot establish whole-pass completion or identify the allocation that caused the kill.
- **Impact:** Search can be empty for an approved session while encrypted copies remain unverified. A timer retry can repeat expensive reads.
- **Next action / closure evidence:** Record revision membership as changes arrive. Test legacy cleanup separately at the deployed memory limit, including interruption, restart, verification of surviving data and independent final evidence for each case.

### [CONFIRMED] A small append still sends a whole rollout

- **Claim(s):** C-001, C-002, C-003, C-004, C-005
- **Severity:** major
- **Refutation / check:** Instrument [capture_group](../../backup/exporters/session_files.py) on 20 real rollouts with cloning disabled. Replay a real file's last 573 bytes after its 1,324,014-byte prefix. Separately invalidate the history generation and remove one session from the prior inventory in memory.
- **Observed:** The append emitted 1,324,587 bytes. The unchanged 8,950,076-byte set took 40 reads totaling 17,900,152 bytes and sent no members. The forced fallback fingerprinted 4,113 histories and increased process read counters by 5,162,472,299 bytes in 7.07 seconds. Only four files totaling 601,777 bytes were emitted, all with expected digests.
- **Evidence / oracle / provenance:** Real source sizes, emitted members, instrumented reads and Linux `rchar` measure different costs. [History reuse](../../backup/exporters/codex_sessions.py) depends on matching generation and inventory. [Projection](../../backup/exporters/codex_projection.py) compares history when that shortcut fails.
- **Counter-check / uncertainty:** A title rename and its retry each produced the same 278-byte member. Idle capture still carried a manifest measured at 2.91 MB in [staging][E]. The fallback was forced. Logical reads are neither physical disk traffic nor bytes stored after deduplication. These tests rule out a full retransmission on every run.
- **Impact:** Incremental file selection works. Busy sessions can still dominate collection time and traffic.
- **Next action / closure evidence:** Track verified append offsets or immutable turn ranges and invalidate them on edits or truncation. Measure source reads, manifest, wire bytes, stored bytes and indexing separately for idle, append, rename and rewrite as the corpus grows.

### [CONFIRMED] The pilot and the deployed capture have different coverage

- **Claim(s):** C-006, C-012, C-013
- **Severity:** blocker
- **Refutation / check:** Compare the live registry inventory, current capture manifest, archived source labels and independent export-only rebuild. Inspect enrollment and qualification boundaries.
- **Observed:** The isolated Codex library contained 15,847 files with no raw databases. The production native payload still included three databases totaling 3.93 GB of 5.88 GB before compression. The current receipt lacked a producer inventory. Historical machine labels and active registry records did not establish a one-to-one accounting.
- **Evidence / oracle / provenance:** Read-only registry and receiver checks. [Fleet discovery](../../backup/exporters/fleet_inventory.py) depends on configured capabilities or mappings. [Capture](../../backup/local_capture.py) can omit that inventory. [Qualification](../../backup/qualify_codex_sessions.py) deliberately restricts input to isolated Codex exports.
- **Counter-check / uncertainty:** A machine record need not run agents. A historical label need not represent a current machine. Subtracting these populations cannot establish a count of missing machines. Native payload size describes one capture, not net storage growth.
- **Impact:** A healthy receipt cannot establish universal coverage, mirror deduplication or readiness to retire legacy formats.
- **Next action / closure evidence:** Join every capable machine, profile and store to a receipt and indexed watermark or an explicit exception. Exercise a transient worker and compare a cross-machine mirror with an independent fork. Rebuild from those exports without native databases.

### [SUSPECTED] A session absent from the library may never clear encrypted history

- **Claim(s):** C-015, C-016
- **Severity:** major
- **Refutation / check:** Trace [empty ownership](../../backup/thread_purge.py) through the [absent preview](../../backup/thread_purge.py) into [case execution](../../backup/removal_case.py).
- **Observed:** An absent preview can lack the library digest. The case tool conditions its encrypted step on that digest and otherwise retains an unchecked result.
- **Evidence / oracle / provenance:** Static path through the working tree. The [completion check](../../backup/removal_case.py) requires a purged result.
- **Counter-check / uncertainty:** Another source or prior journal could supply a digest. No historical-only case was applied. The code appears to keep the case open safely.
- **Impact:** A live-only session or one surviving solely in older snapshots could remain unresolved.
- **Next action / closure evidence:** Establish separate tests for verified never-captured and history-only sessions. Require authenticated evidence of absence or cleanup for each location without extending the approved list.

### [SUSPECTED] One blocked case may leave a whole batch marked partial

- **Claim(s):** C-015, C-017
- **Severity:** major
- **Refutation / check:** Trace the [aggregate result](../../backup/purge_history.py), [resubmission](../../backup/purge_history.py) and [queue drain](../../backup/purge_history.py).
- **Observed:** The worker assigns a single result to all pending jobs. Subsequent passes skip partial jobs. Resubmission returns the stored result.
- **Evidence / oracle / provenance:** Static control flow. No mixed-outcome execution was witnessed.
- **Counter-check / uncertainty:** Shared data can make a common block correct. The risk concerns two independent cases where only one has a blocker.
- **Impact:** An unrelated case may lack an accurate completion report and a repaired case may lack a retry path.
- **Next action / closure evidence:** In isolation, demonstrate one blocked case and one independently verifiable success. Resolve the blocker and prove only outstanding work resumes under its original scope.

### [RULED OUT] An ordinary reply or stale review authorizes removal

- **Claim(s):** C-014, C-016
- **Severity:** blocker
- **Refutation / check:** Rerun the [owner and scope tests](../../backup/test_removal_case.py). Check export paths against the expected owner and an unrelated exclusion.
- **Observed:** Wrong sender, wrong thread, altered phrase, generic agreement and changed scope failed. All 15,847 staged members mapped to the expected exclusion and none matched the unrelated one.
- **Evidence / oracle / provenance:** Existing isolated tests exercise [approval](../../backup/removal_case.py) and review revalidation. The ownership check used staged members for 4,651 session identities.
- **Counter-check / uncertainty:** These checks cover the tested inputs only. Multi-part messages, disconnected sources, delayed transfers, shared attachments and recovery after an interrupted removal remain open.
- **Impact:** Keep the owner and scope checks. They establish permission and do not certify erasure.
- **Next action / closure evidence:** Reject ambiguous multi-part approval. Verify the approved family remains absent after reconnection, replay and reindexing while an unrelated neighbor remains intact.

## Next Evidence / Remediation

| Priority | Action | Type | Fixes | Owner/context | Closure evidence |
|---|---|---|---|---|---|
| 1 | Independently compare native changes with exported and indexed records | fix tests | C-001–005, C-018 | Producer and receiver qualification | Omission and equal-count substitution fail, intact and interrupted replay converge |
| 2 | Export effective settings and consume typed lineage everywhere | fix implementation | C-007–009, C-014–016 | Producer, browser and case tool | Source equality, 891 edges traversable both ways, changed scope stops |
| 3 | Index by session, turn and revision with field filters | fix implementation | C-010–011, C-013 | Search and clients | All ten conjunctions pass, cross-session negatives fail to match, unique prior text found |
| 4 | Bound legacy cleanup and verify each approved case separately | fix implementation | C-015–017 | History worker and case tool | Memory-limited pass, mixed outcomes, interrupted retry, independent proof and surviving neighbors |
| 5 | Measure and reduce busy-source work and record snapshot membership | fix implementation | C-003–005, C-017 | Export, transfer and history | Cost curves for one append, full rewrite and one targeted removal |
| 6 | Reconcile the fleet and prove mixed-provider parity | gather evidence | C-006, C-010, C-012–016 | Registry and each producer | No unexplained sources, cold rebuild, mirror and offline replay checks |

Start with the omission test. It is small and improves the accuracy of every
subsequent result. Metadata and lineage are the next highest leverage because
both search and removal consume them. The larger search and legacy cleanup
changes can proceed independently once those contracts are clear. Prioritize
bounded cleanup for pending cases. Keep existing history covered during the
transition. Defer broad backfill until parity checks can catch omissions and
reintroduced content. Begin the fleet census early and repeat it at acceptance.

## Scope & Calibration

Reviewed the December 28 working tree based on `d8cc662`, including uncommitted
export, receipt, index and cleanup changes. Three independent passes examined
incrementality, search and removal. The lead repeated the omission control,
source metadata comparisons, lineage readback and filter probes, and compared
registry and controller evidence. The staged exporter, latest-search module
and qualifier matched the checkout by SHA-256. This is a spot check of three
files. The deployed rollover worker is a separate version.

The disposable Debian 13 x86-64 guest ran Python 3.13.5 against verified
Codex data. Native tables supplied the reference for field and edge equality.
Manifest consistency and file digests establish transport integrity only.
The command pair above exercised a fresh reader. The [CI discovery commands](../../.github/workflows/test.yml#L13)
were rerun with bytecode disabled.

```sh
python3 -B -m unittest discover -s backup/exporters -v
python3 -B -m unittest discover -s backup -v
```

Of 203 distinct tests, 74 exporter tests and 120 other archive tests passed
in the main runs with optional tools available. Three more passed separately
as a read-only reader on the published staging library. **197 passed and six
remained unexercised.** Three require segmented local capture and search,
two need mixed removal policy or isolated BB and mirror data, and one needs
a retained rewrite. These totals exclude unrelated platform suites.

Production checks used registry listing, archive status, capture and delivery
receipts, service and timer state, filtered journal events, lock ownership and
process counters. No production changes or removal attempts were part of the
review. The live observations are time-bound. Recheck final receipts before
drawing conclusions about pending jobs.

The source sample contained no separate attachment rows. No complete mixed
provider migration, live turn-by-turn transition, destructive fleet rehearsal,
offline replay, browser parity check or full candidate cleanup under production
limits was established. The ten query cases are targeted counterexamples,
not an estimate of general search recall. Alternate lineage evidence could
reduce the live impact of the reader gap. Only an export-only comparison
can retire it. The two suspected case paths require isolated execution.

[V]: ../vision/agentic-session-backup.md
[D]: ../vision/agentic-session-backup.md#capture-changes-as-they-happen
[S]: ../vision/agentic-session-backup.md#search-the-whole-record
[F]: ../vision/agentic-session-backup.md#cover-every-machine
[R]: ../vision/agentic-session-backup.md#forget-a-session-on-demand
[A]: ../plans/0013-local-agent-archive.md
[M]: ../plans/0016-mac-conversation-coverage.md
[L]: ../plans/0018-session-lineage-and-guided-removal.md
[P]: ../plans/0019-background-archive-removal.md
[E]: 2026-12-28-archive-qualification.md#initial-codex-pilot
