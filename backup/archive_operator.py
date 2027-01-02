#!/usr/bin/env python3
"""Install as review or operator beside its private, same-named JSON file."""
import argparse
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile


def fleet_status(config, *, work=None):
    """Summarize the local sender without disclosing its commands, paths or checkpoints."""
    if config.is_symlink() or config.stat().st_uid != os.getuid() or config.stat().st_mode & 0o077:
        raise ValueError("Use a private sender configuration")
    policy = json.loads(config.read_bytes())
    if work is not None:
        from exporters import fleet_inventory
        if fleet_inventory.receiver_work(policy) != work.resolve(strict=True):
            raise ValueError("Fleet status belongs to another archive")
    file = Path(policy["state"]) / "fleet-health.json"
    if not file.exists():
        return dict(state="unobserved", ready=False, reachable_fresh=False)
    report = json.loads(file.read_bytes())
    summary = summarize_fleet(policy, report)
    if "local_receiver" in policy and summary["state"] == "incomplete" and not report.get("finished"):
        summary["collecting_count"] = len(policy["sources"])
        summary["collecting"] = collecting(file.parent, report.get("prior_clocks"), len(policy["sources"]))
    if "local_receiver" in policy and summary["state"] == "finished":
        from exporters import fleet_inventory
        settings = json.loads(Path(policy["local_receiver"]).read_bytes())
        if fleet_inventory.archive_space(settings)["low"]:
            summary.update(state="low-space", reachable_fresh=False, ready=False)
    return summary


