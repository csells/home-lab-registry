# Vault administration. Service managers and task launchers must not receive this.
path "sys/policies/acl/service-manager-example" {
  capabilities = ["read", "update"]
}
