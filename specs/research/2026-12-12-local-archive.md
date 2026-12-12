# Local archive qualification on December 12, 2026

See [plan 0013](../plans/0013-local-agent-archive.md) for open work. Results below cover different staged generations. The final native search used 5,729 files. Earlier experiments used a wider selection and a turn decoder that has since been removed.

## Decision

Keep a single authoritative, unencrypted working archive on local SSD.
Serve indexed discovery and arbitrary read-only analysis over the same
ordinary files. Keep the existing Recoll/Xapian index as a derived search
accelerator. The central backup service encrypts versioned recovery copies
in restic on Google Drive. A Drive outage must allow local search and reads
to continue. An index outage must allow direct file analysis to continue.

Plan for a dedicated VM, initially 4–8 vCPUs and 16 GiB RAM. Use an
expandable volume. The original 256 GiB estimate is provisional. Verify
growth, temporary space and compression before reserving storage. The initial
survey found about 19 GB of searchable files, 38 GB of distinct catalogued
content including prior observations and 40 GB of index files. Reconcile
unclassified inputs and assets separately.

### December 12 storage measurements

One filesystem walk counted shared hard links once. The library and writer
area used 86.94 GiB in total, including 38.73 GiB for Xapian. A separate
20.47 GiB staging rollback directory was outside this total. Of the
catalogued payload, 16.58 GiB was directly searchable, 9.48 GiB was
other content at current paths and 14.82 GiB was only in older versions.

On private scratch, Xapian 1.4.29 compacted the existing database with
`--no-renumber` to 16.75 GiB. Both indexes passed `xapian-check`.
All 23,974 internal documents and 5,729 mapped search results matched
in order for the full query. Two keyword searches and one phrase search
also matched, including every path and pin. The working index stayed in
place. Replacing it with the measured copy would save 21.98 GiB. Allow
room for both copies during maintenance and measure regrowth after writes.

The [storage probe](../../backup/qualify_archive_space.py) verified all
21,543 object digests. It round-tripped independent 128 KiB blocks through
Zstandard level 1 with 4 KiB allocation rounding. The following estimates
include 0.77 GiB of existing overhead held constant.

| Configuration | GiB | Basis |
| --- | ---: | --- |
| Current local archive | 86.94 | Allocated blocks |
| Compacted index | 64.96 | Substitute measured index size |
| Compression alone | 38.39 | Block model |
| Compacted index and compression | 27.91 | Block model on actual compacted output |
| Also share identical blocks | 22.26 | Ideal reuse before bookkeeping costs |

After compaction, adding and removing a real 481,622-byte historical
revision increased the combined length of the index tables by 316.88 MiB.
The four queries still matched in order and by digest. This single update
shows that a compacted index can expand again. It does not establish
steady-state growth.

A second disposable guest used a fresh Btrfs filesystem on a private loop
device with single data and metadata profiles and `compress-force=zstd:1`.
The compacted index after the write test took 10.92 GiB. With the library,
generations, raw mount, SQLite locator, profiles, reference and local
pointers, Btrfs reported **27.54 GiB used** including metadata. The
underlying sparse image occupied 27.73 GiB. This was about 68% below
the original archive footprint without additional deduplication.
It excludes OS, temporary transfers, old rollback material and independent
backup. The compressed index passed all four ordered comparisons again.
The filesystem scrub found no errors. All 21,543 object hashes, 23,755
path-and-digest pairs and 5,186 original inputs passed verification.
The temporary guest and test disk were removed. The live review and
production archive retain their original storage layouts.

Two successive updates to the roughly 2.2 GB Codex history database
changed or added only 1,982,464 and 11,902,976 bytes at matching 4 KiB
page offsets. These are main database measurements. Preserve the complete
SQLite captures and associated journals. Compression alone reduced the
modeled cost of all retained SQLite inputs from 6.39 to 1.83 GiB.

- [x] Compare the block model with actual compressed filesystem usage on
  the staged corpus and verify ranked search.

### December 12 simplification

Keep native session files and their history as the evidence. Use the existing
Recoll index for discovery. The archive client provides file inventory,
search, exact reads, citations and direct analysis. Agents interpret the
provider's own records. This replaces the normalized turn reader and the
proposal to add speaker filters. Keep export and restore compatibility for
existing files, including derived views and partial histories.

- [x] Select primary session content for discovery. Keep sidecars, attachments,
  duplicate renderings and historical revisions accessible by path and digest.
  Account for sessions with only partial or derived evidence.
- [x] Preserve Recoll relevance through mapping, folder filtering and paging.
  Resolve repeated locations by first occurrence and order aliases
  deterministically. Keep directory browsing alphabetical.
- [x] Remove the turn decoder and content inspection from inventory. Verify
  raw access, coverage, index reuse and stable pins on the review VM.
- [x] Repeat the evaluation in isolated sessions without the BB CLI skill or
  guide. Record source selection and limitations separately from correctness.

