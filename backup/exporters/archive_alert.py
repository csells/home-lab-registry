#!/usr/bin/env python3
"""Deliver state changes from the archive freshness probe by authenticated SMTP."""

import argparse
from contextlib import contextmanager
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import smtplib
import ssl
import subprocess
import sys
import time

if __package__:
    from .purge_receipt import receipt
else:
    from purge_receipt import receipt

MESSAGES = {
    "space": "The local archive is below its free-space reserve.",
    "scratch": "Search index maintenance needs more temporary space. The writer will retry automatically.",
    "maintenance": "Search index maintenance failed or stopped early. Check the writer log. The next index job will retry.",
    "index": "The search index is behind the latest capture.",
    "backup": "The archive lacks a recent backup.",
    "hourly-unverified": "The controller could not confirm the hourly backup and its verification marker.",
    "hourly-overdue": "An hourly backup source has passed its freshness limit.",
    "restore": "The archive lacks recent independent restore evidence.",
    "stale": "The last verified archive capture is outside the permitted freshness window.",
    "incomplete": "Archive coverage or publication is incomplete. Check the private monitor report.",
    "failed": "The archive capture or health check failed. See the private monitor log.",
}


@contextmanager
def submission(args):
    auth = json.loads(args.smtp_credential.read_bytes())
    with smtplib.SMTP_SSL(args.smtp_host, args.smtp_port, timeout=30, context=ssl.create_default_context()) as smtp:
        smtp.login(auth["username"], auth["password"])
        yield auth["username"], smtp.send_message


def run(args: argparse.Namespace, *, transport=submission, current=None) -> int:
    os.umask(0o077)
    with args.state.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        details = set()
        daily = {}
        status = probe_status(args, details, current=current, daily=daily)
        if status == "active":
            # The committed snapshot passed its own check. Delivery can still
            # be broken, and activity must not clear an earlier incident.
            problems = delivery_problems(args.delivery, args.staging, details) if args.delivery else set()
            return notify(args, problems, transport, preserve=True, details=details) if problems else 0
        preserve = ((not args.local and status in ("failed", "stale"))
                    or status in ("hourly-unverified", "hourly-overdue"))
        if args.delivery:
            problems = delivery_problems(args.delivery, args.staging, details)
            status = ({status} if status else set()) | problems
        return notify(args, status, transport, details=details, preserve=preserve, daily=daily)


def delivery_problems(config, staging, details=None):
    """A fresh backup can still be absent from the search library."""
    try:
        delivery = json.loads(config.read_bytes())
        report = json.loads(subprocess.check_output([*delivery["receiver"], "health"],
                                                     timeout=60, stderr=subprocess.DEVNULL))
        latest = staging / "committed-snapshot"
        snapshot = latest.read_text().strip()
        grace = delivery.get("delivery_grace_seconds", 0)
        problems = report["problems"]
        if details is not None:
            details.update(read_marks(report))
        if (not re.fullmatch("[a-f0-9]{64}", snapshot) or type(grace) is not int or grace < 0
                or not isinstance(problems, list) or not all(isinstance(p, str) for p in problems)):
            raise ValueError("Invalid archive delivery state")
        # A purge changes the encrypted ID without publishing new observations.
        # Only the receipt for this exact replacement can attest its delivery.
        if record := receipt(staging, snapshot):
            snapshot = record["original"]
        if report["snapshot"] != snapshot and time.time() - latest.stat().st_mtime >= grace:
            problems.append("index behind capture")
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as error:
        print(f"Archive delivery check failed ({type(error).__name__})", file=sys.stderr)
        return {"index"}
    return local_problems(problems) if problems else set()


def read_marks(report):
    values = report.get("marks", [])
    if not isinstance(values, list) or not all(isinstance(v, str) and re.fullmatch("[a-f0-9]{12}", v) for v in values):
        raise ValueError("Invalid coverage marks")
    return set(values)


def hourly_status(fleet, details, *, current=None):
    status, marks = _hourly_result(fleet, current=current)
    if marks:
        details.update(marks)
    return status


