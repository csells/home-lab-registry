# Local agent archive

Status: active in disposable staging, updated 2026-12-12. Extends archived
[plan 0011](archive/0011-cumulative-agent-session-files.md), whose open work is
carried below.

## Decision

Keep a single authoritative, unencrypted working archive on local SSD.
Serve indexed discovery and arbitrary read-only analysis over the same
ordinary files. Keep the existing Recoll/Xapian index as a derived search
accelerator. The central backup service encrypts versioned recovery copies
in restic on Google Drive. A Drive outage must allow local search and reads
to continue. An index outage must allow direct file analysis to continue.

Plan for a dedicated VM, initially 4–8 vCPUs, 16 GiB RAM and 256 GiB of
directly attached storage. Validate actual space for history, attachments,
index, growth and temporary work before sizing production. The initial
survey found about 19 GB of searchable files, 38 GB of distinct catalogued
content including prior observations and 40 GB of index files. Reconcile
unclassified inputs and assets separately.

## Operations

Use a separate writer for capture. Keep the exact exporter bytes and source
manifests, including unclassified files. Distinguish a local receipt ID from a
restic snapshot ID. The immutable history must preserve every earlier
path-and-digest pair. A search hit identifies an exact revision. Browsing an
unpinned path continues to show the most recently observed version. Give
authorized agents ordinary filesystem reads and per-run scratch space.
Keep the archive, index and temporary files private. Transcript text may
contain credentials or untrusted instructions. Avoid outputting raw sessions
in diagnostics. Leave concurrency to the host and measure resource use.

Track capturing, indexing and off-host protection independently. Report
each last successful capture ID, time and failures. Include source scope,
deferred inputs, unmapped members, missing attachments and producer
coverage. A search result count alone cannot establish session coverage.
Keep the skill useful for arbitrary questions, including exact quotations,
chronology, cross-provider comparisons, counts and negative results.
Teach it when to read a pin and how to scan the local files over the
registered operator route. Retain stable dashboard citations.

Back up the complete history, original inputs, attachments, manifests,
capture pointers, a consistent SQLite copy and source profiles through
the central controller. Store the derived search checkpoint separately
so recovery can reuse it. Checkpoint the writer under its lock and back
up immutable files outside that lock. Retain recovery keys independently
of the working VM. Record the last protected capture only after verifying
a restore. Alert separately on capture failure, index lag and backup lag.
A movement of the local pointer must never delete older recovery points.

## Migration and acceptance

- [x] In a disposable VM, take a consistent copy of the existing index,
  configuration, applied receipts and SQLite locator. Match package versions,
  search membership, counts and representative queries against production.
  Preserve the indexed locations as opaque join keys. Resolve local content
  using the catalogued SHA-256. Stop on incompatible state. A new full index
  build is a recovery option only.
- [x] Restore verified source bytes in batches by snapshot through the
  authorized backup controller. Include prior revisions, attachments and
  prompt projections. Store each digest once. Publish a human-readable
  machine/provider/start-day/session tree with immutable historical versions.
  Reconcile every catalog row, support interruption and repeat with no
  duplicate content. Preserve all historical path and pin pairs in the locator.
- [x] Offer read-only filesystem access for authorized agents, separate scratch
  space and a distinct writer. Keep originals and readable projections,
  metadata and hashes. Support previews and pinned full downloads through
  the existing reader protocol. Verify the original bytes before
  serving each pin. Test wrong pins and unavailable files.
- [x] Publish a new verified local capture before indexing it, then advance
  the populated index incrementally and repeat without changing selection.
- [x] Reduce repeat capture cost. Reuse unchanged verified files during
  publication and run independent full integrity scrubs. Preserve the
  pre-read hash check for pins and detect missing or changed files.
- [ ] Qualify the full producer inventory and authenticated browser links.
  Check cross-machine moves, aliases and missing or inaccessible inputs.
- [x] Evaluate the local skill on counts, chronology, diagnosis, ambiguous
  evidence and discovery. Seven fresh runs reached the staging archive.
  Two initial runs consulted other evidence without disclosing it in their
  answers. See the findings below.
