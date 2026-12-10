# Central configuration export

`lab-backup-collect` is the Backrest export hook. Build it using `cargo build --locked --release --manifest-path backup/rust/Cargo.toml`. The runtime base is
`/opt/backrest`; deployment manifests and credentials remain private.

Sources are resolved from fresh registry presence for each export, with stable SSH
host-key aliases. See [registration](../deploy/metrics/REGISTRATION.md). Scheduling,
encryption, retention and the Google Drive backend remain Backrest/restic/rclone
responsibilities. This module adds no per-machine backup timers or retained copies.

## Guest discovery candidate

The proposed `provider` binding uses a fresh, authenticated Proxmox observation
rather than assigning a hypervisor's identity to its guest. Select `kind:
proxmox-ssh`, enrolled `host_id`, provider SSH `username` and dedicated `key`
filename, immutable guest `vmid`/`uuid`, interface `mac`, and `allowed_networks`.
For LXC use `guest_kind: lxc` and the exact root-volume `volume_id` instead of
inventing a UUID. Require its independently configured interface MAC as well.
The source retains its own `username`, `host_key_alias`, optional `port` and archive
`filename`. Optional `export_key` selects a separately restricted exporter key;
the default remains `collector-key`. `hop_username` and `hop_key` opt into a
separately restricted tunnel.
These bindings and all key material remain private.

The provider key must execute a forced, read-only command for authorized guests.
`lab-backup-proxmox-observe --policy /path/to/private-policy.json` accepts only
`discover ID` where the ID is in the operator-owned policy. That policy contains
`node` and a `guests` object mapping decimal ID strings to `qemu` or `lxc`.
It returns `vmid`, `kind`, `uuid` or `volume_id`, `state`, `observed_at` (Unix
seconds), and live `interfaces`. QEMU uses its guest agent; LXC uses the real
container's network namespace through `pct exec`. It reads real configuration/state
and addresses, not cached manifest IPs. Host identity/presence is resolved through
the registry before each query. Observations older than 60 seconds or more than two
seconds in the future are rejected (the latter allows small synchronized-clock skew).
The target must be running, match the configured UUID or volume, and have exactly one allowed
IPv4 on the pinned MAC. Missing, stale or ambiguous observations fail closed.

The hop key must permit forwarding only to that qualified guest/port, with no shell.
The export key must allow only the existing export command. Pin host and guest keys
independently through a trusted channel; do not learn a guest key from its discovered
address alone. Existing host-only manifests remain supported. No automatic fallback
to old addresses or unqualified private SSH profiles is provided.

For a non-root observer account, authorize only the exact root-owned observer and
policy command through sudo. Preserve only `SSH_ORIGINAL_COMMAND` for that account
using a scoped sudoers `env_keep` entry, since the observer validates it. Do not
grant general environment, shell, arbitrary guest-exec or provider mutation access.
The policy, observer and parent directories must not be writable by that user.

Actual fleet acceptance includes host, QEMU, LXC, HAOS and native Mac exports.
Collection/restore evidence does not prove every application's external integrations
or clean source rebuild. Current results and permissions belong in the authenticated
registry, not public source. Production promotion still requires explicit approval.

Archive validation checks gzip completion and tar headers without rewriting the
export. Mac PAX extension metadata remains in the original bytes for native restore;
it does not produce GNU tar's repeated unknown-extension warnings on Linux.

## Agent session exporters

Run `bb_history.py` beside the BB server. It archives readable timelines, raw
BB event responses, available attachments and retained tool output. Omit
`--thread` to include all current, archived and hidden threads that the server
still retains. `--tar` streams a capture and `--output DEST` writes it to a new
private directory. `--verify DEST` checks a restored capture offline.

`bb_legacy.py --database DB --attachment-root DIR --output DEST` reads a
consistent SQLite view and projects the available conversation events as BB
archive records. Use it for retained upgrade databases and when a live BB
timeline is too large for the CLI export. It produces standalone readable files
with referenced assets from the conversation tables. An attachment
reference without a recoverable file is recorded in `missing-attachments.json`.
The database exporter supports `--tar --since -` for incremental capture.
Use a different source scope when switching between the CLI and SQLite
exporters, whose revision fingerprints and projections differ.

`session_files.py` streams exact native payloads from a supplied root. Use
`--file` and `--sqlite` for explicit required inputs, or keep a private JSON
policy with `files`, `sqlite`, `file_globs` and `sqlite_globs`. The archive
records the match count for every discovery rule. A database and its WAL or
rollback journal are one capture unit. Linux checks stable identity and hashes
the source bytes twice. macOS uses APFS copies for SQLite, with the source file
set checked before and after the copies. Verification checks the archived file
set and SHA-256 values before running SQLite integrity checks on a scratch copy.
Pass `--scratch DIRECTORY` to standalone verification when the default temporary
directory is memory-backed and the capture contains large databases.
Set `goose_databases` to the source-relative Goose stores to export as files.
Each session folder includes its transcript, metadata, original message rows
in JSONL, and embedded image attachments and tool outputs when present.
Exported databases and their journals are omitted from the new capture. Use a
fresh archive search workspace when switching an enrolled Goose source from
database capture to folder export to rebuild its canonical conversation index.
Deploy `goose_sessions.py` beside `session_files.py` on an exporter that uses
this policy.

For Visual Studio Code, include JSON and JSONL files under
`User/workspaceStorage/*/chatSessions/`,
`User/globalStorage/emptyWindowChatSessions/`, and
`User/globalStorage/transferredChatSessions/` in the profile's native file
globs. The `state.vscdb` chat session index can show coverage gaps. The native
session files hold the conversation requests.

A changing discovered input is reported as deferred after retries. A changing
or absent required input fails the capture.

### Backrest capture and checkpoint

Invoke `collect_plan.py --config CONFIG --staging STAGING --check-max-age-hours 30`
from the existing backup monitor. It checks the confirmed restic snapshot and
reports a failure when it is stale, has deferred inputs, has missing BB
attachments, or lacks a configured source scope. Run the freshness probe on
its own schedule so that a stopped backup plan can still be reported.
Use `archive_alert.py` to run the probe and email on a failed, stale or
incomplete result. Supply `--config`, `--staging`, `--state`,
`--smtp-credential`, `--smtp-host`, and `--recipient` from private deployment
configuration. The credential file contains the dedicated sender's username
and password. The state lives in a private writable directory. An accepted
submission suppresses repeats of the same condition until recovery or a
condition change. Explicit SMTP rejection allows the next monitor run to
retry. An uncertain outcome remains held for queue verification. A timed-out
freshness probe reports a failed check. The email contains a status category
and no session data.

Use a dedicated archive plan and repository-level retention compatible with
`policyKeepAll`. Earlier snapshots hold unchanged and deleted content. Back up
`STAGING/current` with the hooks below. Put `STAGING` on disk with space for the
capture, incoming tar and SQLite verification copies. Use an always-on Backrest instance and
plan-relative daily scheduling to run overdue backups after an outage
(`maxFrequencyDays: 1`, `clock: CLOCK_LAST_RUN_TIME`). A run
collects changes since the last committed capture regardless of their age.

| Backrest condition | Command arguments |
| --- | --- |
| `CONDITION_SNAPSHOT_START` | `collect_plan.py --config CONFIG --staging STAGING` |
| `CONDITION_SNAPSHOT_SUCCESS` | `collect_plan.py --config CONFIG --staging STAGING --commit {{ .SnapshotId }}` |
| `CONDITION_SNAPSHOT_ERROR` | `collect_plan.py --config CONFIG --staging STAGING --mark-failed` |

The prepare and commit commands also record their own failures so the next
alert check can report them even when Backrest does not run the error hook.
The next verified checkpoint clears this failure signal.

The private config supplies `archive_id`, `restic_command` (an argv array with
repository and a password-file reference), and `sources`. Each source has a
stable `id`, `kind` (`bb` or `native`), and argv array `command` that streams one
export tar. Set `incremental` to `true` and supply a stable `scope` for sources
that accept `--since -`. Change the scope when the source identity or capture
selection changes.

For a source reached over SSH, provision a separate key for that source and
pin its host key. Associate the collector key on the source with
`restrict,command="FIXED_EXPORTER_COMMAND"` in `authorized_keys`. The fixed
command uses the source account, root, policy, and `--since -` selected by the
operator. It must ignore `SSH_ORIGINAL_COMMAND`. Keep the exporter and the
policy out of the backup client's write scope. Invoke SSH with `-T`,
`BatchMode=yes`, and `StrictHostKeyChecking=yes`. Test the manifested export
and verify that the key cannot start a shell or request forwarding.

The start hook validates every source before replacing `current`. The success
hook checks the capture receipt and source manifest digests directly in the
new encrypted snapshot. It reads the snapshot back into a private temporary
directory, checks the manifest-listed bytes and file set, and removes the
readback. Size the checkpoint volume for that readback and its SQLite
verification scratch space. Only then does it update
`STAGING/committed-snapshot`. Requalify older checkpoints before reusing them.
Set `publish_verification` to `true` on a recurring collector. After payload
readback, it writes a small verification snapshot to the same repository,
scoped to the collector's `archive_id` and the exact capture snapshot ID.
In the index configuration, set the scheduled capture selector's
`verification_archive` to that archive ID. Retain the verification
snapshots with the capture snapshots. Use pinned snapshot IDs for older
captures that were independently verified before this setting was available.

For native profiles, declare `required_directories` for directories that must
remain visible even when they contain no sessions.
The next start hook reads its revisions from that encrypted snapshot. A missing
local pointer causes a full capture unless the source has a `bootstrap` entry. A bootstrap entry
names a verified retained baseline using `snapshot` (full restic ID),
`manifest` (absolute path inside that snapshot), `sha256` (manifest digest),
and the matching source `scope`. The collector checks the manifest in restic
before using it and switches to its own checkpoint after the first committed run. A failed snapshot leaves the previous
checkpoint in effect. Configure failure and freshness monitoring through the
backup controller, and check deferred native entries in the source manifests.
See the [Backrest hook contract](https://garethgeorge.github.io/backrest/docs/hooks).

### Codex projection folders

Use a verified native capture that includes the Codex thread-history database
and its journal. The exporter reads a private copy and writes a new directory
containing one folder per conversation. Each folder has a readable
`transcript.md` and a `projection.jsonl` with the exact SQLite row values for
thread turns, items, realtime items and projection state. JSONL uses base64
for SQLite BLOB values. The manifest records file digests and source row
counts. Native rollouts remain the input to CASS search. Keep them and the
original captured database and journals with the derived folders.

```sh
python3 backup/exporters/codex_projection.py --capture CAPTURE \
  --database .codex/thread_history_1.sqlite --output NEW_DIRECTORY
```

A recurring native export can set `codex_projection_database` in its
private capture policy. The collector retains the original SQLite file
set and emits both readable files for each changed conversation together.
An unchanged database and journal reuse the prior projection inventory.

### Search and archive readback

Run `index_archive.py --config CONFIG --work WORK --from-restic` in a separate
Backrest plan. The index config supplies the `cass` and `cass_native_backup`
binaries, `restic_command`, a list `capture_plans`, and a `sources` object keyed
by capture source ID. Each capture plan supplies an absolute `root` and one
selector. Use `tag` for scheduled captures or a full `snapshot` ID for an
individually qualified capture, such as an on-demand backfill or follow-up. Include each source's
`kind` and `host`. Native entries also specify `platform`, with optional
`index_roots` relative to the captured home for stores that need a dedicated
CASS scan root. CASS reads a private copy of SQLite with the journal applied.
The verified restic input keeps the original database and journal bytes.
For a Codex JSONL rollout above CASS's 1 GiB source limit, the search copy
omits top-level `compacted` records that the connector skips. Every other
record stays in order. Exact retrieval always uses the original rollout in
restic. If the search copy still exceeds the limit, the index job reports the
coverage failure and leaves the raw capture available.

Enable `preserve_revisions` on a native index source to use a separate
CASS source for each retained snapshot that emitted files. The archive CLI
groups those sources under the enrolled source filter. Each hit maps to the
verified bytes in the original snapshot. Allow space for the historical
native mirrors and measure the footprint before enabling it on large sources.

For a recurring replay, add `--published` to the `--from-restic` command.
With that option `WORK` holds generation directories and an atomic
`current-generation.json` pointer. Search and open use the same `--work` and
`--published` options. The publisher builds in a fresh workspace when the
snapshot set or configuration changes. It reuses verified raw readback files
through hard links. A failed replay leaves the previous index available.
An unchanged snapshot set and configuration skip the build. Use
`--keep-generations 2` to retain the current and previous managed generation.
During a rebuild, both completed generations and the new index can coexist.
Size the volume for the shared readback cache, all three indexes, staging
scratch space, and growth. Set `--min-free-bytes BYTES` to the measured
additional space a rebuild needs. The publisher checks the workspace
filesystem after detecting new work and before writing a new generation.
A refusal leaves the existing search generation available.
Retirement waits for active search and open operations. Already opened
results live outside generation directories. Older result links require a new
search after retirement. The option leaves unmanaged workspaces and raw
restic conversation captures intact. Set `cache_readback` to `false` in the
index config to discard each restored snapshot after indexing its inputs.
Search results still open from restic. This limits the unpacked readback
cache to one snapshot at a time, with the native mirror and indexes sized
separately. Rebuilds with this setting fetch the retained snapshots again.

The index plan can back up `index/` and `indexed-snapshots.json` from the
published generation (or directly from `WORK` in single-workspace mode), while
excluding that index's `remotes/` input mirror. Configure `index_plan` with the plan `tag` and
its absolute work `root`. `index_archive.py --config CONFIG --work DEST
--restore-index SNAPSHOT` restores both index paths with restic verification.
It updates the verified CASS v9 Quill checkpoints for the new path and lets
CASS check the restored canonical fingerprint. The destination has `DEST/index`.
Search and open results through the same archive CLI.

```sh
index_archive.py --config CONFIG --work DEST --search QUERY --source SOURCE_ID
index_archive.py --config CONFIG --work DEST --search QUERY --workspace PROJECT_PATH --days 30
index_archive.py --config CONFIG --work DEST --open SOURCE_PATH
index_archive.py --config CONFIG --work DEST --open SOURCE_PATH --asset RELATIVE_ASSET_PATH
```

Use a search result's `source_path`. The open command prints the path of the
verified transcript, asset, or result directory in the private archive
workspace. It uses a previously read archive copy when available and otherwise
reads the recorded encrypted snapshot. Every opened file is checked against
its capture-time digest. A SQLite result includes its captured journal. For a fresh rebuild, replay the capture snapshots into an
empty private workspace.

Run unit checks with `cargo test --locked --manifest-path backup/rust/Cargo.toml`.
Real admission, credential and recovery acceptance must additionally run against
the lab from disposable staging.

## Staging review

For a controller recovery drill, restore the required Backrest bootstrap files
from an explicit encrypted snapshot into a fresh private directory. Use the
list in `rust/src/bin/lab-backup-verify.rs` to select the files and `restic restore --verify`
to verify their bytes. Run `lab-backup-verify RESTORE_ROOT`
before starting the recovered controller. The check reports counts without
printing restored credentials or configuration values. Keep the return of
the Backrest service and repository access as separate runtime checks.

`lab-backup-review --report /path/to/redacted-report.json --port 9084` serves a
loopback-only results page and evidence JSON. Supply only redacted source labels,
verification statements and remaining gaps. It serves exactly `/`, `/report.json`
`/healthz` and the generated `/checks.js`. It omits filesystem paths, credentials or backup archives. A separately
owned authenticated relay may expose it for review; the page does not run tests or
promote a build when refreshed.

The review server can optionally take `--check /path/to/operator-owned-checks`
and `--origin https://authenticated-review.example`. Its explicit POST action runs
only that fixed command, admits one job at a time, enforces the configured browser
origin, and returns bounded status without command output. For a readable,
non-executable qualification script, pass an explicit interpreter with
`--check-interpreter /absolute/path/to/interpreter`. Refresh remains read-only.
Use a dedicated disposable staging runtime and the minimum permissions needed by
those checks; qualification can collect real exports and write temporary staging.

Run `npm ci --prefix dashboard/frontend` and `npm run build:backup-review --prefix
dashboard/frontend` with the dashboard's pinned TypeScript toolchain. Install
`backup/rust/target/release/backup-review.js` beside `lab-backup-review` or pass its
path to `--script`. The review service requires the browser bundle at startup.

### Dashboard snapshot browser

The dashboard **Backups** tab lists the plans in the controller’s current Backrest configuration. A repository with multiple plans has an additional folder for snapshots without a matching plan tag. A repository with one plan shows all its snapshots together, including manual backfills. Open a timestamp to browse the files captured in that snapshot. Incremental conversation captures contain the files emitted on that run. Earlier files remain in earlier snapshots.

The dashboard authenticates the browser and sends one bounded JSON request to a fixed helper per navigation. On the controller, [browse.py](browse.py) reads Backrest’s local configuration and uses restic to list or dump immutable snapshots. After dashboard sign-in, the controller opens the selected repository using the credential already configured for scheduled Backrest jobs. The browser requests plans, snapshots and file contents. Repository credentials stay on the controller. Serve this tab through the dashboard’s existing Google SSO and trusted proxy handoff. A reader can see backed-up configuration and conversation content from every configured repository.

Install the helper on the controller with access to its private Backrest config and repository transport. Configure the dashboard’s private `backup-browser-command.json` with an argument array for a pinned SSH invocation. Give its dedicated key a forced command such as `/usr/bin/python3 /opt/backup-browser/browse.py`, with forwarding, shell and PTY disabled. Keep repository passwords and cloud credentials on the controller. Deploy the helper and dashboard changes together. With no helper configured, the existing backup health cards remain available.

The browser displays UTF-8 text and PNG, JPEG, GIF and WebP images. It reads regular files and folders inside tar, gzip-, bzip2- and xz-compressed tar archives without extracting them into the filesystem. Text is read in 512 KiB pages. Raster previews support images up to 8 MiB. Tar inspection accepts up to 128 MiB stored and 512 MiB expanded. Other file types and symbolic links remain visible in their directory.


### Cumulative session folders

Set `session_layout.machine` on a collection source to its stable machine name.
The prepare hook materializes an ordinary-file tree at
`current/agent-sessions/<machine>/<agent>/<day>/`. Each date is the UTC day the transcript started, taken from the
provider’s creation metadata or a timestamped transcript root. BB uses the thread
creation time. A partial transcript, prompt history, or provider export with no
recoverable start stays in `unknown-start/` and remains browsable and searchable.
New start evidence moves the whole conversation and its revisions. Existing
capture-date and activity-date folders are corrected on the next prepare.
Collection and Drive backup both remain daily.

A single transcript starts as `<id>.<extension>`. An exact byte-prefix extension
replaces the single file in the new generation. On any other rewrite, the
session becomes `<id>/current/<member>` plus
`<id>/versions/<previous-sha256>/<member>`. Additional source files such as BB
attachments also require a folder. The capture catalog records the old and new
sizes and hashes on a rewrite. Source disappearance leaves captured files in
place. Content that was created and removed entirely between captures can be
unknown. Metadata-only rewrites may conservatively preserve an extra version.

The module ships path mappings for BB exports and common Codex, Claude Code,
Goose, Pi, Copilot and Spork files. Profiles may override `session_layout.rules`
with a list of `{agent, path, member?}` objects. Each path regex must fully match
a manifest-relative path and capture the stable session ID in group `id`.
The optional `member` group names an attachment. A `date` in a source path
is retained in provenance. Published folders require transcript start evidence.
Unmatched source artifacts continue to be preserved by the raw collector.

Prepare builds a private generation with hard links for unchanged data. The
success hook verifies the session catalog and file hashes in snapshot readback
before advancing the checkpoint. Enabling the layout on an existing incremental
profile starts with the files it emits. Populating earlier history requires
replaying retained observations for each source in order; a single fresh scan
cannot reproduce prior compacted revisions.

For a historical backfill, inventory the immutable snapshot IDs and scopes.
Use one ordered replay plan with a `snapshot`, timezone-qualified `time` and
`sources` for each observation. Each source supplies its `id`, `machine`,
`kind`, an absolute `manifest` filename and its pinned `sha256`. Put the
verified file bodies in `OBJECTS/<first-two-hash-digits>/<full-sha256>`.
Keep the reason for excluding a receipt, duplicate or derived index with the
inventory. Retain the original restic snapshots.

```sh
python3 backup/exporters/project_replay.py --plan plan.json --objects "$OBJECTS" --output "$PROJECTIONS"
python3 backup/exporters/replay_sessions.py --plan "$PROJECTIONS/plan.json" --objects "$OBJECTS" --output "$REPLAY"
```

The first command opens private copies of captured Goose and Codex databases
with their matching journals. The second writes ordinary files, a per-generation
catalog, and per-observation provenance with the disposition of each manifest
entry. It recognizes renamed provider streams from their native session header
and preserves individual CLI prompt-history and title records under their
recorded IDs. A prompt-only record can survive after the corresponding
transcript disappears. Preserve the replay plan and provenance alongside the
historical generation for audit. Repeating an unchanged plan verifies the
published tree. A changed historical input requires a fresh replay directory.

Set `session_layout_seed.generation` to the absolute immutable generation
directory and `session_layout_seed.catalog_sha256` to its independently
verified catalog digest. The first daily capture verifies and uses that tree.
Future captures continue from their committed checkpoints. Each capture also
writes `session-coverage.json` with source discovery, deferred inputs and
manifest paths that were captured outside the session tree.

Cumulative verification uses `verify_session_deltas` by default and requires `diff --json`,
recursive `ls --json` and selective file readback. The first generation gets
a full readback. Later runs check the whole file inventory and compare the
catalogs to restic’s snapshot difference. Only changed session files need
content readback. Local catalog verification still hashes the collection. Source
deltas keep their own manifest verification. Set `verify_session_deltas` to
false for a transport that permits full readback only.

Set `publish_session_files` on the collector to expose verified ordinary files
at `STAGING/verified-session-files/current/agent-sessions`. Configure that
absolute path as `CASS_SESSION_COLLECTION` in the trusted dashboard reader
and install ripgrep. The Backups tab links to the collection directly. Folder
search matches literal text in current and previous revisions, including
readable tool outputs. Binary attachments can be opened from their folder.

A native source may enroll a private list of `agent_profiles`. Each entry
specifies an `agent`, a home-relative `root` or root glob, and relative
`files` and `databases` glob lists. Every scan enrolls newly matching files
into the ordinary capture. Use recursive patterns such as `**/*.jsonl` for
project layouts with nested subagent transcripts. The inventory records
unreadable subdirectories alongside accessible matches. The collector uses
coordinated snapshots for matched SQLite
stores. The coverage receipt records each inspected root, counts and observable
access failures. Choose profile roots explicitly for protected stores. The BB
export reports provider counts for its server inventory, including providers
with no changed threads in that capture.

The freshness monitor reports an inaccessible enrolled root as incomplete.
A BB source can set `enrolled_provider_ids` to its inventory of known provider
IDs. A new provider or a missing provider inventory then raises an incomplete
coverage alert. The alert email contains the status category. Source names and
conversation data stay in the private archive.

For a Gas City source, list the account-relative TOML configuration files in
`gas_city_configs`. Daily discovery compares their `daemon.observe_paths` with
the directories inspected by `agent_profiles`. A new location appears in
the private manifest and raises an incomplete-coverage alert. Enroll its
transcript file patterns to start capturing from it.

### Scheduled CASS search

The optional [index publisher](exporters/index_session_tree.py) verifies the
collector's readback receipt, pins ordinary input files inside an index
generation and builds the native CASS mirrors. The fork's
`cass-native-backup import-session-text` adds readable projections, individual
prompt histories, title records, retained CLI streams and their prior versions
under their source machine and provider. For a session with no readable
projection it also indexes the available JSON, JSONL, Markdown or text files.
These entries retain the archive role so an unparsed stream or metadata record
cannot masquerade as a user or assistant message. The resulting `coverage.json` compares canonical CASS
rows with the source catalog and lists the IDs without an indexed row. Folder
search continues to scan all readable files, including tool output.

Install the [service](systemd/cass-session-index.service) and
[timer](systemd/cass-session-index.timer) on the index host. Give the service
account read access to the verified collection and an index volume sized for
two generations. In its private environment file set `VERIFIED_COLLECTION`
to the verified generation pointer, `CASS` and `CASS_NATIVE_BACKUP` to the
installed absolute binary paths, and `MIN_FREE_BYTES` to the measured build
headroom. The timer runs daily with catch-up. An identical catalog skips the
rebuild. Failed builds leave the previous published generation available.

Search the published generation with its archive provider names, including BB
and Pi. Each result includes an `archive_path` pointing at the exact retained
file. Native CASS hits also identify their search mirror in `source_path`.

```sh
python3 exporters/search_session_tree.py --published /var/lib/cass-session-index \
  --cass /usr/local/bin/cass --agent pi 'search terms'
