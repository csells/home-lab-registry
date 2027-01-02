"""Account for missing Mac members against committed, retained Drive backups."""
from collections import Counter
from datetime import datetime
import hashlib
from itertools import islice
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

# Leave time for the regular receipts and the notification inside the probe's
# 40-minute outer timeout. Explicit operator readback has its own limits.
HISTORY_SECONDS = 900
HISTORY_CUTS = 8
HISTORY_COPIES = 4
HISTORY_READS = 48

if __package__:
    from . import purge_filter
else:
    import purge_filter


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def policy(config):
    if "purge_policy" not in config:
        return set()
    values = json.loads(Path(config["purge_policy"]).read_bytes())
    if not isinstance(values, list) or not all(valid(x) for x in values):
        raise ValueError("Invalid archive exclusions")
    return set(values)


def valid(value):
    return isinstance(value, str) and bool(re.fullmatch("[a-f0-9]{64}", value))


def expected(source, manifest, exclusions):
    """Only absent BB expectations can be satisfied by a current exclusion."""
    if source.get("kind") != "bb" or not source.get("require_thread_census"):
        return source, 0
    observed = manifest.get("event_ledgers", {})
    ids = source.get("expected_threads", [])
    removed = {i for i in ids if i not in observed and purge_filter.session_token("bb", i) in exclusions}
    return dict(source, expected_threads=[i for i in ids if i not in removed]), len(removed)


def projection(manifest):
    """Persist no session names, content, commands or secrets."""
    report = manifest["coverage"]["mac_conversations"]
    return dict(lost=[digest(x) for x in report.get("lost_members", [])],
                versions={digest(x): pin for x, pin in manifest["revisions"].items()},
                files={digest(row["path"]): row["sha256"] for row in manifest["files"]})


def advance(current, snapshot, live, prior, recover=None):
    """Carry only the same version through consecutive verified captures."""
    versions = current["versions"]
    tracked = {}
    def available(key):
        return (key in prior and prior[key][0] in live and valid(prior[key][1]))

    for key, pin in versions.items():
        if not valid(pin):
            raise ValueError("Invalid member version")
        if current["files"].get(key) == pin:
            tracked[key] = [snapshot, pin]
        elif available(key) and prior[key][1] == pin:
            tracked[key] = prior[key]
    absent = set(current["lost"]) - versions.keys() - current["files"].keys()
    missing = {key for key in absent if not available(key)}
    if missing and recover:
        prior = prior | recover(missing)
    retained = {key for key in absent if available(key)}
    tracked.update((key, prior[key]) for key in retained)
    return tracked, retained


def last_versions(wanted, earlier):
    """Trace each disappearance back through uninterrupted absence to its last pin."""
    pending = set(wanted)
    versions = {}
    for row in earlier:
        for key in pending.intersection(row["versions"]):
            if valid(row["versions"][key]):
                versions[key] = row["versions"][key]
        pending.difference_update(row["versions"])
        pending.intersection_update(row["lost"])
        if not pending:
            break
    return versions


def recovery_snapshots(prior, lost, live):
    """Prefer known historical copies, then large captures of this same source."""
    absent = set(lost)
    retained = Counter()
    captures = Counter()
    for key, (snap, pin) in prior.items():
        if valid(snap) and snap in live and valid(pin):
            captures[snap] += 1
            if key in absent:
                retained[snap] += 1
    return sorted(captures, key=lambda s: (-retained[s], -captures[s], s))[:HISTORY_COPIES]


def reconcile(source, manifest, exclusions, history):
    effective, excluded = expected(source, manifest, exclusions)
    coverage = manifest.get("coverage", {})
    if not history or source["kind"] != "native" or "mac_conversations" not in coverage:
        return effective, manifest, excluded, 0
    report = coverage["mac_conversations"]
    retained = history.inspect(source, manifest, exclusions)
    remaining = [x for x in report.get("lost_members", []) if x not in retained]
    updated = dict(coverage, mac_conversations=dict(report, lost_members=remaining))
    return effective, dict(manifest, coverage=updated), excluded, len(retained)