The staged selection reused 5,632 files at 5,417 existing Recoll locations.
Of these files, 243 were prompt histories and one was a rendered transcript
without a native counterpart. Comparing provisional machine, provider and
session keys with the earlier selection found 42 missing keys, all in
separate rendered-view folders. All 20,485 paths and 21,116 path-and-pin
pairs remain in the manifest. The read-only tests verified all 18,912 objects.
The [client checks](../../backup/qualify_archive_client.py) read a search hit,
an unindexed sidecar and original T3 messages by digest.

The initial update removed 9,398 unused Recoll locations in 19 minutes
without rebuilding. A repeat removed zero. Recovery preflight verified
5,632 search pins and 18,912 objects without transferring any backup.
The [order check](../../backup/qualify_search_order.py) compared every page
at the root and within a provider folder against Recoll, including all
5,632 results for `mime:*`. Three content queries returned 1,938, 851 and
529 files. The directory listing remained alphabetical.

For the same YouTube query and the same 1,938 primary matches, alphabetical
sorting would have put 154 BB files in the first 200. Recoll put 29 there,
alongside 160 Codex and 11 Claude Code files. The earlier search had 192 BB
files on page one and 2,479 total hits across the wider selection. These
measurements describe candidate files. They do not measure answer quality.

### Evaluation without the BB skill

Four fresh local Qwen4 sessions received only this archive skill and
read-only client access. No BB skill, guide, CLI or live history was
available. Archived BB records remained eligible. The local model, tool
transport and question grouping differ from the earlier Codex comparison.
This exercise cannot isolate the effect of removing a skill.

The counting answer was correct on the first attempt. Three other attempts
timed out during final inference. Retries used the same questions with a
longer timeout, shorter result pages in the evaluation adapter and clearer
instructions to inspect hits before refining a query.

| Question | Checked outcome |
| --- | --- |
| Authorship | Correctly counted six human messages in one T3 thread and excluded six automated requests. The answer omitted the full pin. |
| Discovery | Failed. Only one of four examples was supported by a distinct user request. The agent treated skill text, a handoff and a summary as additional examples. |
| Chronology | Failed. The agent found the correct file but substituted the session start day for the later dated request and missed the scope change. |
| Absence | Partial. Seven cited lines in archived BB files contained the references claimed. The agent distinguished configuration from saved chats but overstated its search coverage and missed machine labels. |

The skill now calls out event dates and attribution explicitly. The following
Codex evaluation used that revision.

#### Standalone Codex

