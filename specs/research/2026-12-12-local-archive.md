# Local archive qualification on December 12, 2026

See [plan 0013](../plans/0013-local-agent-archive.md) for open work.
Results below cover different staged generations. The first native
selection of 5,729 files missed independent streams. Earlier experiments
used a wider selection and a turn decoder that has since been removed.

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

### Compressed client and block sharing

A fresh scratch guest compacted a copy of the existing index without
renumbering documents. Xapian reported no errors and all four comparisons
matched in order. The copy took about 22 minutes to compact on this
loop device. The experiment used Btrfs with forced Zstandard level 1
compression and single data and metadata profiles. Btrfs reported the
following usage after synchronizing writes, including metadata.

| Step | GiB used | Additional GiB saved |
| --- | ---: | ---: |
| Compact index with the full working tree | 27.35 | |
| Share equal extents across nine SQLite files | 27.08 | 0.27 |
| Also share equal extents in the object store | 23.31 | 3.77 |

The earlier 27.54 GiB measurement included an index write experiment.
These figures exclude the OS, old rollback material, temporary working
space and encrypted backups. The sparse image occupied 23.35 GiB after
trim. A hosting pool may reclaim space later than the guest.

With the original review endpoint restored, the isolated copy ran
`duperemove` 0.11.2 with read-only file opens and 128 KiB blocks.
The two passes took about 16 and 75 seconds. Scrub reported no errors.
The before and after checks verified 21,543 objects including a prompt
source, 23,755 path-and-digest pairs, 65,292 observations and 5,186
original inputs. Reconstruction reproduced the manifest and checked
19 checkpoint members. The 30 unmapped inputs remained available.
This exercise ended at the backup boundary.

The project skill discovered the compressed review through the registry
both before and after sharing blocks. The reader confirmed the mounted
filesystem and compression settings. Nine searches matched the original
review on totals, providers and the first 50 ranked entries including
pins and links. Six client checks and four reader checks passed in both
configurations. Native request comparisons agreed. The original review
route was restored and verified. The scratch guest and disk were removed.

Use compaction and transparent compression as the sizing baseline.
The extra 4.04 GiB saving does not yet justify recurring scans. Retain
complete native databases and journals. Measure growth and the cost of
rewriting shared extents before selecting a schedule.

### Search with BB available

The project instructions and the search skill route past work to the
archive, including work on BB itself. Live thread state and BB actions
belong in the BB CLI. Cross-provider searches retain Recoll relevance.
Each page reports provider totals for the whole query. Agents can page
one provider across machines without changing the query or giving any
provider a ranking bonus.

The first 50 hits for `projects` included three of six matching providers.
BB accounted for 11 of these hits and 453 of 3,933 matching files.
For `mime:*` only two providers appeared on the first 200 hits, neither
of them BB. The operator tests retrieved a pinned file from each of ten
providers, including all eight missing from that page. A short page
retained the original query totals and exact ranked prefix.

Four sampled Codex requests also occurred as BB requests. The T3 streams
contained six distinct human requests and six agent-authored user-role
rows. A literal search of 1,795 current and historical BB event files
found candidate text in three files. None matched a complete T3 request
in a BB request event under that comparison. This misses paraphrases,
split text and other encodings. An indexed VS Code file contained zero
requests. File counts alone cannot measure conversation coverage.

A local Qwen model proposed a first command for eight historical and four
live questions with both skill orders. With the checkpoint checkout
instructions, 13 of 16 historical trials proposed the archive client,
two chose BB and one provided no command. With the revised checkout
instructions and skill, all 16 proposed the archive client. Both versions
chose BB for all eight live trials. The same questions guided iteration.
Intermediate trials included unsupported answers and invalid options.
Six final historical proposals still assumed an incorrect working directory.
These are source choices on a development set. The model did not execute
commands or produce verified answers. The operator tests exercised the
real client separately.

### Full answers with both skills

Three fresh agents had both the archive and BB skills available. All
three reported starting with the archive and staying there. They inspected
native records and supplied pinned citations. These trials test use with
both skills in context. They do not establish routing accuracy on unseen
questions or rule out selection bias.

- A history question compared 51 versions across 14 paths. The agent
  distinguished 36 appends from one other change. A separate read verified
  both hashes of a cited pair, the exact 2,977-line prefix of a 4,663-line
  revision and the record in the later version.
- A comparison found native Spork and Goose exchanges and used archived
  BB events for context. The agent distinguished a proposed task from a
  completed implementation and flagged mirrored sessions. Both sampled
  native pins and their relevant text checked out.
- A chronology used BB requests and checked native Codex and Claude Code
  mirrors. A separate read verified both sampled hashes and line locations.
  The agent reported twelve unmatched layouts and narrowed a truncated
  scan. This supports a chronology with limits, not an exhaustive census.

