# Cumulative agent session files

The [local working archive](0013-local-agent-archive.md) supersedes the
Drive-first serving design and the restriction on a persistent plaintext
working tree below. Keep the existing production reader and encrypted
recovery path through verification and cutover. The collection, history,
identity and coverage requirements here still apply.

Status: active, reconciled 2026-12-12. The production dashboard and the
skill's explicit production route search the migrated Recoll index. The
project skill defaults to the disposable local copy during review. The December 10 receipt advanced the
copied index to 14,353 distinct text locations. Search and pinned Drive reads
passed after the former worker and its disks were released. A fresh VM
restored the encrypted baseline without rebuilding. Its interrupted update
never published. The temporary worker and scratch disk have been released.
The production delivery timer is active.
The December 11 repair added 331 searchable files in production. The index
retained all 16,332 previous entries. The production dashboard and the skill's production route open pinned
sessions in one Drive read. A staging drill verified catch-up after a missed delivery. Production
has verified a normal unattended delivery. A naturally missed production
delivery, recurring checkpoints and publication after an interrupted write
remain open. The replacement staging collector is scheduled for December 12.
The [December 12 writer tests](0013-local-agent-archive.md#december-12-validation)
verified replay on the local copy. The production receipt path still needs
its own interruption and checkpoint catch-up checks.

The skill's `--production` route searches from the agent shell using the
authenticated production dashboard API. A root-scoped search returned 1,301 matches in
1.13 seconds, including BB, Claude Code and Goose on the first page. A
second page returned distinct results. A pinned 2,359-byte Goose session
opened in 13.47 seconds and matched its digest. An incorrect pin produced
a failed read with no session bytes.

## Storage and collection contract

Maintain an ordinary-file archive rooted at
`agent-sessions/<source-machine>/<agent>/<date>/<session-id>.<ext>`.
Use the UTC date the transcript started for every provider, including historical
backfills. Require a provider creation record or a timestamped transcript root.
Use `unknown-start` for partial records whose start cannot be established, including
standalone prompt histories. Capture time, file modification time, later turns and
last-updated fields cannot establish a start. Re-evaluate when another source member
or retained revision supplies start evidence. Store exact captured bytes and retain them after local
deletion. Preserve BB-only history, native sessions, supplementary assets and
provenance from historical copies. Distinguish readable exports from native
transcripts and inferred origin from evidenced origin.

Collect daily from the operator Mac, BB server history, and the production Gas
City host. Compare against the previous verified checkpoint and catch up after
missed runs. Continue long sessions under the same ID. A turn created and
removed between daily observations can be unknowable. Expose known gaps.

Keep one file when later bytes extend all previous bytes. On a rewrite,
truncation, or additional member, keep a session directory. Store latest
observations under current and overwritten non-prefix versions under versions.
Verify sizes and hashes and retain the earlier observation even if the later
file grows overall. Replaying an identical observation is idempotent.

Serve readable files, images and historical revisions through the registry
dashboard's existing owner SSO. Unlock repositories on the controller. Search
and browsing are external to agent products. A cumulative tree must work
independently of the UI and any disposable search database.

## Delivery and verification

- [x] Migrate every provider from the earlier activity-date layout to verified
  transcript start dates or `unknown-start`. The staging migration moved 1,115
  IDs and retained all 5,181 IDs and all 21,290 file paths by member identity
  and hash. Each changed provider had content sampled from the new restic
  snapshot. Reprocessing a completed legacy replay also upgrades its layout
  while preserving its immutable checkpoint. Browser checks opened both an
  undated Claude file and a dated BB transcript. External CASS search opened
  a relocated Claude prompt and a historical BB passage.

- [x] Correct historical Claude Code, Codex and BB capture-date buckets in
  disposable staging. The corrected snapshot moved 3,893 IDs, retained all
  21,290 member and revision paths under their new or existing names, and
  passed source digest, snapshot listing and sampled content checks. The
  authenticated browser opened a November Claude folder and an August BB
  Claude transcript.

- [x] Stage the daily collector's flat-file, append, promotion, rewrite and
  retry paths. Verify two observed versions of one real BB thread through
  prepare, restic backup and verified commit, including a repeat run.
- [x] Stage the owner-authenticated snapshot browser. Verify a real transcript,
  image, multi-page text and archive directory. No browser repository password.
- [x] Replay verified legacy observations in chronological order into the same
  cumulative tree. Record exact source snapshot, scope, day, file hash and
  explicit disposition for every manifest-listed file. Preserve unclassified
  inputs in their original captures and report them separately.
- [x] Seed a three-source daily run with the historical collection. Verify that
  replay resumes from its checkpoint, missing sources cannot advance the served
  pointer, and captured bytes survive source deletion and non-prefix rewrites.
  Reject a restic snapshot missing an older version and verify a corrected retry.
- [x] Reject a file/directory identity collision and preserve the first transcript.
- [x] Browse and search all cumulative file paths without selecting a backup
  date. Open a real historical-only transcript and a removed passage in a
  retained revision through the existing owner sign-in.
- [x] Reconcile canonical CASS coverage against the full ordinary-file catalog.
  The import covered all 5,181 IDs. The three provider-specific searches
  exercised the 305 IDs skipped by the initial readers.
- [x] Verify two successive small CASS generations on retained source files.
  A failed candidate and an identical repeat both kept the verified pointer.
  The next generation reused the previous generation's unchanged file inodes.
- [x] Publish the full CASS lexical index and exercise the installed persistent
  systemd timer in disposable staging. The full coverage receipt listed zero
  unindexed IDs. A missed daily dispatch ran on restart and an identical
  catalog retained the same publication. The index and its pinned files used
  30.94 GiB, counting shared file inodes once.
- [x] Reserve a persistent volume for the ordinary-file collection, index and
  capture scratch space. Record its ownership independently of the review VM.
- [x] Verify two complete, independently searchable publications on that volume
  while the capture scratch files remain present. Check both publications after
  admitting a changed transcript from a subsequent verified daily capture.
- [x] Verify recurring discovery of enrolled root patterns, nested subagents,
  denied directories and changes in BB's provider inventory. Recheck the
  actual worker recorder and all persisted city transcript IDs.
- [x] Compare the running CASS connector inventory and Gas City transcript
  roots with both enrolled accounts. All six open candidate files on the
  workstation matched existing selectors. The city declared no additional
  observation directories. Staging reports new declarations for enrollment.
- [x] Open the archive folder or its existing plan bookmark in staging and browse
  by machine, agent and transcript start date. The browser opened a retained
  Pi transcript and separately opened the snapshot history route. The folder view now shows the hierarchy and one search field. Coverage lives in the verification report.
- [x] Verify unattended ingestion of a changed production receipt. On December 11
  Backrest ran its scheduled backup at 1:30:30 p.m. Pacific. The first daily
  marker after December 10 was written at 1:40:18. The sender timer started at
  1:45:10 and published at 3:24:06. Its journal matched the receiver’s applied
  marker, capture ID, timestamp, classification counts and publication totals.
  The receipt pinned the capture digest and all three source manifests matched
  the snapshot payload paths and sizes (Mac 140, BB 2,144, Gwen 3).
  Of 2,287 captured files, 2,274 matched direct locator entries by member,
  digest and size. Ten Mac and three Gwen inputs remained unclassified.
  Recoll membership matched all 14,814 published locations serving 16,795
  latest file entries. Production dashboard searches found two paths absent
  from earlier locator snapshots. Their 142-byte file and 1,259-byte
  transcript both matched their pins. Only one transfer appeared through the
  5 p.m. sender run.
- [x] Verify backlog replay in staging. The sender and receiver matched the
  hashes of their deployed counterparts. Three different BB transcript files
  matched their December 11 production manifest digests. One seeded the
  isolated index. Two staging receipts arrived while its delivery timer was
  stopped. After a missed calendar tick, restarting the persistent timer
  dispatched one service invocation before the next tick. It applied both
  receipts in order. All three file digests, sizes and Recoll locations
  matched. Repeating delivery transferred zero and preserved both receipts.
- [ ] Confirm a naturally missed production delivery once one occurs. The
  enabled production timer is persistent and checks every 15 minutes.
  The December 11 journal showed one ordinary transfer.
- [x] Compare the December 11 source inventory with the archive. At the start
  and end of the backup window, all 455 BB thread IDs matched the verified
  manifest. Every ID also had an events file and a transcript in production
  search. Among still-present files in the configured Mac session directories
  created by the cutoff, all 274 Claude JSONL files and 3,605 of 3,637 Codex
  rollout files matched manifest paths. The remaining 32 matched by basename
  and SHA-256 at another path. This comparison counts files and cannot
  enumerate sessions deleted before collection. An independent worker API
  check returned zero turns for all 158 known session IDs in both formats,
  with zero errors, recorder calls or recorder events.
- [ ] Verify actual worker turns when the source begins recording them.
  The latest read of all 158 known sessions, including the three live ones,
  returned no raw or structured turns. Both worker recorder tables were empty.
- [x] Read the first naturally scheduled capture and its verification receipt
  from Drive. All three source manifests matched their recorded SHA-256 values
  and the subsequent hourly freshness check passed.
- [x] Verify the second natural production dispatch and its freshness report.
  The controller journal matched both December 8 and 9 starts to previously
  scheduled jobs. Drive readback matched each capture and all six source
  manifest hashes. Both native sources reported zero deferred files on both
  days, and BB reported zero missing attachments. The independent hourly
  monitor passed after each capture.

This repository owns archive capture, search and recovery. The earlier fork
qualification is complete. Its remaining work is tracked here.
Keep private snapshot IDs, host routes, addresses and transcripts outside Git.


## Historical CASS qualification and independent readback

The qualification used an allocator-admitted worker sized for the measured workload.
The 2.5 GiB service limit was imposed during recovery and is not a product
requirement. On December 9, the full run started in a dedicated 24 GiB
guest. The live service reported an unlimited memory setting. The previous
writer released the volume before transfer, and the dashboard retained its
review lease. Both publications returned the historical search result and each
covered all 5,181 archive IDs. An unchanged retry kept the successor selected.
Independent read-only verification on the storage host matched the two pinned
catalog digests and the earlier and later bytes of the changed transcript.
Peak service memory including file cache was 22.73 GiB. With both generations
and capture scratch present, 66.31 GiB was used and 42.24 GiB remained free.
The temporary transport and access were removed and the allocator released
the dedicated worker. The permanent volume is offline under its own owner.
The scheduled three-source Drive check passed. The first durable Gwen worker
transcript is a separate acceptance check.

## Qualification evidence

The chronological staging replay covered fifteen retained conversation captures.
It reconciled 5,181 machine/provider/ID records to 21,290 searchable file paths.
There are 19,797 current members and 1,493 earlier versions across 449 rewritten
records. Of the IDs, 243 survive exclusively in Claude Code prompt history.
The total includes transcripts, partial records, separate BB threads, readable
views and worker metadata. Six independently regenerated historical database
projections matched their pinned manifests. The provenance ledger distinguishes
the remaining 363 source-only observations. Original capture snapshots retain
those files. The transport probe and available superseded manifests added no
unique file content in the comparison.

The review browser opened a historical Goose transcript and found a removed BB
passage by searching its older revision. A real restic readback of a cumulative
baseline retained every ID across a shorter replacement. An unavailable source
left the committed snapshot and served tree intact. A separate three-capture
regression read two changed session files on the rewrite and zero on retry.
The source-side full-profile capture, plain-file search and CASS connector index
have distinct coverage. Staging verified the complete lexical index, small overlapping generations,
full-corpus path-only reuse and recurring publication. The December 8 attempt exhausted the shared review VM's
memory. The dedicated-worker run on December 9 completed the independent
readback described above.

The production plan runs daily and retains all snapshots. The initial manual
run and both December 8 and 9 scheduled runs have independently verified Drive
receipts. After the first daily run, restic verified repository structure and sampled
two data packs. A prune simulation found zero removable blobs.

The three-source readback verified all 5,181 IDs along with 24 BB export files,
7,341 native files from the operator machine and 1,535 files from the production
worker host. Repeating each source against its previous manifest emitted no
payload files. The readable historical tree uses 22.21 GiB. The combined
three-source run occupied 26.309 GiB before indexing. The stable collector
had 13.6 GiB available. The independent file volume has a 112 GiB capacity.

The observed worker inventory contained 158 sessions. Their transcript API
returned zero structured messages for all 158. All three open sessions were
included. A consistent read of the worker recorder returned zero calls and
zero events. Preserve those records as metadata and keep the coverage
alert active for future changes.

A recursive check of 229 native Claude Code files included 204 nested
subagent transcripts. All 204 matched retained hashes. Of the 25 other
transcripts, 23 matched exactly and two had grown after the daily capture.
Both still contained their archived bytes as an exact prefix. Recursive
discovery reports unreadable nested directories even when siblings succeed.

The owner excluded Warp's local conversation store from discovery, collection
and coverage alerts. BB history and existing archive retention keep their
original scope.

The next verified restic generation moved 162 single-member sessions with
nested source names into flat files. All 21,290 file paths in the resulting
catalog were accounted for. Every current and historical digest stayed the
same. Restic read back the 162 relocated files, representing 16.65 MiB of
transcript bytes, and reported 20.11 MiB added for the snapshot. Browser
testing opened a relocated Pi file directly, reopened the historical-only
Goose session and found the older BB passage through collection-wide search.
The historical provenance bundle also passed a separate readback of all 16
files covering the fifteen accepted snapshots.


The full index admitted 4,135 native-reader input paths and 8,621 retained
text observations. Independent reconciliation matched all 8,579 distinct
imported session/member/digest combinations. Search on the full index opened
a historical-only transcript, a BB passage removed from its current version
and a prompt-only record. Exact-text lookup in canonical CASS messages also
covers narrow scopes where globally ranked search can omit a common term.
The verified browser remains independent of the index. A staged repository
check found no structural errors and verified all 29 selected data packs.

## Fleet conversation coverage

Keep the daily capture and Drive transfer with catch-up. Inventory producers by machine, account and provider, including production workers and non-default profiles. Record explicit exclusions and periods with no independent historical denominator. A successful job or search index cannot certify that every conversation reached it.

- Enroll T3 Code using the active v2 thread store, ordered messages, tool items, runs, provider bindings and native Claude/Codex files. Reconcile source IDs and hashes for the historical backfill and a later exchange through Drive.
- Record worker invocation, ordered output, termination and interruption at the executing provider. Verify a real tool exchange and an interrupted run independently from the remote archive. Preserve earlier partial answers and identify any surviving provider copies.
- Keep durable source history until a verified Drive receipt covers its contiguous sequence. Verify that a deleted session and a removed turn survive a missed daily run, a crash and retry. Keep unacknowledged data.
- Compare every enrolled producer's independently observed starts, events, byte hashes and completion markers against the retained files at a common cutoff. Resolve evidenced mirrors and show complete, partial, missing, excluded and unknown coverage separately. Alert on silent producers, missing ordinals and stale receipts. Compare every BB stream and attachment, including large threads.

### Verified coverage and collection boundaries (December 9)

Production collection covers the operator Mac, the BB server and the production worker host. Enroll the T3 production source as the fourth source. Exclude separately owned staging and trial guests from transcript collection. Report those guests separately using inventory observations. A stopped guest has an unknown transcript count. Staging qualification receipts belong to test evidence. Keep existing retained history forever.

- [x] Backfilled all seven T3 threads and 14 native files. Independent Drive readback matched 738 source rows across 19 scoped tables, including all 39 messages and 213 turn items. The staging CASS index admitted all 21 archive IDs. A content search opened each of the seven full T3 message files. Native and T3 IDs can overlap logically.
- [x] Exercised the live T3 exporter twice through the review collector and restic. The first run transferred 98 files and the second transferred zero payload files. A persistent, time-limited review timer is configured for daily catch-up. These two dispatches were manual.
- [x] Verified the shared Pi launcher against a real inference endpoint, with a real tool call and a forcibly interrupted run. The intact stream contained 52 ordered events and the interrupted stream contained two. Both matched their files on Drive. The unsealed run stays partial. This verifies the candidate launcher; historical city records still have gaps.
- [x] Exercised Claude Code and Codex lifecycle hooks in isolated real clients. Two CLI-side test transcripts were removed before daily collection. Both survived in the retained tree, including a pre-rewrite turn. Repeating the collection emitted zero changed files.
- [x] Reconciled 449 BB thread streams and 1,318,085 ordered events against a consistent source transaction. Checked 331 attachment associations. The review dashboard opens the T3 files. The verification receipt reports coverage at the source cutoff. That review catalog contained 5,241 source IDs, including mirrors, partials and metadata-only histories.
- [x] The live registry identified four enrolled producer bindings, three separately owned staging guests and fourteen retired producer records. The running trial had 13 Codex filenames. The other two guests were powered off and their transcript counts are unknown. No transcript contents were collected from those three guests. A pre-transfer test rejected each guest. Checking a real T3-only receipt against the four enrolled bindings correctly flagged the three missing sources and omitted every excluded guest.
- [x] Captured all four enrolled production sources together in a manually dispatched review job. Independent restic readback verified its receipt and all four source manifests. The first run found 140 changed Mac files, 125 BB files, three worker-host files and zero T3 changes. No files were deferred and no attachment was reported missing.
- [x] Repeated the four-source capture directly from the review VM with expiring exporter credentials. Readback verified 25 changed native files, 44 BB files, four worker-host files and zero T3 changes. No deferrals or missing attachments were reported. The original review timer was enabled daily at 3 p.m. Pacific December 10–16 with catch-up. Production collects three sources on Drive.
- [x] Verified native recorder continuity on three real CLI journals in staging. A missed upload, journal rewrite and low-space check exercised the alert and retry paths. A separate forced termination during replay of a native compaction hook left a detectable unfinished operation after retry. The recovered transcript matched the source.
- [x] Joined 453 provider links across 429 BB threads to native history. Of 119 links missing from the staged native catalog, 44 now have independently verified native transcripts on Drive. The cumulative browser retained every previous catalog entry and added those 44, reaching 5,285 source IDs. A complete newly added file matched its source digest through the browser.
- [x] Verified eight older versions of the recovered native files against three daily Drive captures. Each was a byte-for-byte prefix of its retained successor. Two genuine daily Drive receipts also supplied successive versions of a growing BB thread. Both versions were searchable and readable byte-for-byte in a staged CASS index.

### Remaining coverage and verification

- [x] Verify the first scheduled four-source review dispatch. On December 10 the timer fired at 3:00:02 p.m. Pacific and stopped five seconds later at source validation. The live registry had retired T3 at 7:27 a.m. Pacific. No scheduled snapshot or receipt was written. An independent read of the prior manual snapshot and verification receipt confirmed all four manifest hashes and file counts (Mac 25, BB 44, Gwen 4, T3 0), zero deferrals and zero reported missing attachments. These are the prior manual counts. The failed dispatch produced no counts of its own.
- [ ] Verify automatic capture against the current active producers. Retain historical T3 evidence. A new T3 exchange or referenced attachment can only be qualified if a live successor is enrolled. Verify new non-default profiles against an active source. The observed T3 store has seven threads, 39 messages, 213 turn items and no attachment. Check inventory drift and freshness alerts on the scheduled path.
  After the retirement, the review collector selected active bindings from
  inventory. A manual run on December 10 verified 134 changed Mac files,
  168 BB files and three worker-host files against their source manifests.
  All three reported zero deferrals and zero missing attachments in that manual run.
  On December 11 the staging timer fired at 3:00:06 p.m. Pacific and exited
  with status 1 in the same second, during registry inventory discovery.
  The certificate presented to the staging reader expired at 1:44:26 p.m.
  Pacific. The journal and a separate read-only TLS check both confirmed
  the expiry. Restic and the receipt log showed no scheduled snapshot or
  receipt. Mac, BB and Gwen produced no manifests for this invocation, so
  changed files, non-default profiles, attachments and deferrals cannot be
  counted for it. The live registry still lists T3 as retired.
  The former review guest was released after its journal and receipts were
  preserved off-guest. Its replacement on the staging pool verified live
  registry discovery and loaded all three hash-pinned December 11 manifests
  from its own encrypted repository. Its timer is enabled for December 12
  at 3 p.m. Pacific, with an independent receipt check at 3:30 p.m.
  The retained December 10 manual receipt verified the capture digest and
  all three manifest digests. Independently enumerating that snapshot's
  payload paths matched every manifest entry (Mac 134, BB 168, Gwen 3).
  Verify a subsequent natural dispatch and independent receipt readback
  before counting automatic coverage.
- [ ] Verify retention through a real provider compaction, interrupted capture and missed upload on the production CLI, BB and executing worker paths. Check each worker role and monitor acknowledged journal positions and source free space. The shared worker launcher passed staging tests. The production worker check found no provider messages or recorder events for 158 known city session IDs.
- [x] Recorded observed event bounds for each of the 75 remaining Claude provider links. They map to 75 retained BB threads with linked events from August 29 through November 6 UTC. Native transcripts were absent from the inspected files and archive checkpoints. The CLI start and end times remain unknown. Track the 243 prompt-only native identities separately. Reopen historical reconciliation if another source is identified.
- [ ] Qualify the full retained corpus and daily catch-up on permanent search storage. Reconcile raw-only receipts, database-derived transcripts, historical aliases, binary attachments and unsupported inputs with the admitted manifest. Measure index size, exact-version retrieval and query latency at full scale.

### Remaining work from the former companion plan

- Discover provider profile overrides and new readable database stores on enrolled accounts. Report metadata-only and inaccessible stores separately.
- Measure headroom for index growth and working files during real updates. Verify low-space alerts, including exhaustion during publication.
- After verification of the remaining staged features, retire their dedicated review resources under the existing ownership and retention instructions.

### Search implementation decision

Use the stock Recoll incremental file indexer and Xapian for the registry and project-scoped agent-home-lab-search skill. Production uses the encrypted restic repository through cutover. Plan 0013 moves the working files to local storage and keeps restic for recovery. Store searchable terms and immutable file locations locally. Disable stored document text. Use the existing authenticated reader for decryption. Recoll/Xapian is the sole supported archive index. The former CASS trial and its offline volume remain historical evidence. On December 10 the obsolete review timer and publisher were removed. The separate capture timer stayed active. Production returned 179 matches and verified two pinned Drive reads. The review reader verified a 738,273-byte session and the ordinary-file browser listed all four roots.

A real-data trial on the disposable review dashboard covered 795 file references across three verified Drive captures. The first native Recoll pass took 2 minutes 15 seconds. A repeat took 1.2 seconds and added zero documents. Two further verified daily versions of one BB transcript were searchable with the index input offline. Their opened contents matched the saved SHA-256 values. This measures a subset. Full-corpus sizing and automatic receipt coverage remain open.

The 75 Claude provider links also have a verified Drive backfill of 653 BB-derived files, including retained earlier versions. These establish readable BB history for those links. Original native CLI bytes and CLI start times remain unverified.

An archive-wide staged search exercised 14 queries and verified 13 selected file versions against their registered digests. A project name also appeared in unrelated tool instructions. Evaluate full-corpus search with known primary project threads and report version hits separately from distinct conversations.


### December 10 historical search qualification

The review dashboard admitted 2,023 references to 508 distinct BB transcript
versions across 418 threads in six historical Drive snapshots. All 508 versions
passed Recoll membership checks with the index input offline. Source manifests identified
each machine, session and member. Recoll initially returned success while
skipping historical paths containing `var/tmp`. The importer now explicitly
indexes the manifest-selected files and checks Recoll membership before
recording them.

With the index input offline, dashboard searches found the primary Gwen,
allocator, Acquire and archive threads. Their full Drive previews matched
the source SHA-256 at 2,227,128, 149,101, 269,422 and 113,739 bytes,
respectively. The Gwen readback covered all five preview pages.

The wider historical inventory mapped 54,921 file references to 16,853
distinct payloads and left 374 source observations unclassified. These are
input counts. Full Recoll membership, daily catch-up, permanent availability
and producer coverage have separate verification gates.


### Latest-only transcript search

Search indexes the latest retained version of each transcript, including the
last version of a deleted thread. An initial backfill selects current text
before submitting files to Recoll. A later receipt replaces superseded postings.
Earlier transcript versions remain in the encrypted archive for exact pinned reads.
The earlier all-version search measurements above describe the previous candidate.

The review index selected 418 different BB transcripts for 418 BB thread IDs.
All selected SHA-256 values matched an independent comparison of receipt
history. A dashboard search returned only the December 9 pin for a growing
thread. Direct Drive previews of its December 8 and 9 pins matched all
116,544 and 124,351 bytes. The wider staged index passed this same two-day search and pinned readback.

- [x] Compared the wider staged index to the cumulative reference catalog and
  searched all four machine folders in Chromium. One full result per machine
  opened from Drive and matched its digest. The separate T3 and linked-native
  backfills are included. Recoll contained exactly the 14,149 distinct latest
  file locations selected for indexing. Both genuine daily receipt markers
  matched, covering 1,573 and 581 verified source files respectively.
- [x] Reconciled searchable session IDs against the 5,285 reference IDs.
  Search covered 5,037. Of the remaining 248, 243 Claude IDs had prompts
  recovered byte-for-byte from a verified Drive history file. Five BB threads
  began after the December 9 cutoff and opened from the cumulative review
  archive. These two daily receipts establish no Drive claim for those five.
- [x] Verified all five later BB threads in the December 10 Drive capture.
  All five transcript digests matched on independent readback (200,082 bytes).
- [x] Make the 243 prompt-only records individually searchable in staging with verified
  reads from their shared archive member. The review index returned every
  expected session ID, with all 243 per-session hashes matching the retained
  prompt records. One result was also read through the authenticated endpoint.
  The December 10 Drive aggregate contains all 243 records with identical
  per-session hashes. Running the candidate selection against the production
  locator in read-only mode reproduced all 16,332 published members. Including
  the staged prompt rows selected 16,575, with exactly 243 additions and zero
  removals. Full-index publication and retrieval are tracked in the closeout
  below. Keep the partial-history label. Prefer the native transcript if one later appears.
- Initial classification before the December 10 closeout covered 110 daily files omitted from indexing. Of these,
  84 are paired Codex projections for 38 sessions. All 504 distinct dialogue
  text parts occurred in the corresponding indexed transcripts after whitespace
  normalization. All 2,403 distinct nonempty command outputs matched, as did
  2,678 of 2,683 command strings after decoding the shell wrapper. Reconcile
  the five unmatched strings and other structured tool fields. The other 26 files include
  database files and journals, memory notes, session indexes and event or
  orchestration records. Determine which contain unique searchable content.
  The 374 historical observations resolve to 219 distinct source digests.
  Independent reads verified 215 from retained local objects and four from
  Drive (135,327,064 bytes). They include 150 observations of memory notes,
  39 event logs and 39 intent files. Three distinct prompt aggregates contain
  249 Claude identities and 17 Codex identities. Six Claude and all 17 Codex
  identities already appear in production search. The other 243 Claude IDs
  exactly match the staged prompt set. File integrity and session membership
  had been verified at that point. The closeout below records the subsequent findings.

### December 10 historical search and full-read review

Three genuine daily receipts supplied 49 structured Codex files, 49 rendered
transcripts, two Claude tool results and one Claude prompt aggregate. The review
rechecked the corresponding Drive bytes against their capture and source
manifests. A singleton in the older reference catalog had caused the importer
to discard additional files from the same session. The candidate retains the
native transcript and the newest separately exported members.

- [x] Search for words from each of the 243 prompt-only records in the staged
  Recoll index. Every record matched a body-text query. The per-session digest
  and aggregate digest identify exactly which bytes to open on Drive.
- [x] Cover structured fields from all 49 Codex exports across 41 sessions.
  Comparing older and latest structured exports per session found all 4,997
  distinct command values, 4,589 command-output values and 25,033 other
  field values in their latest exports. This covers the five commands that
  could not be matched to a native rollout. The two Claude tool-result text
  files have their own pins and leave their native sessions searchable.
- [x] Compare the resulting selection with all 16,332 production search
  entries in a read-only transaction. The candidate selected 16,663 entries
  with 331 additions and zero removals. The existing full native session
  took precedence over one partial prompt record. After applying that rule
  to the review index, its locator and search index each held exactly the
  331 additions. Repeating publication preserved the selection.
- [x] Classify all 374 previously flagged historical observations by source
  and format. They include project memory, controller activity, session
  indexes, provider databases and their sidecars. Four Goose request logs
  contain model inputs and streamed responses. Two had an exact message ID
  match in the retained Goose database. A third contained 15 input messages
  unique to one retained Goose session. The fourth returned a title unique to one
  retained session and its input contained text unique to the same session.
  The staging index attached all four exact source logs to the corresponding
  Goose sessions. A scan of 185 retained text objects found
  references to missing Claude IDs in memory and scanner metadata. Those
  references did not recover any of the 75 original native transcripts.
- [x] Package the combined platform release from commit `7dfd8d4`. All
  14 files matched the release manifest after copying the bundle off the
  staging guest. The packaged dashboard listed 30 backup roots and verified
  a 1,109,717-byte BB transcript through the ordinary collection and a
  2,522-byte recovered prompt through the separate historical collection.
- Production accepts compatible verified data through its existing incremental
  ingestion path. A staging copy of the production index is unnecessary for
  a data addition. The separate staging requirement applies to importer or
  reader code changes.
- [x] Qualify and install the historical member selection, daily importer and
  prompt reader from `7dfd8d4`. Replaying the former selector against the live
  locator would have added 264 entries and hidden seven existing Codex and
  two Claude entries. A supplemental file could change the chosen layout for
  the entire session. The old reader also lacked the per-session view of an
  aggregate prompt file.
- [x] Apply the 348 verified historical versions incrementally. Before
  publication, the repaired selector preserved every previous path and digest.
  The published locator held exactly 16,663 latest files across 14,684 physical
  index locations. No postings were removed. All 243 partial Claude sessions
  matched queries for their prompt text, and the installed daily importer
  mapped all 100 Codex and Claude supplemental source files tested.
  Through the ordinary production collection, five pinned Drive reads matched
  their digests, including an existing BB transcript and each recovered file
  type. The project skill independently found and read a recovered prompt in
  Chromium. The simultaneous probe hit the reader rate limit and the isolated
  retry passed. The pre-repair locator was saved and hash-verified off-host,
  and temporary plaintext inputs were removed.
- [x] Verified the staged reader in production on December 11. The project skill
  found a recovered prompt in 1.40 seconds and opened its 2,522 bytes in
  one request in 11.40 seconds. The dashboard opened a 1,109,717-byte BB
  transcript in 11.84 seconds and a 12,879,941-byte Codex export in 14.38
  seconds. All three matched their SHA-256 pins. Earlier production paged
  reads verified the same BB transcript and recovered prompt. The endpoint rejected an anonymous request (401), a foreign
  origin (403) and an incorrect pin (502). The backup browser listed 30 roots.

### Migrate the existing Recoll index without rebuilding it

- [x] Move the wider search worker off the decommissioning host to a persistent
  production VM on a different physical host. Confirm placement, resources and
  release ownership in the private registry. The separately migrated offline
  CASS volume holds a different index. Preserve it independently.
- [x] Keep the source available for reads. Under its existing writer lock,
  capture the populated Xapian database, consistent SQLite locator and receipt
  state, Recoll configuration, schema and package versions, source profiles,
  path layout, last verified input and outstanding classifications. Exclude
  credentials. Preserve absolute indexed URLs with identical private mount
  paths or bind mounts. Verify the source file manifest and destination hashes.
  Do not initialize an empty index, replay the historical archive, or run a
  full Recoll build. A copy failure or incompatible package stops cutover.
  The destination matched the file checksums, all 14,149 baseline search
  locations and the location-table digest. Search and pinned-file reads passed
  with the destination indexer disabled.
- [x] Switch readers at verified parity. The copied index opened with indexing
  disabled. After applying the same new daily receipt, both workers served
  14,353 locations and matching searches across the four machine folders.
  The dashboard and skill used the permanent reader after the old guest was
  released. Earlier versions remained accessible by pin.
- [x] Measure end-to-end production latency for scoped dashboard and skill
  searches, paged previews and complete session reads from Drive. See the
  December 11 production timings above and the single-stream checks below.
  Measurements start inside the authenticated route and exclude sign-in.
- [ ] Discover newly verified daily Drive receipts from the live inventory.
  Persist the receipt, member and content-hash checkpoints. Process missed
  receipts in order on restart. Index only new or changed latest members,
  reuse postings for identical bytes and prune superseded postings after a
  successful publication. Preserve earlier pins and sessions deleted at the
  source. Checkpoint partial receipts separately and retry gaps without
  rescanning all prior raw manifests. Alert on delay, failed import, omissions,
  and low space. Exercise a real daily change, a repeated receipt, a missed
  run, and interruption during publication. Measure added and removed postings.
  The December 10 production receipt raised the index from 14,149 to 14,353
  text locations. Both workers published the same 16,332 logical file entries
  and removed 45 superseded locations. Replaying that receipt sent zero files.
  Of the 440 files in that capture, 30 Mac files and three Gwen files still
  lack a search classification. Manifest-to-locator comparison identified
  seven pairs of Codex projection files, six memory notes, five database or
  sidecar files, two event logs, two prompt histories, two text files, a
  session index and one beads file among those 33. The permanent sender checks for new verified
  receipts every 15 minutes. In staging, the receiver rejected a verified
  daily manifest larger than the 64 KiB available on its isolated scratch
  filesystem. All 244 published members remained searchable, the receipt
  stayed unacknowledged and the importer removed all partial inputs.
  This checks intake failure. Alert delivery and disk exhaustion during
  publication remain open.
- [ ] Keep recoverable, consistent encrypted checkpoints of the derived index
  and locator off-host through the existing backup pipeline. Verify an
  independent VM can open a saved checkpoint and apply only subsequent receipts
  with all source agents offline. Keep temporary decrypted inputs bounded
  and avoid a second permanent plaintext conversation collection.
  The staging checkpoint job saved and independently verified 14 members.
  Repeating it with the same generation reused the existing checkpoint.
  A fresh VM read all 35,798,159,360 bytes of the encrypted Drive checkpoint
  and verified its SHA-256. It opened the existing index and matched the
  baseline's 14,149 locations, locator table and results for four machine-scoped
  queries. The drill interrupted the December 10 update immediately before
  publication and verified that the receipt was still unacknowledged.
  The receiver retried the locally retained input. Comparing the baseline
  locator with the selected successor identified 249 new content hashes
  totaling 932,798,981 bytes. The largest input was 231,283,622 bytes.
  After four hours the recovery worker's Recoll counter showed 40 files.
  A five-second device sample showed 100% busy time and approximately
  7 ms per small read or write on its SSH-backed scratch disk. The production
  worker published the same update within a 30-minute observation window.
  Use a worker with sufficient directly attached scratch for future timed
  drills and report receipt publication separately from file counters.
  The retry was stopped before publication after 4 hours 13 minutes. Its
  outcome is inconclusive. The verified baseline and the production receipt
  remain available. The temporary disk was unmounted and disconnected, the
  worker released, and its scratch file removed. The drill watch was deleted.
- [x] Verify the authenticated single-stream reader on the stable release by
  path and pin. Verify the digest, paging equivalence, access controls,
  latency and failure handling. Use this for agent deep reads so a long
  transcript only needs one restic read. Retain existing browser paging,
  search SSO and server-side decryption.
  In staging, a 738,273-byte transcript opened in 1.50 seconds through the
  single-read endpoint and in 2.92 seconds through two preview pages. Both
  reads matched the original digest. A 624-byte prompt result took 1.56 and
  1.42 seconds respectively. The review used its local restic repository.
  Production's existing search and pinned read separately passed for a
  16,485-byte transcript. The project skill now uses the single-request
  endpoint when the dashboard advertises it and verifies the returned digest
  in both modes. Through the staged dashboard, the skill found one scoped
  match in 115 ms and read its 738,273 bytes in 1.56 seconds. Through the
  production dashboard, a scoped search returned 179 matches in 469 ms.
  Paged Drive reads verified 293,413 bytes in 11.88 seconds and 585,771
  bytes in 22.86 seconds (two pages). These are individual dashboard API
  measurements inside the authenticated route. External sign-in time and
  production single-request latency were unmeasured at that point. The
  December 11 production results are recorded above.
  On December 10 an authenticated staging run used the real encrypted Drive repository.
  A BB transcript (1,109,717 bytes) opened in 13.31 seconds, a partial Claude
  prompt (2,522 bytes) in 11.18 seconds and a structured Codex session
  (12,879,941 bytes) in 13.21 seconds. Each completed in a single dashboard
  read and matched its pinned SHA-256. The BB lookup queried the
  production index read-only. The other two queried the incremental staging
  index. The staged controller ran Python in isolated mode and verified the
  prompt against its immutable aggregate without a sibling-module dependency.
  After cleanup of temporary plaintext inputs, the browser skill verified the
  same three hashes with three full-read requests. Searches took 157–1,747 ms
  and full reads took 11.28–13.31 seconds. At that time, the skill retried an explicit
  rate-limit response before read admission. Release `4c6b4959` removed
  dashboard serialization and verified concurrent reads without retries. Two Claude tool results and four
  Goose logs also opened by pin from Drive in 11.16–12.41 seconds.
- [x] After verifying the off-host checkpoint, confirm the old worker has
  no readers, writers or competing hold. Gracefully shut down that guest and
  retain its disk under the owner’s lease. Verify a production search and
  pinned read with the guest offline. Record the handoff and checkpoint in
  the private registry. On December 10 the independent readback verified all
  35,798,159,360 bytes against the checkpoint SHA-256. With the old VM stopped
  and its disk retained, both dashboard collection selectors passed search
  and pinned-read checks. The production reader also verified a new daily
  transcript. The source handoff and checkpoint were read back from the registry.
  The owner subsequently released the fallback for host decommissioning.
  The allocator confirmed release, and the hypervisor showed zero remaining
  guest volumes. After removal, the production dashboard searched and opened
  a 16,485-byte transcript by digest. The registry retained the verified
  Drive checkpoint and recorded the removal.
- [x] Publish the verified review search URL in the search service's private
  registry record and have the project skill discover its collection there.
  A root search and a pinned file read passed through the review dashboard.
- [x] At cutover, change the same `resources.dashboard_search` record to
  the verified production URL and environment. Repeat discovery, search
  and a pinned transcript read using that URL. Restore the review route in
  the record if the reader rolls back.
  The production folder and the previously issued collection selector returned
  the same results from the persistent index. A rendered browser search opened
  a complete pinned transcript. A separate search opened a 16,485-byte BB
  transcript newly indexed from the December 10 receipt and verified its digest.
