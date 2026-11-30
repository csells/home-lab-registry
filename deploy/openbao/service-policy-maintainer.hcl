# For trusted vault policy administrators only. A policy author controls the
# contents of its policies; never attach this grant to a task or service agent.
path "sys/policies/acl/service-manager-*" {
  capabilities = ["create", "read", "update", "delete"]
}
