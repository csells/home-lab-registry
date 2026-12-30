"""Scheduled registry-driven collection. Each receiver owns its checkpoint."""
import argparse
from collections import Counter
from datetime import datetime, UTC
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile

import collect_plan
import fleet_inventory
import fleet_wire
import session_files


def relay(source, scratch, *, diagnostic=None):
    """Forward a delta without a producer-side archive or unverified success marker."""
    name = source["id"]
    if diagnostic is None:
        diagnostic = {}
    diagnostic.update(stage="connect", forwarded=0)
    with subprocess.Popen(source["receiver"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, start_new_session=True) as receiver:
        try:
            hello = dict(id=name, binding=source["binding"])
            fleet_wire.send(receiver.stdin, json.dumps(hello).encode())
            request = fleet_wire.receive(receiver.stdout, 128 * 1024**2)
            if not request:
                raise ValueError("Receiver refused the handoff")
            diagnostic.update(stage="export", checkpoint_bytes=len(request))
            with collect_plan.capture_stream(source["command"], scratch, request, 0, name, typed_status=True) as export:
                while block := export.read(fleet_wire.BLOCK):
                    diagnostic["stage"] = "upload"
                    fleet_wire.send(receiver.stdin, block)
                    diagnostic["forwarded"] += len(block)
            # A complete tar without a successful exporter exit is not a receipt.
            diagnostic["stage"] = "acknowledgement"
            fleet_wire.send(receiver.stdin, b"")
            receiver.stdin.close()
            result = json.loads(fleet_wire.receive(receiver.stdout, 65536))
            if receiver.stdout.read(1) or receiver.wait(timeout=30):
                raise ValueError("Receiver failed")
            return result
        except subprocess.CalledProcessError as exc:
            diagnostic.update(export_exit=exc.returncode,
                              reason=session_files.EXPORT_ERRORS.get(exc.returncode, ("unknown",))[0])
            raise
        finally:
            if receiver.poll() is None:
                try:
                    os.killpg(receiver.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def now():
    return datetime.now(UTC).isoformat()


def expired(*_):
    raise TimeoutError("Collection deadline exceeded")


def census(policy, inventory):
    """Recheck empty hosts as well. Discovering a store always reopens enrollment."""
    reports = {}
    for machine, row in inventory.items():
        command = policy["producers"].get(machine, {}).get("census_command")
        if not command or row["status"] not in ("unknown", "enrolled"):
            continue
        try:
            raw = subprocess.check_output(command, stderr=subprocess.DEVNULL, timeout=75)
            data = json.loads(raw)
            if data.get("homes", 1) < 1 or data["issues"] or data["unmatched"] or data["skipped"]:
                raise ValueError("Incomplete census")
            counts = Counter()
            stamps = []
            for item in data["profiles"]:
                if item["status"] == "observed":
                    n = item["files"] if "files" in item else item["sessions"]
                    if type(n) is not int or n <= 0:
                        raise ValueError("Invalid source count")
                    counts[item["provider"]] += n
                    stamps.append(item["inventory_stamp"])
                elif item["status"] != "no-matches":
                    raise ValueError("Inaccessible provider")
            reports[machine] = dict(profiles=counts, stamps=sorted(stamps))
            if not counts and not row["sources"] and row["status"] == "unknown" and row.get("active") is True:
                row.update(status="inspected-empty", reason="No matching session sources")
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            row["reason"] = "Recheck read-only census route and permissions"
    return reports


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


def collect(config, folder, progress, *, resume=None):
    policy = config["producer_inventory"]
    if not policy.get("all_machines"):
        raise ValueError("Require all-machine discovery")
    inventory = fleet_inventory.discover(dict(policy, census_bindings=True))
    owners = producer_bindings(policy, inventory)
    reports = census(policy, inventory)
    assigned = Counter(name for row in inventory.values() for name in row["sources"])
    sources = config["sources"]
    deadline = config.get("timeout_seconds", 900)
    if type(deadline) is not int or deadline < 1:
        raise ValueError("Provide a positive source timeout")
    if len({s["id"] for s in sources}) != len(sources):
        raise ValueError("Duplicate source")
    receipts, failures, healthy = {}, {}, set()
    if resume is not None:
        # A second upload from a successful source can overwrite a checkpoint
        # needed for rollback. Only resume the original, still-fresh round.
        if (resume["inventory"] != inventory or not resume["failures"]
                or resume["failures"].keys() & resume["receipts"].keys()
                or (resume["failures"].keys() | resume["receipts"].keys()) != {s["id"] for s in sources}
                or any(not fresh(r) or r["missing"] or r["deferred"] or r["issues"]
                       for r in resume["receipts"].values())):
            raise ValueError("Cannot resume a changed, partial or stale checkpoint")
        receipts.update(resume["receipts"])
        healthy.update(receipts)
    for source in sources:
        name = source["id"]
        if name in receipts:
            continue
        diagnostic = dict(stage="inventory")
        try:
            if assigned[name] != 1 or name not in inventory[source["producer"]]["sources"]:
                raise ValueError("Ambiguous producer binding")
            fleet_inventory.validate_sources(inventory, [name])
            signal.alarm(deadline)
            result = relay(source, folder, diagnostic=diagnostic)
            receipts[name] = result
            if result["missing"] or result["deferred"] or result["issues"]:
                failures[name] = "incomplete"
            elif not fresh(result):
                failures[name] = "late"
            else:
                healthy.add(name)
        except Exception as error:
            failures[name] = type(error).__name__
            progress.setdefault("diagnostics", {})[name] = diagnostic
        finally:
            signal.alarm(0)
        if name in healthy:
            progress["last_success"][name] = receipts[name]["searchable"]
            if receipts[name]["files"]:
                progress.setdefault("last_change", {})[name] = {
                    key: receipts[name][key] for key in ("observed", "received", "searchable")}
        progress.update(failures=failures, receipts=receipts)
        save(folder, progress)
    gaps = fleet_inventory.problems(inventory, healthy)
    measured = measure_profiles(sources, receipts, inventory, owners)
    for machine, row in inventory.items():
        owner = owners[machine]
        if row["status"] == "enrolled" and (owner not in reports or measured.get(owner) != reports[owner]):
            gaps.append(f"{machine} needs an independent matching profile census")
    ready = False
    if any(not fresh(r) for r in receipts.values()):
        gaps.append("Source receipts exceeded the freshness interval")
    if healthy and not gaps and not failures:
        fleet_inventory.require_fleet(inventory, healthy)
        ready = True
    return dict(progress, finished=now(), ready=ready, inventory=inventory, census=reports, receipts=receipts,
                failures=failures, gaps=gaps)


def fresh(receipt):
    try:
        observed, received, searchable = (datetime.fromisoformat(receipt[k])
                                          for k in ("observed", "received", "searchable"))
        current = datetime.now(UTC)
        return observed <= received <= searchable <= current and (current - observed).total_seconds() <= 900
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
    if (not receipts or report["failures"] or len(sources) != len(receipts)
            or set(receipts) != {s["id"] for s in sources}
            or not all(fresh(r) and all(r[field] == 0 for field in ("missing", "deferred", "issues"))
                       for r in receipts.values())):
        return False
    fleet_inventory.require_fleet({n: row for n, row in inventory.items() if n not in unknown}, receipts)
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


def save(folder, report):
    with tempfile.NamedTemporaryFile(dir=folder, mode="w", delete=False) as stream:
        json.dump(report, stream)
        stream.flush()
        os.fsync(stream.fileno())
    Path(stream.name).replace(folder / "fleet-health.json")
    descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def run(config, check=False, worker_source=None, reachable=False, resume_failed=False):
    folder = Path(config["state"]).resolve(strict=True)
    revision = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
    health = folder / "fleet-health.json"
    if check or worker_source is not None or reachable:
        report = json.loads(health.read_bytes())
        if report.get("revision") != revision or not report.get("finished") or not report.get("receipts"):
            return False
        if worker_source is not None:
            from worker_journal import final_proof
            source, = [s for s in config["sources"] if s["id"] == worker_source]
            proof = final_proof(Path(source["worker_directory"]))
            return (report["receipts"][worker_source].get("worker_proof") == proof
                    and accepted_coverage(config, report))
        if reachable:
            return report.get("reachable_fresh") is True and accepted_coverage(config, report)
        return report["ready"] and not report.get("gaps") and accepted_coverage(config, report)
    with (folder / "fleet.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        previous = json.loads(health.read_bytes()) if health.exists() else {}
        if previous.get("revision") != revision:
            previous = {}
        resume = previous if resume_failed else None
        if resume_failed and (not previous.get("finished") or not previous.get("failures") or previous.get("error")):
            raise ValueError("No failed collection available for this configuration")
        progress = dict(ready=False, started=now(), revision=revision,
                        last_success=previous.get("last_success", {}), last_change=previous.get("last_change", {}))
        if resume_failed:
            progress.update(started=previous["started"], resumed=now(),
                            previous_diagnostics=previous.get("diagnostics", {}))
        else:
            save(folder, progress)
        try:
            report = collect(config, folder, progress, resume=resume)
            report["reachable_fresh"] = accepted_coverage(config, report)
        except Exception as exc:
            if not resume_failed or "receipts" in progress:
                save(folder, dict(progress, finished=now(), error=type(exc).__name__, reachable_fresh=False))
            raise
        save(folder, report)
        print(json.dumps(dict(ready=report["ready"], received=len(report["receipts"]),
                              failures=len(report["failures"]), gaps=len(report["gaps"]),
                              reachable_fresh=report["reachable_fresh"])))
        return report["ready"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument("--check", action="store_true")
    checks.add_argument("--check-reachable", action="store_true", help="Recheck only the explicitly accepted cohort")
    checks.add_argument("--check-worker", metavar="SOURCE", help="Compare sealed journals before teardown")
    checks.add_argument("--resume-failed", action="store_true", help="Retry sources with no receipt in a fresh round")
    args = parser.parse_args()
    os.umask(0o077)
    signal.signal(signal.SIGALRM, expired)
    try:
        sys.exit(0 if run(json.loads(args.config.read_bytes()), args.check, args.check_worker,
                          args.check_reachable, args.resume_failed) else 1)
    except Exception as error:
        sys.exit(f"Fleet collection failed ({type(error).__name__})")
