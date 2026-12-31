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

if __package__:
    from . import collect_plan
else:
    import collect_plan
import fleet_inventory
from fleet_inventory import accepted_coverage, fresh, measure_profiles, producer_bindings
import fleet_wire
import session_files


def local_route(source, receiver):
    """Keep the binding handshake and the existing single-writer protocol."""
    script = Path(__file__).resolve().parents[1] / "session_fleet.py"
    return dict(source, receiver=[sys.executable, "-E", "-s", "-B", str(script), receiver, source["id"]])


def relay(source, scratch, *, diagnostic=None, witness=None):
    """Forward a delta without a producer-side archive or unverified success marker."""
    name = source["id"]
    if diagnostic is None:
        diagnostic = {}
    diagnostic.pop("reason", None)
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
            with collect_plan.capture_stream(source["command"], scratch, request, 0, name,
                                             typed_status=True, witness=witness, diagnostic=diagnostic) as export:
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
            diagnostic["export_exit"] = exc.returncode
            diagnostic.setdefault("reason", session_files.EXPORT_ERRORS.get(exc.returncode, ("unknown",))[0])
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
        binding = policy["producers"].get(machine, {})
        command = binding.get("census_command")
        direct = "direct_census" in binding
        if (not direct and not command) or row["status"] not in ("unknown", "enrolled"):
            continue
        try:
            if direct:
                import guest_census
                if "census_command" in binding:
                    raise ValueError("Ambiguous census routes")
                data = guest_census.direct_census(machine, binding["direct_census"])
            else:
                raw = subprocess.check_output(command, stderr=subprocess.DEVNULL, timeout=75)
                data = json.loads(raw)
            reports[machine] = fleet_inventory.record_census(row, data)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            row["reason"] = "Recheck read-only census route and permissions"
    return reports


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
            route = local_route(source, config["local_receiver"]) if "local_receiver" in config else source
            result = relay(route, folder, diagnostic=diagnostic)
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
    # Membership can change between census and export. Recheck only the
    # affected owners once, without repeating any successful upload.
    changed = {n: inventory[n] for n in measured if n in reports and measured[n] != reports[n]}
    if changed:
        reports.update(census(policy, changed))
    for machine, row in inventory.items():
        owner = owners[machine]
        if row["status"] == "enrolled" and (owner not in reports or measured.get(owner) != reports[owner]):
            gaps.append(f"{machine} needs an independent matching profile census")
    return finish_collection(config, dict(progress, inventory=inventory, census=reports,
                                          receipts=receipts, failures=failures, gaps=gaps), healthy)


def finish_collection(config, report, healthy):
    """Recheck scope before publishing the result of an otherwise finished round."""
    inventory, receipts = report["inventory"], report["receipts"]
    gaps = list(report["gaps"])
    # A new machine or moved service during a long export invalidates this
    # round's coverage. Keep the receipts and leave exports to the next timer.
    if "local_receiver" in config:
        try:
            live = fleet_inventory.discover(dict(config["producer_inventory"], census_bindings=True))
            if fleet_inventory.changed_bindings(inventory, live):
                gaps.append("Registry producer bindings changed during collection")
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            gaps.append("Registry producer bindings could not be rechecked")
    ready = False
    if any(not fresh(r, hourly="local_receiver" in config) for r in receipts.values()):
        gaps.append("Source receipts exceeded the freshness interval")
    if healthy and not gaps and not report["failures"]:
        fleet_inventory.require_fleet(inventory, healthy)
        ready = fleet_inventory.whole_fleet_evidence(config, receipts, inventory)
    return dict(report, finished=now(), ready=ready, gaps=gaps)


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


def current_discovery(config, health, before, report):
    """Bind all hourly checks to the same registry and health observation."""
    policy = config["producer_inventory"]
    if "local_receiver" not in config or not policy.get("all_machines"):
        raise ValueError("Expected an hourly all-machine collector")
    live = fleet_inventory.discover(dict(policy, census_bindings=True))
    review = fleet_inventory.discovery_review(config, report, live)
    if health.read_bytes() != before:
        raise ValueError("Collection changed during review")
    return review


