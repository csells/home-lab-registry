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

## Backup failure email

Two small programs cover every enabled Backrest plan.

- [backup_report.py](backup_report.py) runs on the backup controller. It reads
  the enabled plans and their results from Backrest and publishes each to its
  `drive-backup-PLAN` registry record. A plan is unhealthy when its last run
  failed or its last good backup is over 30 hours old. The `central-backup`
  record reports problems with the controller as a whole: an enabled plan
  without a registry record, or cleanup of old snapshots that has failed for
  more than two days.
- [backup_alert.py](backup_alert.py) runs on another machine and reads those
  records. It sends one email when a problem has lasted 20 minutes and one
  when it is over. Published results expire after 30 minutes, so a dead
  controller is reported as a single problem. So is an unreadable registry.

Give a new plan an active `drive-backup-PLAN` record with the `backup-health`
capability. List a plan that has its own alerts in `monitored_elsewhere`.

Backrest removes the history entry of a snapshot that its retention policy
has removed. Count past runs from the service journal instead.

`report.json` on the controller:

```json
{"backrest_url": "http://127.0.0.1:9898", "backrest_login": "LOGIN_JSON",
 "backrest_config": "BACKREST_CONFIG_JSON", "registry": "REGISTRY_JSON",
 "monitored_elsewhere": ["agent-conversation-archive"]}
```

`backup_report.py report.json --dry-run` prints the results without publishing.