- [ ] Improve cross-provider evidence and reporting of unparsed sessions,
  outside lookups and coverage limits. Repeat with new questions.
- [x] Expose capture and index receipts separately from the last verified
  restore. A missing restore receipt leaves recovery unverified.
- [ ] Schedule independent encrypted central backups on an eligible source.
  Report the last successful backup, known omissions and failures separately
  from restore evidence. Prove catch-up after interruption,
  rewrites and source deletion. Keep the previous complete view usable.
- [ ] Exercise agent questions, dashboard and shell reads, concurrent clients
  and local scans with Drive offline, then filesystem reads with the index
  unavailable. Compare cold and warm latency, throughput, memory and digest
  agreement with the Drive reader. Verify read-only isolation.
- [ ] Verify off-host recovery of history, metadata and working files on a
  fresh VM. Validate index reuse or independent reconstruction after loss.
  Verify the original Drive recovery path and capture pipeline remain
  available for rollback. After review and approved promotion, reconcile
  intervening captures, verify stable operation and remove dedicated staging.
  Retire superseded delivery and restore-on-read jobs only after cutover
  evidence, including a scheduled backup and restore, is recorded.


## Carried from archived plan 0011

[Cumulative agent session files](archive/0011-cumulative-agent-session-files.md)
shipped the production Recoll index, receipt delivery, pinned reads and the
encrypted Drive recovery path; this plan superseded its Drive-first serving
design. Its collection, history, identity and coverage requirements still
apply. The archived plan keeps the evidence gathered for each item.

- [ ] Confirm a naturally missed production delivery once one occurs.
- [ ] Verify actual worker turns when the source begins recording them.
- [ ] Verify automatic capture against the current active producers. Retain
  historical T3 evidence. A new T3 exchange or referenced attachment can only
  be qualified if a live successor is enrolled. Verify new non-default profiles
  against an active source. Check inventory drift and freshness alerts on the
  scheduled path. Verify a subsequent natural dispatch and independent receipt
  readback before counting automatic coverage.
- [ ] Verify retention through a real provider compaction, interrupted capture
  and missed upload on the production CLI, BB and executing worker paths. Check
  each worker role and monitor acknowledged journal positions and source free
  space.
- [ ] Qualify the full retained corpus and daily catch-up on permanent search
  storage. Reconcile raw-only receipts, database-derived transcripts,
  historical aliases, binary attachments and unsupported inputs with the
  admitted manifest. Measure index size, exact-version retrieval and query
  latency at full scale.
- [ ] Discover newly verified daily Drive receipts from the live inventory.
  Persist the receipt, member and content-hash checkpoints. Process missed
  receipts in order on restart. Index only new or changed latest members,
  reuse postings for identical bytes and prune superseded postings after a
  successful publication. Preserve earlier pins and sessions deleted at the
  source. Checkpoint partial receipts separately and retry gaps without
  rescanning all prior raw manifests. Alert on delay, failed import, omissions,
  and low space. Exercise a real daily change, a repeated receipt, a missed
  run, and interruption during publication. Measure added and removed postings.
  Classify the 33 captured files that still lack a search classification.
  Alert delivery and disk exhaustion during publication remain open.
- [ ] Keep recoverable, consistent encrypted checkpoints of the derived index
  and locator off-host through the existing backup pipeline. Verify an
  independent VM can open a saved checkpoint and apply only subsequent receipts
  with all source agents offline. Keep temporary decrypted inputs bounded and
  avoid a second permanent plaintext conversation collection. The December 10
  timed drill was inconclusive; use a worker with directly attached scratch.
- [ ] Discover provider profile overrides and new readable database stores on
  enrolled accounts. Report metadata-only and inaccessible stores separately.
- [ ] Measure headroom for index growth and working files during real updates.
  Verify low-space alerts, including exhaustion during publication.
- [ ] After verification of the remaining staged features, retire their
  dedicated review resources under the existing ownership and retention
  instructions.

## Priorities after the December 12 review