def check_discovery(config):
    """Read only the configured registry and one stable hourly health report."""
    health = Path(config["state"]) / "fleet-health.json"
    before = health.read_bytes()
    report = json.loads(before)
    if report.get("revision") != hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest():
        raise ValueError("Controller configuration changed")
    review = current_discovery(config, health, before, report)
    print(json.dumps(review))
    return review["fleet_current"]


def run(config, check=False, worker_source=None, reachable=False, resume_failed=False, hourly=False):
    if hourly or "local_receiver" in config:
        fleet_inventory.receiver_work(config)
    folder = Path(config["state"]).resolve(strict=True)
    revision = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
    health = folder / "fleet-health.json"
    if check or worker_source is not None or reachable:
        if "local_receiver" in config:
            settings = json.loads(Path(config["local_receiver"]).read_bytes())
            if fleet_inventory.archive_space(settings)["low"]:
                return False
        before = health.read_bytes()
        report = json.loads(before)
        if report.get("revision") != revision or not report.get("finished") or not report.get("receipts"):
            return False
        if "local_receiver" in config:
            review = current_discovery(config, health, before, report)
            if worker_source is None:
                return review["scoped_current" if reachable else "fleet_current"]
            if not review["scoped_current"]:
                return False
        if worker_source is not None:
            from worker_journal import final_proof
            source, = [s for s in config["sources"] if s["id"] == worker_source]
            proof = final_proof(Path(source["worker_directory"]))
            return (report["receipts"][worker_source].get("worker_proof") == proof
                    and accepted_coverage(config, report))
        if reachable:
            return report.get("reachable_fresh") is True and accepted_coverage(config, report)
        return (report["ready"] and not report.get("gaps")
                and fleet_inventory.whole_fleet_evidence(config, report["receipts"], report["inventory"])
                and accepted_coverage(config, report))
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
            if "local_receiver" in config:
                progress["prior_clocks"] = fleet_inventory.prior_clocks(previous, (s["id"] for s in config["sources"]))
            save(folder, progress)
        try:
            report = collect(config, folder, progress, resume=resume)
            report.pop("prior_clocks", None)
            if "local_receiver" in config:
                settings = json.loads(Path(config["local_receiver"]).read_bytes())
                report["space"] = fleet_inventory.archive_space(settings)
                if report["space"]["low"]:
                    report["ready"] = False
                    report["gaps"].append("Low archive space on " + ", ".join(report["space"]["low"]))
            report["reachable_fresh"] = accepted_coverage(config, report)
            if "local_receiver" in config and not report["reachable_fresh"]:
                report["ready"] = False
        except Exception as exc:
            if not resume_failed or "receipts" in progress:
                save(folder, dict(progress, finished=now(), error=type(exc).__name__, reachable_fresh=False))
            raise
        save(folder, report)
        print(json.dumps(dict(ready=report["ready"], received=len(report["receipts"]),
                              failures=len(report["failures"]), gaps=len(report["gaps"]),
                              reachable_fresh=report["reachable_fresh"])))
        return report["reachable_fresh"] if hourly else report["ready"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument("--hourly", action="store_true", help="Pull on the archive VM and enforce the enrolled cohort")
    checks.add_argument("--check", action="store_true")
    checks.add_argument("--check-discovery", action="store_true",
                        help="Compare live registry bindings with the last round without collecting")
    checks.add_argument("--check-reachable", action="store_true", help="Recheck only the explicitly accepted cohort")
    checks.add_argument("--check-worker", metavar="SOURCE", help="Compare sealed journals before teardown")
    checks.add_argument("--resume-failed", action="store_true", help="Retry sources with no receipt in a fresh round")
    args = parser.parse_args()
    os.umask(0o077)
    signal.signal(signal.SIGALRM, expired)
    try:
        config = json.loads(args.config.read_bytes())
        if args.check_discovery:
            sys.exit(0 if check_discovery(config) else 1)
        sys.exit(0 if run(config, args.check, args.check_worker,
                          args.check_reachable, args.resume_failed, args.hourly) else 1)
    except Exception as error:
        sys.exit(f"Fleet collection failed ({type(error).__name__})")
