path "auth/token/create/lab-task" {
  capabilities = ["update"]
  required_parameters = ["entity_alias", "policies", "renewable", "ttl", "explicit_max_ttl"]
  allowed_parameters = {
    "entity_alias" = ["task-*"]
    "policies" = ["default"]
    "renewable" = []
    "ttl" = []
    "explicit_max_ttl" = []
  }
  min_wrapping_ttl = "1s"
  max_wrapping_ttl = "60s"
}
