# Reusable platform source and deployment boundaries

Status: finished, closed by the owner 2026-12-12. Production runs the Rust
backup collector, allocator and Tart worker from this repository, and the Mac
service helper and Tart recipe qualification were imported with parity checks.
The owner closed the open-ended remainder (packaging the Tart image setup,
whose source copy was not located, and reviewing each remaining private
integration) rather than carrying it: import another component only when it is
needed or changes, under the rules below.

## Outcome

Reusable home-lab infrastructure has maintained, reviewable source in this public
project. Operator-specific deployment glue has an explicit private source owner.
Neither public nor private Git stores credentials, live inventory or recovery archives.

## Source ownership

| Component | Source home and work required |
|---|---|
| Registry, dashboard, collector, browser terminal and reconciliation | Existing source in this repository; preserve current review branches and source ownership |
| Environment allocation and lifecycle | Reusable controller and provider adapters here, following [plan 0001](0001-renewable-test-environments.md); one reservation authority and a separate provider-mutation authorization boundary |
| Mac worker and service-management tooling | Reusable executor, reviewed setup/helper templates, stable automation identity procedures and image tooling here; audit existing helper source before import; signing identities, certificates, accounts and device assignments stay private |
| Central backup integration | The Python collector shipped from main and the [Rust port](0008-remove-python-and-javascript.md) now runs the enrolled production plans. Compare other deployed exporters and controller scripts with tracked source before extracting reusable hooks. Keep operator schedules, deployment manifests, credentials and recovery inputs private |
| Plex sync/maintenance, Alook deployment and mail dynamic DNS | Audit custom integration source and maintain deployment-specific units/templates privately; these use third-party products, not new internally authored Plex/Alook/DNS services |
| Device firmware and household configuration | Establish actual custom content and ownership first; publish reusable tooling only after review; household configuration remains private |
| Applications and shared services with existing repositories | Preserve their existing source owners; correct stale private registry pointers instead of importing duplicate code |

The original assessment found candidate gaps in maintained source ownership, not
proof that code had never appeared on another branch or account. A missing registered
repository pointer is unknown ownership, not permission to relocate code.

## Work

