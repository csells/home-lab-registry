#!/usr/bin/env python3
"""Deliver state changes from the archive freshness probe by authenticated SMTP."""

import argparse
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
    "stale": "The last verified archive capture is outside the permitted freshness window.",
    "incomplete": "The archive capture is missing a source, deferred input, or attachment.",
    "failed": "The archive freshness check failed. See the private backup monitor log.",
}


def run(args: argparse.Namespace) -> int:
    os.umask(0o077)
    with args.state.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return check_and_notify(args)


def check_and_notify(args: argparse.Namespace) -> int:
    probe = Path(__file__).with_name("collect_plan.py")
    try:
        check = subprocess.run(
            [sys.executable, probe, "--config", args.config, "--staging", args.staging,
             "--check-max-age-hours", str(args.max_age_hours)],
            capture_output=True, text=True, timeout=2400,
        )
    except subprocess.TimeoutExpired:
        status = "failed"
    else:
        if check.returncode == 0:
            args.state.unlink(missing_ok=True)
            print(check.stdout.strip())
            return 0
        if "freshness window" in check.stderr:
            status = "stale"
        elif any(reason in check.stderr for reason in
                 ("missing attachments", "deferred inputs", "no capture for its current scope",
                  "inaccessible agent profiles", "unenrolled providers", "no provider inventory")):
            status = "incomplete"
        else:
            status = "failed"
    if args.state.exists():
        existing = json.loads(args.state.read_bytes())
        if (existing["status"], existing["recipient"]) == (status, args.recipient):
            if not existing["accepted"]:
                raise RuntimeError("Earlier SMTP submission has an uncertain outcome; check the delivery queue")
            print(f"Archive check is still {status}; its email was already submitted")
            return 1

    auth = json.loads(args.smtp_credential.read_bytes())
    message = EmailMessage()
    message["From"] = auth["username"]
    message["To"] = args.recipient
    message["Subject"] = f"{'[Staging test] ' if args.test else ''}Agent archive backup {status}"
    message["Date"] = formatdate(localtime=False)
    message["Message-ID"] = make_msgid(domain=auth["username"].split("@", 1)[1])
    message.set_content((f"This is a staging verification of the archive monitor.\n\n" if args.test else "")
                        + MESSAGES[status])
    evidence = {"status": status, "recipient": args.recipient,
                "message_id": str(message["Message-ID"]), "accepted": False}
    with smtplib.SMTP_SSL(args.smtp_host, args.smtp_port, timeout=30, context=ssl.create_default_context()) as smtp:
        smtp.login(auth["username"], auth["password"])
        save(args.state, evidence)
        try:
            smtp.send_message(message)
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
    for name in ("config", "staging", "state", "smtp-credential"):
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
