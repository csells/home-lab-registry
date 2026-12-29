#!/usr/bin/env python3
"""Deliver state changes from the archive freshness probe by authenticated SMTP."""

import argparse
from contextlib import contextmanager
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
import fcntl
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


def run(args: argparse.Namespace, *, transport=submission) -> int:
    os.umask(0o077)
    with args.state.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        details = set()
        status = probe_status(args, details)
        if status == "active":
            # The committed snapshot passed its own check. Delivery can still
            # be broken, and activity must not clear an earlier incident.
            problems = delivery_problems(args.delivery, args.staging, details) if args.delivery else set()
            return notify(args, problems, transport, preserve=True, details=details) if problems else 0
        if args.delivery:
            status = ({status} if status else set()) | delivery_problems(args.delivery, args.staging, details)
        return notify(args, status, transport, details=details)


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
            details.update(str(mark)[:12] for mark in report.get("marks", []))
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


def probe_status(args: argparse.Namespace, details=None):
    if args.local:
        command = [sys.executable, Path(__file__).resolve().parents[1] / "archive_health.py", args.config, "--scheduled"]
    else:
        command = [sys.executable, Path(__file__).with_name("collect_plan.py"), "--config", args.config,
                   "--staging", args.staging, "--check-max-age-hours", str(args.max_age_hours)]
    try:
        check = subprocess.run(command, capture_output=True, text=True, timeout=2400)
    except subprocess.TimeoutExpired:
        print("Archive probe failed (TimeoutExpired)", file=sys.stderr)
        return "failed"
    if check.returncode == 0:
        print(check.stdout.strip())
        return "active" if check.stdout.strip() == "Archive attempt in progress" else None
    if args.local:
        try:
            problems = json.loads(check.stdout)["problems"]
        except (ValueError, TypeError, KeyError):
            # Forward only a bounded exception class from the private probe.
            match = re.search(r"^Archive health failed \(([a-zA-Z]{1,64})\)$", check.stderr, re.M)
            cause = match[1] if match else "invalid health report"
            print(f"Archive health failed ({cause}, exit {check.returncode})", file=sys.stderr)
            return "failed"
        print(check.stdout.strip())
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


def notify(args: argparse.Namespace, status, transport, *, preserve=False, details=()) -> int:
    # The legacy controller probe reports one category. Local checks can
    # report several simultaneous incidents in the same submission.
    active = {status} if isinstance(status, str) else set(status or ())
    previous, known = set(), set()
    # Gaps are only visible while the probe reports them. Keep the known ones
    # through a stale or failed probe, which says nothing about coverage.
    details = set(details)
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
            if "incomplete" not in active or not details:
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
        message.set_content(intro + "\n\n".join(MESSAGES[key] for key in new))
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
    if args.delivery and args.local:
        parser.error("--delivery requires the controller's --staging directory")
    return run(args)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError, smtplib.SMTPException) as error:
        # SMTP errors may contain operator configuration. Keep the service log concise.
        print(f"Archive notification failed: {type(error).__name__}", file=sys.stderr)
        raise SystemExit(1) from None
