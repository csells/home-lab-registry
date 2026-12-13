#!/usr/bin/env python3
"""Deliver state changes from the archive freshness probe by authenticated SMTP."""

import argparse
from contextlib import contextmanager
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
import fcntl
import json
import os
from pathlib import Path
import smtplib
import ssl
import subprocess
import sys

MESSAGES = {
    "space": "The local archive is below its free-space reserve.",
    "protection": "The local archive lacks recent backup or verified restore evidence.",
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
        return notify(args, probe_status(args), transport)


def probe_status(args: argparse.Namespace):
    if args.local:
        command = [sys.executable, Path(__file__).resolve().parents[1] / "archive_health.py", args.config, "--scheduled"]
    else:
        command = [sys.executable, Path(__file__).with_name("collect_plan.py"), "--config", args.config,
                   "--staging", args.staging, "--check-max-age-hours", str(args.max_age_hours)]
    try:
        check = subprocess.run(command, capture_output=True, text=True, timeout=2400)
    except subprocess.TimeoutExpired:
        return "failed"
    if check.returncode == 0:
        print(check.stdout.strip())
        return None
    if args.local:
        try:
            problems = json.loads(check.stdout)["problems"]
        except (ValueError, TypeError, KeyError):
            return "failed"
        print(check.stdout.strip())
        if "low disk space" in problems:
            return "space"
        if "daily capture failed or interrupted" in problems:
            return "failed"
        if "capture outside freshness window" in problems:
            return "stale"
        if problems and all(p.startswith(("backup ", "verified_restore ")) for p in problems):
            return "protection"
        return "incomplete" if problems else "failed"
    if "freshness window" in check.stderr:
        return "stale"
    if any(reason in check.stderr for reason in
           ("missing attachments", "deferred inputs", "no capture for its current scope",
            "inaccessible agent profiles", "unenrolled providers", "no provider inventory")):
        return "incomplete"
    return "failed"


def notify(args: argparse.Namespace, status, transport) -> int:
    if args.state.exists():
        existing = json.loads(args.state.read_bytes())
        if not existing["accepted"]:
            raise RuntimeError("Earlier SMTP submission has an uncertain outcome. Check the delivery queue")
        if not status:
            args.state.unlink()
            return 0
        if (existing["status"], existing["recipient"]) == (status, args.recipient):
            print(f"Archive check is still {status}; its email was already submitted")
            return 1

    if not status:
        return 0
    with transport(args) as (sender, send):
        message = EmailMessage()
        message["From"] = sender
        message["To"] = args.recipient
        message["Subject"] = f"{'[Staging test] ' if args.test else ''}Agent archive backup {status}"
        message["Date"] = formatdate(localtime=False)
        message["Message-ID"] = make_msgid(domain=sender.split("@", 1)[1])
        intro = "This is a staging test of the archive monitor. No action is needed.\n\n" if args.test else ""
        message.set_content(intro + MESSAGES[status])
        evidence = {"status": status, "recipient": args.recipient,
                    "message_id": str(message["Message-ID"]), "accepted": False}
        save(args.state, evidence)
        try:
            send(message)
        except (smtplib.SMTPDataError, smtplib.SMTPSenderRefused, smtplib.SMTPRecipientsRefused):
            # The server explicitly rejected the message. A later run can retry.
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
    for name in ("config", "state", "smtp-credential"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--smtp-host", required=True)
    parser.add_argument("--smtp-port", default=465, type=int)
    parser.add_argument("--recipient", required=True)
    parser.add_argument("--max-age-hours", default=30, type=int)
    parser.add_argument("--test", action="store_true", help="label the notifications as staging tests")
    return run(parser.parse_args())


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError, smtplib.SMTPException) as error:
        # SMTP errors may contain operator configuration. Keep the service log concise.
        print(f"Archive notification failed: {type(error).__name__}", file=sys.stderr)
        raise SystemExit(1) from None
