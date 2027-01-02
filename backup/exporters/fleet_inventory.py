"""Map live registry producer records to their archive sources and explicit exclusions."""
from collections import Counter
from datetime import UTC, datetime
import hashlib
from pathlib import Path
import re
import shutil
import subprocess
import json


def discover(policy):
    argv = policy["registry_list_command"]
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        raise ValueError("Expected registry list command arguments")
    rows = json.loads(subprocess.check_output(argv, timeout=60))["services"]
    return registry_inventory(policy, rows)


def registry_inventory(policy, rows):
    """Apply the same bindings and exclusions to a single registry observation."""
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


def changed_bindings(previous, live):
    """Compare registry scope without mistaking a census result for a binding."""
    def binding(row):
        status = row["status"]
        if status == "inspected-empty" and row.get("active") is True and not row["sources"]:
            status = "unknown"
        return status, row.get("active"), row.get("host"), sorted(row["sources"])

    return {key for key in previous.keys() | live.keys()
            if key not in previous or key not in live or binding(previous[key]) != binding(live[key])}


def discovery_review(config, report, live):
    """Reconcile the last round with current membership without contacting producers."""
    if not report.get("finished") or report.get("error"):
        raise ValueError("No completed census")
    inventory = report["inventory"]
    changed = changed_bindings(inventory, live)
    scoped = not changed and report.get("reachable_fresh") is True and accepted_coverage(config, report)
    counts = coverage_counts(config, report, current=datetime.now(UTC), scoped=scoped)
    policy = config["producer_inventory"]
    owners = producer_bindings(policy, live)
    required = {owners[name] for name, row in live.items()
                if row["status"] in ("unknown", "enrolled")}
    routes = (policy["producers"].get(name, {}) for name in required)
    direct = sum(bool(route.get("direct_census")) and "census_command" not in route for route in routes)
    return dict(changed_bindings=len(changed), current_records=len(live),
                current_census_owners=len(required), configured_direct_routes=direct,
                last_round=counts, scoped_current=scoped,
                fleet_current=scoped and report.get("ready") is True and not report["gaps"]
                and whole_fleet_evidence(config, report["receipts"], inventory))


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


def archive_space(settings):
    """Sample each role separately. The index can be mounted under work."""
    reserve = settings.get("minimum_free_bytes", 1024**3)
    if type(reserve) is not int or reserve <= 0:
        raise ValueError("Archive free space reserve must be positive")
    work = Path(settings["work"])
    paths = {"work": work, "library": Path(settings["library"]), "index": work / "config"}
    available = {role: shutil.disk_usage(path).free for role, path in paths.items()}
    return {"free_bytes": available, "minimum_free_bytes": reserve,
            "low": [role for role, free in available.items() if free < reserve]}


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


def member_coverage_clear(policy, receipts):
    """A fresh census can coexist with an unresolved member or enrollment warning."""
    if "local_receiver" not in policy:
        return True
    return (bool(receipts) and set(receipts) == {s["id"] for s in policy["sources"]}
            and all(row.get("coverage_marks") == [] and row.get("coverage_overflow") is False
                    for row in receipts.values()))


def whole_fleet_evidence(policy, receipts, inventory):
    """A legacy empty result does not say which homes were inspected."""
    return member_coverage_clear(policy, receipts) and all(
        type(row.get("inspected_homes")) is int and row["inspected_homes"] > 0
        for row in inventory.values() if row["status"] == "inspected-empty")


