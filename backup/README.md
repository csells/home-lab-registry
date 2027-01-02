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
An observed root remains in `unreviewed_roots` until it appears in the
independent enrollment. Prior observations still detect disappearances.
They cannot approve a newly discovered profile or a different store inode.
The exporter skips a store whose identity differs from its pin and
reports the change even if a prior issue at that path was reviewed.
A further change during export stops the round.

On an unswapped disposable Linux guest, run
[qualify_profile_replay.py](qualify_profile_replay.py) with a staging root
containing `work/locations.db` and `objects/`. Run as an unprivileged user.
The default check uses two retained Claude Code revisions of one profile. It
withdraws access on a temporary copy, verifies the warning and rejects
the changed suffix without its base. It then restores the complete file
and checks that an idle retry sends no files. Use `--agent codex` to
exercise both log suffixes and projected ranges, or `--agent pi` for Pi.
If Pi has only repeated observations of an identical file, the check
reports `append_verified=false` and tests access loss and idle retry only.

For a guarded restore, call `exercise_omissions(root, library, guard)` on
the disposable guest. It checks two retained revision pairs, takes the
profile copies offline in turn and watches a private mailbox. Bringing an
unreviewed profile back leaves its discovery warning open. Losing it
again triggers another warning. The same check exercises launcher aliases,
a moved profile and a linked session directory without following the link.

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

### Daily coverage monitor

Install the daily collector, `daily_coverage.py`, `session_files.py`, the
purge filter and the alert probe together. The daily probe keeps a private
`.coverage` file beside the alert state. Its `report` contains counts and opaque
marks. A successful daily check can still report gaps. The separate receiver
check verifies publication. Hourly and daily evidence are independent.

The monitor follows the last verified version of each captured Mac file.
A disappearance counts as retained only while that exact version has a
verified copy in a listed snapshot. A missed checkpoint, a change in scope or
exclusions, or loss of the backing snapshot invalidates the corresponding
evidence. A current BB exclusion satisfies only an absent expected thread.
Checks for missing attachments, incomplete ledgers and event gaps still run.
The Mac producer checks application links at discovery time. Leave old
unresolved link reports visible until a new scheduled report replaces them.

If a previously unchanged file disappears without a tracked copy, the
scheduled probe looks up its last recorded checksum through up to eight
earlier receipts. It checks up to four live snapshots already backing files
for the same source, scope and exclusion policy. It tries snapshots holding
other missing files first. It streams matching payloads through SHA-256 and
keeps successful checks for subsequent probes. The automatic lookup stops
after 48 payload attempts or 15 minutes per source. Unverified files stay
in the warning. This check never starts a backup or changes retention.

For initial setup or gaps beyond that search, run the following read-only check as
the monitor account. Use the same private state directory and the same
age limit as the scheduled probe. Supply reviewed full snapshot IDs from
the same encrypted repository. Repeat `--coverage-seed` for older layouts.

```sh
python3 -B exporters/collect_plan.py --config "$CONFIG" --staging "$STAGING" \
  --check-max-age-hours "$MAX_AGE_HOURS" --coverage-state "$STATE_DIR/alert.coverage" \
  --coverage-seed "$FULL_SNAPSHOT" --coverage-seed "$OLDER_SNAPSHOT"
```

The check reads prior receipts until it can identify the last recorded
versions. It hashes matching payloads from the selected snapshots without
writing session data to disk. It serializes updates to the evidence file.
Inspect `status` in the JSON result. In this mode exit zero means the check
ran successfully, including when it reports `incomplete`. Without
`--coverage-state` the original diagnostic exit behavior remains in force.
Never use an index hit, path match or timestamp alone to clear a warning.

For hourly coverage, install the receiver, operator and probe together.
Use `archive_alert.py --hourly` on a separate watcher with a dedicated
state path. In its private config set `archive_status_command` to an argv
array that runs the authenticated archive operator's read-only `status`.
Set `expected_cohort` alongside that array using the independently reviewed
source IDs from the hourly policy. With the archive code on the module path,
compute it using `fleet_inventory.watch_cohort(fleet_inventory.watch_tag(s["id"]) for s in policy["sources"])`
from `exporters.fleet_inventory`. Use the same IDs as the receiver. Do not
learn the expected value from a status response. A missing or mismatched
value fails the check without replacing the last accepted round or clearing
open incidents. Update the watcher configuration when the approved source
set changes. This check covers source IDs. Member and machine omissions
within a source still depend on coverage evidence.

The watcher compares the original observation and search times to its own
clock. The operator sends a digest of the configured source set and a
tag for each receipt, along with counts of clocks and distinct warning
marks. The watcher requires each configured source exactly once, including
during collection. A completed failure can name missing sources by opaque
tag. The received and missing tags together must match the pinned cohort
before a partial round can add member warnings. It cannot clear warnings
or count as a successful collection. Missing counts, truncated lists,
duplicate marks, more than 512 marks on one source or an unavailable
endpoint fail the probe. A truncated warning list or inconsistent source
tags leave the checkpoint unchanged, even on a failed collection. The
watcher can then accept the complete report for that same attempt once.
If every receipt is missing, a complete set of missing source tags can
still raise source incidents. It cannot establish any member coverage.
The watcher keeps open warnings through failed and stale checks. Older
reports without counts cannot clear them. The next scheduled round supplies
the new receipt fields. Never manufacture them from earlier green status.
A departed producer member can remain searchable and still raise a source
warning. A fresh search receipt cannot verify offsite protection.

The independent watcher uses `systemd/session-fleet-watch.service` and
`systemd/session-fleet-watch.timer`. Run it on a machine outside the
archive VM as `archive-watcher` with a status-only SSH route, pinned host
keys and no access to archive content. Restrict the watcher key to a
fixed command running `/usr/bin/python3 -I -B /opt/agent-conversation-archive/archive_query.py --watch`
as the archive writer with no forwarding, terminal or command substitution.
This entry point ignores stdin and omits the inventory and source names.
Put its private SSH command array in
`/etc/session-fleet-watch/status.json` under `archive_status_command`,
`SMTP_HOST` and `RECIPIENT` in the adjacent `notify.env`, and the
registered sender JSON in `alert-credential`. Keep these outside home
directories. Each five-minute check reads status only. A partial round
gets up to 15 minutes while the writer holds the lock and the previous
complete observations remain fresh. This leaves open incidents unchanged.
A released lock, failed source or expired receipt ends that grace period.
The status command must include the expected number of prior source clocks
during collection. The watcher rejects a partial list and any progress
report that predates a completion it has already seen.

For a private two-guest rehearsal, use [qualify_session_watch.py](qualify_session_watch.py).
Bind a disposable, restricted SSH key to `serve REVIEW` on the first guest.
Use only a filtered completed-round review with its corresponding member
evidence. The forced command accepts only `session-fleet-watch`. On the
second guest, run `probe` as the dedicated watcher account with a private
runtime directory preserved between timer invocations. Supply systemd
credentials `reader` (new staging key), `known` (pinned host key), and
`route` (JSON containing host, port, user, timeout and expected_cohort).
Check the private mailbox and the aggregate `checks` log before, during
and after withdrawing the staging key. A restart must preserve known
warnings. This rehearsal sends no SMTP mail and cannot establish live
collection cadence. Retire the listener, timer, identities and runtime
directory after saving the aggregate evidence.

Keep the watcher's `.last-fleet` file beside its alert state across restarts.
It records the last successful completion and the completion time and
digest of the most recent round, including a completed collection failure.
The receiver must have received and indexed each item within the reported
round. A resumed collection retains its original start. Successful rounds
cannot overlap, even across a failed attempt. Two consecutive reports
can both fall inside the 75-minute freshness window. An older completion
or changed evidence for the same completion fails the probe and leaves
existing warnings open. An identical report still ages from its original
source observations. This checkpoint contains no session names or text.

A completed round also identifies failed or missing sources with opaque
marks, even when an exporter returned no bytes. A new omission triggers a
coverage warning while a general failure is open. Repeated observations
stay quiet. Only a verified subsequent round can clear the failure.

### Watch the encrypted hourly backup separately