def collecting(folder, clocks, sources):
    """A crashed attempt can leave a progress file. Require a live writer."""
    import fcntl
    if not isinstance(clocks, list) or len(clocks) != sources or not clocks:
        return None
    with (folder / "fleet.lock").open("rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return [{k: row[k] for k in ("source_tag", "observed", "received", "searchable")} for row in clocks]
    return None


def summarize_fleet(policy, report, *, current=None):
    revision = hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()
    if report.get("revision") != revision:
        return dict(state="configuration-changed", ready=False, reachable_fresh=False)
    finished = report.get("finished")
    state = "finished" if finished else "incomplete"
    if report.get("error") or report.get("failures"):
        state = "failed"
    receipts = report.get("receipts", {})
    current = current or datetime.now(UTC)
    hourly = "local_receiver" in policy
    failed_sources = []
    unverified = set()
    if hourly:
        # Installed alongside the VM controller. Revalidate census, scope,
        # indexing latency and observation age against the live policy.
        from exporters import fleet_inventory
        if finished:
            failed_sources = source_failure_marks((s["id"] for s in policy["sources"]),
                                                  receipts, report.get("failures", {}))
            if failed_sources:
                state = "failed"
        fresh = bool(receipts) and all(
            fleet_inventory.fresh(row, hourly=True, current=current) for row in receipts.values())
        if state == "finished" and fresh:
            accepted, unverified = fleet_inventory.assess_coverage(policy, report, current=current)
            if not accepted:
                state = "incomplete"
        elif finished and fresh and "inventory" in report and "census" in report:
            unverified = fleet_inventory.unverified_machines(policy, report)
    else:
        fresh = bool(receipts) and set(receipts) == {s["id"] for s in policy["sources"]} and all(
            0 <= (current - datetime.fromisoformat(row["observed"])).total_seconds() <= 900
            for row in receipts.values())
    if state == "finished" and not fresh:
        state = "stale"
    scoped = state == "finished" and report.get("reachable_fresh") is True
    cohort = (fleet_inventory.watch_cohort(fleet_inventory.watch_tag(s["id"]) for s in policy["sources"])
              if hourly else None)
    census_marks = {hashlib.sha256(b"missing-census\0" + name.encode()).hexdigest()[:12]
                    for name in unverified}
    evidence = hourly_evidence(receipts, census_marks) if hourly else None
    if failed_sources and evidence is not None:
        missing = {s["id"] for s in policy["sources"]} - receipts.keys()
        if missing:
            evidence["missing_tags"] = sorted(fleet_inventory.watch_tag(s) for s in missing)
    ready = scoped and report["ready"] is True and not report.get("gaps")
    coverage = None
    if hourly:
        ready = ready and fleet_inventory.whole_fleet_evidence(policy, receipts, report["inventory"])
        if finished and all(k in report for k in ("inventory", "census", "receipts")):
            coverage = fleet_inventory.coverage_counts(policy, report, current=current, scoped=scoped)
    return dict(state=state, started=report.get("started"), finished=finished, cohort=cohort,
                ready=ready, reachable_fresh=scoped, coverage=coverage,
                gaps=report.get("gaps", []), accepted_gaps=policy.get("accepted_gaps", []),
                failures=report.get("failures", {}), last_change=report.get("last_change", {}),
                last_success=report.get("last_success", {}),
                hourly_evidence=evidence,
                failed_sources=failed_sources,
                retained_only=sum(row.get("retained_only", 0) for row in receipts.values()))


def source_failure_marks(sources, receipts, failures):
    """Key incidents by source even if a failed exporter supplied no receipt."""
    configured = set(sources)
    missing = (configured - set(receipts)) | (configured & set(failures))
    return sorted(hashlib.sha256(b"missing-source\0" + s.encode()).hexdigest()[:12] for s in missing)


def hourly_evidence(receipts, census_marks=()):
    """Project original clocks and opaque marks, never paths or source commands."""
    import re
    from exporters.fleet_inventory import watch_clocks
    marks = set(census_marks)
    for record in receipts.values():
        values = record.get("coverage_marks")
        if (not isinstance(values, list) or len(values) > 512 or record.get("coverage_overflow") is not False
                or not all(isinstance(v, str) and re.fullmatch("[a-f0-9]{12}", v) for v in values)
                or len(set(values)) != len(values)):
            return None
        marks.update(values)
    return hourly_projection(watch_clocks(receipts), marks)


def hourly_projection(clocks, marks):
    """Bind the sizes at the exporting end, before the watcher receives the lists."""
    return dict(clocks=clocks, marks=sorted(marks), clock_count=len(clocks), mark_count=len(marks))


def route(suffix=".json", ssh=True):
    file = Path(__file__).with_suffix(suffix)
    if file.is_symlink() or file.stat().st_uid != os.getuid() or file.stat().st_mode & 0o077:
        raise ValueError("Use a private, operator-owned route file")
    cfg = json.loads(file.read_bytes())
    if not ssh:
        return None
    return cfg.get("query_user", "archive-writer"), ["ssh", "-T", "-oBatchMode=yes", "-oIdentitiesOnly=yes", "-oStrictHostKeyChecking=yes",
            "-oServerAliveInterval=15", "-oConnectTimeout=10", "-oUserKnownHostsFile=" + cfg["known_hosts"],
            "-i", cfg["identity"], "--", cfg["destination"]]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    ops = parser.add_subparsers(dest="op", required=True)
    search = ops.add_parser("search")
    search.add_argument("query")
    search.add_argument("--path", default="/")
    for option in ("machine", "started-from", "started-through", "model-provider", "model", "effort", "session-id", "parent-thread-id",
                    "child-thread-id", "project-id", "working-dir", "agent-role", "turn-id", "turn-model", "turn-effort",
                    "application", "lifecycle-owner-thread-id", "owned-thread-id", "source-thread-id", "fork-thread-id"):
        search.add_argument("--" + option)
    search.add_argument("--conversations", action="store_true", help="Return one hit per conversation with its verified mirrors")
    search.add_argument("--history", action="store_true", help="Include retained session revisions by exact pin")
    search.add_argument("--provider")
    listing = ops.add_parser("list")
    listing.add_argument("path", nargs="?", default="/")
    for cmd in (search, listing):
        cmd.add_argument("--offset", type=int, default=0)
    ops.add_parser("status")
    purge = ops.add_parser("purge", help="pass one removal request from stdin to the archive writer")
    purge.add_argument("--backups", action="store_true", help="to the encrypted backups instead")
    ops.add_parser("removal", help="run the installed case tool").add_argument(
        "command", nargs=argparse.REMAINDER, help="new, show, search, judge, place, review, apply or abandon")
    for name in ("read", "preview"):
        cmd = ops.add_parser(name)
        cmd.add_argument("path")
        cmd.add_argument("pin")
        if name == "preview":
            cmd.add_argument("--chunk", type=int, default=0)
    ops.add_parser("exec").add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.op == "removal":
        # The private route file names the program, its selectors and the other machines.
        cfg = Path(__file__).with_suffix(".removal.json")
        route(".removal.json", ssh=False)
        return subprocess.call([sys.executable, "-B", json.loads(cfg.read_bytes())["program"], "--config", str(cfg),
                                "--operator", str(Path(__file__).resolve()), *args.command])
    if args.op == "purge":
        _, ssh = route(".history.json" if args.backups else ".purge.json")
        return subprocess.call([*ssh, "purge-history" if args.backups else "purge"])
    query_user, ssh = route()
    if query_user == "session-review" and args.op == "exec":
        raise ValueError("This review endpoint is query-only")
    if args.op == "exec":
        if not args.command:
            parser.error("Provide a command")
        run = """set -eu
umask 077
exec 9</srv/agent-archive/library
flock -s 9
cd /srv/agent-archive/library/current
scratch=$(mktemp -d)
export HOME="$scratch" TMPDIR="$scratch"
trap 'rm -rf -- "$scratch"' EXIT
"$@"
"""
        return subprocess.call(ssh + [shlex.join(["sudo", "-n", "-u", "archive-reader", "--",
                                                  "sh", "-c", run, "review", *args.command])])
    req = dict(vars(args), op="collection-" + args.op, collection="1")
    if args.op == "search":
        req["include_providers"] = True
    if query_user == "session-review":
        program = ["session-query"]
    elif args.op in ("read", "preview"):
        program = ["sudo", "-n", "-u", "archive-reader", "--", "/usr/bin/python3", "-B",
                   "/srv/agent-archive/candidate/local_archive.py", "/srv/agent-archive/library", "serve"]
    else:
        program = ["sudo", "-n", "-u", query_user, "--", "/usr/bin/python3", "-I", "-B",
                   "/opt/agent-conversation-archive/archive_query.py"]
    with tempfile.TemporaryFile() as out:
        subprocess.run(ssh + [shlex.join(program)],
                       input=json.dumps(req).encode(), stdout=out, check=True)
        out.seek(0)
        if args.op == "read":
            if hashlib.file_digest(out, "sha256").hexdigest() != args.pin:
                raise ValueError("Digest mismatch")
            out.seek(0)
            shutil.copyfileobj(out, sys.stdout.buffer)
        else:
            result = json.load(out)
            if "error" in result:
                raise ValueError(result["error"])
            if args.op == "status" and "fleet" not in result:
                config = json.loads(Path(__file__).with_suffix(".json").read_bytes()).get("fleet_config")
                if config:
                    try:
                        result["fleet"] = fleet_status(Path(config))
                    except (ValueError, TypeError, KeyError, OSError):
                        result["fleet"] = dict(state="unavailable", ready=False, reachable_fresh=False)
            print(json.dumps(result))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Archive operator: {exc}")