def coverage_counts(policy, report, *, current, scoped):
    """Count records, distinct census owners and source receipts separately."""
    inventory = report["inventory"]
    statuses = Counter(row["status"] for row in inventory.values())
    excluded = sum(statuses[k] for k in ("excluded", "excluded-staging", "retired"))
    accepted = set(policy.get("accepted_gaps", []))
    empty = sum(row["status"] == "inspected-empty" and row.get("active") is True
                and not row["sources"] and type(row.get("inspected_homes")) is int
                and row["inspected_homes"] > 0 and report["census"].get(name) == dict(profiles={}, stamps=[])
                for name, row in inventory.items())
    bindings = policy["producer_inventory"]["producers"]
    owners = {bindings.get(name, {}).get("census_owner", name) for name, row in inventory.items()
              if row["status"] == "enrolled"}
    sources = {s["id"] for s in policy["sources"]}
    fresh_sources = sum(name in sources and fresh(row, hourly=True, current=current)
                        for name, row in report["receipts"].items())
    return dict(registry_records=len(inventory), excluded_or_retired=excluded,
                required_records=len(inventory) - excluded, enrolled_records=statuses["enrolled"],
                enrolled_census_owners=len(owners), empty_with_home_counts=empty,
                empty_unverified=statuses["inspected-empty"] - empty,
                unknown=statuses["unknown"], registry_missing=statuses["registry-missing"],
                accepted_unknown=sum(name in accepted and row["status"] == "unknown"
                                     and not row["sources"] and name not in report["census"]
                                     for name, row in inventory.items()),
                configured_sources=len(sources), fresh_receipts=fresh_sources,
                matched_sources=len(sources) if scoped else None)


def record_census(row, data):
    """A login-only observation can reveal sessions but cannot clear a machine."""
    measured = census_measurement(data)
    if row["status"] == "enrolled" and data.get("system_scope") is False:
        raise ValueError("Login-only result cannot verify an enrolled machine")
    if (not measured["profiles"] and not row["sources"] and row["status"] == "unknown"
            and row.get("active") is True):
        if (data.get("system_scope") is True and "homes" in data and "home_counts" in data
                and "states" in data):
            row.update(status="inspected-empty", reason="No matching session sources",
                       inspected_homes=data["homes"])
        else:
            row["reason"] = "Missing independent census of eligible homes"
    return measured


def watch_tag(source):
    """Keep source names out of the authenticated watcher response."""
    return hashlib.sha256(b"fleet-watch\0" + source.encode()).hexdigest()


def watch_cohort(tags):
    return hashlib.sha256(json.dumps(sorted(tags), separators=(",", ":")).encode()).hexdigest()


def watch_clocks(receipts):
    return [dict(source_tag=watch_tag(name), observed=row.get("observed"),
                 received=row.get("received"), searchable=row.get("searchable"))
            for name, row in sorted(receipts.items())]


def prior_clocks(previous, sources):
    """Keep the original times from a complete round during its successor."""
    receipts = previous.get("receipts", {})
    if (previous.get("reachable_fresh") is not True or not previous.get("finished")
            or previous.get("failures") or previous.get("error") or not receipts
            or set(receipts) != set(sources)):
        return None
    return watch_clocks(receipts)


def census_measurement(data):
    """An empty result needs the same producer evidence as a nonempty one."""
    if not isinstance(data, dict) or not isinstance(data.get("profiles"), list):
        raise ValueError("Malformed producer report")
    if "system_scope" in data and (type(data["system_scope"]) is not bool
                                   or "homes" not in data or "home_counts" not in data):
        raise ValueError("Incomplete home coverage")
    homes = data.get("homes", 1)
    if (type(homes) is not int or homes < 1
            or any(type(data.get(key)) is not int or data[key] != 0
                   for key in ("issues", "unmatched", "skipped"))):
        raise ValueError("Incomplete census")
    states = data.get("states")
    if (not isinstance(states, dict)
            or any(type(n) is not int or n <= 0 for n in states.values())):
        raise ValueError("Missing census totals")
    # Flattened Linux reports preserve account boundaries without identifying
    # users. An empty account contributes an explicit zero.
    sizes = data.get("home_counts", [len(data["profiles"])])
    if (not isinstance(sizes, list) or len(sizes) != homes
            or any(type(n) is not int or n < 0 for n in sizes)
            or sum(sizes) != len(data["profiles"])):
        raise ValueError("Missing census home boundaries")
    accounts = (i for i, size in enumerate(sizes) for _ in range(size))
    counts = Counter()
    stamps = []
    observed = Counter()
    seen = set()
    for account, item in zip(accounts, data["profiles"], strict=True):
        if not isinstance(item, dict) or item.get("status") not in ("observed", "no-matches"):
            raise ValueError("Inaccessible provider")
        n = item.get("files", item.get("sessions"))
        provider, stamp = item.get("provider"), item.get("inventory_stamp")
        if (type(n) is not int or n < 0 or (n > 0) != (item["status"] == "observed")
                or not isinstance(provider, str) or not provider
                or not isinstance(stamp, str) or not re.fullmatch(r"[0-9a-f]{64}", stamp)
                or item.get("unclassified", 0)
                or (not n and item.get("sessions", 0))):
            raise ValueError("Invalid profile measurement")
        # Stamps include home-relative paths. The same stamp can legitimately
        # occur on separate login accounts in a multi-home report.
        if (account, stamp) in seen:
            raise ValueError("Repeated profile")
        seen.add((account, stamp))
        observed[item["status"]] += 1
        if n:
            counts[provider] += n
            stamps.append(stamp)
    if dict(observed) != states:
        raise ValueError("Incomplete census rows")
    return dict(profiles=counts, stamps=sorted(stamps))