- [ ] Resolve each candidate's actual deployed revision, Git origin/history and owner
  through the authenticated registry and source checkout. Compare deployed files
  with source; keep private findings in operational records.
  The reviewed private integrations and [merged collector delivery](#verified-private-source-progress)
  have provenance evidence. Apply the same check to each remaining component before any import.
- [ ] Separate reusable code/templates from deployment values and incident scripts.
  Review for credentials, private catalog data, personal data, licensing and attribution.
  The collector separates generic export and provider code from private deployment
  profiles. The reviewed Apple helper and toolchain inputs have source and hash evidence.
  The [Mac service helper](../../../deploy/mac-service/README.md) now ships with an
  installer whose owner and prefix are parameters and a signing-identity script;
  the setup's service-specific migration steps stay private. Package the Tart
  image setup and review any additional device integration individually.
- [ ] Import one bounded reusable component at a time, with placeholders/secret
  references, source history where useful, and build/deployment/recovery instructions.
  The [scoped collector](../../../backup/README.md) is available on main. The
  [allocator source](../../../allocator/README.md) includes the Rust Tart
  worker; its capture tool was removed with checkpoints on 2026-12-06. The
  combined release is verified in production.
  On 2026-12-11 two Apple components were imported from the private source
  home at `0548cb9`. The service helper is byte-identical to the installed
  root-owned helper (SHA-256 `1a7c6822…`), and its macOS CI test checks
  that hash, the installer and each validation rule. The Tart recipe
  qualification (`4902c6e1…`, the registry's maintained qualification
  revision) ran unchanged from this tree against the production Mac. A
  disposable clone passed native Swift, Metal compute, simulator boot and the
  XCUITest tap, then was deleted and its registry record retired. Both are
  the owner's own code. The Tart image setup and any later exporter imports
  still require individual source and license review.
- [ ] Give deployment-specific assets a maintained private source home. Configuration
  backups provide recovery evidence, not a substitute for reviewed source ownership.
  The bounded operator-integration batch has a private home. Establish a home and
  ownership for remaining assets as they are verified.
- [ ] Verify source/deployment parity and backup coverage before updating registry
  source pointers; source relocation alone does not authorize deploying a changed build.
  The backup deployment record confirms source hashes and production restore evidence
  for the reviewed slice. Verify parity and recovery for each later delivery.
- [ ] Verify service code changes in a disposable VM against actual lab interfaces,
  and preserve stable state.
  The collector review exercised actual sources and encrypted restore, then was merged
  and promoted with staging cleanup. Apply the same gate to pending service changes.

## Verified private-source progress

The operator's private workspace now maintains reviewed Plex sync code/units, Alook
service/startup definitions, mail-ddclient unit and selected backup exporters/playbooks.
An initial 19 files were source/hash checked; seven additional integration definitions
or address/identity templates followed the dedicated-exporter review. Secrets, runtime
inventory and archives were excluded. Registry source pointers identify the private
source revision. This completes the bounded private source-home slice, not every
reusable component import or service recovery requirement above.

The backup collector, scoped source resolution and portable archive validation
were merged in [PR #1](https://github.com/csells/home-lab-registry/pull/1).
The new collector is running and the dedicated staging resources were retired.
The fleet qualification verified encrypted round trips for 17 remote collection
paths. A fresh comparison matched all five installed modules to the reviewed
source. Private SSH profiles preserve required tunnels and host-key aliases.
The deployment record owns current source identities, coverage and recovery
evidence. Disabled historical plans retain their archives.

Remaining source work covers packaging the Tart image setup and individual
review for integrations outside the verified component scope. The service
helper and recipe qualification were imported on 2026-12-11 (see Work).
The [Rust Tart worker](../../../allocator/rust/src/tart_worker.rs) and the
former [stopped-workspace capture](https://github.com/csells/home-lab-registry/blob/7d0be57/allocator/rust/src/bin/lab-tart-capture.rs)
had prepared-host and production checkpoint and replacement evidence for
one recipe. Capture was removed with checkpoints on 2026-12-06; the worker was
rebuilt from that change and exercised with a production Apple lease.
The running Tart worker executable matched a reviewed build and source
revision. The installed Mac service-management helper matched the tracked
private source byte for byte. The private Tart setup file has a retained
source revision and the prepared image has a pinned configuration hash.
The signed Tart release archive was installed into an empty directory
and matched the running provider. A fresh worker identity and credentials
preflighted the pinned template and verified role separation and an idle slot.
A disposable lease from that template reported macOS 26.6.2 (`25G83`), Xcode
27.0 (`27A266a`) and iOS Simulator 27.0 (`24A434`). The manifest served by
Apple's restore CDN confirmed the same macOS build and virtual Mac support.
Apple's Xcode catalog confirmed the same arm64 simulator build. A new Tart
guest booted from the matching Apple restore image with no Xcode installed.
It installed the Apple-signed Xcode application recovered from the enrolled
recipe, verified the same code-signing digest, and imported the exact
simulator runtime. Native Swift, Metal compute, and the simulator button
interaction passed. The live registry holds the build fingerprints and
test evidence. Keep private device settings, signing identities and
production helper authorization in operator deployment records.
The deployed device firmware matched the versioned upstream project and the
recorded factory build. The deployed television exporter matched the original
file hash in the reviewed private source manifest. The mail exporter's
authenticated installed bytes are tracked in a private source candidate,
with the same configured owner and an exact hash match. The code refers to
external deployment inputs.

Check the actual source revision, license and deployment parity before importing
each component. The private operations plan tracks
individual application and hardware recovery limits.

## Completion criteria

A fresh agent can locate the correct source revision and reproduce a bounded
component without mining transcripts or committing credentials. Published source
contains only reviewed reusable content. Actual deployment state and recovery
evidence remain in the registry and configured encrypted backup service.