Use [session-protection-watch.service](systemd/session-protection-watch.service)
and [its timer](systemd/session-protection-watch.timer) on the independent
watcher. These checks have their own incident state and reuse the registered
notification settings. They never start a backup or delivery. Before
enabling them, verify the private controller route and the actual interval
between scheduled backups. The timer checks every five minutes.

In `/etc/session-protection-watch/status.json`, set
`hourly_protection_command` to the argv array for a pinned SSH route
restricted to the installed controller's `hourly_inventory.py --watch`.
Give the watcher no repository credentials. Set `max_age_seconds` to the
permitted age of the oldest protected source receipt, including time for
the scheduled copy to complete. Keep the identity and host key file
outside home directories. The watcher needs read access to them.

The controller compares both repository listings with its committed
ledger and checks the latest encrypted marker, capture digest and
current exclusions. Version 3 markers record the source clocks from
verified readback. Older markers remain readable for recovery but cannot
prove current coverage. The watcher requires both BB and native clocks
and rejects a rollback. A replay ages from the older source clock.
An idle receipt can advance that clock while the search publication
stays unchanged. The marker upload time never refreshes it.

While the controller holds its writer lock, a partial observation can
defer a new alert only while the previous confirmed clocks remain fresh.
It cannot clear an existing incident. A missing controller, unconfigured
pair or incomplete response leaves protection unverified. A successful
check confirms the committed references and receipt age. A separate
isolated restore is required to verify recoverability.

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

