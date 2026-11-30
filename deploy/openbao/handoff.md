# Individual vault logins from the task launcher

The trusted launcher reads the principal and expiry from the allocator's authenticated grant response. Its optional issuer uses the native OpenBao token role to mint a session for that principal. The allocator bearer stays on the allocator path. Service access comes from [manager assignment](assignment.md). Initial login alone grants no service data access.

## Install on the vault and trusted launcher

Install the [task token role](task-role.json) at `auth/token/roles/lab-task` and the [launcher policy](launcher-policy.hcl) on a dedicated launcher identity. Give the launcher's ordinary Bao CLI that machine login and its registered TLS endpoint and CA. Keep the launcher program, configuration and issuer credentials outside the task's control. Set `openbao_issuer` in its `lab-prepare-task` configuration to the absolute path of the installed [issuance program](issue-task-login). Launchers without this option retain their normal allocator workflow.

When the allocator issues a task grant, the launcher writes a private `openbao.wrap` into the task session. The wrapper is single-use, expires within 60 seconds, and can only be unwrapped at the configured vault. The contained session expires within 120 seconds of issuance and cannot be renewed. Pass the wrapping credential to the task on its existing private handoff. Never put it in logs, command arguments or a registry record. For example, with the task's normal Bao endpoint and CA configured:

```sh
set +x
BAO_TOKEN=$(cat "$task_session/openbao.wrap") bao unwrap -field=token |
    consumer-that-accepts-bao-token-on-stdin
```

When more time is needed, the trusted launcher runs `lab-prepare-task CONFIG TASK_REF --reuse --refresh-openbao`. This explicitly rotates the allocator credential as well. The consumer should read the currently published credential from its private session for subsequent allocator calls. Ordinary reuse of an active allocator session does not silently mint another wrapper. A failed vault issuance during rotation is reported even when the replacement allocator credential has already been published. Retry on the same task reference.

## Assign, withdraw and verify

Use the allocator-issued principal from the trusted control plane. The case-sensitive full principal is hashed into a stable OpenBao token-mount alias. Two independent managers must have different issuer principals. The trusted assignment operator can resolve the principal without accepting an entity ID from the task:

```sh
alias_name=$(deploy/openbao/issue-task-login --alias "$issued_principal")
deploy/openbao/assign-manager grant "$service" --task-alias "$alias_name" --accessor "$token_mount_accessor"
```

Use the same alias and accessor to withdraw the assignment when ownership ends. Retire the allocator credential when the task ends. Allocator credential revocation and vault group withdrawal are separate operations. Withdrawing the group cuts service rights on existing and subsequently issued vault sessions. Reusing a task reference identifies the same principal; retire obsolete memberships before transferring a task reference to another owner.

Use the [lifecycle check](verify-kv) on disposable siblings of the approved paths. The [staged handoff exercise](check-handoff.py) also checks single use, distinct entities, old and reissued sessions, a surviving peer, and a named policy change and rollback by a freshly logged-in [policy maintainer](policy-maintainer.example.hcl). It expects two authenticated grant summaries on stdin with only `principal` and `expires_at`. The test starts an isolated real Bao process. The maintainer is an administrative identity; the ability to change a policy's contents is powerful even when its name is fixed.