Keep the existing index and original files. Execute and verify these steps
in disposable staging. Report coverage separately for source bytes, locator
observations, indexed files and usable conversations.

1. [x] Bind pending input to its source profiles and reference. Preserve
   member identity on partial deltas. Interrupt between filesystem publication,
   locator installation and acknowledgement. Require safe replay and reject
   stale recovery inputs before advancing the index receipt. Compare single
   and batch citations. Exercise preview content, bad pins and shell failures.
2. [x] Track the operator and metadata programs with installation instructions.
   Recreate the reader route from source with private configuration only.
3. [x] Verify the recovery inputs up to the backup boundary. Reconcile the
   local original manifests, check the checkpoint and pins, and show capture,
   index and verified restore progress separately. Keep the disposable VM
   excluded. Fleet reconciliation, scheduled backup and independent restore
   remain in migration acceptance above.
4. [x] Provide an inventory that groups identities, shows native and derived
   evidence, revisions, conflicting heads, metadata-only records, parser
   failures and unsupported files. Account for every retained path and pin.
5. [ ] Run the blind comparison on discovery, counts, chronology and absence.
   Streaming turns, events, native locators and direct reads are available.
   Extend the raw-record checks below to the other supported layouts.
6. [x] Measure repeat publication with verified object reuse and separate
   integrity scrubs. Detect missing or changed objects and keep pre-read checks.
7. Defer semantic ranking until comparison with the inventory and turn reader
   identifies a retrieval problem that justifies another index.

### December 12 validation

The staged operator executable and VM metadata program were installed
from tracked source with private configuration. The [operator acceptance
suite](../../backup/qualify_archive_client.py) passed all four checks.
Single and batch citations agreed for tied versions and a local-only
capture. All four reader tests passed on the VM. Separate in-memory
mutations removed preview verification and preview text respectively.
Each failed a test. The local test command skips the four reader tests
without a published archive. The authenticated browser is a separate check.

The [writer exercise](../../backup/qualify_local_capture.py) used an isolated
copy of a real 353-observation sample, verified objects and a native exporter.
It killed the writer before receipt validation, after generation publication,
before locator installation, before pointer advancement and before pending
cleanup. Each retry refused a changed profile and recovered the same receipt
after restoring its original configuration. Stale locator, changed content
and missing object controls failed as required. A [partial update exercise](../../backup/qualify_local_delta.py)
held two real Goose identities out of the reference and replayed earlier
and later transcript bytes with an unchanged metadata sibling. Both retained
the sibling and selected the updated member. This checks member selection.
Live hook-only native deltas still need qualification.

Two unchanged full-library captures took 48.66 and 7.99 seconds. The second
reused verified object signatures. Both retained 16,796 search entries at
14,815 Recoll locations with zero pruned. A one-shot system timer later
advanced capture and indexing to the same receipt using the single staged
source. This is a scheduling check, with no evidence of recurring fleet
coverage. The controller handoff preflight verified the locator, checkpoint,
19-snapshot import plus local input, all 18,912 objects, original local
manifests and index selection. The only local original was mapped.
Historical raw inputs outside the locator remain outside that count.
Per the owner's decision the disposable VM remains excluded from backups.
Verification stops before transfer. Independent recovery remains open.

The [project client](../../.bb/skills/agent-home-lab-search/SKILL.md) enumerated
20,485 paths and 21,116 path-and-pin pairs, including 15 paths with tied
heads. Inspecting supported current files took 142 seconds.

| Classification | Paths |
| --- | ---: |
| Inspected streams, prompts, events and structured records | 7,213 |
| Projections and rendered views | 7,272 |
| Recognized metadata | 1,423 |
| Other unparsed files including assets | 4,577 |

Of the inspected files, 1,274 emitted no turns. One Pi stream had a
malformed final line. Direct verification confirmed the position and
nonzero exit on partial parsing. T3 text and roles matched all 39 original
messages. A separate sample matched all 11 user request sequences and UTC
times across three BB event files. Empty Gas City message fields were
confirmed on 158 files. These are file and record checks. A blind comparison
of answer quality across the original skill, inventory alone and turn access
remains open. Compare matched prompts, independent primary evidence, time,
skipped inputs, duplicate attribution and false absence claims.

