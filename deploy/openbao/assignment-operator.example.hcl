# Example for the example service. The operator can attach its existing policy.
path "sys/policies/acl/service-manager-example" {
  capabilities = ["read"]
}
path "identity/entity/id/*" {
  capabilities = ["read"]
}
path "identity/group/name/managed-assignment-example.*" {
  capabilities = ["read", "create", "update", "delete"]
  allowed_parameters = {
    "type" = ["internal"]
    "policies" = ["service-manager-example"]
    "member_entity_ids" = []
    "name" = ["managed-assignment-example.*"]
  }
}

# RoleIDs identify roles; SecretID issuance is a separate privilege.
path "auth/approle/role/+/role-id" {
  capabilities = ["read"]
}
path "identity/lookup/entity" {
  capabilities = ["update"]
}
