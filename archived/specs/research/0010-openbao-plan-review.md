# Adversarial Review: service secret management rollout

## Decision

Conditionally proceed with implementation. Seven acceptance claims remain open. The first draft could have passed while two agents shared an identity, one participant lacked deletion, or a stale writer overwrote a newer edit. The revised [plan](../plans/archive/0010-service-secret-management.md) addresses these cases. Staging and production require independent evidence.

## Claim Ledger

Source references identify the original acceptance rows of plan 0010. Status describes the proposed outcome at review time.

| ID | Claim | Source | Status | Confidence | Actual proven scope | Blocking? | Closure evidence |
|---|---|---|---|---|---|---|---|
| C-001 | Independently identified managers receive assigned service rights | Plan C-001 | UNPROVEN | High | Trial signed the service name as subject | Yes | Two distinct managers on one service, third on another, vault decisions |
| C-002 | All existing service-owned paths work | Plan C-002 | UNPROVEN | High | Helper rejected a registered legacy root before transport | Yes | Leaf capability inventory, disposable sibling CRUD, fresh runtime reads |
| C-003 | SSO owner and agent each manage the full lifecycle | Plan C-003 | UNPROVEN | High | Original mixed-actor exercise cannot establish reciprocal rights | Yes | Each actor completes every operation, exchanges edits and handles a stale write |
| C-004 | One agent can be admitted, refreshed and retired independently | Plan C-004 | UNPROVEN | High | Trial had no same-service peer or withdrawal | Yes | Real admission and withdrawal with a fixed time limit covering assertion replay and existing sessions |
| C-005 | Administration survives bootstrap | Plan C-005 | UNPROVEN | High | Registry records no verified persistent administrator | Yes | Fresh operator applies and reverses representative configuration after installation login is retired |
| C-006 | A failed task close reports failure and permits retry | Plan C-006 | FALSIFIED | High | Shipping helper returned success on injected revoke failure | Yes | Forced error retains state; successful retry and independent access check |
| C-007 | Results transfer to the shared installation | Plan C-007 | UNPROVEN | High | Isolated test used its own signer and issued its own owner token | Yes | Same candidate and real integrations; staged and shared checks with cleanup |

Coverage: 7 load-bearing claims → Verification: 0 verified / 6 unconfirmed / 1 contradicted / 0 unchecked (7 total); Attribution: 0 supported / 7 uncited / 0 source-mismatched / 0 attribution-unconfirmed (7 total); artifact discloses its unverified claims: yes. All seven were targets without citations; reviewer evidence below was obtained independently.

## Findings (ranked, most decision-relevant first)

### [CONFIRMED] The trial cannot identify two managers of one service

