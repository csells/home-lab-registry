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