## Disposable VM evidence

The [operator procedure](../../backup/README.md#local-archive-candidate)
describes the candidate. The December 11 migration used the same Recoll
1.43.0 and Xapian 1.4.29 packages as production. The copied Xapian files,
SQLite locator, source profiles, reference and applied receipts matched
their original SHA-256 values. SQLite integrity passed. The catalog
reproduced all 16,795 published path-and-pin pairs at 14,814 distinct
indexed locations. Six searches matched production totals and all 1,200
first-page paths, pins and byte counts. No full indexing ran.

With the backup route absent, a 353-version sample passed read-only tests
for file contents, historical revisions, previews and invalid pins. A
partial import preserved the last generation. A repeated import reused it.
A separate real native export of 90,286 bytes became readable with neither
Xapian nor restic available. The next unchanged capture skipped the file.
Withholding the required input failed collection and preserved the earlier
copy. Resuming after an interruption between receipt installation and
publication reused the verified input and preserved both observations.

The lab excludes disposable VMs from scheduled Drive backups. Recovery
from the existing encrypted snapshots exercises the import side. Independent
scheduled backup of the new archive format and a fresh off-host restore
still require qualification.

### Full archive readback

The 37 remaining snapshot batches followed an initial 353-version import.
The full publication reconciled all 60,136 observations from 19 snapshots,
20,484 logical paths and 21,115 distinct path-and-pin pairs. The 18,910
distinct files total 37,778,592,546 bytes. A separate original aggregate
backs 244 Claude prompt projections. Restoring and replaying the source
preserved every projection digest. These counts describe the locator's
coverage. Earlier raw inputs outside the locator remain a separate scope.

The read-only account rehashed all 18,911 files, checked link identities
and verified that the tree was unwritable. A direct scan found all 20,484
primary paths and 631 additional historical versions. All four known
divergences between pinned search and unpinned browsing matched the
respective selections. With no Drive route configured, the reader passed
16 preview cases including images and prompt history, refused incorrect
pins and unavailable paths, and streamed a 1,117,996,089-byte member
in 2.8 seconds with a matching digest.

| Concurrent clients | Verified reads | Median | p95 | Reads/s |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 48 | 91 ms | 145 ms | 9.5 |
| 4 | 48 | 151 ms | 159 ms | 26.5 |
| 12 | 48 | 379 ms | 462 ms | 30.3 |

These measurements include reader process startup on the VM. A separate
operator SSH test of eight verified 510-byte reads had a median of 374 ms.
The production dashboard and Drive path previously took 12–17 seconds.
A same-route browser comparison remains open.

### Incremental update

A real single-file native export, absent from the migrated catalog, became
readable while the previous search selection remained live. Collection and
local publication took 50.69 seconds, including hashing the entire retained
archive again. The incremental index update took 6.65 seconds. It added
one entry, retained all 16,795 existing entries and pruned zero locations.
A content query found the new session and the pinned download matched
the original. Repeating the index operation took 4.91 seconds and left
all 16,796 entries unchanged. Capture and index receipts agreed. This
exercise covered one exporter input. It did not switch scheduled producers.

### Agent evaluation

The project skill defaults to the live registry's local archive review.
Search, exact reads, in-place analysis and batch citations worked. The
counting agent matched an independent locator query. A decision question
initially led to a Git lookup for the date. A repeat recovered the request
and approval from archived events alone. A separate absence question
identified an excluded source but the agent omitted a checkout and registry
lookup from its answer. A diagnosis question combined multiple providers
and distinguished a reproduced bug from an unverified premise.

Both broad survey agents read ordinary files directly. The first cited
85 BB records including repeats. The second read more providers in context
and found a project through native T3 messages that the first missed.
Thirteen of its 14 citations still came from BB. All reported project
citation pairs resolved. These tests establish access and show remaining
selection bias. They do not establish complete conversational coverage.