def _hourly_result(fleet, *, current=None):
    """Verify age on the independent watcher, even for a replayed green response."""
    if __package__:
        from .fleet_inventory import fresh, watch_cohort
    else:
        from fleet_inventory import fresh, watch_cohort

    def complete(clocks, count, missing=()):
        if (not isinstance(clocks, list) or not (clocks or missing)
                or type(count) is not int or len(clocks) != count):
            return False
        tags = [row.get("source_tag") for row in clocks if isinstance(row, dict)]
        if len(tags) != count:
            return False
        tags.extend(missing)
        return (all(isinstance(tag, str) and re.fullmatch("[a-f0-9]{64}", tag) for tag in tags)
                and len(set(tags)) == len(tags) and watch_cohort(tags) == fleet.get("cohort"))

    if fleet.get("state") == "incomplete" and not fleet.get("finished") and fleet.get("collecting"):
        from datetime import UTC, datetime
        current = current or datetime.now(UTC)
        try:
            start = datetime.fromisoformat(fleet["started"])
            clocks = fleet["collecting"]
            if not complete(clocks, fleet.get("collecting_count")):
                return "failed", None
            if not all(
                    fresh(row, hourly=True, current=current) and datetime.fromisoformat(row["searchable"]) <= start
                    for row in clocks):
                return "stale", None
            return ("active" if 0 <= (current - start).total_seconds() <= 900 else "failed"), None
        except (TypeError, KeyError, ValueError):
            return "failed", None
    evidence = fleet.get("hourly_evidence")
    if not isinstance(evidence, dict):
        return "failed", None
    clocks = evidence.get("clocks")
    # A missing source prevents recovery, but must not hide a new omission
    # reported by a different source in the same completed attempt.
    missing = evidence.get("missing_tags", [])
    if not isinstance(missing, list) or (missing and (
            fleet.get("state") != "failed" or not fleet.get("finished")
            or not isinstance(fleet.get("failed_sources"), list) or len(missing) > len(fleet["failed_sources"]))):
        return "failed", None
    if (not complete(clocks, evidence.get("clock_count"), missing) or type(evidence.get("mark_count")) is not int
            or "marks" not in evidence):
        return "failed", None
    try:
        marks = read_marks(evidence)
    except ValueError:
        return "failed", None
    if (len(marks) != evidence["mark_count"] or len(marks) != len(evidence["marks"])
            or (marks and not clocks)):
        return "failed", None
    if not all(fresh(clock, hourly=True, current=current) for clock in clocks):
        return "stale", None
    if fleet.get("state") != "finished" or fleet.get("reachable_fresh") is not True:
        return "failed", marks
    return ("incomplete" if marks else None), marks


