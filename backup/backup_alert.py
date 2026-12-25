#!/usr/bin/env python3
"""Email when a backup starts failing or stops reporting, and when it recovers.

Runs away from the backup controller and reads the health that
backup_report.py publishes. If the controller dies its reports expire, so its
silence is noticed too.
"""
import argparse
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
import json
import os
from pathlib import Path
import smtplib
import ssl
import subprocess
import sys
import time

SUMMARY = "central-backup"
SETTLE = 3600
ALL, REGISTRY = "*controller", "*registry"
NAMES = {ALL: "Backup machine", REGISTRY: "Home-lab registry"}


def problems(services):
    """Return ({id: sentence} for current problems, {id: name} for every watched record)."""
    watched = {r["id"]: r for r in services if r["spec"].get("lifecycle") == "active"
               and (r["id"] == SUMMARY or "backup-health" in r["spec"].get("capabilities", []))}
    if len(watched) < 2:
        raise ValueError("The registry returned no backup records")
    names = {i: r["spec"]["name"] for i, r in watched.items()} | NAMES
    silent = {i for i, r in watched.items() if r.get("health", {}).get("status") not in ("healthy", "unhealthy")}
    if silent == set(watched):
        return {ALL: "It has stopped reporting, so no backup can be confirmed."}, names
    found = {i: r["health"].get("evidence", "") for i, r in watched.items()
             if i not in silent and r["health"]["status"] == "unhealthy"}
    return found | {i: "No recent result has been reported." for i in silent}, names


def update(state, found, names, now, hold):
    """Advance the open incidents. Return (new, recovered) ids to email about."""
    blind = bool({ALL, REGISTRY} & set(found))
    for key in list(state):
        if key in found:
            continue
        if key not in names:  # The record was retired.
            del state[key]
        elif not blind or key in NAMES:
            # While nothing reports, an earlier failure has not recovered.
            if state[key]["reported"]:
                state[key].setdefault("recovered", now)
            else:
                del state[key]
    for key, text in found.items():
        incident = state.setdefault(key, dict(since=now, reported=False))
        incident["text"] = text
        incident.pop("recovered", None)
    new = [k for k in found if not state[k]["reported"] and now - state[k]["since"] >= hold]
    # After an outage plans recover one by one. Wait for a quiet hour and send one message.
    recovered = [k for k in state if "recovered" in state[k]]
    if not new and recovered and now - max(state[k]["recovered"] for k in recovered) < SETTLE:
        recovered = []
    return new, recovered


def compose(state, new, recovered, names, link):
    def lines(keys):
        return "\n".join(f"- {names[k]}: {state[k]['text']}" for k in sorted(keys, key=names.get))

    ongoing = [k for k in state if state[k]["reported"] and "recovered" not in state[k]]
    subject = []
    for keys, one, many in ((new, "Backup problem", "backup problems"), (recovered, "Recovered", "backups recovered")):
        if len(keys) == 1:
            subject.append(f"{one}: {names[keys[0]]}")
        elif keys:
            subject.append(f"{len(keys)} {many}")
    parts = [f"New:\n{lines(new)}"] if new else []
    if recovered:
        parts.append("Working again:\n" + "\n".join(f"- {names[k]}" for k in sorted(recovered, key=names.get)))
    if ongoing:
        parts.append(f"Still not fixed:\n{lines(ongoing)}")
    return "; ".join(subject), "\n\n".join([*parts, f"Details: {link}"]) + "\n"


def submit(mail, subject, body):
    auth = json.loads(Path(os.path.expandvars(mail["credential"])).read_bytes())
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = auth["username"], mail["recipient"], subject
    message["Date"] = formatdate(localtime=False)
    message["Message-ID"] = make_msgid(domain=auth["username"].split("@", 1)[1])
    message.set_content(body)
    with smtplib.SMTP_SSL(mail["host"], 465, timeout=30, context=ssl.create_default_context()) as smtp:
        smtp.login(auth["username"], auth["password"])
        smtp.send_message(message)
    print(f"Sent: {subject} {message['Message-ID']}")


def run(config, *, now=None, send=submit):
    now = time.time() if now is None else now
    path = Path(os.path.expandvars(config["state"]))
    saved = json.loads(path.read_bytes()) if path.exists() else {}
    state, names = saved.get("open", {}), saved.get("names", {}) | NAMES
    try:
        command = [os.path.expandvars(part) for part in config["registry_command"]]
        reply = subprocess.run(command, stdout=subprocess.PIPE, timeout=60, check=True).stdout
        found, names = problems(json.loads(reply)["services"])
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"Registry read failed ({type(error).__name__})", file=sys.stderr)
        found = {REGISTRY: "It cannot be read, so no backup can be confirmed."}
    new, recovered = update(state, found, names, now, config["hold_minutes"] * 60)

    def save():
        temporary = path.with_suffix(".new")
        temporary.write_text(json.dumps(dict(open=state, names=names)))
        temporary.replace(path)

    save()  # Keep how long a problem has lasted even if sending fails.
    if new or recovered:
        subject, body = compose(state, new, recovered, names, config["link"])
        # A crash after sending can repeat a message. It cannot lose one.
        send(config["mail"], config.get("subject_prefix", "") + subject, body)
        for key in new:
            state[key]["reported"] = True
        for key in recovered:
            del state[key]
        save()
    print(f"{len(found)} current problems, {len(new)} new, {len(recovered)} recovered")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    run(json.loads(parser.parse_args().config.read_bytes()))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, smtplib.SMTPException) as error:
        # SMTP errors can quote the credential exchange.
        sys.exit(f"Backup alert failed ({type(error).__name__})")