The evaluation reused the questions and scoring criteria from the
[earlier comparison](#blind-evaluation-on-december-12).
Each of four fresh sessions had one question, the project skill and a read-only archive
adapter. The adapter provided short excerpts, aggregates and references.
It suppressed dashboard URLs. Local shell tools, web search and delegation
were disabled. No answer hints or feedback were supplied.

All four reported seeing the archive skill and no IDE command skill or
guide. The archive adapter accounted for all 67 recorded calls. Each agent
used inventory and analyzed native files on the VM. Three used ranked
search. None invoked a single-file read or preview. One analysis command
timed out in the adapter and another exited with status 1. Both agents
continued. All 12 answer checks passed. All 21 citations resolved, and
independent hashing verified the 20 distinct file versions.

All four discovery examples had original requests and supporting replies
in Codex files. Each request also matched a BB request event verbatim.
Three of those BB files appeared in the earlier answers. A change of
provider in a citation can reflect two copies of the same conversation.
The counting agent used inventory and native messages directly and
correctly distinguished all six automated requests from the six human ones.
The chronology agent matched user events to Codex messages and separated
the proposal, instruction and scope change from the thread start date.
The absence agent distinguished a project map, a discovery report and
test fixtures from verified original chats. It acknowledged collection gaps.

This tests whether the archive suffices for these questions. The sessions
had no competing history tool. The earlier agents had different guidance,
rankings, tool access and question grouping. These runs cannot establish
which source an unrestricted agent would choose or why.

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

## December 12 production readiness

The latest imported fleet receipt matched the production controller's
committed snapshot. The encrypted copy returned the same receipt, all three
source manifests and one independently hashed member per source. These
checks cover the existing backup format. The new local format has no
verified independent backup or restore.

The [writer](../../backup/local_capture.py) can resume from a verified
imported receipt. It rejected changed source scopes and kinds. The
registry query included retired producers and identified the three
enrolled sources. The first fleet capture included 4,614 native files,
289 BB files from 44 threads and four worker-host files. None were
deferred or reported missing attachments. Sixteen files, including
databases and notes, were retained as original inputs without a session
mapping. The staging test used a private operator handoff from the installed
exporters. The disposable guest received no production credentials.

A second incremental export added 20 native files, 100 BB files and two
worker files. Six were retained without a session mapping. The writer
used the previous local manifests and checked the registry again. A
shortened systemd timer exercised the capture and index service with
the operator-supplied exports. The timer fired while the first index
operation held the lock. The next publication waited for that operation.
The first index update took about 43 minutes. Replacing 11 more indexed
files totaling 980 MB took about 29 minutes. Source handoff and lock
wait time matter when assessing freshness from the receipt timestamp.
An unattended daily run with permanent identities remains open.

The [fleet check](../../backup/qualify_local_fleet.py) rejected the
second capture because one changing Codex file was deferred. The
health check now follows deferred paths across receipts until an
exporter explicitly includes the file under the same source and scope.
No path names appear in the health report.

The next timer run used a third export of 156 files. All three sources
reported zero deferrals and zero missing attachments. The previously
deferred 259 MB file matched its source digest through the reader before
indexing and appeared in search afterwards. The latest publication has
65,292 observations, 20,804 paths, 23,755 path-and-digest pairs and
21,543 verified objects including the original prompt aggregate.
Recoll added 23 locations and removed 15 in about 42 minutes. All
15 superseded pins still opened. All 5,729 indexed files at 5,514
locations matched Recoll order across pages. Three content queries
returned 1,991, 921 and 537 files. The browser, reader and operator
checks passed again.

The [recovery check](../../backup/qualify_local_recovery.py) passed on
both the second and third captures. The final run hashed 5,186 local
inputs, including 30 without a session mapping, verified the 19-member
search checkpoint in a local pipe and recreated all 65,292 observations
from the working locator and same-volume objects. The observation
manifest matched byte for byte. The health service returned failure
for the two outstanding items, backup and independent restore evidence.

The first delta added about 3.65 GB of distinct mapped bytes and 2.34 GB
of other original inputs. One SQLite file contributed 2.19 GB. The next
delta added 1.05 GB of distinct mapped content and 2.31 GB of other
inputs including the changing SQLite stores. The third added 1.42 GB
and 2.35 GB respectively. The guest crossed the 10 GiB test reserve
during indexing and the health check reported low space. Removing
the verified transfer copies cleared that alarm. Size the permanent volume
for historical growth, index writes and temporary extraction. Measure
the cost of retaining repeated large database exports before selecting
the volume. Do not extrapolate a daily growth rate from these samples.

The staged dashboard ran the existing production binary with its own
credentials and the candidate reader. Unauthenticated access returned 401.
Chromium exercised folder listing, search, both directions of paging,
preview, link reload and a full download with SHA-256 verification. A
local-only file also opened by link. Three concurrent searches and three
downloads passed during indexing. Two reads of the same 279,020-byte
member through the operator client took 0.65 seconds each locally and
12.89 and 11.65 seconds through production. These timings include the
operator route. Cache state was uncontrolled.

With Recoll masked and networking disabled for the test process, search
failed and twelve local pins passed read and preview checks. The
[writer drill](../../backup/qualify_local_capture.py) exhausted an isolated
96 MiB tmpfs during publication, preserved the prior view and replayed the
pending receipt. The [health check](../../backup/archive_health.py) detected
index lag, missing backup and restore evidence, incomplete coverage and
violations of stricter age and free-space thresholds. No notifications were
sent. The [checkpoint](../../backup/search_checkpoint.py) now includes both
local pointers and refused to run while the index was behind.

## Earlier qualification

### December 12 validation before simplification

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
confirmed on 158 files. These are file and record checks.

### Blind evaluation on December 12

Three fresh agents received identical unseen questions about discovery,
chronology, counting and absence. Each used one skill variant on the same
staging generation. All retained indexed search and direct file analysis.
The middle variant used the current client with the turn command and its
instructions removed. The agents received no expected answers or feedback.

| Skill | Checks met | Search calls | Inventory calls | Direct analysis calls | Turn calls | Elapsed |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Prior skill (`319311c`) | 12/12 | 1 | 0 | 29 | 0 | 412 s |
| With inventory | 12/12 | 4 | 2 | 22 | 0 | 398 s |
| With inventory and turns (`6ab5a52`) | 12/12 | 4 | 2 | 24 | 0 | 374 s |

Elapsed time covers the first client call through writing the answer.
Counts include failed attempts. The agents shared the VM during the test.
One run per variant cannot establish a speed advantage. Each agent reported
using only the archive. Client traces confirm the review route for all
recorded operations. They cannot rule out unrelated tool use. All 46
citations resolved and independent hashing verified the 23 distinct file
versions. All twelve discovery examples cited BB, including repeats across
answers. The questions allowed several valid choices. This run establishes
neither exhaustive discovery nor an improvement in cross-provider recall.

All three agents filtered original records on the VM. The full-skill agent
reported reusing the decoder directly for multi-file analysis. Raw T3
payloads distinguished six human messages from six automated prompts with
the same user role. All agents counted them correctly. A separate replay of
all seven streams through `turns --role user` returned all twelve without
the creator or submission channel. The absence question also required
distinguishing a discovery report from an actual saved conversation.

The [simplification decision](#december-12-simplification) supersedes the
proposed decoder and speaker-filter work. Inspect authorship and adjacent
events in the native records.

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
See the [December 12 comparison](#december-12-production-readiness) for
the same file through both operator routes. Controlled browser timing on
permanent storage remains open.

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