### Repair and interruption drill

An [independent audit](../../backup/archive_coverage.py) found current
streams missing from the search locator even though the index and capture
receipts agreed. The selector had treated different source paths as one
primary file. The audit checks native stream paths and specific folder
layouts against their published pins. It also reports observed paths,
distinct versions, historical paths and indexed counts per provider.

| Provider | Required stream paths | Missing before | Missing after repair |
| --- | ---: | ---: | ---: |
| Claude Code | 585 | 458 | 0 |
| Codex | 118 | 95 | 0 |
| Pi | 2 | 1 | 0 |

Incremental repair kept all 5,729 prior search pins and added 692 paths
at 628 new locations. The extra 138 paths beyond the missing streams
were other main files previously displaced by those streams. Recoll
reused the existing index. In a separate holdout, first-seen Spork and
VS Code native files survived folder mapping and search selection.
Copilot and Pi worker have eligibility checks but no equivalent live
sample in this corpus.

Nine quoted phrases came from user text in omitted Claude Code streams.
Three initially returned zero files. After repair, eight produced hits.
An escaped newline joined the ninth phrase's first word to the escape.
Searching interior words found the right file. The pin, literal bytes
and user record matched. The skill now describes this fallback and the
client offers a hint when a quoted query returns no results.

The disposable writer stopped after moving 331 verified files into
place, before publication. The previous receipt stayed current. Health
reported an unfinished publication. A single activation of the daily
service recovered those inputs and collected another 170 files against
the recovered manifests. Both receipts included all three sources with
zero deferrals. The parent chain and local observations matched. The
operator supplied fresh registry inventory and exports from the installed
producers. This tested a real service activation with an operator handoff.
Permanent unattended credentials remain unverified.

The restricted SSH operator could query status but could not open the
writer's private directory. The reader verified all 21,804 objects in the
second publication. An intermediate pair of current and historical pins
remained readable and citable after the second publication. Readers saw
index lag explicitly during refresh.

The second publication contained 65,775 observations, 20,972 paths and
24,024 distinct path and digest pairs. All prior pins survived. The index
added 66 locations and pruned 21, leaving 6,466 searchable paths at 6,187
locations. The restricted reader verified all 21 superseded pins.
The [order check](../../backup/qualify_search_order.py) compared each
page of the full selection and three queries returning 2,074, 951 and
542 files. Relevance, provider counts and all 705 required pins matched.
The [client tests](../../backup/qualify_archive_client.py) read one hit
from each of ten providers, including eight absent from the first page.
The latest capture had eight unmapped inputs. Those inputs remain in
the raw archive. No attachment was reported missing.

The index refresh alone took about 61 minutes for 1.89 GB of changed
text. Samples of the two indexer processes' Linux I/O counters showed
at least 270 GB of writes. The four Xapian data files grew by only
442 MB in total. These are guest measurements on the original ext4
review volume. They do not measure physical SSD wear or predict the
cost on compressed storage. Repeat this workload on the intended storage
and compare elapsed time, I/O and peak space before sizing production.