`alert.json` on the other machine. `registry.curl` holds the registry URL, CA
and reader token as [curl options](https://curl.se/docs/manpage.html#-K).
`mail.json` holds `username` and `password`. Use an app password that can only
send. Do not tie it to an address that can change, since the alerts would then
stop silently. Make `alert.json` and the CA file readable to all, because the
service runs under a temporary account. Keep the two credentials readable
only by root.

```json
{"registry_command": ["/usr/bin/curl", "-q", "--fail", "--silent", "--max-time", "30",
                      "--config", "${CREDENTIALS_DIRECTORY}/registry"],
 "state": "${STATE_DIRECTORY}/state.json", "hold_minutes": 20, "link": "DASHBOARD_URL",
 "mail": {"credential": "${CREDENTIALS_DIRECTORY}/mail", "host": "SMTP_HOST", "recipient": "ADDRESS"}}
```

Install the matching [units](systemd) `lab-backup-report` and
`lab-backup-alert`. Both run every ten minutes.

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
Exported databases and their journals are omitted from the new capture. When switching a Goose source to folder export, verify the new receipt and its searchable members.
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

### Mac conversation discovery

Merge [the Mac overlay](profiles/mac-conversations.json) into the **existing**
private native policy. Preserve the legacy selectors, required directories and
Codex projection. Keep the separate unrestricted-by-thread BB SQLite exporter,
its attachment root, other source bindings and exclusions. Install the exporter
modules together, including `mac_conversations.py`, `session_tree.py`,
`goose_sessions.py` and `bb_event_ledger.py`. Keep the forced SSH commands
fixed. Set `required_coverage` to include `mac_conversations` on the controller's
native source. Use `coverage_role: bb` on the BB source and reconcile
`enrolled_provider_ids` against the independent provider inventory. Configure
the same source definitions for the freshness probe.

**Enroll before the first migration.** Keep this inventory private. Review the
known launchers, custom data roots, historical selectors and required profile
directories independently of the candidate scanner. Populate
`expected_mac.profiles` with relative producer roots, and `expected_mac.stores`
with each expected Goose database path relative to the home directory as key
and its numeric device and inode pair as value. On macOS use
`stat -f '%d %i' "$database"` on each separately identified regular store.
Use the underlying store once for aliases. The template cannot certify a
healthy scan with an empty enrollment. A database restore, inode change,
path move or retirement needs explicit reconciliation against retained history.

For BB, independently inventory the complete thread ID set and distinct
provider IDs in read-only SQLite. Set `require_thread_census` to true on the
controller source, populate `expected_threads` and `enrolled_provider_ids`
and keep those lists out of public configuration. New threads remain eligible.
Missing expected threads, unknown or absent providers, orphan events, prefix
changes and missing assets raise coverage warnings. BB itself prunes streamed
chunks, usage readings and progress notes, and trims diffs, environment values
and stored tool output. The prefix check therefore compares the presence and
order of every other event, and the full content of messages and reasoning. A
thread deleted from BB warns until it is listed under `reviewed` on the
controller's BB source, by exact `missing_threads`, `event_gaps` or
`missing_assets` entry. Its archived history is kept. Set `expected_source_ids`
separately on both controller and receiver. Recheck against the live inventory
immediately before any authorized migration.

Every invocation enumerates the [bounded layouts](exporters/mac_conversations.py).
These cover standard Goose data, XDG application and native profile roots,
per-profile CLI stores, editor chat files and BB workspace transcripts. A Goose
root contributes only `data/sessions/sessions.db` or `sessions/sessions.db`.
For a custom `GOOSE_PATH_ROOT` outside these patterns, enroll the literal
home-relative root in `goose_path_roots`. The SSH process cannot infer arbitrary
environment settings of other launchers. Keep protected stores, staging,
backups, temporary workspaces and secret directories outside enrollment.
The new rules never recurse through the home or follow links. A data alias to
a separately observed store counts once. Review any wider pre-existing glob
separately. The search for unknown stores skips credential, test, staging and
backup folders. Files inside a captured session folder are only withheld when
the name itself denotes a credential. `skipped` and `protected_files` name what
either rule left out, and `unmatched` names transcript files that no rule
selects. Inspect `excluded_selectors` for legacy policies crossing protected
boundaries. Review `blocked_selectors`, unreadable directories and unrecognized
formats. Old literal paths to private workspaces do not enroll future ones.

The Goose projection checks the copied database with its journals, compares
row counts and emits original message rows including visibility and compaction
metadata. It keeps embedded images, tool responses and selected session
metadata. It omits model configuration, recipes and the raw store. A standard
store retains its historical identity. Other stores prefix the native ID with
the SHA-256 of the source-relative database path and a dot. Moving a store
therefore needs reconciliation. Named CLI profiles also use stable namespace
prefixes. A file, attachment or image block may name a single regular file as
`attachments/<leaf>` relative to its own data directory. Paths in conversation
text are never opened. Unreferenced files, nested paths, unsupported references,
symlinks and protected names do not authorize collecting an attachment.
Unresolved links, unclassified streams, unfamiliar databases, unclaimed assets,
missing BB threads, vanished stores and changed message prefixes require
investigation. Visibility metadata changes alone preserve the Goose prefix.
An unresolved deferred path survives empty deltas until it is actually copied.
The BB exporter inventories thread and attachment ID pairs separately from
the file lookup. It reports dangling associations, missing rows and project
mismatches without opening a foreign project's attachment. Reconcile
`attachment_associations`, `association_count`, the verified asset hashes
and unresolved IDs in the private coverage report.

**Record what has been reviewed.** Put known harmless entries under `reviewed`
in the private native policy, by kind:

| Kinds | Entry |
| --- | --- |
| `issues`, `lost_members`, `missing`, `regressed`, `rewritten` | The exact text from the private report. No wildcards. |
| `protected_files`, `skipped`, `unclassified`, `unmatched` | A path, or a pattern that names at least one folder. |

Everything else keeps warning. A reviewed loss that returns and is lost again
stays reviewed, so remove its entry once the file is back. On the receiver,
`reviewed_members` accepts exact names per source, for producers without this
policy. `reviewed_legacy_unclassified` accepts a count per source for older
receipts that did not record names. A higher count warns again.

Each warning carries a mark, such as `#1a2b3c4d5e6f`, for every item behind it.
The monitor compares marks, so a new gap sends a new alert while an older one is
still open. Marks are digests and reveal no private path. Look the item up in
the private report.

Inspect the private manifest's `coverage`, `deferred` and `missing_attachments` alongside the
receiver's `unclassified` counts. Raw-only inputs can include databases and
auxiliary files. A conversation first imported from another directory matches
when its machine, session, file name and digest all agree. The receiver checks unchanged and changed members against
current browse pins, the library object links and primary search pins before
acknowledgement. An empty primary retains its browse pin and has no text to
index. Once populated it requires a matching search posting. An empty stream
cannot excuse a missing posting on another member.

When the native policy selects `.claude/history.jsonl`, install
`prompt_history.py` with the reader and the matching `session_tree.py` on
both sides. The first upgraded scan sends this aggregate again even if the
legacy digest matches. If the discovered file stays busy, other sources
can proceed. Its deferral and classification warning persist through
missing scans and retries until the bytes transfer and pass inspection.
A prior digest alone cannot supply a row census.
The producer checks every record for a UUID
`sessionId` and a string `display`. Inspect the receiver's `claude_history`
per source for the raw snapshot and SHA-256, projected rows, catalog skips,
invalid rows and withheld rows. The last raw pin survives empty deltas.
To retrieve the aggregate use the recorded snapshot and the original
source-relative path under the capture root. Verify its digest before use.

A richer catalog member for the same session suppresses the fallback
projection. A skip establishes an identity match only. The prompt can be
absent from search and the richer transcript. An all-skipped aggregate
requires raw snapshot recovery. A projected session also retains the
source under the library's `sources/<sha256>/history.jsonl`. An empty file,
malformed row or unsupported format remains unresolved even when other
rows project. If historical readback would include an invalid display
for the same identity, withhold that projection to avoid an unreproducible
pin. The Drive reader leaves Codex history and session index aggregates
unclassified. Their original bytes remain in the raw captures. Review
these gaps separately from Codex rollout and database projections.

The native census includes unchanged ordinary files from legacy selectors.
The receiver tracks new unclassified names privately by hash. Earlier
receipts can carry counts without recoverable path identities. Their
`legacy_unclassified` counts are included in the total and trigger a separate
migration warning. Per source the anonymous count is the larger of the
prior unresolved count and the prior total less distinct known path hashes.
It can overlap new observations. Neither a quiet
delta nor a replay can prove that an anonymous omission was resolved.
Reconcile the predecessor's raw manifests and published mappings, record
the disposition of each input privately and replay exact missing paths via
`replay_paths`. Retain the warning until a reviewed replacement checkpoint
establishes coverage. Preserve the prior checkpoint and its history.

Snapshots cannot recover rows destroyed before observation. For clients that
support lifecycle recording, retain or separately enroll the
[native hook policy](profiles/native-retention.json) as described below.
Set `native_retention` in required coverage when relying on these hooks.
A scan alone does not establish pre-compaction coverage. Require evidence
of recorder activity and continuity for each intended profile. Do not merge
independent profiles into a common recorder identity. Preserve all snapshots.

For an additive selector expansion on the same machine, change the native
scope and configure `additive_predecessor` on that source with the exact old
`scope` and `sha256` from the verified capture receipt. This reuses unchanged
file hashes across the transition. Namespaced streams replay on migration,
and the BB exporter resends threads without a prior event pin. Size this
catch-up explicitly. A missing pointer or pin mismatch stops the migration. Remove the predecessor after verifying the new checkpoint. Never
use this for changed source ownership or incompatible revision schemes.

Qualify with `python3 backup/qualify_mac_conversations.py` in a disposable
Debian lease with restic, recollcmd, python3-recoll and python3-xapian.
Extract the verified capture release's `backup/exporters` under `old/`
and the prior reader release's `backup` under `reader/`, both beside the
candidate `backup/` directory. Confirm file digests against the deployment.
The drill uses synthetic conversations and the actual predecessor, encrypted
snapshots, populated mappings, interruption, retry, pinned reads and rollback.
Use `--capacity` on disk-backed staging for a larger, compressible binary and
SQLite workload. Its sampled directory peaks omit unrelated consumers and
unlinked files. It does not exercise APFS, scheduled execution or Drive.
After an authorized rollout, verify a scheduled checkpoint, the source census,
delivery receipt, primary search hits, attachments and a previous pin.
For rollback, first suspend both the scheduled sender and receiver intake.
Drain in-flight transfers under the writer lock and preserve the pending
marker, newer receipts, objects, segments, repository markers and pointers.
Restore the saved exporter, controller, monitor, receiver, policies and
matched reader checkpoint together at the original paths. Use the last
compatible verified pointer. Verify pinned reads, search and the feed hold
before allowing a writer. A restored reader can have an older acknowledgement
set. Keep both entry points disabled until every later marker has a reviewed
replay or quarantine disposition. Never advance a time cursor to bypass
unresolved history. The guest drill removes both active configurations,
drains the writer, then exercises predecessor and candidate sender retries
against the hold. It does not operate a production timer.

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
prior generation plus incoming files during prepare, then the new generation
plus restored bytes during readback. The controller streams the tar directly
into unpublished scratch, drains it and requires a successful producer exit.
All streaming sources must emit plain tar with complete end records.
Configure positive `minimum_free_bytes` on controller, producer and receiver.
The Mac overlay and controller default to 1 GiB. Reserve space for the full
producer delta and database copies, and on the receiver for incoming files,
objects, new search segments and the earlier generation. Checks are estimates,
not quotas. Allow for filesystem overhead,
restic cache and SQLite journals. Verification can hard-link a private main
database into scratch for read-only access. Rollback journals or a separate
filesystem require space for a full database copy. Use an always-on Backrest instance and
plan-relative daily scheduling to run overdue backups after an outage
(`maxFrequencyDays: 1`, `clock: CLOCK_LAST_RUN_TIME`). A run
collects changes since the last committed capture regardless of their age.

Keep one writer. A held writer lock or upload handoff within
`upload_grace_seconds` (default 3600) identifies work in progress. The
monitor still checks the committed snapshot, its age and coverage, and the
configured delivery endpoint. Active work alone cannot clear an existing
incident. Missing protection, stale snapshots and delivery failures still
require attention. An expired upload
or unlocked working marker indicates interruption. The next prepare reclaims
owned scratch and an interrupted second rename before receiving new bytes.
Keep the error hook and use the matching alert probe. A lock held indefinitely
requires separate job timeout monitoring.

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

### Session-only Codex export (staging)

[Plan 0020](../specs/plans/0020-incremental-conversation-exports.md) uses the
existing incremental native exporter and receipt. In a private staging policy
replace `codex_projection_database` with the three enrolled source paths.
Substitute the actual numeric versions for `N` in this example.

```json
{
  "codex_sessions": {
    "history": ".codex/thread_history_N.sqlite",
    "state": ".codex/state_N.sqlite",
    "goals": ".codex/goals_N.sqlite"
  },
  "file_globs": [".codex/history.jsonl", ".codex/session_index.jsonl",
                 ".codex/sessions/**/rollout-*.jsonl", ".codex/archived_sessions/**/rollout-*.jsonl"]
}
```

Retain any additional profile selectors. The exporter refuses incomplete
default rollout and history enrollment. Configure the collector's private
`producer_inventory` with `all_machines` set to true and an unfiltered registry
list command. Bind each source to one active producer. Account for every
remaining machine with an explicit disposition. A missing or ambiguous
binding stops a session-only receipt.

The two history selectors split prompts
and session names by owner. Each conversation can have a transcript, structured
history, metadata, prompts and session index. Metadata includes project context,
title, timestamps, model provider, model, reasoning effort, parent links, goals
and attachment records. The exporter
does not follow external paths in attachments. A missing required store,
unassigned prompt or extra raw database selector fails the export.

Each database is read in its own SQLite snapshot. The last committed manifest
supplies the file pins and per-conversation fingerprints. Stable history file
and journal identities permit skipping the history read. A change to either
requires a local scan of the history rows, including edits with unchanged
timestamps. Only changed conversations are rendered and only changed members
are sent. Without delta transport, even an idle response includes the full inventory. SQLite stores
and journals stay on the producer. Use disk-backed `TMPDIR` with room for the
expanded first export. Retry from the last verified checkpoint after failure.

Native rollouts use ordered byte ranges under each session's `streams/`.
The exporter reuses the previous ranges when the verified file identity and
timestamps agree. On a change, it checks the old bytes before extending
the range list. A missing, edited or incomplete range requires resending from
that boundary. An append at a record boundary sends only the suffix. Measure
the full manifest and prefix reads separately from new payload bytes.

Set `session_delta: true` on an incremental native collector source only
when both ends have [session_delta.py](exporters/session_delta.py) and the
producer uses `codex_sessions` or `session_members`. The collector sends a compressed checkpoint.
The producer returns changed pins, removals from the inventory and updated
coverage. The collector validates the base and reconstructed manifest digests
before running normal payload checks. A dropped inventory entry never authorizes
deletion. Restore the previous collector setting to resume full manifest
transfers. The full checkpoint is still required in the request direction.

Install [turn_index.py](turn_index.py) with the writer. Both reader and writer
need SQLite with FTS5 and support for contentless delete, tested on 3.46.1.
Turn searches support words, quoted phrases, AND and `mime:*`. They return
matching response items with offsets relative to the pinned range. A phrase
must occur in one item. Session filters use current thread metadata. Turn
filters use only observed context from the same turn and stream. Use history
search separately for prior file pins. A full text hit can still be available
when no native turn context exists.

For Pi and Claude Code, an assistant posting includes visible text and
native tool names and arguments, including calls without a text block.
Session fields collect the distinct provider, model and effort values
observed in assistant messages. Use turn filters to match model and
effort together on a single message. A session can use several providers.
The reader checks the current pin before returning a message offset.

The private locator maps each retained session observation to its origin,
member, snapshot and pin. An entirely covered Codex library can resolve
ownership from this index. Mixed or incomplete evidence uses the original
ownership checks. Neither a successful preview nor a local exclusion proves
removal from encrypted storage. Keep the normal exact-list approval path.

Use a new scope for the switch. In a disposable VM, extract a complete
session-only export and its subsequent deltas to separate private directories
on one filesystem. Verify each with `session_files.py --verify`. Then run

```sh
python3 backup/qualify_codex_sessions.py --work "$NEW_REVIEW_DIRECTORY" \
  --machine "$MACHINE" --source "$FIRST_HOME" --source "$NEXT_HOME" \
  --source "$NEXT_HOME" "$INITIAL" "$DELTA" "$REPEAT"
```

Use one frozen source home per export. The independent check compares native
rows, aggregate files, rollout ranges and relationships against the received
members. Only session exports enter the reader. The final qualification needs
ten real conversations with terms split across metadata and messages.

### Mixed session exports in staging

Run [the census](exporters/session_census.py) on the enrolled producer with
`--machine "$MACHINE" --registry-client "$REGISTRY_CLIENT"`. The default
report omits paths and machine IDs. Keep `--private` output in protected
storage. A missing report leaves the machine unexamined. The census
checks known layouts. It cannot discover an arbitrary custom installation.

Use a fresh scope. Set `session_members` to true in the native selector
configuration and use the incremental collector with `session_delta`.
Use explicit mapped inputs, the Mac discovery rules or the Codex session
selector. Unassigned shared prompts, runtime database selectors and
colliding owner/member keys fail capture. The producer binds settled
ordinary files to their prior digest, device, inode, size, mtime and ctime.
It reads new writes within two seconds conservatively and rehashes on
every 24th pass. Shared logs and database projections have separate checks.
Use `replay_paths` for an explicit recheck. The cumulative checkpoint
remains private and can grow with inventory.

The live BB SQLite exporter accepts `--session-export` on an incremental
BB source. It uses a read-only transaction and checks ordered event ledgers.
It omits environment resolution values. Enable `bb_suffixes` only with a
collector that can read the previous immutable members. The receiver
reconstructs an append from a verified prefix and checks the resulting pin.
For an interior edit the receiver offers up to 4,096
[event blocks](exporters/bb_blocks.py) from previously acknowledged
histories of at least 1 MiB. Install this module on both ends. The sender
can refer only to increasing block positions in that thread's prior file.
The receiver checks the complete base, reconstructed file and event ledger.
Missing hints fall back to a complete changed member. Removal scrubs the
owner's hints from the checkpoint. Keep transcripts and tool content private.

Run `python3 -B -m unittest test_session_edits` from the guest's backup
directory with `SESSION_EDIT_REVIEW` set to the private combined library's
receiver root. This compares successive local event revisions in temporary
files. It reports encoded event bytes and metadata separately. It does
not measure SQLite reads, tar framing, permanent storage or indexing.
To test [copy-on-write](exporters/session_copy.py) publication, also
set `SESSION_EDIT_BTRFS` to a private scratch directory on the guest's
Btrfs volume outside either library. Run this separately from volume
snapshots. Check both pins after removing the transfer files. Extent
sharing depends on the filesystem and alignment. The receiver's
`stored_bytes` counts logical bytes in new files regardless of sharing.

Settled BB and Goose stores can reuse the last complete receipt. A store
change still requires comparing raw rows. Unchanged sessions can skip
rendering, subject to independent attachment checks. A settled Claude
prompt log can reuse its per-session pins. A missing pin, generation change
or periodic recheck forces inspection. Use the opt-in
[store tests](test_session_stores.py) only on an enrolled producer.
The collector checks new pins against the transfer and unchanged pins against
the last checkpoint. Missing prior assets force a complete changed thread
boundary. The receiver checks retained members before acknowledging coverage.

For the [mixed qualification](qualify_session_members.py) supply a private
directory containing `source/` with screened native files in their relative
layouts, including a shared Claude history with a final append, Goose
exports, Pi and Claude messages with assistant model evidence, and
`bb/` and `bb-idle/` from successive real BB exports. Use a new work
directory on the disposable guest. Keep application databases on the producer.

```sh
python3 backup/qualify_session_members.py --work "$WORK" --inputs "$INPUTS" --machine "$MACHINE"
MIXED_SESSION_REVIEW="$WORK" python3 -m unittest discover -s backup -p test_mixed_session_exports.py
```

The operator supports BB `--application`, `--lifecycle-owner-thread-id`,
`--owned-thread-id`, `--source-thread-id` and `--fork-thread-id`.
BB application IDs identify clients. Use recorded model provider fields
for inference providers. Pi and Claude Code message hits can carry a model
without a turn ID. A missing setting stays unknown.

Use `--started-from` and `--started-through` for inclusive UTC dates in
`YYYY-MM-DD` format. A date filter excludes sessions without a known day.
The local search operator accepts `--machine`, `--session-id`, `--model-provider`,
`--model`, `--effort`, `--agent-role`, `--project-id`, `--parent-thread-id` and
`--child-thread-id`. Provider folders use the existing `--provider` option.
Two to eight plain words separated by spaces or AND can match across files of
the same session. Phrases and advanced Recoll expressions retain file scope.
`--turn-model`, `--turn-effort` and `--turn-id` must describe one recorded
turn context. Text must match the same response item. The returned offset
locates it in the pinned rollout range. Use `--history` for file-level searches including
retained export revisions. Open results by their exact pin. The local operator
includes machine, provider folder, ID, start day and known `current_fields`
in each result's `session` object. These fields describe the current session
even when the matching text is historical. Turn filters require the current
index and return settings for the matching event separately.

Use `--conversations` or **One result per conversation** to group results
before paging. Each hit includes the best matching pin, match count and
source locations. A one-to-one BB provider claim requires a matching app
and native session on the same machine. Goose copies require the same
store-scoped ID, current metadata and nonempty stream, with identical
current and retained member pins across machines. Divergent records stay
separate. Grouping never authorizes removal. Check `limitations` for gaps
in the turn evidence before relying on an empty settings query.

### Private replacement review

Use a new lease, a dedicated query key and private directories on one
filesystem. Keep the seed offline from readers until it passes verification.
The source is the read-only published generation. The
[seed transport](session_seed.py) selects conversation members from its
manifest. It rejects common credential containers and database formats.
Conversation text can itself contain sensitive material. Obtain permission
before copying it. Keep manifests, requests, raw errors and policy private.

1. Stream `catalog` to `manifest.jsonl` in an empty seed directory. Run
   `request` there and pass the requested pins to `send` in the locked
   source generation. Decompress its Zstandard stream into `receive`.
   Repeat until `status` shows zero missing objects. Run `audit`.
2. From the seed directory run [the builder](prepare_session_archive.py)
   with `--work "$WORK" --workers 3`. It verifies text completeness in
   independent batches. Repeating the command verifies finished batches
   and builds missing ones. An optional `--metadata-only` pass can run
   after the catalog exists and transfer is complete.
3. Compare the source catalog again and obtain the current controller
   exclusion set through the registered route. Stop on a change. Repeat
   the builder with `--finish --exclusions "$PRIVATE_POLICY"`. This adopts
   the batches, checks exclusions and compares each browse head and
   retained revision with the source manifest.
4. Run [the search verifier](qualify_seed_search.py) with the work and
   seed directories. Compare receipts and policy again before granting
   the restricted [review user](review_session_seed.py) read access.
   Use the archive client's `--review` option with the registered record.
   Verify status, search, preview and a pinned read through that route.
   Leave gaps visible. Remove review access when the lease retires.

For an existing private receiver built before working directory, fork
or assistant tool indexing, freeze writers and run `python3 -B backup/session_context.py ROOT`
on its local receiver root. Use a verified object inventory. The command
holds the writer lock and populates only missing inputs in one transaction.
It also verifies and reindexes Pi and Claude Code message streams that
predate tool postings. This explicit upgrade keeps that work out of
unrelated removal requests. Repeat it and require zero `inspected` and
zero `message_streams`. Run the search verifier with
`ROOT/work ROOT/library` and exercise both clients. A comparison between
two generations requires the same metadata version on both sides.

Preserve the old source policy, receipt, reader and index until the mixed-provider cutover has
been verified. Existing encrypted history remains subject to its original
removal process.

### Combine a verified import and live receipts

1. Stop staging writers after their last successful receipt. Verify both
   inputs have the same controller exclusions. Keep their libraries and
   work directories intact. Record their checkpoints and the review route.
2. Give [the merger](merge_session_archive.py) a private JSON file naming
   `history` (work), `history_library`, `live` (contains `receiver.json`),
   `policy` (controller exclusions), and `machines` (live source ID to
   registered machine name). Set `prior_seed_snapshots` only for identified
   seed receipts in the live trial. Inspect the binding and overlapping
   native identities before merging. Use absolute paths on private storage.
3. Run `python3 -B merge_session_archive.py CONFIG TARGET` with a new target.
   Budget space for every distinct object, browse links, locator, postings,
   scratch and rollback. The default copies objects independently. Only
   on a disposable VM, `--share-rehearsal-objects` can exercise the full
   build on immutable linked inputs. The resulting directory refuses
   erasure and cannot become a permanent installation.
4. From `TARGET/library`, build using the private replacement procedure
   with `TARGET/work` and `TARGET/policy.json`. Keep both job logs private.
   Use a system service running as the staging account so SSH logout
   cannot interrupt adoption. Set the descriptor limit to at least 4096.
5. Run [the comparison](qualify_session_cutover.py) with `CONFIG TARGET`.
   Verify source multiplicity, original provenance, all pins, browse links,
   owner coverage and receiver checkpoints. Check actual turn changes,
   attachment text and historical-only matches with the search verifier.
   Repeat the controller and published catalog comparison. Stop on drift.
6. Use [the private query units](session_review_units.py) with separate
   writer and restricted login names and a new output directory. The forced
   SSH command runs `review_session_seed.py` with isolated Python. A
   `review-target` file alongside the candidate's `backup` directory
   selects `replacement`, `unified` or `independent`. The combined reader uses a private
   socket with only read-only candidate mounts. Verify both directions
   of an atomic pointer switch, a pinned read and denial of shell access.
   Install the generated `session-review-catalog.service` alongside the
   socket and template. The socket pulls in this service. Each query
   waits for its readiness signal. Its read-only connection keeps SQLite's WAL sidecars
   present between commits. Check that a query works after the writer
   exits, including when the guest starts with no sidecars. Keep the
   work and library mounts read-only in the query service.
7. Run scheduled receipts with the new bindings. Compare again with
   `--subsequent`. The frozen inventories must still match exactly.
   Additional publications need local attestations for the enrolled
   producer and machine. For a changed checkpoint the verifier recomputes
   its receipt digest and compares every delivered member and pin with
   the latest publication. Verify the previous reader
   and exclusions are still available. On failure suspend the staging
   schedule, inspect pending receipts, restore the previous reader and
   keep newer changes for replay. Never roll a reader back across a
   confirmed removal without first reconciling exclusions and verifying
   absence on that reader.

If a sender failed before a receipt, check the receiver first. Confirm
the failed upload is no longer running, has no pending publication and
did not advance the checkpoint. If the acknowledgement alone was lost,
preserve that publication for rollback before collecting again.
`python3 -B backup/exporters/fleet_sender.py CONFIG --resume-failed`
rechecks discovery and retries only sources without a receipt in the
last failed pass. The same configuration, registry inventory and fresh
successful peers are required. It cannot repair a returned receipt
with reported gaps. Check `--check-reachable` and `--check` separately.
The first permits only the named unknown producers and still compares
every enrolled profile fingerprint with the independent census.

If adoption stopped after creating `library/current` but before releasing
the import manifest, leave the reader and schedule on the previous target.
Diagnose the failure. Repeat the independent comparison against the frozen
inputs and run the merger with `--resume-verification`. This checks the
original manifest checksum, all browse choices, ownership and policy before
releasing only the import manifest. Never use it after further receipts.

### Verify a private producer interruption

Run [the relay test](test_session_relay.py) from the enrolled workstation
with `python3 -B -m unittest backup.test_session_relay`. Set
`SESSION_RELAY_SSH` to the executable for the dedicated pinned staging
SSH route. Use this only with permission to transfer live session exports.
The test uses the guest's `candidate/checks/backup` source, screened
`candidate/sample2` input and `candidate/unified` policy and source binding.
It creates a temporary guest library and sends only Goose session exports.
It cuts the first upload, drops the response after a completed second
upload and checks that retry preserves the published counts. It compares
the published message rows and metadata with the source. If the store
changes while comparing, repeat during a quiet period.

With explicit approval for live BB content, set `SESSION_ACTIVE_BB_REVIEW=1`
and run `python3 -B -m unittest backup.test_session_relay.RealRelay.test_busy_bb_upload`
in the current BB thread. Choose an active thread without external attachments.
The test uses the same SSH route and a separate temporary receiver. An
independent SQL query inside the exporter's read transaction checks the
ordered events against the published pin. Record both payload and framing.
The third request counts as idle only if the source stayed unchanged.

### Make an independent copy after live changes

Freeze the staged writers and confirm the original controller policy again.
When the combined library has received changes, copying the two original
inputs would miss those changes. Use the [materializer](materialize_session_archive.py)
with absolute paths to the combined receiver root, an absent private target
and the verified policy file. Keep both roots and the policy unchanged
until qualification finishes. Allow space for the objects, browse tree,
catalog, search index and work files on the destination filesystem.

1. Run `python3 -B materialize_session_archive.py SOURCE TARGET POLICY`.
   After an interrupted object transfer, append `--resume` to the same
   command. The tool checks the frozen inventory, source bindings and
   deposited bytes before continuing. Investigate a changed proof,
   ambiguous catalog or missing checkpoint before proceeding.
2. Rebuild from `TARGET/library` with the metadata and text passes from
   the private replacement procedure. Use `TARGET/policy.json` at adoption.
   Keep the review pointer on the previous target.
3. Run the same materializer command with `--verify`. It compares the
   observation, ownership, receipt, field, turn and search tables and
   rejects external object links. Also run
   `python3 -B qualify_session_cutover.py CONFIG TARGET --subsequent` to
   rehash every pin, compare against the two original inputs and check
   browse paths. Verify both query clients and the controller policy again.
4. For a private copy under `standalone/archive` beside the code directory,
   render the query units with `--independent`. These use a separate
   `session-independent.socket` and catalog service. Verify the mounted
   volume and service dependencies before using the `independent` reader
   selection. Keep writers stopped during reader rollback tests and
   compare exclusions before each switch.
5. After both private sockets and catalog services are active and the
   published policy still matches, run
   `python3 -B backup/switch_session_reader.py independent` from the guest
   candidate directory. The [switch](switch_session_reader.py) holds
   both catalog locks from inventory comparison through atomic replacement
   of the reader selection. It preserves the SSH account's access rule.
   Verify a pinned read, search and shell denial through the registered
   route. Repeat with `unified` and check the same pin. If a receipt or
   removal changed either library, reconcile both inventories and repeat
   qualification before retrying. Never force the selector past drift.

### Rehearse rollback after a private collection

Keep the sender schedule stopped throughout the rehearsal. Check the
registered lease, free space on the backing pool, both receiver files
and the controller exclusion set. Confirm that both catalogs match the
policy and that no removal, upload or publication is pending.

1. With the independent reader selected, render the [upload services](session_receiver_units.py)
   for its receiver file. Preserve the restricted logins and sockets.
   Verify the mount dependencies and the service's writable directory.
   Run one collection round. Recheck the source census and both the
   reachable and whole-fleet health reports.
2. Freeze uploads. Record the [registered reader evidence](qualify_session_reader.py)
   using `--review SERVICE independent --record PRIVATE_FILE` on the
   operator machine. Store the result outside the repository.
3. Run `python3 -B backup/replay_session_handoff.py` in the guest candidate
   directory. This updates only the offline combined reader. It checks
   the common observations, source bindings and exclusion sets, then
   replays verified changes through the normal publisher. The original
   checkpoint time survives replay. An unchanged repeat should report
   zero members and zero checkpoints. An interrupted replay requires
   the same receipts and policy on retry.
4. **Only the latest checkpoint per source is available.** If another
   round superseded a needed manifest, rebuild a separate rollback copy
   from the complete active inventory. Keep the current reader selected
   until every observation and exclusion is accounted for. A policy
   difference requires separate removal reconciliation.
5. Rerun the full content audit with `--subsequent`. Switch to `unified`
   and back to `independent` with the writers frozen. At each stop run
   the reader check with the selected target and `--compare PRIVATE_FILE`.
   It checks pinned bytes, rejection of a wrong pin, workspace filters,
   metadata, coverage and ordered inventory pages. The selector controls
   reads only. Verify the writer destination before resuming collection.

### Measure removal in a private snapshot

Run [the snapshot drill](qualify_session_snapshot.sh) only in the
disposable Linux guest, from its `candidate` directory. It expects the
independent archive under `standalone/archive` on the top-level Btrfs
volume and the frozen family selection catalog at `replacement/locations.db`.
Keep the original catalog closed for writes. Check available space for the
catalog compaction and any changed index segments.

1. Run `bash backup/qualify_session_snapshot.sh --preflight`. It creates
   a temporary snapshot, checks the private mount and network namespaces
   and releases the snapshot. Check that no drill subvolume remains.
2. With the writers stopped, verify the independent copy, search results
   and browser. The staging audit writes a line containing only `VERIFIED`
   to `standalone/audit.log` after all three checks succeed.
3. Identify the actual backing pool of the guest disk through the registered
   hypervisor route. Check the host's other commitments and the allocator
   reservation. On the operator machine, pipe the **single** matching
   `dmsetup status --target thin-pool` line through
   [the capacity check](session_snapshot_space.py) with `--measure`.
   Forward its JSON on stdin to `bash backup/qualify_session_snapshot.sh --run`
   in the guest. Use a pipeline with `pipefail` and forward stdin across
   any service wrapper. Keep host access on the operator machine.

   The check accepts a sample for one minute. It requires a writable pool
   with less than 90% metadata used and enough physical blocks to cover
   all available space on the snapshot volume plus 8 GiB for other writes.
   These margins are specific to this rehearsal. A sample reserves no space.
   Monitor the host pool throughout the run and verify both guest free space
   and host allocations after cleanup. Pause new work on low headroom.
4. The
   [measurement](qualify_session_removal.py) runs in a fresh writable
   snapshot mounted at the original absolute index paths. It checks the
   exact family preview, counts shared pins, observes unrelated objects
   during preview and removal and then tests the observer with a known read.
   After timing it compares the surviving catalog, links, exclusions and
   search inventory and rehashes every surviving object. Check the exit
   status, both aggregate reports and subvolume cleanup before accepting
   the timing. A disconnected launcher can leave a still-running unit.
   Check its status and verify snapshot ownership before cleanup.

The 300-second budget covers confirmed removal through verification and
receipt. It excludes preview and the independent rehash of survivors.
For a seeded, segmented library the writer can
inventory file URLs directly through the Python Xapian binding during
pruning. Missing bindings or unsupported layouts use Recoll. A single
sealed Glass index can be cloned into private scratch on a filesystem
with reflinks. Budget for compaction if the clone is unavailable. Each
replacement passes `xapian-check` and a Recoll inventory comparison.
Before issuing a receipt the writer compares the entire published
location set with a fresh Recoll query.

This exercise covers the independent library. Source applications,
other replicas, offline clients and the encrypted repository require
separate verification.

### Legacy Codex projection folders

Use a verified native capture that includes the Codex thread-history database
and its journal. The exporter reads a private copy and writes a new directory
containing one folder per conversation. Each folder has a readable
`transcript.md` and a `projection.jsonl` with the exact SQLite row values for
thread turns, items, realtime items and projection state. JSONL uses base64
for SQLite BLOB values. The manifest records file digests and source row
counts. The receipt importer indexes verified native rollouts. Keep them and the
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

The project [agent-home-lab-search skill](../.bb/skills/agent-home-lab-search/SKILL.md) defaults to the [permanent local archive](#local-archive). Check its snapshot coverage with `status`. The registry dashboard and explicit `--production` route search the production archive. The [indexed search procedure](#indexed-conversation-search) covers daily updates and encrypted readback.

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
absolute path as `ARCHIVE_SESSION_COLLECTION` in the trusted ordinary-file dashboard reader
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

### Runtime ownership

The dashboard route runs in the existing Rust service. It calls the configured
reader over the private command interface. TypeScript owns the browser. The
controller-side reader, source exporters and Backrest hooks use Python's
standard library alongside the deployed restic and ripgrep binaries. The
collector and index publisher run outside the registry process. Recoll and
Xapian maintain the session index. The dashboard and project skill use its
locator to retrieve the selected version through the authorized restic reader.

For upgrades of the ordinary-file reader, move the existing collection path
from `CASS_SESSION_COLLECTION` to `ARCHIVE_SESSION_COLLECTION` before replacing
the reader. The indexed production reader uses its locator database.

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

At each session start the recorder also writes the BB thread and the parent
Codex or Claude session that the new process inherited. It copies only
those identifiers and never the rest of the environment. For Claude it appends
`AGENT_ARCHIVE_SESSION` to the session's shell environment, because a nested
Claude replaces the ID it inherited. Other agents have no launch record.

[session_links.py](exporters/session_links.py) reads these records, BB's thread
links and the parents that Codex, Claude, Pi and Goose write themselves:

```sh
python3 backup/exporters/session_links.py CAPTURE_FOLDER...
python3 backup/exporters/session_links.py CAPTURE_FOLDER... --under bb:THREAD_ID
```

Each link names its evidence. `started-by` and `ran-in` make a session part of
another, while `copied-from` and `resumed-by` do not. The command exits with
status 1 and lists `unreadable` paths when it could not read everything. A BB
thread captured by an older exporter has no parent field, which means unknown.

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

Conversation search on the production and staged dashboards uses the stock Recoll file indexer, Xapian and Recoll's Python query API. Install the distribution's `recollcmd` and `python3-recoll` packages. Give the indexer a private Recoll configuration based on `backup/recoll/`. Set `topdirs` to the actual read-only input mount before creating the index. `indexStoreDocText = 0` applies when the index is created. The index contains sensitive terms, positions and file metadata. Restrict its storage and serve queries through the existing authenticated registry endpoint.

Use the receipt's full snapshot ID, capture root and SHA-256 to resolve files. The snapshot mount must expose a stable directory named for each full ID. Run `index_archive_receipts.py --help` for the verified cumulative-catalog adapter. It submits paths to `recollindex -i`, which handles tokenization, file changes and posting updates. Files with the same content digest can share an indexed path. The separate SQLite catalog contains only paths, checksums, sizes, timestamps and snapshot references. Keep the locator catalog and Recoll index together when rebuilding. For raw receipts, provide source profiles keyed by capture source ID and pin the reference session catalog by its receipt SHA-256. Mapping uses the machine, provider, session ID and member name. Historical content versions carry their own digest and exact snapshot location. A previously unseen session can use its own start metadata. The adapter reports unclassified inputs separately. Every admitted file must match its manifest digest. After collecting receipt locations, the adapter selects the latest retained text members, indexes missing ones with Recoll, switches search results to that set and removes superseded postings. It checks the physical index against the selected files. A thread deleted at its source remains searchable at its last retained version. Previous versions stay readable by snapshot and content pin. Binary attachments remain available by path.

For earlier captures that predate the verification marker, use `--history-plan` and `--history-sha256` with an independently verified inventory. Each snapshot entry supplies its full `snapshot`, `time` and `sources`. Each source supplies `machine`, `kind`, the absolute `manifest_member` inside that snapshot, and the verified manifest `sha256`. An optional `rules` list uses the collector's session layout syntax. Supply the same pinned reference catalog as for raw daily receipts.

The [mount-based timer](systemd/agent-session-search.timer) is an
alternative for a standalone receipt import. Keep it disabled on a
Drive receiver. Run only one delivery writer per index.

For a populated index on a separate machine, the backup controller runs the
[delivery timer](systemd/agent-session-search-delivery.timer). Its [sender](search_receipt_feed.py)
reads the destination's applied markers before opening a capture. The
[receiver](receive_search_receipt.py) verifies the capture against its receipt,
publishes the latest searchable files, and records the marker and any unmapped
inputs. Use one delivery service for that index. Keep the prebuilt Xapian
database, locator, source profiles, and indexed absolute paths together when
migrating it. Update the receiver, receipt adapter, latest-member selector,
locator, prompt-history module, browse module and session-tree mapper from the
same revision. The isolated controller-side browse script must support prompt
projection before publishing prompt-only entries. At backfill time, compare
the proposed latest paths and digests with the live selection. A newly
discovered supplemental member can share a session with its native transcript.

The [remote dashboard reader](remote_search_reader.py) accepts the existing
browse API. Its adjacent private `routes.json` supplies three commands.
`index` performs conversation lookups. `local_archive` serves previews
and verified file reads. `files` handles other backup folders and the
historical snapshot browser. The previous two-command configuration
resolves pins through the encrypted reader and remains a rollback path.
Restore the matching index and file routes together.

### Local archive

The [local archive](../specs/plans/0013-local-agent-archive.md) entered
production on December 14 UTC. Its `search_members` function indexes
primary provider streams and falls back to a surviving projection, rendered transcript or prompt history when
necessary. Inventory and folder browsing include all retained files. Follow
the returned `file` with ordinary tools in `exec`. Keep the logical path
and SHA-256 pin for citations or exact reads across updates. Search
preserves Recoll's order, including across pages. Aliases sharing a posting
are ordered by path. Directory listings keep their alphabetical order.

Local search includes a `providers` map of matching file counts across
the entire requested path before paging. Use `search QUERY --provider NAME`
to page just that provider across machines in the same relevance order.
The map stays unchanged and `total` counts only the selected provider.
Use the exact folder name from the map. The client can shorten a page
with `--limit N`. Continue with `--offset` set to the returned
`next_offset` until it is null. Compare indexed coverage with
`inventory --summary` and inspect the underlying requests before counting
conversations. The dashboard route supports path scoping. Use the default operator for provider filtering.

Before changing selection, save a consistent copy of the locator, index
configuration, Xapian database and receipt state with the writer stopped
or locked. Compare the proposed paths and pins with `search_files`. Apply the next verified receipt on the populated review copy.
This reuses unchanged postings and prunes excluded locations. Allow time
for deletion on a large index. Compare search totals only for identical
selection rules. Verify with `python3 qualify_search_order.py CONFIG TERM1 TERM2`
using real terms with multiple pages and non-alphabetical results. Run
`python3 backup/qualify_archive_client.py` on the operator Mac afterwards.

Keep this tree on a private Linux filesystem with hard links and Python 3.11
or later. The writer owns a private work directory and a separate library on
the same volume. Give the library a setgid reader group and mode 2750.
Only authorized readers may traverse it. Production installs
[`archive_operator.py`](archive_operator.py) at
`~/.config/home-lab/agent-archive/operator` with a private `operator.json`
containing `destination`, `identity`, `known_hosts` and `query_user`.
Register the operator SHA-256 with `local_archive.protocol` set to 1 and
`dashboard_local` true only after checking the dashboard against the
same pins. The explicit `--production` client option uses that dashboard.

Without a permanent route, the project skill
discovers the single active `agent-session-archive-staging` service. Its
private resources provide `lease_expiry`, `review_protocol` (1), a
`review_command` under the enrolled operator's private thread storage,
and `review_command_sha256`. The command supports status, search, list,
preview, verified read, citation lookup and read-only exec. The client
checks the lease and command before dispatch. Search and citation results
identify which pins are available on the production dashboard. Keep exporter credentials, the
locator, Recoll files and unfinished captures private to their respective
services. Use a separate scratch directory for analysis.

#### Remove a session permanently

Installed in production since December 28, 2026. No session has been removed
there yet. Status, evidence and open work are in
[plan 0018](../specs/plans/0018-session-lineage-and-guided-removal.md).

An agent investigates and proposes a list, the owner approves that exact list,
and fixed code deletes it. Agents follow the
[removal procedure](../.bb/skills/agent-home-lab-search/references/removing-a-session.md)
in the search skill. Four programs do the work:

| Program | Runs on | Does |
| --- | --- | --- |
| [removal_case.py](removal_case.py) | Operator Mac | Keeps the case, searches, writes the review, checks the approval and runs every step |
| [purge_sources.py](purge_sources.py) and [removal_files.py](removal_files.py) | Operator Mac, or another machine over SSH | Delete listed provider sessions and listed files |
| [thread_purge.py](thread_purge.py) | Archive writer | Removes listed sessions from the library and its index |
| [purge_history.py](purge_history.py) and [older_backups.py](older_backups.py) | Backup controller | Rewrite the encrypted backups that hold them, in the current layout or an earlier one |

**What decides ownership.** The list names sessions as `AGENT:ID`. Recorded links
([session_links.py](exporters/session_links.py)) and the archive add everything
they know belongs with them. If the request leaves one out, the writer answers
`incomplete` and names it. Nothing is added silently. The shared rules in
[purge_filter.py](exporters/purge_filter.py) then decide each file:

* A file belongs to a listed session if its path or its own header carries that
  ID, or if it is listed by exact path and hash. A file whose IDs disagree stays
  and is reported.
* A fork is a separate conversation and stays. So does a session that quotes
  this one.
* Shared Codex databases and prompt histories lose only the listed rows. All
  other rows are compared before and after. A database with an unfamiliar
  column holding a listed ID is left whole and reported.
* If the archive would lose the fullest copy of a session that stays, the review
  says so under `only_copies`.

##### Install

* **Writer.** Install `thread_purge.py` with the receiver and its Python imports
  in the root-owned bundle. Give the archive writer a dedicated SSH key
  restricted to `restrict,command="/usr/bin/python3 -B /opt/agent-conversation-archive/thread_purge.py"`.
  It accepts the verb `purge` and reads `/etc/agent-conversation-archive/receiver.json`.
* **Controller.** Give the backup controller a second forced key for
  `/usr/bin/python3 -B /opt/agent-conversation-archive/purge_history.py` with
  the same restrictions. Install [purge_scan.py](purge_scan.py) alongside it and
  enable [the timer](systemd/agent-history-purge.timer) with
  [its service](systemd/agent-history-purge.service). Only the local worker can
  drain the queue. Keep one controller per repository. During an upgrade,
  preserve the existing delivery and prepare lock files. If a synchronous job
  is still running, leave its release in place and gate the worker on the
  existing locks. Verify the old result before resuming its case.
* **Operator Mac.** Install the updated [operator](archive_operator.py) and
  attest its digest in the registry. Beside it, in private mode 0600 files, put
  `operator.purge.json` and `operator.history.json`, each with `destination`,
  `identity` and `known_hosts`, and `operator.removal.json`:

| Key in `operator.removal.json` | Meaning |
| --- | --- |
| `program` | Absolute path of `removal_case.py` in a trusted checkout |
| `rules` | The collector's private selectors for this Mac |
| `machine` | This Mac's name in the archive |
| `machines` | Other machines by name, each with the `ssh` command that reaches it |
| `archive_replicas` | Map each additional managed library to an object with an absolute installed `operator` path and an explicit `encrypted` boolean. A bare path denotes a standalone library without encrypted history. |
| `other_copies` | Retained copies that no command reaches. The agent must account for each |
| `review_only` | `true` on staging, which reads live sessions. Prepares a removal and refuses to apply one |
| `cases` | Folder for case files. Default `~/.local/share/agent-archive/removals` |

A staging installation uses the same names starting with `review`. Keep the
reader, delivery, purge and history identities separate.

Every configured replica needs a complete preview for the same sessions.
Manual file selections require separate investigation and block this path.
The owner review binds each preview digest and the configured replica
route. It lists retained shared objects by count. A replica missing after
approval stays open until the matching receipt arrives. The candidate
rejects a changed operator path even when a replica name is reused.
Reviews with replicas that predate route binding cannot be resumed by
this version. Keep existing cases on their installed release.
Use a pinned purge route for each library and a dedicated history route for
each encrypted repository. A library receipt must match its approved digest.
An encrypted replica also needs a successful history check with no blockers.
Offline replicas remain pending across retries. Enumerate all managed copies
before review. An unconfigured repository cannot be verified by this check.

The controller reads a private `/etc/agent-conversation-archive/history.json`:

* Use the checkpoint job's `reader_command` and locking `restic_command`.
  Pin `repository_id` to the full ID from `restic cat config`. Keep the
  controller wrapper's credentials private and pass through
  `RCLONE_DRIVE_USE_TRASH=false` for repository erasure.
* Use the delivery job's `receiver` argv, which must answer `status`, and its
  absolute `delivery_lock`. Point `capture_root` at the collector's absolute
  `current` folder and `scratch` at private disk space for one copy of the
  largest backup and 1 GiB more. An older backup that does not fit is `blocked`. Use absolute paths for commands and credentials.
* Install the exporters folder with the collector. Set `purge_policy` in both
  configurations to the same private file outside the capture tree. Initialize
  it once with an empty JSON array. Include it in controller configuration
  recovery together with the adjacent private `history-queue.json`. Keep both
  when restoring. The queue contains hashed approvals and results. The adjacent
  `history-index` directory is disposable. Keep all three outside the repository.
* Install [purge_receipt.py](exporters/purge_receipt.py) in the exporters
  package for delivery, freshness checks and the worker. Update delivery and
  freshness checks before enabling replacement of the committed capture.
  Keep the collector's private `committed-snapshot` pointer and its matching
  `purge-delivery-<snapshot>` file together during controller recovery. Reserve
  space beside `current` for one restored capture and database verification.
  The staging filesystem must support Linux directory exchange.
* Set `index_checkpoints` to true in the scheduled checkpoint configuration and
  supply the same `repository_id`, `capture_root`, `scratch` and `purge_policy`.
  This indexes the verified locator during readback. Reserve scratch for the
  locator database and private space for the index.
* `search_older_layouts` reads every byte of each older snapshot for the IDs.
  Without it those that do not name the session in a path are reported as
  `not searched`.

##### How the archive steps behave

`purge` takes one JSON request on stdin: `root`, `sessions`, `kept`,
`observations` (exact path, member and hash of a file listed on judgment) and
`apply`, which is null for a preview or the preview's digest. States are
`preview`, `incomplete`, `absent`, `pending`, `purged` and `already_purged`.

The writer checks the digest under the delivery lock, finishes any interrupted
index exchange, removes the exact observations, republishes the library and
drops objects nothing refers to. Keep enough space for index consolidation on
both volumes. After an interruption repeat the same request before maintenance,
delivery or checkpoint export. The locator keeps hashed exclusions, which travel
in later checkpoints, so a late or replayed receipt cannot restore the session.
For recovery use a checkpoint containing every purge.

The controller checks the completed library purge, installs exclusions and
durably queues the approved digest. The Mac can then return `queued`. Each
case has its own lock. Applications still serialize across cases. The worker
rechecks each digest and coalesces the pending scopes into a single pass.
Repeated requests return the saved status. A combined job reports any
unresolved backup against all its cases. The staged worker rechecks each partial case separately on later timer runs
with bounded retry delays. Check the installed version before relying on this behavior.

The worker checks the committed capture first. Once the search library has
received that capture, the worker can replace it in the same pass as older
captures. It reports `awaiting_delivery` if the receiver has yet to acknowledge
the receipt. A legacy layout that cannot serve as a replacement incremental
checkpoint still needs a new capture (`awaiting_clean_capture`). The timer
resumes queued work after a restart. The worker holds neither delivery nor prepare
locks during discovery. It takes both before rewriting and checks the committed
capture, pending upload, inventory, exclusions, delivery receipts and checkpoint
generation. A changed plan returns `retry` and the next pass starts from the
new state. A worker error leaves the queue pending. Inspect the service result
and private journal before diagnosing a quiet job.

The private index is keyed by repository, capture root, classifier version and
immutable snapshot ID. It stores digests of paths, file sizes and answers to
hashed ownership queries. Only identical answers allow reuse. Operations
that enumerate the policy require the same whole policy. A missing or corrupt
entry requires a fresh scan. Snapshot age alone never proves absence.
For a new ownership predicate or layout, bump the index version.

Each affected capture
is restored, filtered, saved, read back in full and compared. Before any snapshot is
forgotten, every file that could be recovered before must still resolve in the
snapshots that will remain. Otherwise the command stops with nothing forgotten.

For the current raw capture the worker also checks the local tree against
the original or its exact replacement, runs the collector's verification
tools and preserves the capture time to the second. It records which receipt
the library already applied, exchanges the local directories and atomically
updates the incremental checkpoint before retiring the original. A crash on
either side of that update leaves a usable encrypted checkpoint. The receiver
keeps its original delivery ID. Rewriting a capture neither republishes
observations nor resets the freshness clock.

Backups from before the current capture layout go through the same steps. Their
files sit under other folders, so the code does not rely on a list of layouts. For
each file it applies the first rule that fits:

1. The library already decided about these exact bytes at this path. Its answer
   stands.
2. A manifest or session catalog lists the file. It is filtered as in a current
   capture, and the manifest, catalog and receipt are rewritten to match.
3. The file is a shared prompt history or Codex database. Only the listed rows go.
4. Its path or its own records name exactly one owner. It goes if that owner is
   listed. Files in the folder BB keeps for a listed thread go too, except a
   transcript of another session that the library does not have.
5. Nobody owns it, but it is a list or report with separate entries. Entries that
   name a listed session go.

A file that names a listed session and fits none of these stays, and the backup
is `blocked`. So is an older BB database, a compressed file that cannot be read
and a damaged manifest. A replacement must keep every file the library still
lists for that backup.

Three older kinds are derived from other data and are deleted, not rewritten: an
index checkpoint without a generation, a full archive export and an early search
index. The first two go only if the library still has every other file they
list, the last only if every backup it was built from is still present.

`purged` means every snapshot was examined and nothing is left to settle.
`partial` lists what is `blocked` and why. `older_replaced` counts rewritten older
backups and `older_files_removed` the files taken out of them. Record the returned checkpoint ID in the private recovery inventory.

##### On the Mac

Codex sessions go through `codex delete` and BB threads through
`bb thread delete`. `codex delete` leaves reviewers, generated images and the
deleted text in unused database space, so the tool handles the first two and
then rewrites those databases when no program has them open. BB keeps its own
database open, so deleted text can remain there until BB reuses the space.

`search` skips files last changed before the oldest listed session began. Any
write moves a file's change time, and a program cannot set it back.

The approval check looks in BB for a message the owner sent. It stops a mistaken
agent and instructions hidden in a transcript. It does not stop a program that
sets out to misuse this account, because such a program could delete the files
or edit BB's records directly.

##### Test

`test_removal_case`, `test_purge_ownership`, `test_purge_sources` and the
exporter tests need no real data. Neither does `test_older_backups`. [qualify_thread_purge.py](qualify_thread_purge.py)
runs the archive steps on real archived threads in private repositories on a
disposable guest. Its parts are independent and take up to five minutes each.
`test_thread_purge` exercises an offline receiver subset, set with
`PURGE_REVIEW_ROOT` and `PURGE_REVIEW_SESSIONS` (space-separated `AGENT:ID`), and
a raw capture, set with `PURGE_REVIEW_CAPTURE` and `PURGE_REVIEW_POLICY`.

#### Drive-backed delivery and reconstruction

Keep the central daily Backrest plan, its producer credentials, the encrypted
Drive snapshots, the freshness monitor and the existing delivery timer.
Only one receiver writes each index. The local tree contains verified mapped
files and original prompt aggregates. Unmapped source inputs stay in the
original snapshots. Preserve these snapshots and the derived index
checkpoint together. The checkpoint alone contains no native file library.

1. Start with an empty private recovery directory on the destination.
   Provision `ROOT/library` with the reader group and mode 2750. Keep
   `ROOT/work` private to the writer. Use the same filesystem for both.
   Install the complete Python bundle and Recoll/Xapian dependencies.
   Look up the snapshot and generation together in the permanent search
   service's verified checkpoint record. Preserve the legacy snapshot
   and its separate digest for rollback.
2. Run the following from the controller with shell pipe failure propagation.
   `writer` represents the pinned administrative SSH command on this trusted
   offline destination. Run the commands with private output and temporary
   directory permissions. The operator controls the restore plan. Never
   accept arbitrary member lists from untrusted clients. Keep the repository
   credentials on the controller. Choose a disk-backed scratch directory
   with enough space for a batch and normal jobs.

   Use the generation containing the repaired locator. Allow room for
   the full uncompressed checkpoint unless you have measured compression
   on this filesystem. Limit recovery to one disk-backed stream
   at a time on a memory-constrained controller and budget the recovery
   process separately from production jobs.

   ```sh
   set -euo pipefail
   umask 077
   RESTIC_WRAPPER dump "$snapshot" /agent-session-search-checkpoint.tar |
     writer python3 -B restore_drive.py checkpoint ROOT --generation "$generation"
   writer python3 -B restore_drive.py plan ROOT |
     python3 -B restore_drive.py fetch --scratch-directory /var/tmp --scratch-bytes "$budget" |
     writer python3 -B restore_drive.py ingest ROOT
   writer python3 -B restore_drive.py publish ROOT --compact
   writer python3 -B restore_drive.py audit ROOT
   ```

   For legacy rollback only, replace `--generation "$generation"` with
   `--sha256 "$digest"` and run
   `writer python3 -B restore_drive.py mappings ROOT --sha256 "$repair_digest" < "$repair_manifest"`
   before `plan`. The original export predates 88 historical mappings.
   Verify both digests against trusted inventory.

   For a split installation, run `checkpoint` with the empty index
   volume as its target. Before `plan`, create a private `ROOT/work`
   on the data volume. Move every restored entry except `config` into
   it and verify the transferred files. Bind the restored `config` at
   `ROOT/work/config` and verify both UUIDs. Keep that mount through
   publication and normal operation. An empty mount point must never
   substitute for the index. Keep the recovery tree offline until the
   audit passes.

   The December 13 index is fragmented. Allow space for a second copy
   during `--compact`. Skipping that step on the tested 56 GiB volume
   left too little free space for automatic consolidation. Omit it for
   an already packed base. It preserves document IDs.

   The [recovery command](restore_drive.py) verifies the locator, deduplicates
   by content digest and reconstructs prompt slices from their original
   aggregates. A failed transfer can resume at `plan`. Each complete object
   is verified before linking. Publication checks Xapian, reopens Recoll
   with the local mount setting and verifies the full library. Preserve
   absolute URLs inside existing postings. No recursive index scan is needed.
   For a checkpoint that predates the local library, publication takes
   the latest acknowledged receipt from the restored locator and reapplies
   main-stream selection. Quiet delivery retries this step if interrupted.
   Before enabling catch-up, compare the audit's observation counts,
   history and searchable path and digest pairs with the trusted report
   for the same cut. The audit verifies every object, link and required
   native stream. Keep reports in private storage.
   Watch memory and disk consumption on the controller and recovery host.
   Run one restore stream at a time on small controllers.

3. Run `ARCHIVE_REVIEW_ROOT=LIBRARY python3 -m unittest test_local_archive`
   from this directory as the read-only account. The suite reads and hashes
   every unique file. Use `current/agent-sessions` for the most recently
   observed version of each path, `current/history/<sha256>` for other
   versions and `current/sources` for original prompt aggregates.
   `current/manifest.jsonl` records each observation, including the source
   member, capture ID, timestamp and digest. Paths can alias one session.
4. Add the optional `local_archive` command array to the private reader
   routes. Run `python3 local_archive.py LIBRARY serve` under the reader
   account through the restricted operator route. Search and directory
   listings still use `index`. Conversation previews and pinned downloads
   use local files exclusively. Other backup folders continue to use
   `files`. Keep the dashboard's authentication and the client's final
   digest check. Test both incorrect pins and missing bytes.
5. Configure the [receiver](receive_search_receipt.py) with absolute
   `work`, `library` and `capture_root`, the trusted `reference_sha256`,
   `expected_source_ids` and a measured `minimum_free_bytes`. Use the
   directory restored above. Check the source profiles against enrollment.
   If the index has its own filesystem, relocate all of `work/config`
   together while offline. Verify the copy and mount it at that path.
   Set `separate_index` to true. Pin `work_uuid` and `index_uuid` to the
   expected filesystem UUIDs, independently verified against the volume
   records. Check each with `findmnt -no UUID -T PATH`. Configure boot
   mounts by UUID and order the index mount after the data mount.
   Require both mounts before starting the service. Test a missing
   mount while offline and confirm status and maintenance fail without
   populating the underlying directories. Remount and repeat the audit. Check
   the reserve on each volume. Keep `work/mount` and `library/objects`
   on one filesystem so replacement segments can reuse immutable files.
   Restrict its SSH key to this program. It accepts only `status`,
   `receive`, `maintain` and `health`. Keep that key distinct from the
   recovery administrator and the read-only operator.
6. Enable `local_library` in the existing [delivery configuration](search_receipt_feed.py).
   Preserve the verified import boundary in `after`, the existing capture root
   and applied marker IDs. The sender checks for missed receipts on each
   run. The receiver adds native files and their historical links, publishes
   the index and acknowledges the receipt last. After catch-up the sender
   calls maintenance even on quiet runs. The writer reclaims only retired
   managed directories when it can lock out readers. Update the read and
   exec programs together before enabling reclamation.
7. Add `--delivery DELIVERY_CONFIG` to the existing controller alert command.
   Set `delivery_grace_seconds` to reflect the timer and measured processing
   time. The monitor compares the committed snapshot to the published
   snapshot and reports low space and maintenance failures separately.
   Preserve the original delivery configuration, reader, index and applied
   markers for rollback. Restore the old route and its sole writer together
   if necessary, then verify receipt catch-up and a pinned read.

Schedule [index-only checkpoints](systemd/agent-session-search-checkpoint.timer)
on the central controller. Use a separate forced-command key for
`search_checkpoint.py`. Give it the receiver's `work`, `library` and
mount checks, the permanent writer's `service_id` and a read-only
`producer_inventory.registry_list_command`. Check the returned service
identity, lifecycle, capabilities and lease state before enrollment.
Keep `restic_command` and `reader_command` in the controller's private
checkpoint configuration. Use the same repository as the original
snapshots and retain the verified snapshot ID and generation together.
The [checkpoint job](systemd/agent-session-search-checkpoint.service)
shares the delivery lock so heavy repository operations do not compete
on the controller. Queries and file reads remain independent. Verify the
saved generation by restoring it without the legacy manifest. Do not
enroll a disposable guest for backup or schedule another collection job
on a Drive-backed receiver.

#### Hourly session collection on the indexed archive VM

Start with a verified [session library](prepare_session_archive.py) and its
exclusions. Use dedicated private directories for the sender state, receiver
work and library. Run the receiver as the sole writer. Keep production and
review routes, accounts and checkpoints separate.

1. Supply the [sender](exporters/fleet_sender.py) a private JSON file with
   `state`, `producer_inventory`, `sources` and a positive per-source
   `timeout_seconds`. Use the [inventory policy](exporters/fleet_inventory.py)
   with `all_machines` enabled. The registry list and census commands are
   argument arrays. Enroll each source exactly once. Give each producer a
   `census_command` that combines [observations](exporters/session_census.py)
   from every eligible home and reports failures. A colocated service can
   set `census_owner` to another enrolled record on the same registry host.
   Record explicit exclusions and recheck empty homes every cycle.
2. Install the controller on the indexed VM as `archive-writer`. Use the
   private file `/etc/agent-conversation-archive/fleet.json`. Set
   `local_receiver` to the absolute path of the receiver JSON for this
   library. Its `work`, `library`, `minimum_free_bytes` and `sources` map
   stay with the archive. Keep the same source IDs and binding fields
   (`machine`, `kind`, `scope`) to retain checkpoints. Changing selectors
   requires a fresh binding. Omit per-source `receiver` commands.
3. On the VM, give the registry client its own read-only access. Run the
   registry list there each round, independently of any workstation. Provide
   a pinned census route per eligible machine and export routes per enrolled
   source. Each source has an `id`, registry `producer`, exporter `command`
   argument array and `binding`. Use dedicated keys restricted to fixed
   commands, with forwarding and PTYs disabled. Use noninteractive SSH with
   strict host key checking, a verified host file and a connect timeout.
   Only a producer opens its runtime stores. Export BB sessions with suffix
   support or native session members with delta support and read the
   checkpoint on stdin. Never grant the controller general shell access.
   A newly discovered machine without a route appears as a gap.
4. The local [receiver](session_fleet.py) verifies the source binding,
   returns its checkpoint and applies exclusions under the writer lock.
   It publishes and verifies the index before acknowledging the revision.
   An offline source fails independently. The next round uses the last
   committed checkpoint. If membership changes during export, the controller
   rechecks that owner's census once without repeating the export.
5. Set `fleet_config` in the VM's private `query.json` to the absolute path
   of `fleet.json`. Use mode 0600 and writer ownership for the controller
   config and a private state directory. Install the query helper with
   `archive_operator.py` and `exporters/fleet_inventory.py`. The remote
   fleet summary takes precedence over older operator-local results. Remove
   the local sender reference at cutover. Keep the health file, routes and
   checkpoints private.
6. Install the [service](systemd/session-fleet.service) and persistent
   [hourly timer](systemd/session-fleet.timer) together. In staging start
   the service once, verify its result, then enable the timer. The scheduled
   service requires a local receiver and succeeds for the explicitly
   accepted cohort. The timer catches up once after downtime. The unit
   and fleet lock prevent overlapping rounds. Verify both
   `python3 -B exporters/fleet_sender.py CONFIG --check-reachable` and
   `--check`. The latter fails for any gap. A receipt may be at most
   75 minutes old, with at most 15 minutes from observation to search.
   Failed, incomplete and stale rounds cannot certify coverage.

   In the isolated VM, run the [hourly checks](test_hourly_collection.py)
   from the installed backup directory as the writer after a completed round.
   Set `SESSION_HOURLY_REVIEW` to the private controller config and run
   `python3 -B -m unittest test_hourly_collection`. Compare receipt ages at
   the hourly boundary, verify that a changed inventory invalidates health
   and confirm that a different library cannot inherit the result.
   To review through the project skill, set `library` alongside `work` and
   `fleet_config` in the staging query config. Use
   [the private reader](review_session_seed.py) with `--hourly` behind a
   dedicated read-only socket. Keep the producer key and registry credential
   inaccessible to the reader. Verify both default and historical searches
   with the registered `--review` target.

   For native JSONL appends the receiver offers prior immutable log sizes
   in checkpoint order. The sender skips an unchanged prefix only after
   verifying its digest. The receiver checks the base and the full
   reconstructed revision. A rewritten prefix or truncation sends the
   whole changed file. Compare `reused_prefix_bytes` with `payload_bytes`
   and `stored_bytes` to distinguish transfer savings from storage savings.

**Existing index paths.** A migrated index can still name an earlier
mount. Before switching, check distinct local paths in both `search_files`
and `search_versions` as the writer inside the new unit's mount namespace.
Carry over any verified read-only alias from the receiver in a private
systemd drop-in. Bind only the archive's mount to its recorded prior path.
Keep the library and work tree under one writable parent so hard links
still work. Keep producer keys and registry settings read-only. Check that
every indexed path opens and a changed export publishes successfully.
A failed acknowledgement can leave `fleet-pending`. Let the receiver finish
it under its writer lock before accepting the next checkpoint.

**Switch and rollback.** Keep the legacy [upload units](session_receiver_units.py)
and [Mac sender](exporters/session_launch_agent.py) available for rollback.
Save their configuration and verified recovery material independently.
Drain the old sender and disable its schedule before starting hourly pulls.
Check for pending writes and compare the current checkpoints and exclusions.
Verify two timer receipts, pinned searches, idle replay and a scoped failure
followed by catch-up. To roll back, stop the timer, drain the service and
restore the original sender against the latest library. Never run both
schedules together. Check encrypted off-host protection separately.

Keep explicit `accepted_gaps` in the private sender policy. A fresh
`reachable_fresh` result covers only enrolled producers with matching
independent censuses. Any unknown beyond that named set, source failure
or late receipt fails the check. Whole-fleet `ready` stays false while
any gap remains. Use `--check-reachable` to recompute the scoped check
against the current clock and sender configuration. The sender records
verification, transfer, storage and
index counters separately. Typed row bytes measure logical verification
work, excluding filesystem and SQLite page overhead.

On a busy BB store, compare `read_windows`, `peak_window_bytes` and
`peak_window_ms` with `verified_row_bytes`. The exporter renews a WAL
snapshot between conversations after 64 threads, 64 MiB of checked rows
or two seconds. A single large thread can exceed any time or byte target.
Check `read_asset_bytes` and `reused_asset_bytes` separately. The exporter
rehashes settled attachments on every 24th pass and whenever the accepted
pin or file generation changes. An interrupted upload records the stage,
forwarded bytes and, when available, the exporter exit code and reason.
Review these counters and the receiver checkpoint before a retry.

After a changed native publication, freeze the private sender. Run
[`qualify_native_changes.py`](qualify_native_changes.py) with `--guest ROOT`
on the private receiver. Pipe its stdout over the registered SSH channel
directly to the same program with `--producer CONFIG` on the enrolled Mac,
using the sender configuration. Never log the intermediate fingerprints.
Compare only the aggregate producer result. The check requires one native
source, a matching completed round and accessible enrolled profiles. It
checks the published change list against objects, ownership, search and
independent source reads. A prefix match proves only the captured range.
Later items, forward cursor movement, completion of an open turn and
newer update times are reported separately. Unsupported members or a
changed earlier row fail the check.

For a separate full file audit add `--all-files` to both commands.
This rereads every discovered profile file through its acknowledged
length, including all retained ranges of a split rollout. It also checks
membership against the receiver checkpoint. Missing older files on the
receiver fail the comparison. New files born after receipt and newer
tails still need a subsequent collection. This audit covers accessible
profile files. It cannot establish completeness of the profile selectors
or detect an omitted row in a database-backed adapter.

Inspect `retained_only` separately. A missing native member counts there
only if the receiver can still verify its last directly observed pin,
immutable object, browse link and search entry on the same machine.
Unverified losses and visibly incomplete sources still fail the check.
Disappearance from a producer never authorizes erasure.

For temporary workers configure `worker_journal` on the native exporter
and census, and an absolute `worker_directory` on the corresponding sender
source. Quiesce the producer, finish a scheduled transfer, then run
`python3 -B exporters/fleet_sender.py CONFIG --check-worker SOURCE` on
the producer. Require success before teardown. This compares all three
sealed journal members against a fresh indexed receipt. An unsealed run
that disappears remains an issue on later passes. The check itself
neither stops a worker nor releases its lease.

The live receiver targets one GiB of input per index batch and limits
the number of new batches for each group of additions or survivors.
Size the first sender timeout for the full initial import. A timeout can
leave a receiver working. Inspect the receiver lock, pending receipt and
committed checkpoint before interpreting a missing acknowledgement.
An expired connection alone is insufficient evidence to restart a job.

#### Earlier direct collection experiment

The next procedure applies only to isolated direct collection experiments.
Use a separate directory. Never combine these pointers with Drive delivery.

1. For new captures, use one local writer and a dedicated copy of the work
   directory. Stop competing receipt delivery to that copy. Run
   `python3 local_capture.py CONFIG capture` and independently
   `python3 local_capture.py CONFIG index`. The private configuration supplies
   absolute `work` and `library` paths, the pinned `reference_sha256`, and
   the existing raw exporter `sources` with matching profiles. Use
   `expected_source_ids` and `producer_inventory` for fleet reconciliation.
   The initial capture requests full inputs unless a verified bootstrap is
   supplied as described below. Subsequent incremental exports
   use verified local manifests for matching scopes. An interrupted commit
   resumes the pending capture first. Manual `capture` stops after replay.
   The scheduled `daily` command holds the writer lock through replay and
   a fresh export against the recovered source manifests. Compare the capture IDs and times in
   `local-capture.json` and `local-index.json`. Check unclassified files,
   deferred inputs, missing assets and the individual source manifests.
   The index command requires a populated checkpoint.
   A daily invocation records `daily-in-progress.json` under the writer
   lock. When the lock is free, a remaining marker means collection
   failed or stopped early. A successful daily retry clears the marker.

In a local receipt the locator's snapshot field is the digest of
`capture.json`. The manifest labels this origin `local`. Only `restic`
origins identify encrypted snapshots. Preserve raw inputs and all capture
metadata, including unmapped files, for independent encrypted backup.
A successful capture or index update gives no assurance of off-host recovery.
Keep the old production checkpoint, reader and backup chain independently
recoverable during migration.

#### What the index contains

Everything readable is searchable: messages, tool calls and output, field
names, identifiers, numbers, times and whole digests. The
[text filter](searchable_text.py) indexes each distinct value once per file,
so a replayed history costs nothing and history seen only in a replay is still
found. It leaves out only encoded images and ciphertext, which it recognizes by
content and never by field name. JSON inside a string is decoded. A short
value follows its name, so the phrase `"exit_code 137"` matches. A file the
filter cannot parse is indexed as plain text.

Full output and received files saved beside a session are indexed too:
`outputs`, `tool-results` and `attachments`, when they hold text. PDF files,
images, renderings of an indexed session and older revisions are not. Use
`exec rg` on the native files for those.

The filter runs from the installed release for every new segment. It does not
depend on the restored or installed Recoll configuration. Its last term in each
file proves that the text reached the index. A build missing that term in any
file fails and leaves the published index in place. Each segment is packed
with `xapian-compact` before it is published.

After installing a release that changes these rules, install `xapian-tools`
on the writer, set `segment_flush_mb` to 512 in the receiver configuration and
rebuild. The production rebuild took 20 minutes and about 4 GB of RAM:

```sh
sudo -u WRITER python3 -B receive_search_receipt.py CONFIG --rebuild
```

Searches continue on the old index until one SQLite commit switches to the
new one. Deliveries wait for the writer lock. Consolidation then replaces the
old base without copying it. A killed rebuild leaves the old index published
or is finished by the next delivery. Allow space beside the existing index
for the new one twice over, once before packing and once after. Take
an index checkpoint before a rebuild and another after it.

#### Smaller index writes

Install the matching reader, writer, [maintenance module](index_maintenance.py)
and checkpoint tools together, including `xapian-compact` and `xapian-check`.
The local writer uses segmented updates by default on a populated archive.
Production sets `segment_flush_mb` to 512. This
applies only to building new indexes and used about 2.5 GiB of RAM in
the [comparison](../specs/research/2026-12-12-local-archive.md#segmented-index-updates).
Omit the flush setting to use the existing Recoll configuration. Use a
flat configuration with default relative database and cache paths.

The writer leaves the original Xapian database in place. It builds new
indexes in `config/segments`, verifies their contents and publishes the
active set and latest pins in one SQLite transaction. Reserve this
directory for the writer. Retain the writer lock through cleanup. A retry
removes abandoned builds. The reader opens all active indexes in one
Recoll query and selects only published locations in relevance order.
Use one process per request. The staging Recoll binding retained open
descriptors after iterating results to exhaustion.

Watch `segments`, `hidden_base_locations`, `repacked_bytes`, free space
and query latency in addition to new input bytes and write counters.
Unchanged segments stay in place. Surviving files from a partly retired
segment go into a separate index. Retired base postings remain on disk
and can influence relevance statistics until consolidation. They cannot
return a superseded pin through the published search. Back up every
active segment together with the base and locator.

The [scheduled index step](systemd/local-agent-archive.service) decides
whether to consolidate after each successful publication, even a retry
with no new postings. Initial triggers are eight active segments or a
hidden base location count at least one tenth of the published location
count. These are provisional scheduling choices. They do not restrict
clients, captures or publication. The older receipt importer retains its
single-index default. Explicit `index_segments: false` selects the legacy
in-place path and bypasses automatic maintenance.

The writer checks for `minimum_free_bytes` plus one logical index size
per temporary copy. Pruning requires two copies. When `work/config`
is a separate filesystem, the first merge and removal use private
`work/.fold-*` scratch and the packed replacement uses
`work/config/.fold-*`. Otherwise both copies use the index filesystem.
The preflight checks each distinct filesystem. The tools can consume
more than the input size, so provision for measured peaks and growth.
The writer samples free space while each tool runs, checks Xapian
and verifies the entire set of
published locations before exchanging directories on Linux. The filesystem
must support `renameat2(RENAME_EXCHANGE)`. Readers use the published view
while the replacement builds. A marker in the new base tells readers
to ignore redundant segments until SQLite commits. The writer finishes
interrupted switches and reclaims abandoned scratch on subsequent runs.
Before checking the reserve, the next capture or index job removes
marked collection and consolidation directories, unfinished segment
builds and segments absent from the committed locator. The writer holds
the writer lock and waits for readers before removing retired segments.
It preserves pending receipts for replay.

The index receipt records `maintenance.state`. The scheduled monitor
reports deferred work, failures and interruptions through archive alerts.
Each later index job reevaluates maintenance against current disk space
and search state. No separate maintenance timer or configuration toggle
is required. Leave headroom for allocation between samples and keep the
writer, reader and checkpoint code on the same version.

On a disposable writer, run the [segment replay](test_segmented_index.py)
from this directory with `ARCHIVE_REVIEW_CONFIG=CONFIG python3 -B -m
unittest test_segmented_index`. It reads two real retained Codex streams
with multiple versions, clones the locator into private scratch, then
checks replacement, repacking, retry and consolidation. Use
[the page comparison](qualify_search_order.py) for the full published view.

For a longer [capture replay](qualify_segment_replay.py), use a disposable
Linux writer with Recoll, Xapian tools and at least four retained local
captures. Set `TMPDIR` to private scratch on the filesystem being measured.
For example, from this directory:

```sh
python3 -B qualify_segment_replay.py CONFIG --max-path-mb 15 --reserve-gib 5
```

The replay clones the locator and builds a private base from the first two
selected captures. It includes a path only if every local revision fits the
specified decimal MB limit. It replays later captures in order, retries the
last view, exercises the replacement even below the automatic thresholds
and runs `xapian-check`. The installed index stays
untouched. Change indexes use a 512 MB flush setting. Supply
`--base-flush-mb 512` to override the initial private base setting as well.
The free-space guard samples the filesystem during each subprocess. Leave
room for writes between samples. Neither example value configures the service.

Save the JSON lines and check the exit status. Compare the final path, pin
and size fingerprint, hit counts and top-ten overlap across consolidation.
Each query runs three times in fresh processes. Times exclude process startup.
The descriptor count samples the Python worker. RSS is the largest individual
high-water mark of that worker and its children. Multiply the Recoll
`output_blocks` counters by 512 for guest write bytes during updates.
The consolidation step reports child writes in `write_bytes`. The [staging
measurements](../specs/research/2026-12-12-local-archive.md#successive-updates-and-consolidation)
describe the limits of extrapolating from these subsets.

#### Recreate the review route

Use the disposable VM's dedicated task account for the writer. Install this directory's
Python modules, including `search_checkpoint.py` and `exporters/`, in its
private `~/candidate/`. Put the writer's absolute-path configuration there
as `local.json`. Keep the dashboard's `routes.json` beside `remote_search_reader.py`.
Use the fixed query command below for its local index route.
The local archive route runs `local_archive.py` from a
separate read-only installation as `archive-reader`. Install that copy and
the reader tests under `/srv/agent-archive/candidate` with root ownership,
group archive-reader and no group write access. Use
`/srv/agent-archive/library` for the setgid library.

Use a separate SSH account for the operator with no writer group membership
or administrator privileges. Restrict the key and pin the host. Permit the
following exact commands with noninteractive sudo. The shell grants arbitrary
analysis as the reader. It must have no write access to the library, no
access to private writer files and no further sudo rights.

| Run as | Command |
| --- | --- |
| archive-reader | `/usr/bin/python3 -B /srv/agent-archive/candidate/local_archive.py /srv/agent-archive/library serve` |
| archive-reader | `/bin/sh` with arguments for in-place analysis |
| archive-writer | `/usr/bin/python3 -I -B /opt/agent-conversation-archive/archive_query.py` |

Install [the query helper](archive_query.py), `archive_status.py`,
`archive_index.py`, `browse.py` and `prompt_history.py` together in the
root-owned installation, including root-owned parent directories. Keep
`/etc/agent-conversation-archive/query.json` root-owned and readable by
the writer, with a single `work` field naming the absolute work directory.
Status, list and search each accept a single JSON request on stdin.
For a disposable writer with another account name, set `query_user` in
the private route and use that same name in the fixed sudo rule.
Keep the operator identity and VM host pins outside the checkout.

Install [archive_operator.py](archive_operator.py) as `review` (0700) in a
private directory under the operator's BB thread storage. Put a 0600
`review.json` beside it with string keys `destination` (SSH user@host),
`identity` and `known_hosts` (absolute local file references). Record the
executable path and SHA-256 on the staging service with the lease expiry.
The executable uses [archive_status.py](archive_status.py) for status and
dashboard availability. Both citation forms resolve against one generation's
manifest using the project client. Recheck after installation with
`python3 backup/qualify_archive_client.py -v` from the checkout on the
operator Mac. This suite needs retained T3, BB, Gas City, ambiguous heads
and, on a direct writer, a review-only file. It uses retained data.

#### Direct collection experiment and health

The optional `bootstrap` object contains `snapshot` and `directory`. Use
the complete snapshot ID of the newest imported fleet capture. Put its
original `capture.json` and `SOURCE/manifest.json` files in that private
directory. The writer checks the receipt against the locator's capture
attestation and checks the source scope, kind and digest before using a
manifest as the starting watermark. A subsequent local receipt with the
same scope takes precedence. Remove the bootstrap setting after verifying
the first complete fleet receipt. Reconcile any intervening deliveries
from the old pipeline before cutover. Keep original manifests and raw
inputs even when they have no session mapping.

Configure `sources` with dedicated exporter commands and scopes,
`expected_source_ids` with the complete enrolled set, and
`producer_inventory` with the existing fleet discovery policy. Include
retired records in the read-only registry list so discovery can distinguish
retirement from a missing binding. Unknown producers, absent bindings and
missing enrolled sources fail collection before any exporter runs.

To retire a source, remove it from `sources` and `expected_source_ids` on the
controller and from `expected_source_ids` in the search receiver's
`receiver.json`. The receiver refuses a capture that lacks a source it still
expects. Make the same change in any saved rollback configuration. Search keeps
the conversations already delivered from the retired source.

For an eligible installation, put the writer under
`/opt/agent-conversation-archive` and its private config in
`/etc/agent-conversation-archive/local.json`. Run the
[daily capture and index service](systemd/local-agent-archive.service)
as `archive-writer`. Use its [persistent timer](systemd/local-agent-archive.timer)
and a separate [hourly timer](systemd/local-agent-archive-health.timer)
for the [health service](systemd/local-agent-archive-health.service).
Ensure the archive writer owns its work area and the library has the
reader group and setgid permissions described above. The operator and
dashboard must have read-only access. Never leave a second writer pointed
at this database.

Set `minimum_free_bytes`, `max_capture_age_seconds`,
`max_backup_age_seconds` and `max_verified_restore_age_seconds` to the
site's reserve and recovery objectives. Run `python3 archive_health.py CONFIG`
under the same identity. It returns nonzero on gaps or stale evidence.
The local writer checks the configured reserve before capture, while
extracting streamed members, before
copying SQLite databases for verification and before updating the index.
Concurrent writes and in-progress Xapian writes can still consume more
space. Allow headroom and monitor free space
independently. The index receipt records bytes added and the elapsed time
and child output blocks for addition and pruning separately. Linux reports
these blocks in 512-byte units. They do not measure physical SSD wear.
The `producer_metrics` field lists typed reports received per source.
An empty list means coverage is unknown. The hourly unit and the alert
wrapper pass `--scheduled` to flag missing enrollment even before the
producer upgrades. Assign each source a `coverage_role` in private config.

| Role | Required evidence |
| --- | --- |
| `cli` | Agent profile discovery and native retention spool continuity |
| `bb` | Provider thread counts and a separately reviewed `enrolled_provider_ids` list |
| `worker` | Worker journal inspection for the configured runs |

Use `required_coverage` to add reports or specify the requirements of a
different producer explicitly. Available keys are `agent_profiles`,
`gas_city_observe_paths`, `native_retention`, `server_provider_threads` and
`worker_runs`. Set `enrolled_provider_ids` to check the BB inventory itself.
Inspect journal continuity, missing spools, unsealed runs and missing reports
even when the deferred count is zero. The [stream audit](archive_coverage.py)
compares current pins to the locator. Run `qualify_search_order.py CONFIG
allocator 'mime:*'` to check the underlying search engine as well.
An earlier deferred input stays outstanding until a later manifest for
the same source, kind and scope includes that exact file. The native
exporter retries a deferred file on the next incremental run even if
its digest matches the last good copy. SQLite retries include the
database and present journal files together. A deferred
worker directory requires a sealed run with matching event digest and
retained launch and exit pins. Reconcile renames and deletions explicitly.
Unclassified inputs are counted separately. The existing notification
wrapper accepts `--local` in place of `--staging STAGING` with the local
writer config and a dedicated private state file. Configure and verify
delivery independently. A failed unit on its own is only a local signal.

For an installation that sends notifications, install the [notification
override](systemd/local-agent-archive-health.service.d/notify.conf.example)
as `local-agent-archive-health.service.d/notify.conf`. Put `SMTP_HOST` and
`RECIPIENT` in the private `notify.env`. Provision the registered sender
credential through the site's secret service. The unit reads the protected
credential through systemd and keeps incident state outside the library.
Use separate state for staging and production. Confirm delivery in the
recipient mailbox and verify repeat suppression. A check sends one
message for newly active categories. Existing incidents stay suppressed
until they clear. A failed probe cannot clear a previous incident.
Check the queue before
clearing an uncertain submission, even if the probe has since recovered.

The central controller owns encrypted backup and independent recovery.
Only after a successful job, publish its `local-backup.json` receipt
atomically in the work directory. Only after verifying an independent
restore, publish `local-verified-restore.json`. Each needs the local
`capture` digest and a timezone-aware completion `stamp`. Preserve the
snapshot ID, job evidence, omissions and verification results separately.
The status reader validates the capture against the local locator and the
health check measures the age of the protected data. The writer never
creates either receipt.

#### Direct writer recovery experiment

Keep the existing index-only checkpoint job separate. For an eligible
persistent local writer, configure the central controller's
`reader_command` as a pinned, restricted SSH route to
[`search_checkpoint.py`](search_checkpoint.py) with the writer's private
configuration. Configure `restic_command` through the controller's
registered encrypted repository. Keep the repository secret on the
controller. Install [archive_payload.py](archive_payload.py) and its
dependencies on both ends. Only the controller runs the save operation.

```sh
python3 -B search_checkpoint.py CONTROLLER_CONFIG --save --full-archive
```

The writer checks its registered identity before answering
`archive-state` or `archive-export-GENERATION`. The full archive has a
separate tag and filename. It includes the index, locator, publication
heads, profile and reference data, the original local receipt chain and
all retained objects. The recovery map links raw paths to SHA-256
digests. A file shared between the raw capture and the object store
travels once. Unmapped inputs and original prompt aggregates travel too.
The export covers the local receipt chain and retained library. Historical
Drive inputs never imported into either still require the original backups.
The controller reads the snapshot back through restic and verifies the
complete stream, including every digest named by the map. Record the
snapshot, generation and capture from the successful result. Preserve
deployment configuration and identities separately through the existing
central configuration backup.

On an isolated recovery guest, use an empty private parent directory.
Stream the verified snapshot from the controller over the authenticated
recovery route. The following shows the data flow. Keep repository
credentials on the controller.

```sh
set -o pipefail
RESTIC_WRAPPER dump SNAPSHOT /agent-session-local-archive.tar |
  ssh RECOVERY_GUEST python3 -B /opt/agent-conversation-archive/restore_local_archive.py GENERATION NEW_DIRECTORY
```

The [offline restore](restore_local_archive.py) accepts a new directory
only. It validates member names and hashes, runs SQLite and Xapian checks,
and reconstructs `work/mount` and `library` before exposing the directory.
Keep the recovered tree offline if either process fails. Restore the
writer and reader ownership, setgid directories and private permissions
before use. Preserve the configured absolute paths. Check the manifest,
ranked search and historical pins with producers offline. Verify the next
incremental capture separately. Only independent recovery and successful
verification justify recording a restore receipt.

#### Permanent operator route

Use the same operator interface and remote directory layout as the review,
with dedicated permanent SSH credentials. Install the operator as
`~/.config/home-lab/agent-archive/operator` (0700) with `operator.json`
(0600) beside it in a private directory. Verify the signed-in dashboard
serves the same local archive, including pins unique to local capture.
The activation field is `resources.local_archive` on the active
`agent-session-search` record. It requires `protocol` 1, the installed
`operator_sha256` and `dashboard_local` true. An invalid installation
fails closed. An absent field selects the leased review. The explicit
`--production` option uses the authenticated dashboard route throughout.
Keep the previous operator configuration and dashboard routes for rollback.

#### Measure storage on a disposable copy

On the review writer, use a separate mounted scratch filesystem that
supports copy-on-write clones. Prepare a private configuration directory with
a byte-identical Recoll configuration and a populated `xapian-compact
--no-renumber` copy in its `xapiandb` subdirectory. Keep the writer idle
while preparing the copy. Use a previous locator that includes superseded
versions retained by the current library.

```sh
python3 -B qualify_index_refresh.py CONFIG SCRATCH_CONFIG PRIOR_LOCATOR \
  --input-mib 24 --flush-mb 50 10 50
```

The [refresh comparison](qualify_index_refresh.py) uses the same historical
pins for every run. Each run starts with a fresh clone of the compacted
database. It measures additions and removals separately and checks the
full location set and four ordered queries after each cycle. Linux child
process block accounting excludes some filesystem activity. Free space is
sampled every quarter second and after sync. The clone retains shared
blocks until the trial ends. Measure normal in-place updates separately.
Start small. A 162 MB change exhausted more than 10 GiB of headroom in
staging. Keep the original index for rollback. Discard an interrupted trial.

Run [the space check](qualify_archive_space.py) with
`python3 -B qualify_archive_space.py CONFIG` on the staged Linux writer
with `libzstd.so.1`. It takes a shared lock, requires matching capture and
index pointers and reads the entire corpus and search index. Run it
between updates. It skips repeat hard links, verifies object digests and
round-trips every block. No archive content is printed or rewritten.

The JSON lines report bytes. `allocated` counts file blocks on disk.
`zstd` models independent 128 KiB blocks at level 1 rounded up to 4 KiB,
keeping the original block when smaller. `unique_zstd` counts only the
first occurrence of each block by SHA-256 within the archive, then starts
a fresh count for the index. Group order affects attribution. The model
excludes filesystem metadata, the locator, generation manifests, cache,
snapshots, backup and scratch. Measure actual usage separately with one
`du -x -B1 -sc LIBRARY WORK` invocation so shared files count once.

Measure compaction separately. On a quiescent disposable copy, use the
matching Xapian tools and an empty private destination with enough space
for the output. Run `xapian-check SOURCE`, then
`xapian-compact --no-renumber SOURCE DESTINATION` and
`xapian-check DESTINATION`. Keep the source untouched. Open both databases
through the same Recoll configuration and compare ordered results and
pins, including a phrase and the full selection. Before adopting a
compacted index, exercise incremental updates and recovery on that copy.

#### Failure and recovery qualification

On an isolated VM, run from the installed Python directory. Use a real
replayable export and private scratch. The first command copies the supplied
object directory, so use a verified pre-local sample with its matching
locator and enough scratch space. It deliberately terminates its own child
writer and corrupts a private copy. The second uses real Goose revisions
and holds out their identities to check partial member updates.

```sh
python3 qualify_local_capture.py CONFIG PRE_LOCAL_SAMPLE_DB SAMPLE_OBJECTS
python3 qualify_local_delta.py CONFIG
python3 qualify_local_fleet.py CONFIG --profile-drill
python3 qualify_local_fleet.py CONFIG
python3 local_capture.py CONFIG scrub
python3 local_capture.py CONFIG preflight
python3 qualify_local_recovery.py CONFIG
```

To exercise a genuine out-of-space error, add `--full-disk` to the
first command inside a disposable systemd service with
`TemporaryFileSystem=/tmp:rw,nosuid,nodev,size=96M,mode=1777` and
`TMPDIR=/tmp`. Use only a small real sample. The drill fills the private
tmpfs first with abandoned segment scratch to check automatic reclamation,
then during publication to check the old view and retry the pending receipt
after releasing the space.

The recovery exercise holds a shared lock for its duration. It hashes
original inputs, streams the restricted checkpoint export directly to the
controller verifier on the same VM and retains only the exported locator
in private scratch. It checks SQLite integrity and compares the recovered
locations with the full Recoll result set. It reconstructs a fresh tree
using the recovered locator and hard links to objects on that volume. It
checks the reconstructed manifest without the export mount or cache.
Allow time for sequential reads of the entire index and object store.
This test leaves no backup or independent recovery receipt.

On disposable storage with room for a second complete index, use
`python3 qualify_local_recovery.py CONFIG --restore-index`. The verifier
restores every expected member to a new private directory under the
writer's work area. It rereads each file and compares its digest with
the checkpoint, runs `xapian-check`, reopens Recoll and compares the full
ordered location set before removing the temporary copy. Keep the
default relative database location in the Recoll configuration.

Use `python3 qualify_local_recovery.py CONFIG --full-archive` to exercise
the complete local stream through a private pipe without a repository.
The verifier checks the streamed bytes, restores the locator, and
reconstructs both the raw and published trees with same-volume links.
This needs the original volume. It neither submits a backup nor proves
off-host recovery. Combine with `--restore-index` when scratch permits.

Run the profile drill without root privileges. It removes and restores
read permission on a private copy of a retained CLI profile, verifying
the warning and the recovered digest with zero deferrals.
Run the fleet exercise after two successive fleet captures with the same
enrolled scopes. The latest must be complete and earlier deferred files
must have arrived. Keep the original bootstrap configuration available
for that test. It checks both receipts and the alarm thresholds against
the real inventory. Missing backup and restore receipts are
reported separately and do not prevent testing an excluded staging VM.

The index checkpoint includes the local capture and index pointers when
the writer has local receipts. A pending publication, missing pointer or
divergent capture ID blocks checkpointing. Configure the local writer's
`service_id` with its own registry record and the producer inventory
command with access to lifecycle, capabilities and lease metadata.
The restricted controller entry point checks the active persistent index
service before returning either a generation or bytes. Never bind a
disposable guest to a production identity. Local qualification uses a
separate pipe to the verifier and has no repository command. For recovery,
verify the immutable object and raw-input sets against this generation.
Preserve the path layout for index updates. Recreate the reader tree from
the locator and objects with `local_archive.py LIBRARY publish DATABASE MOUNT`.
Before reconnecting a writer, run the scrub, preflight, read-only tests
and position-by-position search comparison against the restored files.

The writer binds new receipts to the previous capture, profile hash and
pinned reference. Resume with those same inputs. Earlier unbound pending
receipts must finish with their original writer first. New local sessions
use named members even when one file changed. The single writer may reuse
verified object signatures while preparing a generation. A separate scrub
checks hard links, original local inputs and every digest independently of
the cache. A pinned read still verifies the bytes. Keep the signature file
private and disposable.

Preflight also checks SQLite integrity, selected pins, populated Recoll
locations, receipt agreement and the index checkpoint identity. It holds
the writer lock for a consistent inspection and performs no transfer.
The original-input counts cover local receipts only. Imported observations
are bounded by the historical locator. Keep local raw inputs including
unmapped files, manifests, published history, profiles, reference, receipts,
SQLite snapshot and index checkpoint in the recovery scope. A null verified
restore means no independent restore has been recorded. Never infer off-host
protection from a passing preflight or a matching index receipt.