def save(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w") as f:
        json.dump(value, f, separators=(",", ":"))
        f.flush()
        os.fsync(f.fileno())
    Path(f.name).replace(path)


class History:
    """Private monitor state, separate from capture, notification and deletion state."""

    def __init__(self, config, root, snapshot, path, seeds=(), *, in_progress=False):
        self.config, self.root, self.snapshot, self.path = config, root, snapshot, path
        self.deadline = None
        catalog = json.loads(self.read("snapshots", "--json"))
        self.live = {row["id"] for row in catalog}
        self.seeds = seeds
        if not all(valid(x) and x in self.live for x in seeds):
            raise ValueError("Unavailable coverage seed")
        self.cuts = sorted((row for row in catalog if str(root) in row["paths"]),
                           key=lambda row: datetime.fromisoformat(row["time"]), reverse=True)
        if in_progress:
            # Backrest can list the next snapshot before the commit hook
            # finishes its verification. Only the committed cut is evidence.
            self.cuts = self.cuts[next((i for i, row in enumerate(self.cuts)
                                        if row["id"] == snapshot), len(self.cuts)):]
        if not self.cuts or self.cuts[0]["id"] != snapshot:
            raise ValueError("Unconfirmed latest capture")
        if path.exists() and (path.is_symlink() or path.stat().st_uid != os.geteuid() or path.stat().st_mode & 0o077):
            raise ValueError("Coverage state must be private to the monitor")
        self.previous = json.loads(path.read_bytes()) if path.exists() else {}
        if self.previous and set(self.previous) != {"sources", "snapshot", "report"}:
            raise ValueError("Invalid coverage state")
        if self.previous.get("snapshot") not in {r["id"] for r in self.cuts[:2]}:
            self.previous = {}
        self.sources = {}

    def timeout(self):
        if self.deadline is None:
            return 600
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Historical coverage budget exhausted")
        return min(600, remaining)

    def read(self, *args):
        return subprocess.check_output([*self.config["restic_command"], *args],
                                       stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=self.timeout())

    def earlier(self, source):
        for cut in self.cuts[1:]:
            snap = cut["id"]
            receipt = json.loads(self.read("dump", snap, str(self.root / "capture.json")))
            record = receipt["sources"].get(source["id"])
            if (receipt["schema"] != 1 or receipt["archive"] != self.config["archive_id"]
                    or not record or record["kind"] != source["kind"] or record["scope"] != source.get("scope")):
                break
            data = self.read("dump", snap, str(self.root / source["id"] / "manifest.json"))
            if hashlib.sha256(data).hexdigest() != record["sha256"]:
                raise ValueError("Invalid historical manifest")
            manifest = json.loads(data)
            if "mac_conversations" not in manifest.get("coverage", {}):
                break
            yield projection(manifest)

    def readbacks(self, source, names, exclusions, snapshots):
        earlier = self.earlier(source)
        if not self.seeds:
            earlier = islice(earlier, HISTORY_CUTS)
        versions = last_versions(names.values(), earlier)
        pending = {}
        for name, key in names.items():
            if key in versions and purge_filter.classify(
                    exclusions, "native", name, f"/sessions/{source['id']}/{name}", versions[key]) == purge_filter.OTHER:
                pending[name] = key
        attempts = 0
        for snap in snapshots:
            if not pending:
                break
            # Older full exports used a different root. Accept the exact
            # suffix only after independently checking the entire payload.
            for line in self.read("ls", "--json", "--recursive", snap).splitlines():
                entry = json.loads(line)
                if entry.get("type") != "file":
                    continue
                path = entry["path"]
                name = next((path[i+1:] for i, char in enumerate(path)
                             if char == "/" and path[i+1:] in pending), None)
                if name is None:
                    continue
                key = pending[name]
                if not self.seeds and attempts >= HISTORY_READS:
                    return
                attempts += 1
                if self.payload_digest(snap, path) == versions[key]:
                    yield key, [snap, versions[key]]
                    del pending[name]
                    if not pending:
                        break

    def bootstrap(self, source, names, exclusions):
        return dict(self.readbacks(source, names, exclusions, self.seeds))

    def payload_digest(self, snap, path):
        from threading import Timer
        timeout = self.timeout()
        with subprocess.Popen([*self.config["restic_command"], "dump", snap, path],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            timer = Timer(timeout, proc.kill)
            timer.start()
            try:
                value = hashlib.file_digest(proc.stdout, "sha256").hexdigest()
                if proc.wait():
                    raise OSError("Historical readback failed")
                return value
            finally:
                timer.cancel()

    def inspect(self, source, manifest, exclusions):
        identity = digest(json.dumps([self.config["archive_id"], source["id"], source.get("scope"),
                                      sorted(exclusions)], sort_keys=True))
        prior = self.previous.get("sources", {}).get(identity, {})
        current = projection(manifest)

        def recover(missing):
            names = {x: digest(x) for x in manifest["coverage"]["mac_conversations"]["lost_members"]
                     if digest(x) in missing}
            if self.seeds:
                return self.bootstrap(source, names, exclusions)
            snapshots = recovery_snapshots(prior, current["lost"], self.live)
            if not snapshots:
                return {}
            self.deadline = time.monotonic() + HISTORY_SECONDS
            recovered = {}
            try:
                recovered.update(self.readbacks(source, names, exclusions, snapshots))
            except (OSError, subprocess.SubprocessError) as error:
                # Keep the alert for every unresolved member. Do not discard
                # completed readbacks when a slow repository exhausts the budget.
                print(f"Historical coverage incomplete ({type(error).__name__})", file=sys.stderr)
            finally:
                self.deadline = None
            return recovered

        tracked, retained = advance(current, self.snapshot, self.live, prior, recover)
        self.sources[identity] = tracked
        return {x for x in manifest["coverage"]["mac_conversations"].get("lost_members", [])
                if digest(x) in retained}

    def commit(self, report):
        if (self.root.parent / "committed-snapshot").read_text().strip() != self.snapshot:
            raise ValueError("Capture changed during check")
        save(self.path, dict(snapshot=self.snapshot, sources=self.sources, report=report))


LABELS = {
    "lost_members": "Missing files without verified retained copies",
    "issues": "Discovery or link checks needing review",
    "missing_threads": "Missing threads",
    "event_gaps": "Event gaps",
    "missing_assets": "Missing attachments",
    "unreviewed_roots": "New locations needing review",
    "protected_files": "Inaccessible files",
    "regressed": "Regressed inputs",
    "rewritten": "Rewritten inputs",
    "other": "Other coverage checks",
}


def summary(issues, retained, excluded, in_progress):
    groups = {}
    for issue in issues:
        for kind, marks in getattr(issue, "groups", {"other": issue.marks}).items():
            groups.setdefault(kind if kind in LABELS else "other", set()).update(marks)
    return dict(status="incomplete" if issues else "active" if in_progress else "ok",
                groups={kind: sorted(items) for kind, items in groups.items()},
                retained=retained, excluded=excluded)
