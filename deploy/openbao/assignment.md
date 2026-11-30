# Service manager assignments

Use the existing authenticated machine or human identity. OpenBao resolves its login alias to an entity ID. The trusted launcher or operator obtains that ID from the authenticated enrollment result and checks the alias and auth mount against the intended agent. An ID supplied by a prospective manager is insufficient evidence of identity. Every independently withdrawable manager needs a distinct entity.

The service owner approves the exact KV paths once. Publish those grants in a policy named `service-manager-<service-id>`. Both environment paths belong in that policy. A service that manages several disjoint roots can include all its owned paths. A credential reference on a consumer's registry card alone does not establish ownership. One existing policy is reused by all managers of a service. The assignment command performs zero policy writes.

Use a service-scoped assignment operator to grant or withdraw access. The example operator policy permits assignment of the example service's existing policy. Substitute the same canonical service ID throughout when preparing that operator's scope. Ordinary agents use their own normal sign-in. They do not receive an assignment operator credential.

```sh
deploy/openbao/assign-manager grant example --approle "$registered_role" --accessor "$registered_accessor"
deploy/openbao/verify-kv secrets home-lab/example/staging
deploy/openbao/assign-manager withdraw example --entity "$verified_entity_id"
```

For the default AppRole mount and RoleID alias convention, the operator resolves the registered role to its RoleID and looks up its authenticated entity under the registered accessor. Use a role unique to this agent. Record its entity ID at grant time for later withdrawal even if its login is retired. For another auth method, use `--entity` with an independently verified ID.

Run the first and last commands as the operator, and the middle command in the managing agent's session. The CLI inherits the configured native Bao login, TLS and endpoint. Each assignment is an internal OpenBao group containing one entity and one service policy. A repeat grant converges on the same record. Withdrawal deletes that record and verifies absence. Independent agents and different services have separate records. Withdrawal of service membership keeps the agent's other authorized work available. Check effective access through both open and fresh sessions. An older token policy or another group can independently grant rights and must be reconciled during migration.

The integration check starts its own temporary server on loopback and requires the real Bao executable, Python 3 and Bash. Run it in a disposable guest:

```sh
python3 deploy/openbao/check-assignments.py
```

After retiring initialization authority, the test assigns agents to two services, exercises both environments and verifies withdrawal with a surviving peer. It moves one agent between services and checks both its existing and newly issued tokens. A separate session expires naturally and signs in again as the same entity.

## Maintaining service policies

Use an independently authenticated vault administrator to install the [service policy maintainer grant](service-policy-maintainer.hcl) on a durable administrative identity. The grant allows creating, reading, updating and deleting service manager policies. A policy author chooses the contents of those policies, so this identity is the vault's full administrator. Agents on the Mac mini operator route use it to administer the vault; never give it to a workload. Service agents receive their service policy by assignment. Installation of assignment operators, auth roles and owner SSO mappings requires an administrator authorized for those objects.

Run `python3 deploy/openbao/check-policy-maintenance.py` in the disposable guest with the deployed Bao version on PATH. It initializes a private loopback vault with temporary Raft storage and retires bootstrap root. An ordinary administrator creates a new service policy. After restarting only that test process, a fresh login verifies the policy, updates it, rolls it back and deletes it. Routine service policy edits use the running vault. The restart tests persistence.

## Workload sign-ins

A staging or production workload that fetches its own secrets gets an AppRole named `workload-<registry-id>`. Its tokens carry only the `default` policy and it requires a SecretID. It reaches secrets only through a managed assignment, like an agent. The shared vault's service administrator holds this authority through the `service-manager-workload-enrollment` policy and its own managed assignment group. That policy allows only `default` token policies, requires a SecretID, and refuses custom RoleIDs and changes to roles outside `workload-*`. On VM100, with the administrator session in `BAO_TOKEN`:

```sh
deploy/openbao/workload-signin enroll "$record_id"                 # prints the RoleID
deploy/openbao/workload-signin secret-id "$record_id" > "$private_file"   # one-use SecretID
deploy/openbao/assign-manager grant "$service" --approle "workload-$record_id" --accessor "$approle_accessor"
deploy/openbao/workload-signin retire "$record_id" --service "$service" --accessor "$approle_accessor"
```

Deliver the RoleID and SecretID to the workload over its pinned route and keep them out of logs. To retire a workload, first withdraw each assignment, which ends service access for every open session immediately, then delete the role so no fresh login succeeds. Neither step restarts the vault or needs root. The workload's identity entity remains, inert, with no login route or membership. The AppRole mount accessor appears in any AppRole entity alias (`identity/entity/id/<id>`, `aliases[].mount_accessor`), including the administrator's own.

## Accepting a shared installation

1. Discover the running vault, seal, recovery and backup status, ordinary administrator login and owner mapping from the live registry. Record the vault start time and the exact installed role, policy and membership objects affected by the change. Keep a recoverable copy of their previous configuration and the most recent verified off-host snapshot reference.
2. Establish which identity can maintain each object through the normal endpoint. Service policy maintenance, trusted group assignment, launcher token-role configuration and human owner policy mapping are separate operations. The sample service policy maintainer covers the first operation. Qualify the route for each required operation before retiring installation authority. If the registry has no such identity, record the missing grant and use the separately authorized bootstrap procedure for that installation.
3. From a fresh administrative login, create a disposable service manager policy, update it, read it back, restore the original body and retire it. Verify the administrator can also maintain the intended assignment, launcher and owner bindings. Check fresh authentication and independent recovery of that administrator before closing bootstrap. Keep credential values off the registry card.
4. With an actual assigned agent and the owner's authenticated session, use uniquely named disposable siblings of the owned paths. Exercise both environments, conditional cross-principal updates, stale-version rejection, soft deletion, historical read and metadata purge. Withdraw and reassign an agent, reauthenticate it and check its old and fresh sessions while its peer remains active. Fetch the existing runtime credentials through their normal clients.
5. Verify cleanup of every disposable object, restored configuration and continued vault uptime. Record fresh-login results, the owner of each remaining action and the verified rollback point on the service card.
