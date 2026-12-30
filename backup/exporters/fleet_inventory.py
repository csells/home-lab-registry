"""Map live registry producer records to their archive sources and explicit exclusions."""
import re
import subprocess
import json


def discover(policy):
    argv = policy["registry_list_command"]
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        raise ValueError("Expected registry list command arguments")
    rows = json.loads(subprocess.check_output(argv, timeout=60))["services"]
    capabilities = set(policy["producer_capabilities"])
    if policy.get("all_machines"):
        capabilities.add("machine")
    mappings = policy["producers"]
    result = {}
    seen = set()
    for row in rows:
        identity, spec = row["id"], row["spec"]
        if identity in seen:
            raise ValueError("Duplicate registry producer identity")
        seen.add(identity)
        if identity not in mappings and not capabilities.intersection(spec.get("capabilities", [])):
            continue
        binding = mappings.get(identity, {})
        if not re.fullmatch(r"[A-Za-z0-9_-]+", identity):
            raise ValueError("Invalid producer identity")
        lifecycle = spec.get("lifecycle")
        if lifecycle == "retired":
            status = "retired"
        elif (set(spec.get("capabilities", [])) & set(policy.get("staging_capabilities", []))
              or binding.get("staging") is True):
            status = "excluded-staging"
        elif binding.get("excluded_reason"):
            status = "excluded"
        elif lifecycle != "active" or not binding.get("sources"):
            status = "unknown"
        else:
            status = "enrolled"
        if not isinstance(binding.get("sources", []), list):
            raise ValueError("Producer sources must be an array")
        result[identity] = {"status": status, "sources": binding.get("sources", []),
                            "reason": binding.get("excluded_reason"), "registry_revision": row["revision"]}
        if policy.get("census_bindings"):
            result[identity].update(host=spec.get("host"), active=lifecycle == "active")
    for identity in mappings.keys() - seen:
        result[identity] = {"status": "registry-missing", "sources": mappings[identity].get("sources", [])}
    return result


def validate_sources(inventory, sources):
    allowed = {source for row in inventory.values() if row["status"] == "enrolled" for source in row["sources"]}
    excluded = {source for row in inventory.values() if row["status"] != "enrolled" for source in row["sources"]}
    sources = set(sources)
    if sources - allowed or sources & excluded:
        raise ValueError("A configured archive source is excluded or lacks an active producer binding")


def problems(inventory, captured):
    findings = []
    for name, row in inventory.items():
        if row["status"] in ("unknown", "registry-missing"):
            findings.append(f"{name} needs producer inventory reconciliation")
        if row["status"] == "enrolled" and set(row["sources"]) - set(captured):
            findings.append(f"{name} lacks an enrolled source capture")
    return findings


def require_fleet(inventory, sources):
    """Session-only receipts need independent, unambiguous producer coverage."""
    if not inventory:
        raise ValueError("Session exports require a registry producer inventory")
    captured = set(sources)
    validate_sources(inventory, captured)
    if problems(inventory, captured):
        raise ValueError("Unreconciled producer inventory")
    assigned = [source for row in inventory.values() if row["status"] == "enrolled" for source in row["sources"]]
    if len(assigned) != len(set(assigned)) or set(assigned) != captured:
        raise ValueError("Ambiguous producer bindings")