- **Claim(s):** C-001, C-004.
- **Severity:** Blocker.
- **Refutation / check:** Read the recorded trial signer's claims, role binding and two-service loop. Inspect the normal client and the real registry's recorded assignment prerequisites.
- **Observed:** The service string was the subject. Reissuing a credential for it identified the same service. The shipping task helper selects a local prefix on a fixed machine role.
- **Evidence / oracle / provenance:** The original isolated trial and the [published client](https://github.com/csells/agent-skills/blob/7d655f1/skills/home-lab/scripts/obo_kv.py). The live registry explicitly marked trusted assignment and admission outstanding.
- **Counter-check / uncertainty:** Distinct production consumer identities already refresh successfully. They establish that machine login works for those consumers.
- **Impact:** Two green logins do not establish individual withdrawal.
- **Next action / closure evidence:** Bind assignments to independently authenticated principals. Withdraw one of two same-service managers, test unexpired login material and existing and renewable sessions through the fixed deadline, and show peer continuity.

### [CONFIRMED] Current rollout instructions have no verified policy installer

- **Claim(s):** C-005, C-007.
- **Severity:** Blocker.
- **Refutation / check:** Read the live operator route, recorded grants, pilot status and isolated fixture's owner construction.
- **Observed:** Bootstrap retirement was recorded, the admin pilot recorded parsing only, and the fixture minted its own owner session.
- **Evidence / oracle / provenance:** Live registry readback and provisioning fixture. No new administrative grant or owner session was exercised during review.
- **Counter-check / uncertainty:** A working administrator outside the registered routes could exist.
- **Impact:** Installing the candidate and using the deployed SSO binding remain dependencies.
- **Next action / closure evidence:** Establish initial authority, use dedicated staged bindings, prove a reversible post-bootstrap configuration write and rollback with a fresh operator session, then run the actual human login.

### [CONFIRMED] The original client tests could pass with partial rights or lost retry state

- **Claim(s):** C-002, C-003, C-006.
- **Severity:** Major.
- **Refutation / check:** Run the validator with the canonical and legacy roots. Execute the emitted close shell with a successful and a failing harmless revocation double. Compare the draft CRUD exercise with the operations it assigns to each actor.
- **Observed:** The helper rejected the legacy prefix. Both revocations returned zero and discarded state. The draft exercised only some operations per actor.
- **Evidence / oracle / provenance:** The shipping client above, its independently observed shell exit and filesystem state, and [caller contract](https://github.com/csells/acquire-service/blob/4682c37/tests/test_acquire_openbao.py).
- **Counter-check / uncertainty:** Local rejection proves a client mismatch only. A properly scoped native client could operate at that path. The failure injection establishes no leaked live token.
- **Impact:** A green mixed-actor demo and a printed cleanup message were insufficient.
- **Next action / closure evidence:** Test each actor end to end, include previous versions and an existing unrelated control, and independently verify loss of the closed session.

### [SUSPECTED] A multi-field update can accept a stale edit

- **Claim(s):** C-003.
- **Severity:** Major.
- **Refutation / check:** Trace the helper's expected version through both patch paths in the installed version's [CLI implementation](https://github.com/openbao/openbao/blob/v2.7.3/internal/command/kv_patch.go).
- **Observed:** The fallback reads again and uses the later version. The initial draft had no stale-editor case.
- **Evidence / oracle / provenance:** Upstream implementation and the helper command. A production race was not reproduced.
- **Counter-check / uncertainty:** Native patch can succeed directly. A missing patch capability alone does not establish an update failure.
- **Impact:** A successful write followed by correct readback need not preserve a concurrent editor's change.
- **Next action / closure evidence:** Use a single versioned snapshot and conditional write. Two editors start at the same version, one succeeds, one conflicts; compare field values and version count independently.

### [RULED OUT] A separate policy is inherently required for each agent

- **Claim(s):** C-001.
- **Severity:** Major.
- **Refutation / check:** Trace the two independently signed service subjects into the same auth role and policy in the recorded OpenBao trial. Compare existing distinct machine sign-ins.
- **Observed:** One role and templated policy handled both service subjects. The registry records independent refresh for deployed machine consumers.
- **Evidence / oracle / provenance:** Real server trial with a test signer, private registry and fixture; reviewers inspected the artifact and records for this pass.
- **Counter-check / uncertainty:** The trial did not represent two managers on one service, or a live human SSO login.
- **Impact:** A reusable policy remains viable.
- **Next action / closure evidence:** Retain server-side enforcement and repeat with actual assignments and paths.

## Next Evidence / Remediation

| Priority | Action | Type | Fixes | Owner/context | Closure evidence |
|---|---|---|---|---|---|
| 1 | Preserve retry state and expected versions | Fix implementation | C-003, C-006 | Client maintainer; small independent change | Red/green tests and actual CLI results |
| 2 | Identify trusted assignment writer and authoritative ownership | Fix implementation | C-001, C-002, C-004 | Identity and registry maintainers; highest scope risk | Real new principal, owned and unrelated paths, timed withdrawal and surviving peer |
| 3 | Stage normal owner and administration routes | Gather evidence | C-003, C-005 | Vault/SSO maintainer; determines installability | Fresh owner CRUD and representative operator change after installer retirement |
| 4 | Compare release and verify existing consumers | Change release decision | C-007 | Platform operator; defer shared rollout until staging passes | Candidate identity, rollback evidence, production result and cleanup |

## Scope & Calibration

Three independent reviewers checked assignment and withdrawal, client/data behavior, and deployment and staging. They inspected the live registry, the recorded OpenBao 2.7.3 trial, code for normal callers, and the actual helper at revision 7d655f1. Local shell probes exercised two revoke outcomes and two prefix conventions. The lead checked the registry operator runbook, repeated failing client tests and compared the plan to the fixture. Full production owner login, race reproduction, and withdrawal were outside this read-only review. No production credential contents or private inventory are included here. File, command, and capability evidence establishes the documented blockers; a newly registered issuer or operator route could close those prerequisites.
