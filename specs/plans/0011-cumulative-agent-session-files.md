# Cumulative agent session files

Status: active, reconciled 2026-12-09 on the dashboard candidate branch. The production daily archive stores verified incremental captures.
The cumulative file layout and SSO backup browser are staging candidates.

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
  Pi transcript and separately opened a snapshot through Snapshot history.
- [ ] Verify that a production daily capture updates the cumulative search tree
  on the qualified volume and that both generations remain searchable.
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

The CASS fork owns search and the overall archive qualification plan. This
repository owns the collection hook, source exporters and registry dashboard.
Keep private snapshot IDs, host routes, addresses and transcripts outside Git.


## Full-corpus memory and independent readback

Use an allocator-admitted worker with physical RAM for the measured workload.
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