def census_issues(producers, inventory, census, accepted):
    """Identify each unverified machine, even when several fail at once."""
    issues = (producers.keys() | census.keys()) - inventory.keys()
    for machine, row in inventory.items():
        status = row["status"]
        if status not in {"enrolled", "unknown", "excluded", "excluded-staging",
                          "retired", "inspected-empty"}:
            issues.add(machine)
        elif status == "inspected-empty":
            if (row.get("active") is not True or row["sources"]
                    or census.get(machine) != dict(profiles={}, stamps=[])):
                issues.add(machine)
        elif status == "enrolled":
            if row.get("active") is not True or not row["sources"]:
                issues.add(machine)
        elif machine in census or (status == "unknown" and (machine not in accepted or row["sources"])):
            # An exception permits absence only. A login-only measurement
            # cannot turn an unknown machine into an inspected empty one.
            issues.add(machine)
    return issues


def unverified_machines(config, report):
    """Reconcile real measurements once per owner, including shared hosts."""
    policy = config["producer_inventory"]
    inventory, census = report["inventory"], report["census"]
    issues = census_issues(policy["producers"], inventory, census, config.get("accepted_gaps", []))
    missing = {s["producer"] for s in config["sources"]
               if s["producer"] not in inventory or s["id"] not in inventory[s["producer"]]["sources"]}
    if missing:
        return issues | missing
    owners = producer_bindings(policy, inventory)
    # A missing export already has its own incident. Only compare profiles
    # for owners whose entire set of exports arrived.
    incomplete = {owners[s["producer"]] for s in config["sources"] if s["id"] not in report["receipts"]}
    measured = measure_profiles(config["sources"], report["receipts"], inventory, owners)
    enrolled = {owners[name] for name, row in inventory.items() if row["status"] == "enrolled"}
    for owner in enrolled:
        if owner not in census:
            issues.add(owner)
        elif owner not in incomplete and (owner not in measured or measured[owner] != census[owner]):
            issues.add(owner)
    return issues


def accepted_coverage(config, report):
    """Separate the reachable cohort from whole-fleet readiness. Never hide the gaps."""
    return assess_coverage(config, report)[0]


def assess_coverage(config, report, *, current=None):
    """Return the scoped verdict and its machine incidents from one comparison."""
    accepted = config.get("accepted_gaps", [])
    if not isinstance(accepted, list) or any(not isinstance(name, str) for name in accepted):
        raise ValueError("Expected named registry records")
    inventory = report["inventory"]
    issues = unverified_machines(config, report)
    if issues:
        return False, issues
    unknown = {name for name, row in inventory.items() if row["status"] == "unknown"}
    if sorted(report["gaps"]) != sorted(f"{name} needs producer inventory reconciliation" for name in unknown):
        return False, issues
    receipts = report["receipts"]
    sources = config["sources"]
    if (not report.get("finished") or report.get("error")
            or not receipts or report["failures"] or len(sources) != len(receipts)
            or set(receipts) != {s["id"] for s in sources}
            or not all(fresh(r, hourly="local_receiver" in config, current=current)
                       and all(r[field] == 0 for field in ("missing", "deferred", "issues"))
                       for r in receipts.values())):
        return False, issues
    require_fleet({n: row for n, row in inventory.items() if n not in unknown}, receipts)
    return True, issues