Hourly collection ([task 0020](../BDP.md#find-a-record)) uses the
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
must occur in one item. Session filters use current thread metadata for current files and recorded revision metadata for earlier files. Turn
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
The default registry comparison covers active machine records. For the
hourly scope, supply `--producer-inventory` with a private projection of
the sender's `producer_inventory` containing `all_machines`, capability
lists and producer bindings. Keep source IDs, staging flags and exclusion
reasons. Omit commands, routes and credentials. This includes configured
guests and services without a machine capability. The comparison refuses
reports for excluded or missing producers. A single home check can find
sessions, but leaves machine coverage incomplete. Only a validated system
census can report the machine inspected.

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
in each result's `session` object. With the [revision index](revision_fields.py),
`metadata_scope` identifies which fields matched. Earlier pins match
`revision_fields` from the same publication and version directory. The
`observed_at` time is the last observation of those bytes. A missing field
on an earlier pin stays unknown, even if the current session supplies it.
Date filters omit undated revisions. For searches returning metadata,
`limitations.before_date_filter` reports `matching_revisions` and
`undated_revisions` after the other filters, including provider and
text. These counts use distinct path and pin pairs before grouping
or paging, even when a file has multiple matching turns. The older
`unknown_start_files` count covers the whole index. Turn filters require the current
index and return settings for the matching event separately.

Include the revision module with the writer. A normal publication upgrades
an older index in the catalog transaction. Plan room and time for the first
pass over retained native streams. The publisher caches parsed settings
by source and digest. For native streams it also binds the observation
and ownership evidence. A Pi bridge needs an explicit alias before its
native session header can supply a start day. Changing a mapping retires
its dependent links.
Run [the comparison](qualify_revision_fields.py) with `WORK LIBRARY` against
a private installation. Pass `--revisions` after those paths to
[the browser check](qualify_archive_browser.py) to compare the operator
results with the dashboard and inspect the details of older hits.
Use `--streams` on a private index with retained Pi, Claude Code and Codex
streams to compare text, model and date matches with the event records.
The session model filter includes each model observed in a verified
native Codex rollout. Use turn filters to bind settings to one response.
Use `--providers` on the smaller provider subset to check T3 model and
project filters, VS Code Chat dates, Gas City provider fields, Spork
and worker-recorder results. Each mode runs the browser locally and
returns aggregate counts. T3 model selection describes the thread.
It cannot establish which model answered a specific turn.

Run `qualify_revision_fields.qualify_policy(work, policy)` against the
private review index with an independently verified denial set. It checks
the imported origins, direct receipt paths, superseded shared sources and
references from the revision metadata. Check encrypted history separately.

#### Rehearse a metadata backfill with limited space

Use [the private backfill check](qualify_revision_backfill.py) on an
unswapped disposable guest. Under a continuous independent policy grant,
reconstruct the admitted published catalog in an in-memory SQLite
connection. Commit the reconstruction and set `row_factory` to `sqlite3.Row`.
Call `review(db, sizes, caches, scratch, guard, fetch, progress)` with the
reconstructed object sizes, private object directories, an empty private
tmpfs directory and the grant check. The operator's read-only
`fetch(digest, size)` must check current exclusions and membership against
the same admitted observations and yield blocks of at most one MiB.
Send only aggregate counts to `progress`. Discard the connection and
scratch directory on exit, including on a failed check.

The check uses the publication rules for file selection, metadata and
revision links. For each stream path, it reads the longest needed revision
first. At each earlier length it compares the running SHA-256 digest with
the retained pin before parsing that prefix. A different prefix needs a
separate read. Parsed settings carry forward only across complete JSONL
records with the same path and ownership evidence. A second publication
must need no inputs and make no row changes. This checks metadata
reconstruction only. Validate full-text postings and offsite recovery
separately.

#### Check an incremental search update

Use [the private delta check](qualify_revision_delta.py) with the same
in-memory catalog, grant and member reader. Run it in a dedicated process
on an unswapped guest with private scratch under `/dev/shm`. Call
`review(db, sizes, count, guard, fetch, progress)` with the number of
publications in the last independently identified update. The check
requires an additive update with existing heads and retained revisions
for each affected provider. It includes displaced heads, companion
metadata and the preceding ranges of changed Codex streams. It rejects
a subset if it changes which of those revisions are current.

The check builds a temporary index for each affected provider, rolls back
an interrupted catalog append, applies the update and retries it. It
compares the visible timestamps with the admitted observations and checks
physical postings, current and historical text results, metadata filters
and catalog writes on retry. If the common search words miss a member,
the check tries up to four complete words from its first MiB. These
queries stay inside the guest. Keep tracing disabled and record only
counts. A member without a usable match fails the check.
Call `reobserve(db, sizes, guard, fetch, progress)`
to check that a newer observation of identical metadata advances the
search date without adding postings. These checks do not exercise an
offsite restore or certify the rest of the full-text index.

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

The dashboard authenticates the browser and sends one bounded JSON request to a fixed helper per navigation. On the controller, [browse.py](browse.py) reads Backrest’s local configuration and uses restic to list or dump immutable snapshots. After dashboard sign-in, the controller opens the selected repository using the credential already configured for scheduled Backrest jobs. The browser requests plans, snapshots and file contents. Repository credentials stay on the controller. Serve this tab through the dashboard’s existing Google SSO and trusted proxy handoff. A reader can see backed-up configuration and conversation content from general repositories. Reserve Backrest IDs beginning with `session-hourly-` for private hourly recovery. The helper omits those repositories and exact URI aliases from listings and refuses direct snapshot requests for them. Keep the reserved IDs through retirement. This restriction applies to the helper only. Restrict access to Backrest and controller credentials separately.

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

The local archive ([task 0013](../BDP.md#find-a-record)) entered
production on December 14 UTC. Its `search_members` function indexes
primary provider streams and falls back to a surviving projection, rendered transcript or prompt history when
necessary. Inventory and folder browsing include all retained files. Follow
the returned `file` with ordinary tools in `exec`. Keep the logical path
and SHA-256 pin for citations or exact reads across updates. Search
preserves Recoll's relevance order across pages for text queries. Aliases
sharing a posting are ordered by path and pin. The `mime:*` inventory uses
path and pin order independently of the physical segment layout. Directory
listings keep their alphabetical order.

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
using real terms with multiple pages and non-alphabetical results. Add
`--history` immediately after `CONFIG` to include retained revisions.
Include `'mime:*'` alongside a ranked query to check physical posting
coverage and stable inventory order. Run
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

Guided removal entered production on December 28, 2026. See the
[repository beads guide](../BDP.md#find-a-record) for lineage and removal
(task 0018) and encrypted history verification (task 0019).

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

#### Check what Drive can recover

Use [drive_inventory.py](drive_inventory.py) for a read-only comparison
before a recovery drill. Use the registered controller and reader routes
and a disposable private verifier. Set `umask 077` and enable pipe failure
propagation. The two inventories contain private digests. Keep them in
restricted temporary storage outside the repository.

1. On the controller, run `python3 -B drive_inventory.py controller`.
   Stream stdout into the verifier's private `drive` file. The controller
   checks each encrypted marker, capture and source manifest and checks
   the snapshot list again before writing the completion record.
2. On the indexed reader, run
   `python3 -B drive_inventory.py reader WORK LIBRARY` with the configured
   archive paths. Stream stdout into the verifier's private `reader` file.
   A busy writer or pending publication blocks this read.
3. On the verifier run
   `python3 -B drive_inventory.py compare PRIVATE/reader PRIVATE/drive`.
   Run `DRIVE_INVENTORY_REVIEW=PRIVATE python3 -B -m unittest test_drive_inventory`
   to exercise the rejection checks on these same inputs.

The comparison counts distinct whole-file hashes and sizes declared in
the verified daily increments. A newer file can contain an older revision
as a prefix. Unmatched hashes alone cannot establish lost text. Matching
hashes also leave the actual bytes, original handoffs, authorization,
exclusions and searchable metadata to verify. An hourly reference counts
only a marker and its matching capture descriptor. The comparison never
certifies a restore.

Use [qualify_drive_sample.py](qualify_drive_sample.py) for a separate
daily recovery check. On the controller run
`python3 -B qualify_drive_sample.py --policy POLICY` with the current
controller exclusion file. Pipe stdout directly through the authenticated
private channel into `python3 -B qualify_drive_sample.py --scratch PRIVATE`
on the isolated verifier. **The stream contains session content.** Never
tee, log or persist it. Keep credentials on the controller. Run the
receiver unprivileged with a loopback-only network namespace, private
temporary storage on tmpfs, swap and core dumps off, and the deployed
Recoll and Xapian dependencies. Require successful exits on both ends.
The drill verifies a bounded BB and native sample from the latest verified
daily increment, builds a fresh index and tests positive and negative
queries. Check the returned provider list. It does not cover providers
absent from the sample. For a historical drill add `--capture-time STAMP`
on the controller, using the exact timestamp of a daily payload in the
private inventory. Discard the temporary inventories after saving
aggregate results.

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
   `census_command` or the direct Linux route below. Each census combines
   [observations](exporters/session_census.py)
   from every eligible home and reports failures. A colocated service can
   set `census_owner` to another enrolled record on the same registry host.
   Record explicit exclusions and recheck empty homes every cycle.

   For an enrolled Linux machine, install [guest_census.py](exporters/guest_census.py),
   `session_census.py`, `mac_conversations.py`, `session_tree.py` and
   `session_files.py` together in a root-owned directory outside user homes.
   Bind a dedicated key to the controller address with `restrict`, `from=`
   and a forced command. Limit sudo to that exact command with the machine's
   fixed registry ID, for example
   `sudo -n /usr/bin/python3 -I -B /opt/session-reader/guest_census.py --serve MACHINE_ID`.
   Verify the host key independently and pin it under the registry ID.
   In that producer's private binding, set only `direct_census` for the census
   route, with `address` (numeric IP), `user`, `identity` and `known_hosts`
   (both file paths absolute). Install `guest_census.py` beside the sender.
   Verify the returned ID and home count from the archive VM. Install the
   census reader and sender together. Each direct poll sends a fresh
   32-character hexadecimal request ID on standard input to the fixed
   command. End input after the ID. The reader runs the inspection and
   returns that ID with the result. A cached reply or a missing ID fails
   the check, even when the last inspection found no sessions. This binds
   a response to a poll. It cannot establish the origin of the sessions.
   Each census includes `states`, the
   producer's totals by profile status, summed across the inspected homes.
   An empty profile list needs explicit empty totals. Missing or contradictory
   totals leave coverage unverified. On Linux, `home_counts` gives the
   number of consecutive profile rows for each inspected home, including
   zero for empty homes. Multi-home reports require these counts. This lets
   the receiver reject repeated stamps within each home without learning
   account names. Home-relative paths can legitimately repeat across
   accounts. Only the Linux system reader sets `system_scope` to true.
   A report limited to one login can identify sessions that need enrollment.
   It cannot establish that a machine is empty. The controller records
   `inspected_homes` only after validating a system report with explicit
   per-home counts. Older empty reports lack that evidence and require a
   fresh census for whole-fleet readiness. This route supplies inventory only.
2. Install the controller on the indexed VM as `archive-writer`. Use the
   private file `/etc/agent-conversation-archive/fleet.json`. Set
   `local_receiver` to the absolute path of the receiver JSON for this
   library. Its `work`, `library`, `minimum_free_bytes` and `sources` map
   stay with the archive. Keep the same source IDs and binding fields
   (`machine`, `kind`, `scope`) to retain checkpoints. Changing selectors
   requires a fresh binding. Omit per-source `receiver` commands.
   Health checks compare the reserve separately against free space at
   `work`, `library` and `work/config`. A low reading on any volume
   invalidates scoped health even between scheduled runs.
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
   The saved inventory must account for every configured producer,
   including machines whose last census found no sessions. A partial
   inventory and matching partial census cannot establish coverage.

   Use `python3 -B exporters/fleet_sender.py CONFIG --check-discovery`
   to compare the last completed round with the live registry. This
   reads the health report and registry only. It prints counts, including
   distinct census owners, configured direct routes and unverified empty
   machines. A configured route still needs a successful census.
   `scoped_current` allows declared gaps. Only `fleet_current` returns
   exit code zero. A new or missing record, host move, lifecycle change
   affecting eligibility or changed source binding invalidates coverage.
   Unrelated revision changes do not. The hourly controller's `--check`,
   `--check-reachable` and `--check-worker` require the same live comparison.
   If the registry read fails or the health report changes during the read,
   a check cannot certify coverage. The hourly collector also rechecks
   membership before finishing. If that read fails or scope changes, keep
   the receipts and let the next scheduled round collect again.

   For a failed exporter, check the stage, byte count, exit code and
   reason in private controller diagnostics. Some earlier SSH exporters
   return exit code 1. The relay recognizes a single exact error class
   line from those exporters and discards all other diagnostics. It
   never stores stderr. The reason is a troubleshooting hint only.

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
or late receipt fails the check. Each inspected empty host needs a fresh
empty census. A configured host missing from both reports fails the check.
For a completed round with fresh receipts the watcher tracks each failed
census separately. A new machine gap triggers a warning even while other
warnings remain open. The watcher receives opaque identifiers and the
email contains no machine names or identifiers.
If an accepted gap reports sessions, review its enrollment before counting
the reachable cohort as covered. Whole-fleet `ready` stays false while
any gap remains. Hourly readiness also requires a fresh census and an
explicit empty warning list from every sender. A missing or truncated
list cannot establish coverage. A file retained in the index can still
carry a warning about its disappearance from the producer.
For completed hourly rounds, the operator's collection status includes
`fleet.coverage`. Count configured sources separately from enrolled registry
records and distinct census owners. Two sources can share one host.
`fresh_receipts` measures age, while `matched_sources` requires a successful
scoped comparison and is null when that comparison is unverified.
`empty_unverified` counts empty claims without valid per-home evidence.
Accepted unknowns remain in the required record count. These figures
describe the recorded round and do not clear member warnings.
Use `--check-reachable` to recompute the scoped check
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
the [comparison](../archived/specs/research/2026-12-12-local-archive.md#segmented-index-updates).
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
measurements](../archived/specs/research/2026-12-12-local-archive.md#successive-updates-and-consolidation)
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

### Private recovery inventory and original handoff rehearsal

Use [drive_inventory.py](drive_inventory.py) over the registered read-only
routes. Pipe stdout into private files on the disposable verifier. Keep all
digest inventories, locators and receipts out of logs and Git. Stop on any
failed command. Never infer deletion, coverage or successful restoration
from a missing or matching digest.

1. Run `reader WORK LIBRARY --provenance` on the published reader and
   `controller --provenance` on the repository controller. Use a single
   immutable reader cut. If the writer holds the lock, wait for completion.
2. Pass only the sorted unique snapshot IDs from reference rows with an
   original member (column six) as a private JSON array on stdin to
   `recovery_provenance.py controller`. It reads historical manifests and
   catalogs from the same encrypted repository. It never uses a local
   receipt as a substitute for a missing Drive snapshot.
3. On the verifier run `recovery_provenance.py compare READER DAILY HISTORY`.
   It checks the complete snapshot set and separates matching historical
   receipts from matching file declarations with a different publication
   pin. Objects with multiple observations count once in the origin totals.
   Roles can overlap. A longer stream at the same path requires a separate
   prefix check. Keep projected prompts separate from shared inputs.
4. For a bounded daily readback, pipe [qualify_drive_sample.py](qualify_drive_sample.py)
   with `--policy POLICY` to the same script with `--scratch DIR` on an
   unprivileged, network-isolated, unswapped verifier using private tmpfs.
   The sample rebuilds search only for the selected members. A full restore
   requires an independent hourly marker, source originals and admissions,
   complete objects, policy reconciliation and search parity.

For a reader without a producer journal, the private
[file export](published_files.py) keeps the latest direct publication for
each source as the recovery point. During an idle hour the
[collector](session_fleet.py) retains the prior publication digest and
inventory commitment alongside the current checkpoint. The exporter checks
the idle receipt, exclusion policy and membership against those commitments
and checks each member against the latest archive observations. A quiet
hour leaves the publication time unchanged.

The receiver compares the complete filtered membership with the last
checkpoint inside the write transaction. An empty delta with a missing
profile fails before the receiver replaces its last good checkpoint.
An exact retry must still match the stored receipt, publication,
manifest, inventory and current exclusion policy.

Run [the native idle rehearsal](qualify_native_idle.py) in a private
unswapped guest with a guarded restored library. Call `run` with the
restored work directory, library, current exclusions and live policy guard.
It uses two real revision pairs in temporary memory, takes one profile
offline, checks stale and repeated receipts, then restores the profile and
applies both edits. This exercises the receiver locally. A scheduled idle
hour across both sources still requires independent evidence.

For a separate [encrypted idle rehearsal](qualify_dual_idle.py), pass
`approved_bb=packet, encrypted=True` to the same `run` call. The packet
must contain the enrolled profile, two independently approved BB originals
(publication and idle successor) and the screened publication payload.
Use an isolated guest process with private tmpfs for its home, temporary
directory and Restic cache. Verify that `/dev/shm`, `/tmp` and the user's
`/run/user/UID` are three distinct tmpfs mounts. Keep the policy grant live throughout. The
rehearsal pairs these BB exports with the two native revision pairs.
It creates temporary local encrypted payload and witness repositories,
commits the initial publication, the two idle receipts together and the
subsequent native changes. Between commits it replaces the scratch ledger
using the saved receipt bytes and chain head. It checks which object bodies
required readback. After removing the writer ledger, it puts the portable
history and trusted head in separate private directories on the other
two mounts. The mounted input check stays active while the existing local
Restic handles audit the three generations and stream the final one.
The rehearsal restores into a fresh reader and compares current and historical index
entries. It queries every text revision in this small rehearsal and
checks session identities, dates, links and available metadata filters.
The mounts share one guest. This verifies local continuity and leaves
the controller's cloud connection, scheduled Drive interval, independent
key custody and native producer origin unverified.

An older idle checkpoint that already lost its publication proof needs a
new direct publication from that source. Never manufacture a receipt or
force a collection to fill the gap. File recovery exports digest commitments
only for these checkpoints. The recovered library stays read-only and cannot
serve as evidence of producer originals or as a collector restart point.

For a bounded comparison, use [qualify_archive_sample.py](qualify_archive_sample.py)
on both sides of a published-files recovery. Call `inspect_objects` with
the admitted catalog, object directory, independently pinned receipt and
current policy guard. Keep its selection digest outside the recovery guest.
Pass the same digest and receipt to `inspect_search` after rebuilding.
Run both sides with the same Python and sampler versions.

The default draw chooses 299 machine, provider and session identities
without replacement, or all identities for a smaller catalog. It selects
one distinct member and revision per identity. With no failures in 299
random trials the one-sided 95% upper bound is about 1% for defects
detectable by that draw. Mirrors may be separate identities. Report
supplemental provider, link and revision checks separately. The bound
does not apply to individual providers, every revision, or excluded files.
Keep the complete storage integrity, receipt and exclusion checks in place.

For a separate targeted check after restoring search, run
[qualify_recovered_sessions.py](qualify_recovered_sessions.py) on the
private reader. Pass `qualify(work, library, db, guard)` the restored work
and library directories, an open read-only transaction on `locations.db`
with `query_only` enabled, and the live exclusion and receipt guard.
Keep the process private. Save aggregate counts only.

The check uses pinned downloads to compare Goose messages with their
retained source rows and tool outputs, then searches for text in a hidden
output from before compaction. It verifies a BB attachment against the
digest in its session export. It also looks for an edit that preserves
event IDs and sequence numbers, then checks that the superseded text
is searchable only in history. A wrong path and digest pairing must
return no bytes. The check limits downloaded session data to 64 MiB.
A missing example leaves that case unverified. These selected cases
provide no statistical estimate or independent proof of producer origin.

To check a shortfall against earlier daily backups, use
[qualify_gap_recovery.py](qualify_gap_recovery.py). Run `project` once
on the original private comparison bundle. Keep its canonical digest
outside the recovery guest. Under the current exclusion guard, call
`unpack` with that digest and open a read-only transaction on the cold
index. `compare` checks every original publication and locator, including
whether the object was in the shortfall. It reports both direct and
imported mappings and counts missing source aggregates separately.
This step reads metadata only.

Use `qualify` with the independently pinned recovery receipt for content
checks. It samples up to 299 distinct gap objects without replacement,
rehashes each and tests one indexed reference per sampled text object.
It checks nontext objects separately. Repeating the same draw adds no
independent statistical evidence. For a new increment check its parent,
changed members and exclusions before reusing earlier results. A verified
published copy does not establish that its original producer supplied
a signed envelope.

For targeted text checks, call `inspect_terms(work, objects, receipt, guard)`
on the isolated rebuilt index. It compares exact current and historical
hit sets with words selected from verified bytes. It checks up to four
small sessions per provider label, including labels found only in history.
Compare `text_providers` with `providers` before claiming text coverage.
An inventory match alone cannot prove that a term was indexed. Revisions
with only numeric changes may share every tested word. Check their distinct
digests through the pinned reader. Keep the words and paths private.

The private [hourly writer](hourly_writer.py) expects an exclusively
managed spool under a single controller directory shared by all invocations
for a repository pair. Keep each capture in its own private `hourly`
directory. Use read-only regular files. Only `capture.json`, `cut.z`,
`objects/` and `manifests/` belong there. The last directory must be
empty for the published-files profile. Never use a live library or a
producer-controlled directory as the spool.

Supply the independently observed capture digest, current exclusion
reader, prior controller head, retained receipt sequence and dedicated
repository handles to `protect`. It takes a nonblocking lock, verifies
the exact catalog and file set before the first append, checks encrypted
readback and writes a separate verification marker. The controller
records the exact snapshot, marker, capture and prior head as pending
before checking both repositories. Confirming the pair advances the
ledger and clears the pending record in one transaction. Install the
writer and its ledger client together. The writer can reuse its own in-memory
file identities for an unchanged private cache. Discard that cache evidence
on process loss. An interrupted operation can leave uncommitted repository
data. Stop for reconciliation if either inventory differs from the ledger.
The staging harness supplies temporary repository handles only.

The central controller entry point is `protect_configured(expected, prior)`.
Provide the externally pinned capture digest and previous chain head.
It reads the controller's private history and Backrest settings. Under
`hourly_history`, the writer requires `writer_scope` set to
`published-files`, an absolute private `spool`, a separate `ledger`,
and distinct `payload` and `witness` repositories. Each role identifies
its Backrest entry by `name` and its pinned Restic repository by `id`.
Both Backrest entry names must begin with `session-hourly-`. Install
the matching [backup reader](browse.py) before attaching the repositories.
Each must have its own Drive location and password, with no competing
Backrest plan. The controller owns the transport credentials. The writer
does not create a repository, initialize a ledger or enable a schedule.

The default `writer_input` is `spool`. The controller reads
`<spool>/<expected>/hourly`. Budget space for the complete eligible
file set on encrypted private storage in this mode.

To group incremental readback requests, set `hourly_history.readback_scratch`
to an absolute, owner-only directory on encrypted storage or unswapped
private memory outside the incoming payload. Allow 512 MiB per batch plus
filesystem overhead. The writer restores up to 1,024 changed objects per
batch and checks each digest, size and file type before committing the
marker. Larger objects stream individually. Omit the setting for streaming
readback without temporary files. No object bodies are read on an idle
increment with unchanged blob identities.

The optional `bounded` input uses [a temporary read-only view](hourly_view.py)
on Linux with FUSE 3, pyfuse3 and Trio. Keep `objects/` empty and place the
admitted catalog and capture document in the same private layout. Set
`hourly_history.source` in the private controller settings to the registered
`host`, `port`, `user`, absolute paths to the dedicated SSH `identity` and
pinned `known_hosts` file, and an integer `timeout` in seconds (1 to 3600).
The [transport](hourly_transport.py) opens one SSH connection per transfer.
The deadline applies separately to the initial handshake, each batch
including its receipt, and the final acknowledgement with EOF and clean
SSH exit. A failed connection ends the attempt. The writer accepts no
remote path or command from a request.

The `stream` input uses the same bounded view and SSH roles. It creates
a fresh private directory under the locked spool. On the same connection,
the source regenerates the published catalog and checks the capture against
the previously approved document before sending either file. The controller
limits the capture to 8 MiB and the compressed catalog to 385 MiB. It checks
the file digests and reconstructs the inventory before exposing the object
view. On exit it unmounts the view and removes its two files and empty
directories. A leftover mount or unconfirmed snapshot needs investigation.

On the source, restrict the dedicated key to a forced command invoking
`/usr/bin/python3 -B /opt/archive/hourly_transport.py WORK LIBRARY CAPTURE AUTHORITY`.
Use absolute paths from the source installation. Disable forwarding,
interactive access, PTYs and user startup commands. The source expects the
SSH operation `hourly-batch-v3`. Update the controller and forced command
together. Use the already approved capture document
and a fresh independent [policy grant](policy_witness.py) bound to its digest.
The grant must remain current across the [handoff](export_source.py). A
changed epoch or expired grant invalidates the transfer. The source checks
the current publication and policy at open, before and after each batch,
and at close, even on an idle transfer. On the first batch it builds an
in-memory lookup from the pinned manifest. Only the selected object files
are opened. The source still checks the manifest digest on each handoff.
No source lock spans a network transfer. Each request and receipt carries
a sequence number. The writer requires confirmation of the final batch
count and clean SSH exit before it can write the verification marker. Keep the
grant issuer independent of the sender. Leave the route disabled until the
source, grant renewal and controller have been verified together.

For both `bounded` and `stream`, set `hourly_history.grant` to the separate SSH
`user` and private key path `identity` for the [grant relay](hourly_grant.py).
The controller uses the same pinned host and port for both connections.
Restrict the grant key to the operation `hourly-grant-v1`. Its forced
command runs the installed relay with three fixed arguments, a dedicated
runtime directory, the approved capture document and the registered
controller hostname's SHA-256 digest. The pinned SSH key authenticates the
controller. The digest checks that the intended controller was selected.
Install the relay and its imports in a root-owned, read-only location.
The relay runs as root with write access confined to its runtime directory.
Keep the directory, capture and all parent directories root-owned and
unwritable by group or others. The file reader needs read access to
`CAPTURE` and `AUTHORITY`, which is the runtime directory's `current` file.

The relay locks the directory for one job. The controller answers fresh
challenges with the live exclusion digest at startup, every 30 seconds
during active checks, and before the verification marker and ledger commit.
Each grant expires after 120 seconds. All batches must match the same
grant epoch. Disconnecting the relay withdraws
the grant. A broken connection, stale grant or changed policy stops the
operation. Check the controller head and both repositories before starting
again. If a crashed relay left a grant behind, verify ownership and reconcile
that interruption before clearing it. Never extend the old grant manually.

The controller verifies the receipt, member set, sizes, headers and hashes
before exposing any bytes from a batch. It keeps a single anonymous file
in the private capture directory and discards it when the next batch starts.
Allow 256 MiB per batch plus 65 bytes per member (at most 256 members).
A larger object travels alone and needs up to 3 GiB plus 65 bytes.
Budget separately for catalog data, Restic working space and memory.
Use encrypted scratch or unswapped private memory. Run the reader under
the writer account and keep the mount private. A missing transport,
incomplete read or failed unmount stops verification before the marker.
After an interruption, verify that the view is unmounted and reconcile
any pending snapshot before reusing the directory.

Restic uses the previous committed
payload snapshot as its explicit parent. A policy or configuration change
interrupts the operation. On a lost response, compare the independently
retained head with both repository inventories and the ledger before
continuing. Submitting the same capture again cannot advance the chain.

The optional [timer](systemd/session-hourly-protect.timer) invokes the
[controller service](systemd/session-hourly-protect.service) at 15 minutes
past each hour and catches up once after downtime. Keep it disabled until
the dedicated repositories, recovery material, independent admission feed,
source route and monitoring have been verified together. Installing the unit
files alone does not schedule any transfers. Keep daily protection in place.

The scheduled entry point requires `writer_input` set to `stream` and
`scheduled_request` set to an absolute controller file outside the spool
in a private directory. Independent custody must atomically supply a
controller-owned, mode 0400 regular file. Use the compact JSON encoding
from `hourly_recovery.canonical`, without a newline. In order, supply
`version` (integer 1), `payload` and `witness` (repository IDs), `policy`
(current exclusion digest), `previous` (trusted prior chain head) and
`capture` (independently approved capture digest). Keep it stable until the
run finishes. The timer cannot issue its own approval or select a capture
from the source listing.

For automatic delivery, the independent custodian can call
[`hourly_admission.send`](hourly_admission.py) after verifying the capture
and prior head. Pass the custodian's pinned SSH route, the tuple of payload
ID, witness ID and current policy digest, the prior chain head, the approved
capture digest and a guard that raises if custody changes. Use the same
route fields as the file transport with a separate identity restricted to
this operation. Supply `custody=` with the absolute path of the custodian's
own private [receipt ledger](hourly_ledger.py) on a separate machine. Initialize
it once for a new repository pair with the same policy digest. For an existing
pair, restore it from the independently verified receipt history. A missing
or pending predecessor prevents the custodian from sending the next request.
Never give this key to the publication or file sender.

Both `send` and `collect` require `recovery=` pointing to the same absolute,
private directory on separately protected recovery storage. Use a dedicated
directory per pair, owned by the custodian with mode 0700. The filesystem
must support locking, atomic rename and directory sync. The client refuses
the custody ledger's own filesystem. Verify independent failure domains
and encryption when provisioning the mount. A different filesystem alone
cannot prove either. Start empty for a new pair. For an existing pair,
install the independently verified portable history as `receipts.json`
with mode 0400 and check it against the separately held chain head.

Supply `anchor=` to both calls. This is a second private 0700 directory
on a third filesystem with the same locking and sync requirements. Maintain
it in a separate failure domain under trusted custody. Protect it against
rollback independently of the portable history. A filesystem check can
detect shared storage in some configurations but cannot prove independence.
Provision `head.json` once, mode 0400, using the exact output of
`hourly_admission.anchor_bytes(authority, head, capture)`. For a new pair
use `hourly_inventory.start_chain(*authority)` and `None` for the capture.
For an existing pair use the independently confirmed head and approved
capture. Never initialize a missing record automatically. Upgrade the
custodian and its caller together.

Restrict the controller side to the forced command
`/usr/bin/python3 -E -s -B /opt/agent-conversation-archive/hourly_admission.py`
under the controller account. Disable forwarding, PTYs, interactive access
and user startup commands. Only `hourly-admit-v1` is accepted. The controller
chooses the request path from its private configuration. The handoff checks
the policy and ledger under the writer lock and atomically installs the
request. It neither opens the repositories nor starts the writer.

An acknowledgement covers only delivery of the request. After a lost reply,
resend the identical pins. A pending request must be resolved before another
one can replace it. If the writer lock is busy, let that job finish and check
the ledger again. Keep the independent pins through reconciliation.

After the scheduled job finishes, use a second identity restricted to
`/usr/bin/python3 -E -s -B /opt/agent-conversation-archive/hourly_admission.py --receipt`
with the same SSH restrictions. This read-only handler accepts only
`hourly-receipt-v1` for the exact current request. It returns the request
digest, snapshot and marker IDs and committed chain head. It refuses
uncommitted generations, replaced requests and a busy writer.

Call `hourly_admission.collect(route, custody, authority, prior, expected, guard, recovery=directory, anchor=trusted)`
with this second route and the same custody path and independently held pins.
The custodian checks the response against the request, recomputes the chain
head, commits one receipt and reopens its ledger. Under a directory lock,
it verifies the previous portable history, atomically replaces it with
the extended history, syncs the directory and reads back the exact bytes.
Only then does it atomically advance the separate trusted head, sync its
directory and verify the result. Before admitting another generation,
`send` verifies both copies against the custody ledger. Keep the approved
capture digest independently available even if both mounts are lost.
After an interruption, repeat collection with the same pins. A repeated
confirmation adds no rows. If an earlier generation is missing, recover
the verified predecessor before retrying. Receipt collection alone cannot prove that the
encrypted data is still readable or that recovery material survived offsite.

Under the same nonblocking writer lock, a new request at the current
ledger head selects `append`. A matching durable pending pair selects
`reconcile`. An exact replay of the committed head selects `confirm`.
The latter two use read-only repository handles and require a fresh grant.
Neither advances the source clock. A stale, missing, replaced or conflicting
request stops the service without falling back to a new transfer. Check the
independent protection monitor for freshness even after successful confirmation.

For a lost reply after marker creation, use the controller's
`reconcile_configured(expected, prior)` with the same independently
retained capture digest and previous chain head. While a pair is pending,
the ledger withholds the current head, receipt export and permission to
begin another backup. Reconciliation takes the normal writer lock, opens
both repositories read-only and checks their membership, receipt binding,
publication order and exclusions. Bounded transfers require a fresh
grant for the same capture. If the original transaction already committed,
the controller confirms its result without appending anything. Otherwise
only the exact pending pair can finish. Neither path transfers session
files or creates another snapshot.

If the interruption preceded the durable pending record, or a marker,
payload or independent pin is missing, keep the material quarantined.
Do not reconstruct a pending record from repository listings or retry the
capture. A changed exclusion policy also requires separate reconciliation.

For an interrupted verifier, use the controller-side
[incremental readback](hourly_readback.py). Supply the independently
retained chain head and latest capture digest to `resume_configured` with
the configured history and explicit `files_only` scope. It checks the
[ledger](hourly_ledger.py), both repository inventories and the latest
marker. It reconstructs prior file and blob identities from that exact
encrypted snapshot and checks the marker, inventories, policy and head
again. An unpaired snapshot stops the next run. Preserve it for
reconciliation.

The returned predecessor can only guide the next `verify` call. A
successor must retain earlier observations and receipts, preserve source
bindings and keep each source checkpoint current. New or changed blob
lists require byte verification. Reusing prior identities does not test
whether old data is still readable. A [cold restore](hourly_stream.py)
checks the complete receipt sequence and reads all required bytes again.

#### Recover after losing the controller ledger

After each confirmed commit, retain the exact bytes returned by
[`hourly_ledger.export_receipts`](hourly_ledger.py) in private recovery
storage outside the controller. The export contains ordered snapshot,
marker and capture digests. Keep the trusted chain head, latest capture
digest, repository identities and current exclusion digest under
independent custody. Keep the credentials and current exclusions available
through the recovery procedure. A copy of the digest list alone cannot
establish which generation was last committed.

On an isolated recovery controller, configure read access to the dedicated
Backrest repositories. Leave scheduled writers disabled. Supply the
independently recovered current exclusion file as `purge_policy` or use
the independent recovery grant below. Mount the receipt and anchor
directories separately and keep private scratch outside both. Use
[`hourly_stream.send_mounted`](hourly_stream.py) for recovery from these mounts.

```python
send_mounted(history, scratch, recovery, anchor, authority, approved_capture,
             guard, sink, files_only=files_only, grant=grant, retention=retention)
```

Supply the trusted `(payload_id, witness_id, policy_digest)` tuple as
`authority` and a private output pipe as `sink`. Obtain the approved capture
from the operator decision outside both mounts so that rolling both back
cannot silently select a stale generation. The guard must raise if that
approval changes. The sender checks the full history against the trusted
head once and rechecks both directories and files at each policy check,
including before each transfer block. If a file disappears or is replaced,
discard the incomplete transfer and revalidate the recovery mounts.

For independently authenticated detached bytes, `hourly_stream.send_recovered`
requires the portable history and a separately supplied chain head.
It cannot observe changes to the original mounts on its own. The recovery
settings need no ledger path. The temporary ledger is removed when the
stream finishes or fails. No repository listing can replace the export.
The recovery sender verifies the portable ledger before loading repository
credentials or opening either store. For a receipt-only drill use
`hourly_stream.recovery_ledger(current_policy, scratch, raw, authority, chain, approved_capture)`
as a context manager. This verifies the operator inputs and checks the
policy again on exit. It cannot attest to repository contents.

For a persistent ledger rebuild, call
`hourly_ledger.restore_receipts(path, raw, authority, chain, current_policy, capture=approved_capture)`
on a new path in a private directory. Supply the approved capture from
the operator's separate record. Reading it from the last row of the export
would allow an older export and its matching historical head to pass
without checking the intended recovery point. Verify the restored head and
exact exported bytes before using it. Keep the original ledger untouched.

If the exclusion file is unavailable on the recovery controller, the
independent custodian must still have the current exclusion policy and
the confirmed receipt ledger. Use separate pinned SSH identities for the
recovery controller and reader. On each host restrict the grant key to
`hourly-recovery-grant-v1` with the fixed command
`python3 -B /path/to/hourly_grant.py --recovery RUNTIME CAPTURE_DIGEST POLICY_DIGEST CUSTODIAN_DIGEST`.
Use the same ownership and confinement rules as the transfer relay.
Set these three digests from independent custody, including the SHA-256
of the custodian hostname. No source capture document is required.

On the custodian, hold
`hourly_grant.recovery_channel(route, custody, authority, chain, expected, current)`
open for each host through the operation. Pass the confirmed ledger path
as `custody` and a callback that rereads the current policy digest as
`current`. Poll the live recovery job and call each lease's `current()`
at least every 30 seconds. A renewal checks the chain head and latest
receipt against custody. Any pending commit, changed head, mismatched
policy or lost grant stops verification. Pass the controller relay's
`RUNTIME/current` path as `grant` to the recovery sender. Omit `purge_policy`
only when using this grant. If both are supplied both must agree.
Keep all output private on any error, including a failed final renewal.

Send the pipe to `hourly_stream.receive_bound` on a fresh private reader
with its own current grant for the expected capture and matching scope.
For a replacement after an exclusion change, supply the independently
verified `retention=(proof, trusted_digest)` to the reader as well as the
sender. The reader compares the incoming catalog with the surviving history
before creating its output directory or accepting the first object.
Require both sides to finish successfully and check the rebuilt index
before using the result. Neither side enables collection. To check
incremental continuity separately, use the pairs and head callback from
`hourly_stream.rebuilt_history` inside its context with
`hourly_readback.resume`. Keep the resulting predecessor separate from
the controller's writable state.

[Private recovery](recover_index.py) checks current and historical file
owners, related sessions and original file references against exclusions
before accepting session bytes. For journal restores it also checks the
latest producer checkpoints and rejects retired receipts before transfer.
Historical manifest contents still require verification in quarantine.
During local hashing, the reader rechecks its grant every 8 MiB or 256
files, whichever comes first. A failed check stops recovery. Treat any
partial output as private quarantine and never serve it.

Before retiring a backup, use `hourly_readback.audit_configured` with
the configured history, independently retained chain head and explicit
`files_only` scope. It checks every retained snapshot against the current
exclusions, including owners, original file references, related sessions
and producer receipts. It checks the encrypted file listings without
reading session bodies. If the policy changes or a snapshot is missing,
stop and reconcile the discrepancy. This audit cannot verify physical
erasure, close a removal case or replace a cold restore.

#### Check preserved history after an exclusion change

Use [the private retention comparison](hourly_retention.py) while the old
published-files cut is still eligible. Only an operator already handling
an approved case can supply the original library plan. Under the library
lock, use the freshly computed plan that matched the approved digest and
the admitted catalog for that same state. Call
`freeze(view, tokens, expected, current_policy, approved=(job, approved_digest))`
with the existing exclusions, trusted capture digest and independent
policy reader. Without a case, omit `approved` to require preservation of
all earlier records. A shared prompt rewrite needs separate evidence and
stops this comparison.

Keep the resulting private bytes outside the repository being replaced.
Keep their SHA-256 digest under independent custody. Never reopen an
ineligible catalog to generate a missing baseline. For the dedicated
replacement pair, set `hourly_history.retention` to an object with an
absolute private file `path` and the independently held `sha256`. Keep
the setting with recovery configuration. Verification stops on a missing
file or conflicting proof. In isolated checks the same bytes and digest
can be passed together as `retention=(proof, trusted_digest)`.

For a pack-based restore, first audit the committed sequence with
`hourly_readback.audit_configured`. Pass the same proof and digest to
`hourly_readback.restore_published` on the controller and
`recover_index.rebuild_published` on the isolated reader. Both require
the `retention` keyword. Use `None` only for a pair with no retention
baseline. Resolve a configured proof with `hourly_retention.configured`
before calling the restore. Never substitute `None` if the file is
missing or fails verification. The controller checks the admitted catalog
before materializing objects. The reader repeats the comparison from its
own catalog reconstruction before opening restored object files. Neither
single-snapshot operation verifies earlier encrypted generations.

To exercise both checks, use the admitted `PUBLISHED_REVIEW` catalog
and its live `HOURLY_AUTHORITY` grant on an isolated Linux guest with
Restic and unswapped tmpfs. In [test_hourly_stream.py](test_hourly_stream.py)
run `PublishedStream.test_rebuild_requires_witness_and_all_restored_files`
and, with `HOURLY_PACK_REVIEW=1`,
`PublishedStream.test_pack_restore_checks_survivors_before_objects`.
The second test writes a temporary encrypted catalog with no object bodies.
An incomplete publication history must fail before the missing files are
examined. An intact history must still fail on those missing files.

With a retention proof configured, the writer checks the committed
predecessor before opening the next transfer. This catches an earlier
omission even if the new catalog restores the missing reference. The
writer checks the new catalog before requesting object bodies and
checks encrypted readback before creating a marker. The retained-history
audit compares every generation before recovery. Earlier publications,
attestations and surviving observations must match, including ownership,
links and origins. Shared objects must retain the other references. An
object unique to the removed rows must stay absent even under a new name.
After a removal, both sources must have a direct publication outside the
frozen baseline, newer than their respective last accepted receipts.
A later idle receipt may follow a fresh publication. An idle receipt alone
cannot carry an old publication across a removal. The [native idle
rehearsal](qualify_native_idle.py) checks this rule without modifying
exclusions. A successful comparison cannot authorize deletion, prove
erasure of the old repository or clear the legacy removal hold.

For a fast regression check, use two scheduled collections in which both
sources published changes under the same policy. In a private temporary
directory, save the two digest-only projections as `prior` and `current`.
Each contains `receipts`, the local `attestations` for the two heads,
`checkpoint_pins`, any `idle_pins` and `policy_digest`. Supply the
independently checked exclusion digest as `policy`. From this directory
of source code, run
`PUBLISHED_PINS=PRIVATE_DIR python3 -B -m unittest test_published_files.PublishedPins`
under the policy guard. Discard the temporary projections afterward.
This check reads no session bodies. It tests publication continuity and
refusal of incomplete advances. It cannot certify storage or removal.

The BB session and native session exporters can require an independent
custodian by passing `--witness-fd FD` from a trusted local launcher. Use a
fresh anonymous Unix socket pair per invocation. Pass only the producer end
to the exporter. In the independent custodian process use
[producer_witness.journal_original](exporters/producer_witness.py) with
the other end, the private R3 journal, its authenticated request and the
current exclusion set. Preserve the independent declaration and binding
outside the receiver. An unavailable declaration, changed policy, wrong
source or failed commit stops the witnessed export before tar delivery.
The regular hourly schedule has no automatic witness enrollment.

[The rehearsal](qualify_producer_witness.py) requires the separately
verified private R3 runtime on the import path, a fresh controller grant,
root-owned enrollment and declaration, and two independently approved BB
originals supplied privately. The default rehearsal exercises the first
journal write, retry, reopen and refusal paths without advancing the source.

With a private `replay` packet, the [pair check](qualify_witness_pair.py)
also runs the BB exporter, framed fleet relay and collector locally. A
refusal must stop the relay before it forwards a tar block. The packet supplies the
enrolled profile, the screened member payloads in manifest order and a
dedicated operator control socket. The operator receives the first receipt
on that socket and replies with `+` only after installing the independently
approved successor declaration bound to that receipt. The collector screens
the transmitted manifest before reconstructing deltas. The check compares
the original, transmitted and admitted documents separately, builds a new
index, verifies member bytes and confirms a publication followed by an idle
acknowledgment in a disposable journal. This checks historical BB replay.
Live delivery, independently enrolled native evidence and a complete hourly
recovery cut still need separate verification. An inherited local witness
socket does not cross SSH.

For SSH producers, install [producer_gate.py](exporters/producer_gate.py)
at the producer with a fixed, operator-owned command and route. The
restricted SSH command runs `python3 -I -B producer_gate.py ROUTE` with
absolute paths. The route has `argv` (the local exporter command),
`kind`, `binding`, `endpoint` (a local Unix socket), `custodian_uid`
and `scratch`. Keep the route and its parent directories under root
ownership. Never derive the route or command from the SSH request.

Under a separate non-root account on that producer, open `listener` in
a dedicated directory owned by the custodian. Allow producer traversal,
without directory write access. Call `serve_once` with the enrolled
producer UID, independent journal, kind, sequence and current exclusions.
Both peers check the other's OS identity. The custodian checks the
controller grant and independent declaration before authorizing export.
Only the local anonymous socket descriptor passes to the custodian.
Journal confirmation still needs the separate receiver admission proof.
An unavailable custodian, declaration or grant must stop collection.
Deploying these helpers alone does not enroll a scheduled source.

For a bounded controller-side check of historical attachments and projected
prompt histories, use [verify_drive_members.py](verify_drive_members.py).
Run `select READER DAILY HISTORY` on the verifier and retain its private
output as `REQUESTS`. Pipe those exact bytes to `controller POLICY` over the
authenticated operator route. Pipe the output to `check READER REQUESTS`.
Shared prompt files stay in controller memory. The verifier compares the
hash and length of each eligible ordered projection. The check refuses
policy changes and incomplete streams. Passing this check establishes
member readback only. It does not authenticate an unrelated publication
receipt or authorize a new import.

Use [checkpoint_proofs.py](checkpoint_proofs.py) for older publication
pins. Keep all intermediate streams private and check every process exit.

1. Run `reader WORK` on the archive reader. Save the hashed inventory as
   `PUBLISHED` on the verifier. Give `controller POLICY` a private JSON
   request on stdin with the independently selected full snapshot ID in
   `checkpoint`. Save its output as `ARCHIVED`. Only the first SQLite member
   is inspected in controller memory. The database stays on the controller.
2. Run `compare PUBLISHED ARCHIVED REQUEST` with that same request. The
   aggregate counts separate matching publication pins and member mappings
   from receipts that exist only locally. Comparison requires identical
   exclusions and complete input streams.
3. To verify member bytes, add a `select` array of full historical snapshot
   IDs to the comparison request. Pipe the resulting private plan to
   `readback POLICY` on the controller. Use small provider backfills only.
   Each selected snapshot streams in full and must be under 160 MiB.
   For a single backfill or rollout catchup under 1 GiB, the operator
   can explicitly select `readback POLICY --bounded-cut`.
   Require successful exit, a result for every requested snapshot and the
   completion record. Count unique object digests across overlapping
   selections only once. Neither operation verifies the whole checkpoint,
   proves all hourly objects recoverable or authorizes publication.

For larger histories, [checkpoint_batches.py](checkpoint_batches.py)
reads individual members. Use a private verifier directory and authenticated
operator pipes. Keep results in the same private environment as the plan.

1. Give `select PUBLISHED ARCHIVED REQUEST JOURNAL` the comparison request
   with all relevant legacy snapshots in `select` and the one to read in
   `snapshot`. Save stdout privately as `PLAN`. The default selection limits
   are 32 distinct objects and 1 GiB per invocation. Set `count` or `budget`
   (bytes) to lower either limit. A large single member can use an explicit
   budget up to 1,152 MiB. An empty selection stops before a controller read.
2. Pipe the exact plan to `controller POLICY` on the controller and pipe
   its output to `record PUBLISHED ARCHIVED REQUEST JOURNAL PLAN` on the
   verifier. Never expose this operator interface as an untrusted service.
   Run one batch at a time and check all exit codes.
3. A failed batch can contain complete, independently rehashed members.
   Rerun selection against the same private journal. The verifier checks
   policy, snapshot, path digest, file digest and length for every row
   before skipping a verified digest across snapshots. Use
   `summary PUBLISHED ARCHIVED REQUEST JOURNAL` to count distinct results.
   For objects checked by a separate procedure, an optional `defer` in
   the request holds the matching `policy` digest and an `objects` list of
   distinct in-scope file digests. Selection skips them. The summary
   counts them separately from verified journal rows. The journal tracks
   operator observations and cannot authorize a restore.

For multiple individual reads from one snapshot, pass `--series` to
both `select` and `record`. The controller accepts up to eight batches
sharing one verified listing. Each read still checks the exclusion
policy, original size, digest and repository exit. On interruption
reselect from the durable journal before retrying.

Use [checkpoint_groups.py](checkpoint_groups.py) to verify complete eligible
directories with one reader. Use the same private inputs and exclusive
journal as the individual member procedure.

1. Run `pending PUBLISHED ARCHIVED REQUEST JOURNAL` and pipe the result to
   `inventory POLICY` on the controller. Keep the returned hashed topology
   as `TREE` on the verifier. This path accepts up to four pending snapshots.
2. Save `select PUBLISHED ARCHIVED REQUEST JOURNAL TREE` privately as
   `PLAN`. Every file in a directory must be requested and outstanding.
   Verify each path even when multiple files share a digest. Record each
   distinct digest once. The limits of 512 files and 1 GiB per directory,
   256 directories and 8 GiB per pass apply before deduplication.
3. Pipe the plan to `controller POLICY` and the reply to
   `record PUBLISHED ARCHIVED REQUEST JOURNAL PLAN`. Check every process
   exit. The controller independently resolves and screens all members,
   streams file hashes and requires a clean repository exit for each
   directory. Reselect from the journal after interruption. Use individual
   reads for leftovers. These results establish byte readback only.

For a local receipt without an identical archived file, use
[checkpoint_prefixes.py](checkpoint_prefixes.py) on private operator pipes.
Build `candidates` from the published inventory and the authenticated
checkpoint. Use `select` to group targets by declared source and supply
only selected physical member hashes, source hashes, lengths and target
lengths keyed by digest to `measure` on the controller. Recompute the
selection independently and call `checked` after a clean controller exit.
Keep matches separate from the exact-member journal.

For direct observations, also run `reader WORK --direct-through STAMP`
with the exact timestamp from the original comparison, including its
time zone. Keep this private output separate and pass it to `candidates`
as `direct`. The reader checks the source prefix, local receipt and
exclusions. These observations can identify more targets for comparison.
They cannot stand in for missing producer originals. To consider a daily
capture outside the shared publication set, supply `captures` keyed by
snapshot with independently verified capture digests. The checkpoint
must attest the same digests.

The comparison hashes the entire source even for a short prefix. It can
also reproduce the BB event array with environment data suppressed or
the two absent BB override fields set to null. It accepts only exact
length and digest matches. A match demonstrates reproducible bytes.
Original delivery evidence and a working restore require separate checks.

Use [checkpoint_daily.py](checkpoint_daily.py) to reconcile the exact
snapshot listing, daily manifests and publication counts before applying
any of those matches to a daily comparison. Keep one controller reader.
Journal the primary selection first. Then select alternatives only for
unresolved digests and skip each previously tested target and input pair.
Verify a full response trailer even when all requested hashes appeared.

For Codex, [checkpoint_codex.py](checkpoint_codex.py) accepts only
index entries or byte ranges bound to observed members. It splits the
shared index in original order and screens each group before returning
hashes. Rollout checks require the original path key, session identity,
recorded offsets and complete source digest. Runtime stores stay outside
this check. Run `python3 -B checkpoint_summary.py PRIVATE` in the isolated
verifier to replay the journals and separate previously documented checks
from newly witnessed reads. The input directory contains sensitive
inventory hashes. Keep it private and retain the aggregate separately.

To check whether an hourly file catalog covers the remaining daily gaps,
use [checkpoint_coverage.qualify](checkpoint_coverage.py) in private
staging. Supply the comparison directory, independent watcher directory,
scheduled operation number, reviewed catalog directory and current grant.
The check replays the daily journals and matches every earlier observation
by publication, original member, path, digest and size. It rejects a lost
reference even when another session still uses the same bytes.

Read `full_scope` for the entire reviewed cut. It distinguishes journal
matches, separately held evidence, manifest declarations and unresolved
objects. Objects added since the baseline are counted separately, including
those with no daily match. Each group counts shared bytes once and splits
current from historical-only objects. The first publication time relative
to the daily cut helps distinguish collection lag from older gaps.
Neither a declaration nor a local readback proves a Drive-only restore.

For new hourly revisions, use [added_prefixes](checkpoint_supplement.py)
with the admitted cut and the same authenticated daily inventory. Screen
the matching members under the current exclusion policy. Require the
original session owner and member digest before reading a candidate.
Use the positive selections to read the encrypted members serially.
Keep the request, screening result and complete readback journal under
`extraPrefix`, `extraHints` and `extraJournal`, each followed by the
operation number, in the private comparison directory. Pass
`verify_additions=True` to `qualify` to replay this evidence. Only exact
matches from complete batches count toward `new_projection`. Keep
unmatched versions visible, including those newer than the daily cut.

For a partial encrypted rehearsal, pass a fresh private `scratch` directory
on unswapped tmpfs and the approved `caches` of session objects. Remove
that scratch directory after the run. Count the rehashed subset separately.
It cannot reduce the daily recovery shortfall or qualify as an offsite
restore. No producer database is needed for this comparison.

For the remaining files, pass [a private transfer](qualify_checkpoint_batches.py)
as `transfer` instead of `scratch`, keeping the same approved cache set.
The transfer needs its own empty private tmpfs directory and a trusted
operator pipe. The operator must check the requested receipt, policy,
exact sizes and observation hashes against the authorized scope and pin
the published generation before supplying bytes. Keep the pipe private.
Never print its requests or acknowledgments.

Each batch uses a fresh local encrypted repository. The guest discards
its plaintext input before restoring, verifies every digest and removes
the temporary repository before acknowledging the batch. The operator
retains the request digest and acknowledgments outside the guest. Only
resume after checking every earlier acknowledgment against the same
request and generation. The resumed run reports only its own reads.
Use `reconcile` with the independently recomputed request, final summary
and ordered acknowledgments to check the combined result. This tests
recovery from temporary copies and creates no durable backup.

For a scheduled originals run, use [daily_witness.py](daily_witness.py)
over a restricted operator pipe. Its controller observes a specific
successful Backrest operation and checks the committed snapshot, capture
digest, encrypted verification marker and acknowledgement from the
receiver configured by the delivery service. On the private observer
use `publish` with a dedicated Ed25519 signer and a private, single-writer
directory. On the watcher use `verify` with a separately pinned public key,
expected operation and independent clock. The age limit runs from the
original snapshot time. This signature attests to the observer's checks.
It provides no authority for a new capture, restoration or removal.