```

Use `--machine` for a single source or omit both filters for the whole
collection. The catalog and native mirror map determine which files belong to
each machine and agent. A new index generation reuses the unchanged bytes of
the previous generation on the index volume.

A sole transcript stays flat even if its source name includes nested
directories. The collector upgrades those singletons on its next run. If only
file placement changes, the index publisher verifies every new path against the
catalog and reuses the existing search postings. Search results expose the
new ordinary-file path, including a corrected date folder.
A change in session membership, source identity,
digest or revision history still requires a new search generation.

For a layout-only update, `active-layout.json` records the newly verified
catalog and the catalog used to build the index. The original
`coverage.json` and indexed source paths remain available for audit.

### Runtime ownership

The dashboard route runs in the existing Rust service. It calls the configured
reader over the private command interface. TypeScript owns the browser. The
controller-side reader, source exporters and Backrest hooks use Python's
standard library alongside the deployed restic and ripgrep binaries. The
collector and index publisher run outside the registry process. CASS owns its
Rust import and search binaries. The controller and disposable Linux candidate
were checked on Python 3.13, and the Mac exporter was checked on Python 3.14.

Use `--literal` to search for exact text in canonical CASS messages and retained
text revisions. Ranked searches use CASS's native source filter when the
archive scope permits it. When a scoped ranked query returns no hits, the
archive client also checks the selected canonical messages for that literal
text. The JSON response identifies literal matches. Dashboard folder search
includes additional readable files outside the canonical message index.

### Producer coverage and retention

Merge the applicable keys from the [T3 source profile](profiles/t3-code.json),
[worker profile](profiles/worker-journal.json) and [native retention profile](profiles/native-retention.json)
into each private source configuration. A T3 source requires the active v2
projection schema. The exporter emits per-thread JSONL rows, including the
source payload fields, and preserves the raw native CLI files. The attachment
directory is captured as source evidence. An empty event table is possible on
an imported database.

The Pi worker launcher owns its private launch and event journals. The collector
reads them daily and compares every sequence and the SHA-256 of the exact stream
with the producer exit record. A missing exit record identifies an open or
interrupted run. A damaged sequence or unmatched seal also raises a coverage
warning. The collector keeps the available bytes in each case.

For an enrolled Claude Code or Codex profile, `retain_native.py --print-hooks`
generates the native hook definitions. Set `--agent`, repeat `--source-root`
for the allowed transcript directories and supply an absolute private `--spool`
ending in `native-retention`. Merge the generated handlers with existing hooks.
Use the normal provider review and trust process. The recorder retains each
observed transcript and preserves its previous contents across a non-prefix
change. The journal and version files remain on the source across missed uploads.
A client that omits hooks or deletes unobserved turns still has unknown coverage.

Configure `expected_source_ids` on the controller from the independent producer
inventory. The freshness checker alerts if an expected source disappears from
the verified receipt. The coverage report records each source measurement
and its UTC capture date. BB SQLite captures carry one ordered event digest per
thread. Cumulative verification reads unchanged as well as changed streams.

Set `producer_inventory` to a registry list command, producer and staging
capabilities, and explicit producer-to-source bindings. The controller checks
those bindings before running any source command. Mark separately owned trial
guests as staging. The coverage report records these inventory observations separately
and excludes them from capture totals and missing-source alerts.
A powered-off trial has an unknown transcript count. Unknown producers and
missing enrolled sources require reconciliation.

The T3 exporter matches message attachments by ID, checks the size and any
supplied SHA-256, and retains matching files alongside the thread. Missing
or ambiguous references remain visible as coverage gaps.

For native lifecycle retention, deploy `native_watermarks.py` beside
`session_files.py`. Set `native_retention_spool` to the enrolled spool's
relative path. An optional `native_retention_min_free_bytes` sets the
source's free-space alert threshold. Each verified manifest records journal
bytes, record counts and SHA-256. The next export checks the acknowledged prefix
and compares the spool's journals to the selected files. Missing or omitted
journals, rewritten prefixes, unfinished hooks and incomplete reads remain
visible to the freshness checker. The recorder syncs a start record before
reading the transcript and syncs a completion record afterward.

To audit BB/native overlap, run `bb_native_links.py --bb-db <database>
--catalog <session-catalog.json> --machine <machine> --provider claude-code
--provider codex --output <private-report.json>`. It reads provider IDs in a
consistent BB read transaction and reports native matches, prompt-only entries
and gaps. Keep the private identity report with the catalog digest and source
cutoff. A missing native match can still have a complete BB timeline.

### Indexed conversation search

The staged dashboard uses the stock Recoll file indexer, Xapian and Recoll's Python query API. Install the distribution's `recollcmd` and `python3-recoll` packages. Give the indexer a private Recoll configuration based on `backup/recoll/`. Set `topdirs` to the actual read-only input mount before creating the index. `indexStoreDocText = 0` applies when the index is created. The index contains sensitive terms, positions and file metadata. Restrict its storage and serve queries through the existing authenticated registry endpoint.

Use the receipt's full snapshot ID, capture root and SHA-256 to resolve files. The snapshot mount must expose a stable directory named for each full ID. Run `index_archive_receipts.py --help` for the verified cumulative-catalog adapter. It submits paths to `recollindex -i`, which handles tokenization, file changes and posting updates. Files with the same content digest can share an indexed path. The separate SQLite catalog contains only paths, checksums, sizes, timestamps and snapshot references. Keep the locator catalog and Recoll index together when rebuilding. For raw receipts, provide source profiles keyed by capture source ID and pin the reference session catalog by its receipt SHA-256. Mapping uses the machine, provider, session ID and member name. Historical content versions carry their own digest and exact snapshot location. A previously unseen session can use its own start metadata. The adapter reports unclassified inputs separately. Every admitted file must match its manifest digest. After collecting receipt locations, the adapter selects the latest retained text members, indexes missing ones with Recoll, switches search results to that set and removes superseded postings. It checks the physical index against the selected files. A thread deleted at its source remains searchable at its last retained version. Previous versions stay readable by snapshot and content pin. Binary attachments remain available by path.

For earlier captures that predate the verification marker, use `--history-plan` and `--history-sha256` with an independently verified inventory. Each snapshot entry supplies its full `snapshot`, `time` and `sources`. Each source supplies `machine`, `kind`, the absolute `manifest_member` inside that snapshot, and the verified manifest `sha256`. An optional `rules` list uses the collector's session layout syntax. Supply the same pinned reference catalog as for raw daily receipts.

The [search timer](systemd/agent-session-search.timer) checks hourly for completed receipts and catches up after downtime. It indexes daily captures on their own schedule. The [service](systemd/agent-session-search.service) reads `/etc/agent-session-search/index.env`. Set `SNAPSHOT_MOUNT` to the authorized reader's read-only mount with full snapshot IDs, `VERIFIED_MARKERS` to its atomically refreshed JSON output from `restic snapshots --json --tag archive-verified:agent-conversation-archive`, and `CAPTURE_ROOT` to the capture root inside each daily snapshot. Set `SOURCE_PROFILES`, `REFERENCE_CATALOG` and `REFERENCE_SHA256` for raw mapping. Install the Recoll configuration in the service state directory and set its `topdirs` to that mount. The index service needs read access to these inputs and write access to its own state directory. The dashboard reader continues to handle decryption.

For a populated index on a separate machine, the backup controller runs the
[delivery timer](systemd/agent-session-search-delivery.timer). Its [sender](search_receipt_feed.py)
reads the destination's applied markers before opening a capture. The
[receiver](receive_search_receipt.py) verifies the capture against its receipt,
publishes the latest searchable files, and records the marker and any unmapped
inputs. Use one delivery service for that index. Keep the prebuilt Xapian
database, locator, source profiles, and indexed absolute paths together when
migrating it.

The [remote dashboard reader](remote_search_reader.py) accepts the existing
browse API. Its adjacent private `routes.json` supplies two command argument
arrays. `index` performs conversation lookups. `files` opens the resulting
pinned snapshot member and serves other backup folders. Each command can use
its own restricted SSH identity. The project search skill discovers the
dashboard's SSO URL from the search service in the registry.

Configure the dashboard helper with `indexed_reader.py --database <locations> --recoll-config <confdir> -- <existing-authorized-reader-command>`. The helper queries Recoll, resolves a selected version against its receipt and uses the existing restic reader for each preview page. All other backup operations go to the existing reader. A staging-only selector allows qualification alongside the existing archive. The project skill is `agent-session-search`.