def watched_fleet(fleet, checkpoint, details, *, current=None):
    """Reject older completed rounds even while both rounds are fresh."""
    from datetime import UTC, datetime
    current = current or datetime.now(UTC)
    sources = read_marks({"marks": fleet.get("failed_sources", [])})
    if sources and (fleet.get("state") != "failed" or not fleet.get("finished")
                    or len(sources) != len(fleet["failed_sources"])):
        raise ValueError("Invalid failed source evidence")
    status, marks = _hourly_result(fleet, current=current)
    # An empty set is verified coverage. None cannot anchor a checkpoint:
    # a repaired projection of the same attempt must still be admissible.
    # Legacy failures without member telemetry have only source evidence.
    legacy = "hourly_evidence" in fleet and fleet["hourly_evidence"] is None
    # A finished round can fail inventory reconciliation even when all its
    # receipts arrived. Preserve fresh, fully validated member warnings and
    # reject rollback just as for a failed source. Do not advance on a
    # truncated projection, live progress or a mutable low-space overlay.
    completed_failure = fleet.get("finished") and (
        (fleet.get("state") == "failed" and (marks is not None or legacy))
        or (fleet.get("state") == "incomplete" and marks))
    if status in ("failed", "stale") and not completed_failure:
        return status
    prior = last = completed = None
    if checkpoint.exists():
        prior = json.loads(checkpoint.read_bytes(), object_pairs_hook=_unique)
        if (not isinstance(prior, dict) or set(prior) not in ({"finished", "digest"},
                                                             {"finished", "digest", "completed"})
                or not re.fullmatch("[a-f0-9]{64}", prior["digest"])):
            raise ValueError("Invalid collection checkpoint")
        last = datetime.fromisoformat(prior["finished"])
        previous = prior.get("completed", prior["finished"])
        if previous is not None:
            completed = datetime.fromisoformat(previous)
            if completed > last:
                raise ValueError("Invalid collection checkpoint")
    if status == "active":
        if last is not None and datetime.fromisoformat(fleet["started"]) < last:
            raise ValueError("Replayed collection progress")
        return status
    end = datetime.fromisoformat(fleet["finished"])
    if end > current or (fleet.get("started") and datetime.fromisoformat(fleet["started"]) > end):
        raise ValueError("Invalid collection interval")
    evidence = fleet.get("hourly_evidence")
    if marks is not None:
        # Receipt and round timestamps share the receiver's clock. A resumed
        # attempt preserves its original start, including earlier successes.
        start = datetime.fromisoformat(fleet["started"])
        for row in evidence["clocks"]:
            if datetime.fromisoformat(row["searchable"]) > end:
                raise ValueError("Collection finished before indexing")
            if datetime.fromisoformat(row["received"]) < start:
                raise ValueError("Receipt predates collection")
    fields = [fleet["state"], fleet.get("started"), evidence]
    if sources:
        fields.append(sorted(sources))
    payload = json.dumps(fields,
                         sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    digest = hashlib.sha256(payload).hexdigest()
    if prior is None or last != end or prior["digest"] != digest:
        if last is not None and end <= last:
            raise ValueError("Collection replayed or changed")
        if fleet["state"] == "finished" and completed is not None and start < completed:
            raise ValueError("Overlapping completed collections")
    if legacy and not sources:
        # Preserve rollback detection above even when a source list vanishes.
        return status
    if fleet["state"] == "finished":
        completed = end
    record = dict(finished=end.isoformat(), digest=digest,
                  completed=completed.isoformat() if completed is not None else None)
    if prior != record:
        save(checkpoint, record)
    if details is not None:
        details.update(marks or ())
        details.update(sources)
    return status


def protection_clocks(observed, current):
    """Time of the oldest protected input, never upload time or search freshness."""
    from datetime import datetime
    if type(observed) is not dict or observed.keys() != {"bb", "native"}:
        raise ValueError("Missing hourly backup source")
    clocks = {key: datetime.fromisoformat(value) for key, value in observed.items()}
    if any(t.utcoffset() is None or t > current for t in clocks.values()):
        raise ValueError("Invalid hourly backup clock")
    return clocks


def protection_age(clocks, current, max_age):
    if type(max_age) is not int or max_age <= 0:
        raise ValueError("Invalid hourly backup limit")
    if (current - min(clocks.values())).total_seconds() > max_age:
        return "hourly-overdue"
    return None


def protection_status(report, checkpoint, max_age, *, current=None):
    from datetime import UTC, datetime
    current = current or datetime.now(UTC)

    def decode(row):
        if (type(row) is not dict or set(row) != {"status", "generation", "observed", "witnessed", "restore_verified"}
                or row["status"] != "hourly-pair" or row["restore_verified"] is not False
                or type(row["generation"]) is not int or row["generation"] < 1):
            raise ValueError("Missing hourly protection proof")
        clocks = protection_clocks(row["observed"], current)
        witness = datetime.fromisoformat(row["witnessed"])
        if not max(clocks.values()) <= witness <= current:
            raise ValueError("Invalid hourly verification clock")
        return clocks, witness

    if report == {"status": "writing", "restore_verified": False} and report["restore_verified"] is False:
        prior, _ = decode(json.loads(checkpoint.read_bytes(), object_pairs_hook=_unique))
        return protection_age(prior, current, max_age) or "active"
    clocks, witness = decode(report)
    status = protection_age(clocks, current, max_age)
    if checkpoint.exists():
        previous = json.loads(checkpoint.read_bytes(), object_pairs_hook=_unique)
        prior, old_witness = decode(previous)
        if previous == report:
            return status
        if (previous["generation"] >= report["generation"] or old_witness >= witness
                or any(clocks[name] < stamp for name, stamp in prior.items())):
            raise ValueError("Hourly backup rolled back")
    save(checkpoint, report)
    return status


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate field")
    return result


def daily_status(data, details, daily):
    if __package__:
        from .daily_coverage import LABELS
    else:
        from daily_coverage import LABELS
    report = json.loads(data, object_pairs_hook=_unique)
    if (not isinstance(report, dict) or set(report) != {"status", "groups", "retained", "excluded"}
            or not isinstance(report["groups"], dict) or set(report["groups"]) - LABELS.keys()
            or report["status"] not in ("active", "ok", "incomplete")
            or (report["status"] == "incomplete") != bool(report["groups"])
            or any(type(report[key]) is not int or report[key] < 0 for key in ("retained", "excluded"))):
        raise ValueError("Invalid daily coverage")
    groups = {}
    for kind, values in report["groups"].items():
        marks = read_marks({"marks": values})
        if not marks or len(marks) != len(values):
            raise ValueError("Invalid daily markers")
        groups[LABELS[kind]] = marks
    if details is not None:
        details.update(set().union(*groups.values()))
    if daily is not None:
        daily.update(groups=groups, retained=report["retained"], excluded=report["excluded"])
    return None if report["status"] == "ok" else report["status"]


def daily_message(daily, known):
    lines = ["The daily backup passed its freshness check. These coverage checks still need attention."]
    for label, marks in sorted(daily["groups"].items()):
        lines.append(f"- {label} — {len(marks)} ({len(marks - known)} new)")
    lines.extend(["", f"Missing at source with a verified backup copy — {daily['retained']}",
                  f"Absent threads covered by current exclusions — {daily['excluded']}",
                  "See the private monitor report for details."])
    return "\n".join(lines)


def probe_status(args: argparse.Namespace, details=None, *, current=None, daily=None):
    if getattr(args, "hourly_protection", False):
        try:
            policy = json.loads(args.config.read_bytes(), object_pairs_hook=_unique)
            command = policy["hourly_protection_command"]
            if not isinstance(command, list) or not command or not all(isinstance(x, str) and x for x in command):
                raise ValueError("Expected an authenticated protection command")
            data = subprocess.check_output(command, stdin=subprocess.DEVNULL, timeout=120, stderr=subprocess.DEVNULL)
            if len(data) > 2048:
                raise ValueError("Oversize protection report")
            report = json.loads(data, object_pairs_hook=_unique)
            return protection_status(report, args.state.with_suffix(".last-pair"), policy["max_age_seconds"],
                                     current=current)
        except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
            return "hourly-unverified"
    if getattr(args, "hourly", False):
        try:
            policy = json.loads(args.config.read_bytes(), object_pairs_hook=_unique)
            expected = policy["expected_cohort"]
            if not isinstance(expected, str) or not re.fullmatch("[a-f0-9]{64}", expected):
                raise ValueError("Missing expected archive sources")
            command = policy["archive_status_command"]
            if not isinstance(command, list) or not command or not all(isinstance(x, str) and x for x in command):
                raise ValueError("Expected an authenticated archive status command")
            status = subprocess.check_output(command, stdin=subprocess.DEVNULL, timeout=60, stderr=subprocess.DEVNULL)
            fleet = json.loads(status, object_pairs_hook=_unique)["fleet"]
            # Counts in the response cannot detect a receiver which lost
            # both a source and its configuration. Use the watcher's own pin
            # before advancing the checkpoint or clearing any incidents.
            if fleet.get("cohort") != expected:
                raise ValueError("Archive source set changed")
            return watched_fleet(fleet, args.state.with_suffix(".last-fleet"), details, current=current)
        except (KeyError, TypeError, AttributeError, ValueError, OSError, subprocess.SubprocessError):
            return "failed"
    if args.local:
        command = [sys.executable, Path(__file__).resolve().parents[1] / "archive_health.py", args.config, "--scheduled"]
    else:
        command = [sys.executable, Path(__file__).with_name("collect_plan.py"), "--config", args.config,
                   "--staging", args.staging, "--check-max-age-hours", str(args.max_age_hours),
                   "--coverage-state", args.state.with_suffix(".coverage")]
    try:
        check = subprocess.run(command, capture_output=True, text=True, timeout=2400)
    except subprocess.TimeoutExpired:
        print("Archive probe failed (TimeoutExpired)", file=sys.stderr)
        return "failed"
    if check.returncode == 0:
        if not args.local:
            try:
                return daily_status(check.stdout, details, daily)
            except (TypeError, ValueError):
                return "failed"
        return None
    if args.local:
        try:
            report = json.loads(check.stdout)
            problems = report["problems"]
            if details is not None:
                details.update(read_marks(report))
        except (ValueError, TypeError, KeyError):
            # Forward only a bounded exception class from the private probe.
            match = re.search(r"^Archive health failed \(([a-zA-Z]{1,64})\)$", check.stderr, re.M)
            cause = match[1] if match else "invalid health report"
            print(f"Archive health failed ({cause}, exit {check.returncode})", file=sys.stderr)
            return "failed"
        return local_problems(problems)
    if details is not None:
        details.update(re.findall(r" #([0-9a-f]{12})\b", check.stderr))
    if "freshness window" in check.stderr:
        return "stale"
    if any(reason in check.stderr for reason in
           ("missing attachments", "deferred inputs", "no capture for its current scope",
            "conversation discovery gaps", "coverage report",
            "inaccessible agent profiles", "unenrolled providers", "no provider inventory")):
        return "incomplete"
    return "failed"


def local_problems(problems):
    categories = {
        "low disk space": "space",
        "daily capture failed or interrupted": "failed",
        "capture outside freshness window": "stale",
        "index behind capture": "index",
        "index maintenance failed or interrupted": "maintenance",
        "index maintenance deferred for space": "scratch",
    }
    active = set()
    for problem in problems:
        if problem.startswith("backup "):
            active.add("backup")
        elif problem.startswith("verified_restore "):
            active.add("restore")
        else:
            active.add(categories.get(problem, "incomplete"))
    return active or {"failed"}


def notify(args: argparse.Namespace, status, transport, *, preserve=False, details=(), daily=None) -> int:
    # The legacy controller probe reports one category. Local checks can
    # report several simultaneous incidents in the same submission.
    active = {status} if isinstance(status, str) else set(status or ())
    previous, known = set(), set()
    # Gaps are only visible while the probe reports them. Keep the known ones
    # through a stale or failed probe, which says nothing about coverage.
    details = set(details)
    if details:
        active.add("incomplete")
    existing = None
    if args.state.exists():
        existing = json.loads(args.state.read_bytes())
        if not existing["accepted"]:
            raise RuntimeError("Earlier SMTP submission has an uncertain outcome. Check the delivery queue")
        if not active:
            args.state.unlink()
            return 0
        if existing["recipient"] == args.recipient:
            previous = set(existing.get("active", [existing["status"]]))
            known = set(existing.get("details", []))
            if preserve or (args.local and status == "failed") or (
                    not args.local and not getattr(args, "hourly", False)
                    and not daily and ("incomplete" not in active or not details)):
                details |= known
            if preserve or (args.local and status == "failed"):
                # A broken probe cannot tell us which incidents cleared.
                active.update(previous)
            if previous - active or known - details:
                previous &= active
                known &= details
                existing.update(active=sorted(previous), details=sorted(known))
                save(args.state, existing)
    if not active:
        return 0
    new = active - previous
    if details - known:
        # A long-standing gap must not hide the next one.
        new.add("incomplete")
    new = sorted(new)
    if not new:
        print("All current archive incidents were already reported")
        return 1
    status = ", ".join(new)
    with transport(args) as (sender, send):
        message = EmailMessage()
        message["From"] = sender
        message["To"] = args.recipient
        message["Subject"] = f"{'[Staging test] ' if args.test else ''}Agent archive alert — {status}"
        message["Date"] = formatdate(localtime=False)
        message["Message-ID"] = make_msgid(domain=sender.split("@", 1)[1])
        intro = "This is a staging test of the archive monitor. No action is needed.\n\n" if args.test else ""
        messages = MESSAGES.copy()
        if daily and daily["groups"]:
            messages["incomplete"] = daily_message(daily, known)
        message.set_content(intro + "\n\n".join(messages[key] for key in new))
        evidence = {"status": status, "active": sorted(active), "details": sorted(details), "recipient": args.recipient,
                    "message_id": str(message["Message-ID"]), "accepted": False}
        save(args.state, evidence)
        try:
            send(message)
        except (smtplib.SMTPDataError, smtplib.SMTPSenderRefused, smtplib.SMTPRecipientsRefused):
            # The server explicitly rejected the message. A later run can retry.
            if previous:
                save(args.state, existing)
            else:
                args.state.unlink()
            raise
        evidence["accepted"] = True
        save(args.state, evidence)
    print(f"SMTP accepted {status} archive alert {message['Message-ID']}")
    return 1


def save(path: Path, data: dict) -> None:
    temporary = path.with_suffix(".pending")
    temporary.write_text(json.dumps(data) + "\n")
    temporary.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--staging", type=Path)
    mode.add_argument("--hourly", action="store_true", help="watch hourly search from an independent machine")
    mode.add_argument("--hourly-protection", action="store_true", help="watch the separate encrypted hourly backup")
    mode.add_argument("--local", action="store_true", help="check the local writer and its protection receipts")
    parser.add_argument("--delivery", type=Path, help="also check the Drive receiver against the committed snapshot")
    for name in ("config", "state", "smtp-credential"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--smtp-host", required=True)
    parser.add_argument("--smtp-port", default=465, type=int)
    parser.add_argument("--recipient", required=True)
    parser.add_argument("--max-age-hours", default=30, type=int)
    parser.add_argument("--test", action="store_true", help="label the notifications as staging tests")
    args = parser.parse_args()
    if args.delivery and not args.staging:
        parser.error("--delivery requires the controller's --staging directory")
    return run(args)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError, smtplib.SMTPException) as error:
        # SMTP errors may contain operator configuration. Keep the service log concise.
        print(f"Archive notification failed: {type(error).__name__}", file=sys.stderr)
        raise SystemExit(1) from None
