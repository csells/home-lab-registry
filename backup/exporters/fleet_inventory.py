"""Map live registry producer records to their archive sources and explicit exclusions."""
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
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


def receiver_work(config):
    """Bind controller health to the receiver and source scopes being queried."""
    path = Path(config["local_receiver"])
    if not path.is_absolute() or any("receiver" in s for s in config["sources"]):
        raise ValueError("Hourly collection requires a local receiver")
    settings = json.loads(path.read_bytes())
    for source in config["sources"]:
        binding = source["binding"]
        profile = settings["sources"][source["id"]]
        if binding != {field: profile[field] for field in ("kind", "machine", "scope")}:
            raise ValueError("Controller source does not match the local receiver")
    return Path(settings["work"]).resolve(strict=True)


def producer_bindings(policy, inventory):
    """A service may use a host census only when both registry records agree."""
    result = {}
    for name, row in inventory.items():
        spec = policy["producers"].get(name, {})
        owner = spec.get("census_owner", name)
        if owner != name:
            if (owner not in inventory or inventory[owner]["status"] != "enrolled"
                    or not row.get("host") or row["host"] != inventory[owner].get("host")):
                raise ValueError("Unverified shared census")
        result[name] = owner
    return result


def measure_profiles(sources, receipts, inventory, owners):
    measured = {}
    for source in sources:
        name, machine = source["id"], source["producer"]
        if name not in receipts:
            continue
        if name not in inventory[machine]["sources"]:
            raise ValueError("Wrong producer for receipt")
        group = measured.setdefault(owners[machine], dict(profiles=Counter(), stamps=[]))
        group["profiles"].update(receipts[name]["profiles"])
        group["stamps"].extend(receipts[name]["stamps"])
    for group in measured.values():
        group["stamps"].sort()
    return measured


def fresh(receipt, *, hourly=False, current=None):
    try:
        observed, received, searchable = (datetime.fromisoformat(receipt[k])
                                          for k in ("observed", "received", "searchable"))
        current = current or datetime.now(UTC)
        return (observed <= received <= searchable <= current
                and (searchable - observed).total_seconds() <= 900
                and (current - observed).total_seconds() <= (4500 if hourly else 900))
    except (KeyError, ValueError, TypeError):
        return False


def accepted_coverage(config, report):
    """Separate the reachable cohort from whole-fleet readiness. Never hide the gaps."""
    accepted = config.get("accepted_gaps", [])
    if not isinstance(accepted, list) or any(not isinstance(name, str) for name in accepted):
        raise ValueError("Expected named registry records")
    inventory = report["inventory"]
    unknown = {name for name, row in inventory.items() if row["status"] == "unknown"}
    if unknown - set(accepted) or any(inventory[name]["sources"] for name in unknown):
        return False
    if sorted(report["gaps"]) != sorted(f"{name} needs producer inventory reconciliation" for name in unknown):
        return False
    receipts = report["receipts"]
    sources = config["sources"]
    if (not report.get("finished") or report.get("error")
            or not receipts or report["failures"] or len(sources) != len(receipts)
            or set(receipts) != {s["id"] for s in sources}
            or not all(fresh(r, hourly="local_receiver" in config)
                       and all(r[field] == 0 for field in ("missing", "deferred", "issues"))
                       for r in receipts.values())):
        return False
    require_fleet({n: row for n, row in inventory.items() if n not in unknown}, receipts)
    # Reconstruct the comparison when reading saved evidence too. A success
    # flag from an earlier collection cannot certify a different inventory.
    owners = producer_bindings(config["producer_inventory"], inventory)
    measured = measure_profiles(sources, receipts, inventory, owners)
    for machine, row in inventory.items():
        if row["status"] == "inspected-empty":
            if report["census"].get(machine) != dict(profiles={}, stamps=[]):
                return False
        elif row["status"] == "enrolled":
            owner = owners[machine]
            if owner not in measured or measured[owner] != report["census"].get(owner):
                return False
    return True