The installed source manifests supplied no typed profile, provider,
retention or worker reports. Zero deferrals alone give no assurance of
complete producer coverage. Blocking access to a private copy of a real
Codex profile produced a warning with zero deferrals. Restoring access
cleared the warning and produced the original pin. Requiring missing metrics produced warnings
for each source. The monitor classified incomplete coverage, low space,
stale capture and missing protection locally. Only the expected missing
backup and restore receipts kept the baseline health unit red after
catch-up. That run inspected classifications locally. The later
[delivery test](#scheduled-producer-and-alert-checks) exercised email.
Keep the disposable VM excluded from encrypted backup.

The [recovery drill](../../backup/qualify_local_recovery.py) hashed
5,687 original local inputs including 48 without session mappings.
It verified the 19-member checkpoint stream and checked SQLite integrity
on the exported locator. The locator contained all 6,466 search paths.
Using that locator and same-volume objects, the reconstructed tree
matched the published manifest byte for byte. This verified the handoff
up to the backup boundary. It did not establish independent recovery or
test opening a restored search engine on another VM.

### Compressed index updates

The latest populated index held 6,466 search paths at 6,187 distinct
locations. Compaction preserved document IDs. On Btrfs with forced
Zstandard level 1, the compacted tables occupied about 11 GiB, with a
logical length of 17.11 GiB. The ext4 working index remained online.

Three superseded BB, Claude Code and Codex files totaled 161,774,975
bytes. Adding them to a compacted copy exhausted a 15 GiB volume. With
22 GiB and a 200 MB flush setting, the add succeeded. All three extra
locations were present. Pruning those same locations filled the volume,
which had started with over 10 GiB free. These runs modified disposable
copies directly. Neither required rebuilding the working index.

The [repeatable comparison](../../backup/qualify_index_refresh.py) used
two retained files totaling 24,982,125 bytes. Each trial started from a
fresh copy-on-write clone of the same compacted index on a 25 GiB Btrfs
volume. The Linux process counters include child block writes. These
measurements used a mix of disk and RAM backing. They do not measure
physical SSD wear or predict permanent storage latency.

| Flush MB | Add / prune seconds | Add / prune writes, GB | Peak RSS, MiB | Free space consumed, GiB | Table growth, GiB |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 50 | 21.08 / 10.27 | 1.95 / 1.41 | 117 | 1.50 | 2.02 |
| 10 | 32.04 / 19.29 | 2.71 / 1.86 | 79 | 2.03 | 1.59 |
| 50 | 19.59 / 13.06 | 1.95 / 1.41 | 116 | 1.50 | 2.02 |

Free space is the difference from each trial's starting point to its
lowest sample. The filesystem reclaimed the clones after deletion.
Table growth compares logical file lengths before addition and after
pruning. Each cycle restored all locations and the order of four queries.
Keep Recoll's 50 MB default. The smaller setting saved memory but issued
36% more writes. At the default, adding then removing these files still
issued about 134 bytes of writes per input byte. Measure the full daily
change set on permanent storage before choosing a growth reserve.

The [local restore](../../backup/qualify_local_recovery.py) wrote all 18
members of the compacted checkpoint to a fresh directory. The earlier
19-member checkpoint also included an optional daily marker reference
absent from this copy. All restored hashes, SQLite integrity and
`xapian-check` passed. Recoll reopened the restored index with the same
6,187 ordered locations. The recovered locator reconstructed 65,775
observations from the 21,804 objects still on the guest. The manifest
matched byte for byte. Separate paging checks on the compacted copy
verified all 6,466 paths and 705 required stream pins. The working index
remained in place throughout. This exercise relied on the original object
store and did not test encrypted off-host recovery.

### Earlier scheduled Drive capture

An earlier staging timer exercised the encrypted capture path on
December 12 from 3:00:03 to 3:03:55 p.m. Pacific. Independent restic
readback matched the receipt, capture and three manifests. File sizes
and SHA-256 digests matched all 5,015 files from the active producers,
including 4,702 Mac native, 309 BB and four worker-host files. No files
were deferred and no BB attachments were missing. T3 was already
retired. This check predates the local recovery format. The disposable
local archive remains excluded from scheduled backups.

### Scheduled producer and alert checks

The scheduled probe now requires a reporting policy on every source.
The review bound its three producers to CLI, BB and worker roles.
A read-only count found eight BB provider IDs across 460 non-deleted
threads. This was a point-in-time input for the private enrollment list.
The monitor compares subsequent provider reports with that list.

An isolated systemd timer ran the [health service](../../backup/systemd/local-agent-archive-health.service)
against the latest three real source manifests. The unit exited with an
incomplete result. Four reports were absent despite zero outstanding
deferrals. The current Mac native retention profile returned two absent
directories and a missing spool. The worker host lacked the configured
journal directory. The installed BB exporter omitted provider counts.
No live producer installation changed. The staging registry inventory
was supplied by the operator and expires after 30 minutes.

The [writer drill](../../backup/qualify_local_capture.py) withheld source
enrollment in scratch before any receipt existed. The prior publication
stayed readable and the attempt marker survived the failed run. A daily
retry with the real exporter cleared the marker. The five publication
interruptions also passed.

One labeled staging protection alert reached the registered inbox within
two seconds of submission. Staging generated the message and the registered
controller submitted it using its existing credential. A repeated probe
suppressed a second submission. The delivered message ID differed from
the submitted ID. Verification used sender, recipient, subject, time and
the inbox label. Incident clearing was exercised separately with the
accepted delivery state. The excluded guest still lacks backup protection.
The optional systemd notification override passed unit verification.
An unattended production delivery cycle remains open.

The [checkpoint helper](../../backup/search_checkpoint.py) refused both
controller operations against the live staging record. Neither returned
any bytes. The local drill uses the same exporter and verifier through
a private pipe, with no encrypted job or new protection receipts.

### Scheduled capture and complete recovery

A temporary launchd job collected real changes from the two candidate
Mac exporters and the installed worker exporter through the central
controller. Each transfer was bound to the preceding manifest digest.
The scheduled systemd writer verified 54 native files, 113 files for
six BB threads and three worker-host files. No inputs were deferred and
no attachments were missing. Eight inputs had no session mapping. The
previous index remained searchable while the reader reported publication
lag. The operator stopped a second launchd iteration and removed its
incomplete scratch files. It never reached publication.

The writer added 23 locations for 1,582,129,862 input bytes in 1,870
seconds, then pruned 14 locations in 1,798 seconds. Child process
output counters measured 157.8 and 88.2 GB respectively, about 155
bytes written per input byte. Those counters measure guest I/O and
cannot establish physical SSD wear. The 61-minute refresh finished
with 6,475 searchable paths at 6,196 locations. Four paged comparisons
matched 2,079, 959, 545 and 6,475 results in order. All 705 audited
native stream pins matched again.

Profile discovery checked 16 locations. Two had matches, one had none
and 13 were absent. The file set matched the existing selectors. The
BB exporter reported eight providers and 460 thread ledgers. The native
retention report flagged a missing spool. The worker had no configured
journal directory. None of the ten local captures supplied a hook or
worker launch journal. The 77 retained recorder streams contained 144
rows. The 61 recorded model turns contained numeric token counts and
cost metadata. They cannot supply the missing conversation text.

An independent launchd interval ran the staged health check. The first
test relay mistook diagnostic output for a message and stopped before
SMTP. The corrected relay sent one labeled alert through the controller.
It reached the registered inbox in two seconds. The probe suppressed a
repeat. Both Mac jobs were removed. This covered a scheduled staging
cycle with the signed-in operator's access. No stable exporter, credential
or schedule changed.

The scheduled probe still flagged both missing journals, missing backup
and missing independent restore evidence. The controller rejected both
state and export operations for each backup format, emitting zero bytes.
The temporary service and its three verified transfer files were removed
after publication, freeing 1.32 GB.

After this run the receiver gained a reserve check during compressed
transfer. A test using a real 461,311,545-byte source and only 4 MiB
above the test reserve stopped at 4,194,304 bytes. The retry under the
normal staging reserve matched the source digest. A fresh incremental
export, restore and replay of the sample below also passed with this
check enabled. The full three-source timing above predates this change.
Recompressing the three retained source directories and passing them
through the updated receiver reproduced all three manifest digests and
all 170 file digests across 4,169,752,286 bytes in private scratch.

The [complete recovery stream](../../backup/archive_payload.py) adds
the original local capture inputs and retained objects to the derived
checkpoint. The [offline restore](../../backup/restore_local_archive.py)
rejected an index-only checkpoint. Interrupting a full transfer left no
destination. A clean retry restored 374 members from a real retained
sample, reproduced the manifest for 354 observations, passed SQLite and
Xapian integrity checks and preserved the order of 269 indexed locations.
After deleting the earlier input from private scratch and adding a real
387,298-byte session, the next capture preserved the old pin and indexed
one new location. Repeating it added none. This test used local pipes
and no repository or production writer.

The full-size local drill streamed 21,977 members. It verified 21,957
distinct payload digests covering 63,075,274,092 bytes before the index
and other checkpoint files. The map covered 21,873 ordinary objects,
one original prompt aggregate and 5,889 raw members including 5,857
source files. These sets overlap. The restored locator passed SQLite
integrity checks and matched all 6,196 live index locations. Rebuilding
the raw tree and library with hard links to verified files on the same
volume reproduced the published manifest for 65,937 observations,
21,004 paths and 24,094 path-and-digest pairs. Only the smaller drill
wrote independent physical copies of the payloads. Neither drill
establishes independent recovery after loss of the volume.

### Segmented index updates

The original refresh spent nearly as long deleting postings as adding
them. A disposable trial kept the populated index in place and wrote
only the changed files to a separate Recoll database. Recoll queries
the databases together. The locator selects the current pins before
counting, filtering or paging.

| Trial | New input, GB | Seconds | Guest writes, GB |
| --- | ---: | ---: | ---: |
| Original update including physical pruning | 1.582 | 3,668 | 246.02 |
| Same 23 files, empty change index, 50 MB flush | 1.582 | 135 | 20.75 |
| Same 23 files, empty change index, 512 MB flush | 1.582 | 124 | 3.47 |
| Same files over the 14 superseded inputs | 1.582 | 130 | 3.46 |
| Prior selection over full current base in private scratch | 1.426 | 119 | 3.27 |
| Next live three-source refresh on full staging archive | 1.395 | 122 | 3.31 |

GB is decimal. The first five rows count Recoll child output blocks.
The last includes the whole index job, including SQLite and the index
receipt. Times exclude capture. The middle two empty-index trials
measure creation alone. Peak process memory rose from 385 MiB to
2.54 GiB at the larger flush size. The same 23, 22, 18 and eight
locations matched four queries. Order matched for both keywords and
the phrase. The all-files query ordered some ties differently.

The 23-file replay used only the changed subset of the original
catalog. All 37 old and new file hashes matched, only the 23 current
locations appeared and a retry made no posting changes. A separate
full-size test reconstructed the preceding selection with 6,466 paths
and 6,187 locations over the current base. The 23 later files were
hidden. A repeat added nothing. These are different controls. Neither
is an exact rerun of the former full archive on identical storage.

The next live update verified 57 native, 135 BB and four worker-host
files with zero deferrals and missing attachments. Eleven inputs had
no session mapping. The previous 6,475 paths remained searchable
throughout the observed writer activity. The writer added 26 locations,
retained the original database and hid 14 obsolete locations. At the
lowest sample the filesystem had 12,830,412,800 free bytes. The new
database occupied 2,849,480,843 bytes. A repeat took 6.5 seconds and
wrote 94,208 bytes with no posting edits. The update reduced guest
writes per input byte from about 155 to 2.37. This does not measure
physical SSD wear or include a future consolidation.

All 40 changed and superseded object digests passed. The new database
passed `xapian-check`. The four queries hid 14, 14, 13 and seven stale
locations respectively. The full view had 6,487 paths at 6,208
locations. All 705 independently audited streams matched. The base
still contains postings for 1,310,530,728 bytes of superseded input.
These can affect corpus statistics and scores. Exact ranking parity
with a physically pruned single index remains unproven.

The first long paging test ran out of descriptors. With the installed
Recoll binding, fully consuming ten queries grew the descriptor count
from four to 84 despite explicit closes. The [page comparison](../../backup/qualify_search_order.py)
now runs each request in its own process like the deployed reader.
The repeat verified all pages, scopes and provider counts against
Recoll for 2,080, 964, 546 and 6,487 results. All six operator client
checks passed across ten providers. The read-only account verified
21,945 objects. The project client opened both versions of one changed
session, verifying 847,148 current bytes and 570,821 prior bytes against
their respective digests. Measure descriptor use as active indexes accumulate.

Four alternating measurements per query during local recovery compared
opening the base alone with opening the base plus the new segment. These
are median milliseconds to enumerate raw locations in a fresh process,
excluding startup, locator joins, paging and SSH. The base alone lacks
the new inputs and includes superseded inputs. It is a cost comparison
only. The all-files query showed the largest increase.

| Query | Base | Base plus one segment |
| --- | ---: | ---: |
| `"Gemini CLI"` | 150 | 157 |
| `YouTube` | 251 | 265 |
| `allocator` | 155 | 204 |
| `mime:*` | 928 | 2,123 |

A forced termination after building a change index and before the
SQLite commit left the previous search usable. Retry discarded the
abandoned build. Restoring a 385-member stream reopened both indexes.
With the previous work directory offline, the next capture replaced
one member and retained the other in a separate index. Consolidating
under the new root changed two internal URLs and preserved every public
path, digest and size. The small restore exercised physical copying.

The full segmented checkpoint drill verified 22,067 members and
22,042 distinct payloads totaling 67,067,195,280 bytes before the
index and metadata. The restored locator matched all 6,208 published
locations. Reconstructing the library using verified same-volume links
reproduced the original manifest for 66,122 observations, 21,045 paths
and 24,172 path-and-digest pairs. All 6,053 local source inputs were
included, including the 67 without a direct mapping. No backup ran.

### Successive updates and consolidation

On December 13 UTC the [capture replay](../../backup/qualify_segment_replay.py)
used eight real local captures on the disposable ext4 writer. The first two
populated a private base. The other six arrived one at a time. The test
retried the same view and then consolidated it using the legacy in-place writer.
It cloned the locator and read the original immutable members. Neither the
published index nor the imported Drive history participated in the replay.

The initial trial admitted paths with no local revision larger than 15 MB.
It used the installed base settings and 512 MB flushes for change indexes.
The six updates added 160.47 MB and reindexed 146.94 MB of unchanged files
in 27.32 seconds. The fourth update repacked 49.32 MB for just 9.93 MB of
new content. The writer retained three change indexes, and 17 superseded
locations remained hidden in the base. The retry made no posting edits.

Consolidation took 11.85 seconds and purged all 17 obsolete locations.
It issued 1,998 MB of guest writes to reclaim 25.49 MB. All six updates
together had written 402 MB. The final index passed `xapian-check`.
Every path, pin and size stayed the same. Six content queries kept all
60 top-ten entries, with two positions exchanged for `allocator`.
The catch-all `mime:*` query kept three of its first ten while returning
all 2,364 paths. Its median time fell from 109 to 91 ms.

The second trial admitted paths up to 50 MB per revision and used 512 MB
flushes for the private base as well. The two trials changed both inputs
and settings, so they cannot isolate the effect of the flush setting.
The wider selection included 5,926 of 5,986 local observations.
An independent comparison with the unrestricted local selection found
2,352 matching path-and-pin pairs out of 2,368. Removing larger streams
also admitted 12 alternate files. The two samples therefore have the
same number of results but different contents.

| Wider replay | New MB | Repacked MB | Guest writes, MB | Seconds | Index MB | Active segments |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Private base | 1,499.5 | 0 | 3,125.1 | 146.71 | 2,708 | 0 |
| Update 1 | 92.9 | 0 | 92.5 | 6.86 | 2,800 | 1 |
| Update 2 | 108.5 | 1.1 | 114.6 | 8.41 | 2,822 | 2 |
| Update 3 | 246.8 | 38.3 | 285.8 | 21.38 | 2,996 | 3 |
| Update 4 | 138.3 | 149.4 | 290.2 | 20.81 | 3,000 | 3 |
| Update 5 | 164.3 | 142.9 | 318.7 | 21.47 | 3,029 | 3 |
| Update 6 | 188.8 | 146.0 | 349.0 | 23.84 | 3,059 | 3 |
| Retry | 0 | 0 | 0 | 0.33 | 3,059 | 3 |
| Consolidate | 0 | 0 | 2,816.5 | 34.37 | 3,497 | 0 |

MB is decimal. Writes count Recoll child output blocks at 512 bytes each.
The six updates took 102.77 seconds and wrote 1,451 MB including the cost
of reindexing 478 MB of survivors. Consolidation copied 336 MB of already
published content into the base and purged 17 obsolete locations. Sampled
temporary growth reached 573 MB. Even after retiring all three segments,
allocated space **increased by 438 MB**. Removing postings does not ensure
the database releases blocks to the filesystem. Consolidation here runs
the regular single-index writer. It does not run `xapian-compact`.

| Query | Three segments plus base, ms | Consolidated, ms | Same top-ten positions |
| --- | ---: | ---: | ---: |
| `"Gemini CLI"` | 27.71 | 23.59 | 10 |
| `YouTube` | 41.85 | 35.82 | 10 |
| `allocator` | 47.55 | 39.24 | 8 |
| `archive` | 95.99 | 80.61 | 10 |
| `compression` | 32.53 | 27.13 | 10 |
| `migration` | 78.11 | 63.44 | 10 |
| `mime:*` | 124.13 | 106.94 | 1 |

Times are medians of three first-page searches in fresh processes,
including the locator join and excluding startup and transport. Each
content query kept the same top ten. The all-files query retained three.
All totals and the complete published path, pin and size fingerprint
matched. `xapian-check` passed. The comparison includes both removing
stale postings and changing the order of documents across databases.
It cannot attribute the small ranking change to either factor alone.

Sampled reader descriptors rose from 11 to 15, 19 and 23 with successive
indexes. They stayed at 23 through update six and returned to 11 after
consolidation. The largest sampled writer process count was 37 descriptors.
Individual peak RSS reached 34.4 MiB for queries, 979 MiB during updates
and 1,326 MiB during consolidation. Separate operator and read-only tests
on the published archive passed, including verification of 21,945 objects.

The six unrestricted local deltas would introduce 8,349 MB of changed
content by distinct digest per step. The wider selection included only
940 MB of this workload by volume. The largest individual revision was
495 MB. Path counts alone would seriously understate the work excluded.
The full staged base already occupied 41 GiB while the filesystem had
about 13 GiB free. These trials leave capacity planning and the cost of
consolidating that larger base open.

### Automatic index maintenance

The scheduled writer now [evaluates maintenance](../../backup/index_maintenance.py)
after each publication. Its initial triggers are eight active segments or
a hidden base count at least 10% of published locations. These are provisional
heuristics. The longer replay reached three segments and increased sampled
reader descriptors by four per segment. The chosen thresholds have yet to
be tuned on the permanent filesystem.

Repeating the 15 MB trial with the new replacement path merged three
segments and removed all 17 obsolete locations. This benchmark deliberately
exercised consolidation below the automatic trigger. Allocated index space
fell from 1,984 to 933 MB. It took 23.36 seconds, wrote 2,362 MB in guest
child writes and used 2,362 MB of sampled temporary space. The compacted
index passed Xapian checks and preserved all 2,364 paths, pins and sizes.
All six content queries retained their top ten, with two positions exchanged
for `allocator`. The all-files query dropped from 114 to 88 ms.

The [real-stream tests](../../backup/test_segmented_index.py) exercised the
automatic trigger on retained revisions. They checked a space deferral,
a later successful fold, termination immediately after the directory
exchange, reads before recovery, recovery by the next writer and another
update and fold. A transient systemd timer ran the installed index step on
the full staging archive. It correctly left one segment and 14 hidden
locations alone across 6,208 published locations and 6,487 paths. The
transient units expired. Permanent unattended collection and full-size
consolidation remain open in [plan 0013](../plans/0013-local-agent-archive.md).

### Recurring maintenance and alerts

A second staging drill installed a temporary systemd timer at a 25-second
interval. It ran the candidate's index command against an isolated ext4
volume, using a read-only mount of the original capture files. Nine batches
of ten retained native streams built the base and eight segments. A probe
after each run checked every path and pin against the private published
manifest and ran the scheduled health checks with a fresh operator export
of the live producer registry.

| Run | Condition | Maintenance | Active segments | Verified pins |
| --- | --- | --- | ---: | ---: |
| 1 | Insufficient scratch | Deferred | 8 | 90 |
| 2 | Same pressure | Deferred | 8 | 90 |
| 3 | Space restored, scratch creation denied | Failed | 8 | 90 |
| 4 | Directory access restored | Completed | 0 | 90 |
| 5 | No further changes | Idle | 0 | 90 |

The reserve plus estimated scratch required 287,252,480 free bytes.
The first two runs saw 248,475,648 bytes. The monitor selected the space
deferral alert. The operator relay used the registered controller sender
and suppressed a duplicate submission. One labeled test reached the
registered inbox, verified by sender, exact subject and time. The delivered
Message-ID differed from the submitted ID. The deliberate permission
failure selected the maintenance failure alert locally. No second email
was sent. After removing the injected conditions the unchanged timer
recovered without a writer restart or configuration change. Table bytes
fell from 77,537,280 to 57,540,608. The temporary timer, mount and test
volume were removed.

This isolated the scheduled index and health steps. The staging monitor
still reported missing native retention, worker runs and both independent
protection receipts. The drill used the existing operator relay and did
not install permanent producer or delivery credentials.

### Concurrent reads on the imported base

A separate replay mounted the full populated base and its input tree
read-only on the original staging VM. A private locator selected the
previous 6,475 paths from 6,196 locations without building postings.
The writer then applied the latest real receipt. Four concurrent,
fresh-process reader requests ran in each of 44 batches, with a
two-second pause between batches. Latency below excludes SSH, process
startup and transport.

| Query | Previous hits | Updated hits | Median ms during write | Maximum ms |
| --- | ---: | ---: | ---: | ---: |
| `mime:*` | 6,475 | 6,487 | 1,042 | 1,204 |
| `allocator` | 959 | 964 | 191 | 244 |
| `"Gemini CLI"` | 545 | 546 | 174 | 218 |
| `YouTube` | 2,079 | 2,080 | 299 | 332 |

All 176 sampled first pages and provider counts matched the previous
publication. The segment build took 131.92 seconds and issued 3.45 GB of
guest writes for 1.395 GB of new inputs. The minimum free space sampled
by the readers was 11.05 GB. The publication added 26 locations, hid 14
and matched every reference path, digest and size.

The exact first-page order check failed for `mime:*`. Comparing every
hit against the previously staged publication found three paths in
different positions among 6,487 equally scored results. Internal document
IDs differed for 23 paths. The top ten were the same set. All three
content queries matched in full order. No path, pin or displayed score
differed for any query. Pagination across different index generations
can therefore move tied results. This drill left the imported base in
place and removed the private segment and mounts.

### Unrestricted local replay

On December 13 UTC a second disposable Linux VM provided 64 GiB of
provisioned disk, 12 GiB of RAM and eight virtual CPUs. It used ext4,
Recoll 1.43.0 and Xapian 1.4.29. The [replay](../../backup/qualify_segment_replay.py)
set the path limit to the largest recorded local revision, 495,339,657
bytes. It admitted all 5,986 local locator observations in eight captures,
including all 2,368 final searchable paths. It used 512 MB flushes and
a 6 GiB free-space reserve. Only indexed inputs were transferred. The
separate imported-base test above covers the wider search collection.

| Phase | New MB | Repacked MB | Guest writes, MB | Seconds | Index MB |
| --- | ---: | ---: | ---: | ---: | ---: |
| Base | 3,570 | 0 | 12,371 | 228.30 | 6,427 |
| Update 1 | 980 | 0 | 1,440 | 51.89 | 7,866 |
| Update 2 | 1,342 | 1 | 2,946 | 80.20 | 8,979 |
| Update 3 | 1,893 | 38 | 4,905 | 122.03 | 10,087 |
| Update 4 | 1,149 | 787 | 4,269 | 121.72 | 10,208 |
| Update 5 | 1,583 | 510 | 4,031 | 134.16 | 10,011 |
| Update 6 | 1,402 | 782 | 4,666 | 140.61 | 10,628 |
| Retry | 0 | 0 | 0 | 0.39 | 10,628 |
| Consolidation | 0 | 0 | 14,967 | 165.84 | 3,689 |

The six updates took 650.61 seconds. They wrote 22.26 GB for 8.35 GB
of new input, including the cost of reindexing 2.12 GB of surviving
files. The busiest update temporarily used another 4.20 GB. The largest
individual update process reached 2.59 GiB RSS. The writer sampled up to
37 descriptors. The reader reached 23 with three segments and stayed there.
The retry kept all three segments and 19 obsolete locations in the base.
MB and GB are decimal. Guest writes are child output block counts and
exclude physical storage overhead.

The automatic thresholds would have left this selection segmented.
The replay explicitly exercised the same consolidation code in scratch.
It required 11.83 GB of temporary growth, wrote 14.97 GB and recovered
6.94 GB of allocated index space, about 2.16 bytes written per byte
reclaimed. The replacement passed `xapian-check` and kept all 2,368 paths,
pins and sizes. The next writer pass found no new or hidden locations.
Reader descriptors fell from 23 to 11 and the median all-files query
from 221 to 137 ms. The temporary guest and its disks were released and
verified absent on the host. The permanent disk had yet to be installed.

#### Isolating the ranking changes

A second merge of the same immutable indexes deliberately kept obsolete
postings. This control passed Xapian checks and matched the compacted
index's internal document IDs for all 6,444 documents at live locations.
Comparing the segmented and merged views isolated changes from database
ordering. Comparing the two merged views isolated the effect of removing
obsolete postings while holding document IDs fixed. All three views
returned the same live locations for each query.

| Query | Before, ms | After, ms | Hits | Ranks moved by merge | Ranks moved by pruning | Top-ten positions changed by pruning |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `"Gemini CLI"` | 31.17 | 22.40 | 145 | 0 | 66 | 2 |
| `YouTube` | 46.64 | 37.48 | 477 | 26 | 228 | 0 |
| `allocator` | 77.32 | 57.86 | 483 | 47 | 430 | 2 |
| `archive` | 168.67 | 123.49 | 1,303 | 390 | 1,004 | 2 |
| `compression` | 39.23 | 31.16 | 315 | 0 | 154 | 2 |
| `migration` | 114.79 | 90.54 | 947 | 203 | 611 | 2 |

Times are medians of three first-page queries before and after the whole
operation. Counts compare full result orders in the two separate steps.
Merging left all 60 content-query top-ten positions unchanged. Pruning
moved ten positions but kept every top-ten member. It changed the displayed
relevance for 1,947 of 3,670 query hits, counting a file once per matching
query. For `mime:*`, merging moved 2,367 positions at equal displayed
scores. Pruning moved none.

Only 19 hidden locations remained against 2,368 published locations
(0.8%). They accounted for 1.49 GB of the original 3.57 GB of indexed
input (41.8%). Location count alone missed substantial stale content.
Evaluate a byte-based trigger alongside segment count and measured costs.
These comparisons measure ranking drift. They cannot establish which
ordering is more useful to a person.

### Raw inputs outside session search

Across ten local captures the count rose from 48 to 56 observations
without a direct session mapping. They represent 17 paths, 54 distinct
path-and-digest pairs and 53 distinct digests. They comprise 26 Codex
database and WAL entries, five session indexes, four Claude memory files,
two Claude pre-compaction summaries, 12 worker metadata and event files
and seven worker database and WAL entries. The summaries contain message
and summary fields. These inputs remain in the raw receipt chain. They
are excluded from primary session search.

The eleventh capture added four Codex database and WAL observations,
one session index, two Claude Markdown files, two worker metadata and
event files and two worker database and WAL observations. Across all
eleven captures, 67 unmapped observations represent 19 paths, 64
path-and-digest pairs and 63 distinct digests.

The December 10 Drive receipt reported 33 unmapped inputs. Comparing
its pinned source manifests with the current locator accounted for 16
later direct mappings (seven Codex projection and transcript pairs and
two Claude tool results). The other 17 share nine names and zero digests
with the 56 local observations. One Claude history file backs the prompt
projections. The remaining 16 inputs total 2,228,858,671 bytes and
include memory files, histories, indexes, databases and event logs.
Their original versions still depend on the earlier Drive archive.
The controller streamed each of those 16 files from the encrypted
snapshot and verified its size and SHA-256 digest against its pinned
source manifest. No second plaintext collection was kept.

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
indexing and appeared in search afterwards. That third publication had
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
