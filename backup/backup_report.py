#!/usr/bin/env python3
"""Publish the result of every enabled Backrest plan to the home-lab registry.

Runs on the backup controller. The mailer in backup_alert.py reads these
records from another machine.
"""
import argparse
import base64
import json
from pathlib import Path
import ssl
import sys
import time
import urllib.request

MAX_AGE = 30 * 3600
CLEANUP_GRACE = 2 * 86400
TTL = 1800
SUMMARY = "central-backup"
DONE = ("STATUS_SUCCESS", "STATUS_WARNING")
RUNNING = ("STATUS_PENDING", "STATUS_INPROGRESS")


def when(stamp):
    return time.strftime("%b %d %H:%M", time.localtime(stamp))


def finished(operations, kind, now):
    rows = [(int(o.get("unixTimeEndMs") or o["unixTimeStartMs"]) / 1000, o["status"])
            for o in operations if kind in o and o["status"] not in RUNNING]
    return sorted(r for r in rows if r[0] <= now)


def assess(operations, now):
    """Return (healthy, sentence) for one plan from its Backrest operations."""
    backups = finished(operations, "operationBackup", now)
    good = [stamp for stamp, status in backups if status in DONE]
    last = f"The last good backup was {when(good[-1])}." if good else "No good backup is on record."
    if not backups:
        return False, "No backup has run."
    if backups[-1][1] not in DONE:
        return False, f"The backup failed {when(backups[-1][0])}. {last}"
    if now - good[-1] > MAX_AGE:
        return False, f"No backup for {(now - good[-1]) / 3600:.0f} hours. {last}"
    return True, last


def cleanup_failing_since(operations, now):
    """When removal of expired snapshots began failing, or None. One failure is harmless."""
    failing = []
    for stamp, status in reversed(finished(operations, "operationForget", now)):
        if status in DONE:
            break
        failing.append(stamp)
    return failing[-1] if failing and failing[0] - failing[-1] > CLEANUP_GRACE else None


class Backrest:
    def __init__(self, url, login):
        auth = json.loads(Path(login).read_bytes())
        pair = base64.b64encode(f"{auth['username']}:{auth['password']}".encode()).decode()
        self.url, self.headers = url, {"Content-Type": "application/json", "Authorization": f"Basic {pair}"}

    def operations(self, plan):
        body = json.dumps({"selector": {"planId": plan}, "lastN": 400}).encode()
        request = urllib.request.Request(f"{self.url}/v1.Backrest/GetOperations", data=body, headers=self.headers)
        with urllib.request.urlopen(request, timeout=30) as reply:
            return json.load(reply).get("operations", [])


class Registry:
    def __init__(self, path):
        self.config = json.loads(Path(path).read_bytes())
        self.context = ssl.create_default_context(cafile=self.config["ca_file"])

    def call(self, method, path, body=None, revision=None):
        token = self.config["reader_token" if method == "GET" else "writer_token"]
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                   "User-Agent": "HomeLabRegistry/1"}
        if revision is not None:
            headers["If-Match"] = str(revision)
        request = urllib.request.Request(self.config["url"].rstrip("/") + path, method=method, headers=headers,
                                         data=None if body is None else json.dumps(body).encode())
        with urllib.request.urlopen(request, context=self.context, timeout=15) as reply:
            return json.load(reply)

    def active(self):
        return {r["id"]: r["revision"] for r in self.call("GET", "/v1/services")["services"]
                if r["spec"].get("lifecycle") == "active"}

    def observe(self, record, revision, healthy, evidence):
        self.call("POST", f"/v1/services/{record}/observe",
                  dict(status="healthy" if healthy else "unhealthy", evidence=evidence, ttl_seconds=TTL), revision)


def enabled(config):
    return [p["id"] for p in config["plans"] if not (p.get("schedule") or {}).get("disabled")]


def report(plans, elsewhere, operations, registry, *, dry_run=False):
    """Publish each plan, then what is wrong with the controller as a whole.

    Cleanup belongs there: a stale repository lock fails it for every plan.
    """
    records = registry.active()
    unreported, uncleaned = [], {}
    for plan in plans:
        if plan in elsewhere:
            continue
        try:
            now, history = time.time(), operations(plan)
            healthy, evidence = assess(history, now)
            if since := cleanup_failing_since(history, now):
                uncleaned[plan] = since
        except (OSError, ValueError, KeyError) as error:
            healthy, evidence = False, f"The backup check failed ({type(error).__name__})."
        print(f"{plan}: {'ok' if healthy else 'PROBLEM'}. {evidence}", flush=True)
        record = f"drive-backup-{plan}"
        if record not in records:
            unreported.append(plan)
        elif not dry_run:
            try:
                registry.observe(record, records[record], healthy, evidence)
            except (OSError, ValueError) as error:
                # The unreported record expires, which the mailer notices.
                print(f"{plan}: registry update failed ({type(error).__name__})", file=sys.stderr)
    faults = []
    if unreported:
        faults.append(f"Enabled plans without an active registry record: {', '.join(unreported)}.")
    if uncleaned:
        faults.append(f"Removing old backups has failed since {when(min(uncleaned.values()))} "
                      f"for {', '.join(uncleaned)}. New backups are not affected.")
    summary = " ".join(faults) or f"Checked {len(plans)} enabled plans."
    print(summary)
    if not dry_run:
        registry.observe(SUMMARY, records[SUMMARY], not faults, summary)
    return not faults


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path, help="JSON with backrest_url, backrest_login, backrest_config, "
                                                  "registry and monitored_elsewhere")
    parser.add_argument("--dry-run", action="store_true", help="print the results without publishing them")
    args = parser.parse_args()
    config = json.loads(args.config.read_bytes())
    plans = enabled(json.loads(Path(config["backrest_config"]).read_bytes()))
    backrest = Backrest(config["backrest_url"], config["backrest_login"])
    return 0 if report(plans, config["monitored_elsewhere"], backrest.operations,
                       Registry(config["registry"]), dry_run=args.dry_run) else 1


if __name__ == "__main__":
    sys.exit(main())
