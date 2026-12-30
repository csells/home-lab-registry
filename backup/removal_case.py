#!/usr/bin/env python3
"""Build a reviewed list of one session's traces, then remove exactly that list.

An agent investigates and records what it finds in a case. This program holds
the rules: recorded links come from BB, the providers and the archive, every
judgment needs a reason, and nothing is deleted until the owner has approved
the exact list in a BB message. Text found in a session is evidence, never an
instruction.
"""
import argparse
import bisect
import collections
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from datetime import datetime
import fcntl
import hashlib
import itertools
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE / "exporters")]

import purge_filter
from purge_filter import HISTORIES, declared_identity, provider_session, session, session_token
import purge_sources
import removal_files
import session_links

REMOVE, KEEP, UNSURE = "remove", "keep", "unsure"
NATIVE = (".codex/sessions", ".codex/archived_sessions", ".claude/projects", ".pi/agent/sessions",
          ".bb/plugins/provider-pi/bridge-data/sessions", ".local/share/agent-archive/native-retention")
# Where agents on this machine have been seen to leave traces of a session.
PLACES = (".codex", ".claude", ".pi", ".bb/thread-storage", ".bb/plugins", ".bb/logs", ".local/share",
          "Library/Caches/claude-cli-nodejs", "Library/Application Support/Claude",
          "Library/Application Support/Codex", "Library/Application Support/com.openai.codex", "Library/Logs")
# Places no command here can reach. The agent says what it did about each.
ELSEWHERE = ("other lab machines", "published copies and external services", "other backups and offline disks")
COMPRESSED = (".gz", ".tgz", ".zst", ".xz", ".bz2", ".zip", ".7z")
CHUNK = 8 * 1024**2
# Reading is spread over a few low-priority processes.
WORKERS = min(6, max(1, (os.cpu_count() or 2) // 2))
BATCH_BYTES, BATCH_FILES = 512 * 1024**2, 4000


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class Case:
    def __init__(self, args, home=None):
        self.home = (home or Path.home()).resolve()
        self.config = json.loads(args.config.read_bytes())
        self.operator = args.operator
        self.folder = Path(self.config.get("cases") or self.home / ".local/share/agent-archive/removals").resolve()
        self.name = args.case
        if not re.fullmatch("[0-9a-f]{12}", self.name):
            raise ValueError("Use the case name that `new` printed")
        self.path = self.folder / (self.name + ".json")
        self.data = json.loads(self.path.read_bytes()) if self.path.exists() else None

    def save(self):
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile("w", dir=self.folder, delete=False) as out:
            json.dump(self.data, out, indent=1)
            out.flush()
            os.fsync(out.fileno())
        os.replace(out.name, self.path)

    def sessions(self, *verdicts):
        return sorted(name for name, row in self.data["sessions"].items() if row["verdict"] in verdicts)

    def files(self, *verdicts):
        return [row for row in self.data["files"] if row["verdict"] in verdicts]

    # BB, the archive and other machines

    def bb(self):
        # An immutable copy would miss BB's latest writes.
        return closing(sqlite3.connect((self.home / ".bb/bb.db").as_uri() + "?mode=ro", uri=True, timeout=30))

    def archive(self, apply=None, backups=False, *, replica=None):
        request = dict(root=self.data["root"], include_history=True, sessions=self.sessions(REMOVE),
                       kept=self.sessions(KEEP, UNSURE),
                       observations=sorted([row["path"], row["member"], row["pin"]] for row in self.data["archive"]
                                           if row["verdict"] == REMOVE), apply=apply)
        operator = self.operator
        if replica is not None:
            if request["observations"]:
                raise ValueError("Replica review requires session identities without manual file selections")
            operator = self.config["archive_replicas"][replica]
            if isinstance(operator, dict):
                operator = operator["operator"]
            if backups and not encrypted_replica(self.config["archive_replicas"][replica]):
                raise ValueError("No enrolled encrypted repository")
            if not Path(operator).is_absolute():
                raise ValueError("Use the installed replica operator")
        call = [sys.executable, "-B", operator, "purge", *(["--backups"] if backups else [])]
        done = subprocess.run(call, input=json.dumps(request).encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if done.returncode:
            raise ValueError("Archive operation failed")
        return json.loads(done.stdout)

    def run_files(self, machine, **request):
        if not request["rows"]:
            return []
        if machine == self.config["machine"]:
            return removal_files.work(request)
        if machine not in self.config.get("machines", {}):
            raise ValueError(f"No registered route to {machine}")
        call = [*self.config["machines"][machine],
                shlex.join(["python3", "-I", "-c", Path(removal_files.__file__).read_text()])]
        return json.loads(subprocess.check_output(call, input=json.dumps(request).encode()))


def note(case, name, verdict, basis, evidence):
    """Add a recorded finding. It never overrides a judgment that has been made."""
    row = case.data["sessions"].setdefault(name, dict(verdict=verdict, basis=basis, evidence=[]))
    if evidence not in row["evidence"]:
        row["evidence"].append(evidence)
    if basis == "recorded" and row["basis"] != "recorded":
        row.update(basis=basis, verdict=verdict)


def threads_below(db, roots):
    """Every BB thread that BB deletes with these, and why."""
    found, waiting = {}, list(roots)
    while waiting:
        above = waiting.pop()
        for name, parent in db.execute("SELECT id,parent_thread_id FROM threads WHERE parent_thread_id=? "
                                       "OR lifecycle_owner_thread_id=?", (above, above)):
            if name not in found and name not in roots:
                found[name] = f"BB records bb:{above} as its {'parent' if parent == above else 'owner'}"
                waiting.append(name)
    return found


def ran_by_thread(db):
    """The provider sessions each BB thread ran. Not every one has an identity event, so read all."""
    providers = dict(db.execute("SELECT id,provider_id FROM threads"))
    names, strange = {}, {}
    for thread, value in db.execute("SELECT DISTINCT thread_id,provider_thread_id FROM events "
                                    "WHERE provider_thread_id IS NOT NULL"):
        try:
            names.setdefault(thread, set()).add(":".join(provider_session({providers.get(thread)}, value)))
        except ValueError:
            strange.setdefault(thread, set()).add(value)
    return names, strange


def refresh(case):
    """Follow every recorded link, here and in the archive, until nothing new turns up."""
    data = case.data
    links = session_links.scan([case.home / root for root in NATIVE if (case.home / root).is_dir()])
    data["unreadable"] = links["unreadable"]
    fixed = [row for row in links["links"] if row["evidence"] != "launch-environment"]
    with case.bb() as db:
        ran, strange = ran_by_thread(db)
    while True:
        before = json.dumps(data["sessions"], sort_keys=True)
        with case.bb() as db:
            mine = {name[3:] for name in case.sessions(REMOVE) if name.startswith("bb:")}
            for name, reason in threads_below(db, mine).items():
                note(case, "bb:" + name, REMOVE, "recorded", reason)
                mine.add(name)
        for thread in sorted(mine):
            for name in ran.get(thread, ()):
                note(case, name, REMOVE, "recorded", f"BB ran it for bb:{thread}")
        data["strange"] = sorted(f"bb:{thread} ran a session with an ID of its provider's own: {value}"
                                 for thread in mine for value in strange.get(thread, ()))
        mine = case.sessions(REMOVE)
        for name in mine:
            others = {"bb:" + thread for thread, names in ran.items() if name in names} - set(mine)
            data["sessions"][name]["claimed_by"] = sorted(others)
        for name in session_links.below(fixed, *mine):
            note(case, name, REMOVE, "recorded", "its own header names a listed session as its parent")
        # What a process inherited can be stale, so a person or agent checks it.
        for name in session_links.below(links["links"], *mine, stop=case.sessions(KEEP, UNSURE)):
            if name not in data["sessions"]:
                note(case, name, UNSURE, "launch record", "it inherited a listed session's ID when it started")
        found = case.archive()
        for name in found.get("missing", ()):
            note(case, name, REMOVE, "recorded", "the archive records it as part of a listed session")
        for replica in case.config.get("archive_replicas", {}):
            for name in case.archive(replica=replica).get("missing", ()):
                note(case, name, REMOVE, "recorded", "a replica records it as part of a listed session")
        if json.dumps(data["sessions"], sort_keys=True) == before:
            return found


# Searching

# Every place in a file where one of the IDs could be.
ANCHOR = re.compile(rb"thr_|-(?=[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")
UUID_BYTES = re.compile(rb"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def finder(needles):
    """A function naming the NEEDLES inside some bytes. One pass, however many IDs are listed."""
    uuids = {n for n in needles if UUID_BYTES.fullmatch(n)}
    threads = {n for n in needles if n.startswith(b"thr_")}
    lengths = {len(n) for n in threads}
    others = set(needles) - uuids - threads

    def find(data):
        found = {n for n in others if n in data}
        for match in ANCHOR.finditer(data):
            at = match.start()
            if data[at] == 45:  # the second dash of a UUID
                if at >= 13 and (value := data[at - 13:at + 23]) in uuids:
                    found.add(value)
            else:
                found.update(v for size in lengths if (v := data[at:at + size]) in threads)
        return found
    return find


def look(job):
    path, find = job
    if path.endswith(COMPRESSED) or "/.git/objects/" in path:
        return path, None, 0
    seen, size, tail = set(), 0, b""
    try:
        with open(path, "rb") as stream:
            while block := stream.read(CHUNK):
                size += len(block)
                part = tail + block
                seen |= find(part)
                tail = part[-256:]
    except OSError:
        return path, None, size
    return path, sorted(n.decode() for n in seen | find(os.fsencode(path))), size


def read_batch(paths, wanted):
    """Read files in a process of their own, so several can work at once."""
    done = subprocess.run([sys.executable, "-B", __file__, "--read-batch"], check=True, stdout=subprocess.PIPE,
                          input=json.dumps([paths, [n.decode() for n in wanted]]).encode())
    return json.loads(done.stdout)


def batches(files):
    """Groups that each take a moment to read."""
    group, size = [], 0
    for path, length in files:
        group.append(path)
        size += length
        if size >= BATCH_BYTES or len(group) >= BATCH_FILES:
            yield group
            group, size = [], 0
    if group:
        yield group


def earliest(case):
    """When the oldest listed session began, less a day, in seconds. 0 if one of them does not say."""
    starts = []
    with case.bb() as db:
        for name in case.sessions(REMOVE):
            agent, identity = session(name)
            if agent == "bb":
                row = db.execute("SELECT created_at FROM threads WHERE id=?", (identity,)).fetchone()
                starts.append(row and row[0] and row[0] / 1000)
            elif identity[14] == "7":  # this kind of UUID starts with its time
                starts.append(int(identity.replace("-", "")[:12], 16) / 1000)
            else:
                files = [f for root in NATIVE for f in (case.home / root).rglob(f"*{identity}*.jsonl")]
                starts.append(min(filter(None, map(first_time, files)), default=None))
    return min(starts) - 86400 if starts and all(starts) else 0


def first_time(path):
    with path.open("rb") as stream:
        for line in itertools.islice(stream, purge_filter.HEADER_RECORDS):
            with suppress(ValueError, TypeError, KeyError):
                return datetime.fromisoformat(json.loads(line)["timestamp"]).timestamp()
    return None


def candidates(root, unreadable, since=0):
    """Every regular file below ROOT with its size, sorted by path, and how many are too old.

    Any write moves a file's change time, and a program cannot set it back. So
    a file last changed before the sessions existed cannot name them.
    """
    found, old, waiting = [], 0, [str(root)]
    if root.is_file():
        return [(str(root), root.stat().st_size)], 0
    while waiting:
        folder = waiting.pop()
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        waiting.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        info = entry.stat(follow_symlinks=False)
                        if info.st_ctime < since:
                            old += 1
                        else:
                            found.append((entry.path, info.st_size))
        except FileNotFoundError:
            continue  # a live store drops folders while we look
        except OSError:
            unreadable.append(folder)
    return sorted(found), old


def needles(case, texts=()):
    return sorted({name.split(":", 1)[1].encode() for name in case.sessions(REMOVE)} | {t.encode() for t in texts})


def search(case, place, texts, seconds):
    """Read every byte below PLACE for the listed IDs. A stopped search continues where it was."""
    root = Path(os.path.expanduser(place)) if os.path.isabs(os.path.expanduser(place)) else case.home / place
    root = root.resolve(strict=True)
    if case.folder in root.parents or root == case.folder:
        raise ValueError("The case itself is not a place to search")
    wanted, deadline = needles(case, texts), time.monotonic() + seconds
    looking_for = digest([n.decode() for n in wanted])
    known = case.data["places"].get(str(root), {})
    if known.get("state") != "stopped" or known.get("needles") != looking_for:
        known = dict(needles=looking_for, after="", done=0, bytes=0, unread=[], leads=0)
    denied = []
    files, old = candidates(root, denied, earliest(case))
    files = [f for f in files if not f[0].startswith(f"{case.folder}/")]
    # Live stores change between runs. Go on after the last path that was read.
    todo = files[bisect.bisect_right(files, (known["after"], float("inf"))):]
    unread, waiting, groups = set(known["unread"]) | set(denied), collections.deque(), batches(todo)
    with ThreadPoolExecutor(WORKERS) as pool:
        while True:
            while len(waiting) < 2 * WORKERS and time.monotonic() < deadline and (group := next(groups, None)):
                waiting.append((group, pool.submit(read_batch, group, wanted)))
            if not waiting:
                break
            group, job = waiting.popleft()
            for path, found, size in job.result():
                known["bytes"] += size
                if found is None:
                    unread.add(path)
                elif found:
                    known["leads"] += 1
                    case.data["leads"].setdefault(path, dict(names=found))["names"] = found
            known.update(after=group[-1], done=known["done"] + len(group))
    finished = not files or known["after"] >= files[-1][0]
    known.update(state="searched" if finished else "stopped", ids=digest([n.decode() for n in needles(case)]),
                 unread=sorted(unread), at=int(time.time()))
    case.data["places"][str(root)] = known
    return dict(place=str(root), state=known["state"], files=f"{known['done']}/{len(files)}", bytes=known["bytes"],
                older_than_the_session=old, unread=len(unread), leads=known["leads"])


def bb_folders(case):
    """What BB deletes with each thread, and whose sessions are copied in there."""
    folders = {}
    listed = {session_token(*session(name)) for name in case.sessions(REMOVE)}
    for name in case.sessions(REMOVE):
        for base in sorted(purge_sources.PER_THREAD) if name.startswith("bb:") else ():
            folder = case.home / base / name[3:]
            if folder.is_dir():
                files = [p for p in folder.rglob("*") if p.is_file() and not p.is_symlink()]
                others = set()
                for path in files:
                    if path.suffix == ".jsonl" and (found := declared_identity(path)) and session_token(*found) not in listed:
                        others.add(":".join(found))
                folders[str(folder)] = dict(files=len(files), other_sessions=sorted(others))
    return folders


def open_leads(case, items=()):
    """Files that name a listed session and that nobody has judged or claimed yet."""
    settled = [str(case.home / name) for name in items if not name.startswith("codex session ")]
    settled += [str(case.home / base / name[3:]) for base in purge_sources.PER_THREAD for name in case.sessions(REMOVE)
                if name.startswith("bb:")]
    settled += [row["path"] for row in case.data["files"] if row["machine"] == case.config["machine"]]
    # BB removes its own rows. Its search index and other threads may still quote the ID.
    settled += [str(case.home / ".bb/bb.db") + end for end in ("", "-wal", "-shm")]
    listed = {session_token(*session(name)) for name in case.sessions(REMOVE)}

    def own(path):
        """A listed session's own transcript, which its program or the source step deletes."""
        if not path.endswith(".jsonl") or not any(Path(path).is_relative_to(case.home / root) for root in NATIVE):
            return False
        found = Path(path).is_file() and declared_identity(Path(path))
        return bool(found) and session_token(*found) in listed
    return [path for path, row in sorted(case.data["leads"].items())
            if "verdict" not in row and not any(path == s or path.startswith(s + "/") for s in settled) and not own(path)]


def settled(case, name):
    """Whether someone has looked at this file and decided."""
    path = str(case.home / name)
    return (case.data["leads"].get(path, {}).get("verdict") == KEEP
            or any(row["path"] == path and row["verdict"] == KEEP for row in case.files(KEEP)))


def required(case):
    """Every place that must be searched or explained."""
    return [*(str(p.resolve()) for name in PLACES if (p := case.home / name).exists()), *ELSEWHERE,
            *case.config.get("other_copies", ())]


# Reviewing

def encrypted_replica(route):
    # Legacy path entries are standalone session libraries. A structured
    # installation has to declare whether it also owns an encrypted repository.
    if not isinstance(route, dict) or "operator" not in route:
        return False
    if type(route.get("encrypted")) is not bool:
        raise ValueError("Declare the encrypted history for this replica")
    return route["encrypted"]


def history_replica(config):
    """During migration the old encrypted repository can remain behind a separate operator."""
    if "encrypted_history_replica" not in config:
        return None
    name = config["encrypted_history_replica"]
    routes = config.get("archive_replicas", {})
    if not isinstance(name, str) or not name or name not in routes or not encrypted_replica(routes[name]):
        raise ValueError("Select the enrolled encrypted archive operator")
    return name


def history_result(case):
    journal = case.data["journal"]
    legacy = history_replica(case.config)
    if legacy != journal["plan"].get("encrypted_history_replica"):
        raise ValueError("Encrypted history operator changed since review")
    if legacy:
        require_reviewed_routes(journal, case.config["archive_replicas"])
        expected = journal["plan"]["replicas"][legacy]["digest"]
        verified = (journal.get("replica_receipts", {}).get(legacy) == expected and
                    journal.get("encrypted_receipts", {}).get(legacy) == expected)
        return dict(encrypted_history="purged" if verified else "unchecked")
    if journal["library"]:
        return case.archive(journal["library"], backups=True)
    return dict(encrypted_history="unchecked")


def review_replicas(routes, archive):
    """Bind each independent library's exact preview to the same owner review."""
    previews = {}
    for name in sorted(routes):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
            raise ValueError("Invalid replica name")
        row = archive(replica=name)
        if row.get("state") != "preview" or not re.fullmatch("[a-f0-9]{64}", row.get("digest", "")):
            raise ValueError(f"Replica {name} needs a complete preview before review")
        if row["digest"] in {item["digest"] for item in previews.values()}:
            raise ValueError("Duplicate archive replica")
        previews[name] = dict(digest=row["digest"], route_digest=digest(routes[name]), files=sorted(row["files"]),
                              observations=row["observations"], shared_files_kept=row["shared_files_kept"])
        if encrypted_replica(routes[name]):
            previews[name]["encrypted"] = True
    return previews


def apply_library(archive, expected, **route):
    result = archive(apply=expected, **route)
    if result.get("state") not in ("purged", "already_purged") or result.get("digest") != expected:
        raise ValueError("Mismatched library receipt")


def verify_library(archive, expected, **route):
    """Recheck a completed step without sending apply or requesting history work."""
    current = archive(**route)
    if current.get("state") != "already_purged" or current.get("digest") != expected:
        raise ValueError("Previously acknowledged library lost its receipt")


def verify_primary(journal, archive):
    if journal["library"] != journal["plan"]["library"]:
        raise ValueError("Primary library changed since approval")
    if "archive" in journal["done"]:
        if not journal["library"]:
            raise ValueError("Missing approved primary library")
        verify_library(archive, journal["library"])


def require_reviewed_routes(journal, routes):
    """A reused display name cannot transfer approval or an old receipt to a new operator."""
    approved = journal["plan"].get("replicas", {})
    if approved.keys() != routes.keys() or any(
            preview.get("encrypted", False) != encrypted_replica(routes[name])
            or preview.get("route_digest") != digest(routes[name])
            for name, preview in approved.items()):
        raise ValueError("Archive replica list changed since approval")
    return approved


def reconcile_replicas(journal, routes, archive, save):
    """Resume only approved replicas. A missing acknowledgement stays open."""
    approved = require_reviewed_routes(journal, routes)
    if not approved:
        return []
    receipts = journal.setdefault("replica_receipts", {})
    pending = []
    for name, preview in approved.items():
        expected = preview["digest"]
        try:
            if receipts.get(name) != expected:
                apply_library(archive, expected, replica=name)
                receipts[name] = expected
                save()
            else:
                # A different replica may have been offline for days. Check
                # the earlier acknowledgement again without reapplying it.
                verify_library(archive, expected, replica=name)
            if preview.get("encrypted"):
                history = journal.setdefault("encrypted_receipts", {})
                if history.get(name) != expected:
                    answer = archive(apply=expected, replica=name, backups=True)
                    if answer.get("encrypted_history") != "purged" or answer.get("blocked"):
                        pending.append(f"Replica {name} still has unverified encrypted history")
                        continue
                    history[name] = expected
                    save()
            continue
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        pending.append(f"Replica {name} has no verified removal receipt")
    return pending


def inspect(case):
    """Look at everything again. Return the exact plan, what blocks it and what will be left."""
    data, stops, left = case.data, [], []
    library = refresh(case)
    if library["state"] in ("pending", "already_purged"):
        stops.append(f"The archive already has a removal for this session ({library['state']})")
    scope = library.get("scope") or dict(tokens=sorted(session_token(*session(n)) for n in case.sessions(REMOVE)))
    here = purge_sources.survey(case.home, json.loads(Path(case.config["rules"]).read_bytes()), scope)
    running = os.environ.get("BB_THREAD_ID")
    with case.bb() as db:
        status = dict(db.execute("SELECT id,status FROM threads"))
        for name in case.sessions(REMOVE):
            row = data["sessions"][name]
            if row.get("claimed_by"):
                stops.append(f"{name} also belongs to {', '.join(row['claimed_by'])}, which is not listed")
            if name == f"bb:{running}":
                stops.append("The list includes the thread that is running this")
            elif name.startswith("bb:") and status.get(name[3:]) == "active":
                stops.append(f"{name} is still running")
        kept = {n[3:] for n in case.sessions(KEEP, UNSURE) if n.startswith("bb:")}
        for name in threads_below(db, {n[3:] for n in case.sessions(REMOVE) if n.startswith("bb:")}).keys() & kept:
            stops.append(f"BB deletes bb:{name} together with a listed thread, so it cannot be kept")
    for problem in here["problems"]:
        if problem["store"] == "sessions":
            stops += [f"{path} was {problem['reason']}" for path in problem["paths"]]
        elif problem["store"] != "bb":
            left += [f"{path}: {problem['reason']}" for path in problem["paths"] if not settled(case, path)]
        elif not problem["reason"].startswith("BB keeps this"):
            left += [f"{path}: {problem['reason']}" for path in problem["paths"] if not settled(case, path)]
    machines = sorted({row["machine"] for row in case.files(REMOVE)})
    for machine in machines:
        rows = [row for row in case.files(REMOVE) if row["machine"] == machine]
        for row, state in zip(rows, case.run_files(machine, rows=rows)):
            if state != "same":
                stops.append(f"{machine}:{row['path']} is {state}. Judge it again")
    data["handled"] = sorted(here["items"])
    if leads := open_leads(case, here["items"]):
        stops.append(f"{len(leads)} files name a listed session and are not judged yet: {', '.join(leads[:5])}"
                     + (" and more. See `show --leads`" if len(leads) > 5 else ""))
    left += data["strange"] + [f"{path}: unreadable" for path in data["unreadable"]]
    left += [f"{name}: owner not settled" for name in case.sessions(UNSURE)]
    left += [f"{row['machine']}:{row['path']}: owner not settled" for row in case.files(UNSURE)]
    left += [f"{row['path']}: owner not settled" for row in data["archive"] if row["verdict"] == UNSURE]
    left += [f"{path}: owner not settled" for path, row in data["leads"].items() if row.get("verdict") == UNSURE]
    wanted = digest([n.decode() for n in needles(case)])
    for place in required(case):
        # Searching a folder covers every place inside it.
        above = [str(p) for p in Path(place).parents] if place.startswith("/") else []
        row = data["places"].get(place) or next((r for p in above if (r := data["places"].get(p, {})).get("ids") == wanted), {})
        if "note" in row:
            if row["state"] == "not searched":
                left.append(f"{place}: not searched, {row['note']}")
        elif row.get("state") != "searched":
            stops.append(f"{place} has not been searched, and no reason is given")
        elif row["ids"] != wanted:
            stops.append(f"{place} was searched before the list grew. Search it again")
        elif row["unread"]:
            left.append(f"{place}: {len(row['unread'])} compressed or unreadable files not searched")
    left += [f"{name}: {row['note']}" for name, row in data["places"].items() if row["state"] == "remains"]
    plan = dict(root=data["root"], sessions={n: r["verdict"] for n, r in sorted(data["sessions"].items())},
                files=sorted([r["machine"], r["path"], r["pin"]] for r in case.files(REMOVE)),
                archive=sorted([r["path"], r["member"], r["pin"]] for r in data["archive"] if r["verdict"] == REMOVE),
                sources={n: {k: v for k, v in i.items() if k != "store"} for n, i in sorted(here["items"].items())},
                library=library.get("digest"), folders={p: r["other_sessions"] for p, r in bb_folders(case).items()})
    if legacy := history_replica(case.config):
        plan["encrypted_history_replica"] = legacy
    if routes := case.config.get("archive_replicas"):
        plan["replicas"] = review_replicas(routes, case.archive)
        if library.get("digest") in {p["digest"] for p in plan["replicas"].values()}:
            raise ValueError("The primary library was listed twice")
    return plan, stops, sorted(set(left)), library, scope


def document(case, plan, left, library, code):
    data = case.data
    def section(title, lines):
        return [f"## {title}", "", *(f"- {line}" for line in lines), ""] if lines else []

    def why(row):
        return "; ".join(row["evidence"])
    judged = [f"`{n}`: {why(data['sessions'][n])}" for n in case.sessions(REMOVE) if data["sessions"][n]["basis"] != "recorded"]
    judged += [f"`{r['machine']}:{r['path']}` ({r['files']} files, {r['bytes']} bytes): {why(r)}" for r in case.files(REMOVE)]
    judged += [f"archive `{r['path']}`: {why(r)}" for r in data["archive"] if r["verdict"] == REMOVE]
    folders = bb_folders(case)
    copies = [f"`{path}` also holds copies of {len(r['other_sessions'])} other sessions: "
              + ", ".join(f"`{n}`" for n in r["other_sessions"]) for path, r in folders.items() if r["other_sessions"]]
    copies += [f"the only full copy in the archive of `{path}`" for path, _, _ in library.get("only_copies", ())]
    lines = [f"# Permanent removal of `{data['root']}`", "", "This cannot be undone.", "",
             *section("Read this first: copies of sessions that otherwise stay", copies),
             *section("Included on judgment, not on a recorded link", judged),
             *section("Sessions and threads with a recorded link", [
                 f"`{n}`: {why(data['sessions'][n])}" for n in case.sessions(REMOVE) if data["sessions"][n]["basis"] == "recorded"]),
             *section("Folders BB deletes with its threads", [f"`{p}` ({r['files']} files)" for p, r in folders.items()]),
             *section(f"Provider files on {case.config['machine']}", [
                 f"`{n}` ({'its lines or rows only' if i['action'] != 'delete' and '/' in n else 'whole'})"
                 for n, i in plan["sources"].items()]
                 + ["Codex's databases are then rewritten without their unused space, while no program uses them"]
                 * any(i["action"] == "codex" for i in plan["sources"].values())),
             *section("Archive and backups", [
                 f"{library['observations']} archived files in {library['paths']} places, from {library['snapshots']} backups",
                 f"{library['rewritten_histories']} shared prompt histories lose only these sessions' lines"]
                 + [f"`{path}` ({pin[:12]})" for path, pin in library.get("files", ())]
                 if "observations" in library else ["Nothing in the archive"]),
             *section("Additional session libraries", [
                 line for name, row in plan.get("replicas", {}).items()
                 for line in [f"{name} has {row['observations']} observations and retains "
                              f"{row['shared_files_kept']} shared objects",
                              *([f"{name} also has encrypted history"] if row.get("encrypted") else []),
                              *(f"{name} `{path}` ({pin[:12]})" for path, pin in row["files"])]]),
             *section("Encrypted backups", ([f"The encrypted history operator is {plan['encrypted_history_replica']}"]
                                           if plan.get("encrypted_history_replica") else []) + [
                 "Every backup that holds these sessions is replaced by a copy without them. An older backup can also hold"
                 " files the library never listed. Those go only if their path or their own records name a listed session",
                 "An old copy of the search index, or an old export, is deleted if it holds them and the library has"
                 " everything else in it"]),
             *section("Stays, by decision", [f"`{n}`: {why(data['sessions'][n])}" for n in case.sessions(KEEP)]
                      + [f"`{r['machine']}:{r['path']}`: {why(r)}" for r in case.files(KEEP)]
                      + [f"`{path}`: {row['because']}" for path, row in sorted(data["leads"].items())
                         if row.get("verdict") == KEEP]),
             *section("Will remain or was not searched", left),
             "## Approval", "", f"Send this as its own message in the BB thread that prepared this list, `{os.environ['BB_THREAD_ID']}`:", "", f"    approve removal {code}", ""]
    return "\n".join(lines)


def approval(case):
    """The owner's own BB message naming this exact list. BB marks who sent each message."""
    review = case.data["review"]
    pattern = re.compile(rf"\s*approve removal {review['code']}\s*[.!]?\s*", re.I)
    with case.bb() as db:
        for event, raw in db.execute("SELECT id,data FROM events WHERE thread_id=? AND type='client/turn/requested' "
                                     "AND created_at>=? ORDER BY sequence", (review["thread"], review["at"])):
            row = json.loads(raw)
            if row.get("initiator") != "user" or row.get("senderThreadId"):
                continue
            parts = row.get("input")
            if (isinstance(parts, list) and len(parts) == 1 and isinstance(parts[0], dict)
                    and parts[0].get("type") == "text" and isinstance(parts[0].get("text"), str)
                    and pattern.fullmatch(parts[0]["text"])):
                return event
    raise ValueError(f"No approval yet. The owner must send `approve removal {review['code']}` "
                     "as its own message in the BB thread that ran the review")


# Removing

def delete_threads(case):
    listed = {name[3:] for name in case.sessions(REMOVE) if name.startswith("bb:")}
    with case.bb() as db:
        present = {name: (parent, owner, status) for name, parent, owner, status in db.execute(
            "SELECT id,parent_thread_id,lifecycle_owner_thread_id,status FROM threads")}
        if extra := threads_below(db, listed & present.keys()).keys() - listed:
            raise ValueError(f"{len(extra)} threads were started since the review. Review the list again")
    here = listed & present.keys()
    if any(present[name][2] == "active" for name in here):
        raise ValueError("A listed thread is running")
    for name in sorted(here, key=lambda n: bool({present[n][0], present[n][1]} & here)):
        with case.bb() as db:
            if not db.execute("SELECT 1 FROM threads WHERE id=?", (name,)).fetchone():
                continue
        subprocess.run(["bb", "thread", "delete", name, "--yes", "--confirm-child-threads"], check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    with case.bb() as db:
        if any(db.execute("SELECT 1 FROM threads WHERE id=?", (name,)).fetchone() for name in listed):
            raise ValueError("BB still has a listed thread")
    # BB empties a deleted thread's folders shortly afterwards.
    deadline = time.monotonic() + 30
    while any(Path(p).exists() for p in case.data["journal"]["plan"]["folders"]) and time.monotonic() < deadline:
        time.sleep(1)


def delete_files(case, machine):
    rows = [row for row in case.files(REMOVE) if row["machine"] == machine]
    states = case.run_files(machine, rows=rows, apply=True)
    if not set(states) <= {"deleted", "missing"}:
        raise ValueError(f"A listed file on {machine} changed. Nothing more was deleted. Review the list again")


def delete_sources(case):
    """Whether everything went. Codex may refuse for now, and the next run tries again."""
    journal = case.data["journal"]
    found = purge_sources.purge(case.home, json.loads(Path(case.config["rules"]).read_bytes()), journal["scope"],
                                journal["plan"]["sources"])
    journal["errors"] = found.get("errors", [])
    return not found["items"]


def in_use(path):
    """Whether a program has this file open. Without a way to tell, assume so."""
    program = shutil.which("lsof") or "/usr/sbin/lsof"
    if not Path(program).exists():
        return True
    files = [name for name in (str(path), f"{path}-wal", f"{path}-shm") if Path(name).exists()]
    return bool(subprocess.run([program, "-t", "--", *files], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout.strip())


def names_removed(path, find):
    """Whether these bytes, or SQLite's log beside them, hold a removed ID. None if unreadable."""
    results = [look((str(p), find))[1] for p in (path, Path(f"{path}-wal")) if p.is_file()]
    return None if None in results else any(results)


def compact(case):
    """Codex deletes its rows but leaves their text in unused space. Rewrite the file without it."""
    journal, find = case.data["journal"], finder(needles(case))
    journal["space"] = []
    if "provider files" not in journal["done"]:
        return False
    for path in sorted({p for pattern in purge_sources.CODEX_STORES for p in case.home.glob(pattern)}):
        if str(path) in journal.setdefault("compacted", []) or not names_removed(path, find):
            continue
        if in_use(path):
            problem = "a program has it open. Close every Codex session, then run `apply` again"
        elif shutil.disk_usage(path.parent).free < 3 * path.stat().st_size + 1024**3:
            problem = "too little free disk space to rewrite it"
        else:
            with closing(sqlite3.connect(path, timeout=5)) as db:
                db.execute("VACUUM")
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            # Any mention left is in a row of another session, which stays.
            journal["compacted"].append(str(path))
            case.save()
            continue
        journal["space"].append(f"{path}: deleted text can remain in its unused space: {problem}")
    return not journal["space"]


def apply(case):
    data = case.data
    if case.config.get("review_only"):
        # Staging reads this machine's live sessions, which only production may erase.
        raise ValueError("This installation can prepare a removal but not apply one")
    if "review" not in data:
        raise ValueError("Write a review first")
    if "journal" not in data:
        plan, stops, _, library, scope = inspect(case)
        if stops or digest(plan) != data["review"]["digest"]:
            raise ValueError("The list changed since the review. Review it again")
        data["journal"] = dict(approval=approval(case), plan=plan, scope=scope, library=library.get("digest"), done=[])
        case.save()
    journal = data["journal"]
    routes = case.config.get("archive_replicas", {})
    if history_replica(case.config) != journal["plan"].get("encrypted_history_replica"):
        raise ValueError("Encrypted history operator changed since review")
    if digest(journal["plan"]) != data["review"]["digest"] or journal["plan"].get("replicas", {}).keys() != routes.keys():
        raise ValueError("Approved plan or archive replica list changed")
    require_reviewed_routes(journal, routes)
    verify_primary(journal, case.archive)
    steps = [("BB threads", lambda: delete_threads(case))]
    steps += [(f"files on {machine}", lambda machine=machine: delete_files(case, machine))
              for machine in sorted({row["machine"] for row in case.files(REMOVE)})]
    steps += [("provider files", lambda: delete_sources(case)), ("unused space", lambda: compact(case))]
    if journal["library"]:
        steps += [("archive", lambda: apply_library(case.archive, journal["library"]))]
    for name, step in steps:
        if name not in journal["done"]:
            if step() is not False:
                journal["done"].append(name)
            case.save()
    remaining = reconcile_replicas(journal, routes, case.archive, case.save)
    return result(case, history_result(case), remaining)


def result(case, backups, remaining=()):
    """Search again, and say what is left. Only an empty list is complete."""
    journal, left = case.data["journal"], list(remaining)
    here = purge_sources.survey(case.home, json.loads(Path(case.config["rules"]).read_bytes()), journal["scope"])
    left += journal.get("errors", []) + journal.get("space", []) + [f"{name}: still present" for name in here["items"]]
    left += [f"{path}: {p['reason']}" for p in here["problems"] for path in p["paths"] if not settled(case, path)]
    left += [f"{folder}: BB has not deleted it" for folder in journal["plan"]["folders"] if Path(folder).exists()]
    left += [line for line in case.data["review"]["left"] if line not in left]
    # Histories were edited line by line and databases rewritten, so what they
    # still say belongs to another session.
    find = finder(needles(case))
    checked = {str(case.home / name) for name in HISTORIES} | set(journal.get("compacted", ()))
    checked |= {line.split(": ")[0] for line in journal.get("space", ())}
    for path, row in sorted(case.data["leads"].items()):
        if "verdict" not in row and path not in checked and Path(path).is_file() and (
                found := names_removed(Path(path), find)) is not False:
            left.append(f"{path}: " + ("unreadable" if found is None else "still names a removed session"))
    if backups["encrypted_history"] != "purged":
        left.append("encrypted backups: " + backups["encrypted_history"].replace("_", " "))
    left += [f"encrypted backups: {reason} ({count})" for reason, count in backups.get("blocked", {}).items()]
    answer = dict(complete=not left, done=journal["done"], backups=backups["encrypted_history"], left=left)
    if not left:
        # The case names everything it removed. Keep proof without the names.
        receipt = dict(root=session_token(*session(case.data["root"])), list=case.data["review"]["digest"],
                       approval=journal["approval"], finished=int(time.time()), sessions=len(case.sessions(REMOVE)))
        if journal.get("replica_receipts"):
            receipt["replicas"] = sorted(journal["replica_receipts"].values())
        if journal.get("encrypted_receipts"):
            receipt["encrypted_replicas"] = sorted(journal["encrypted_receipts"].values())
        (case.folder / (case.name + ".receipt")).write_text(json.dumps(receipt) + "\n")
        case.path.with_suffix(".md").unlink(missing_ok=True)
        case.path.unlink()
    return answer


# Commands

def judge(case, verdict, items, machine, member, pin, because):
    """Record a reasoned decision about sessions, files, leads or archived files."""
    data, here = case.data, case.config["machine"]
    if not because.strip():
        raise ValueError("Say why")
    if member or pin:
        if len(items) != 1 or not member or not pin:
            raise ValueError("Name one archived file with its --member and --pin")
        data["archive"] = [r for r in data["archive"] if (r["path"], r["member"], r["pin"]) != (items[0], member, pin)]
        data["archive"].append(dict(path=items[0], member=member, pin=pin, verdict=verdict, evidence=[because]))
        return
    sessions = [item for item in items if re.match(r"[a-z-]+:", item)]
    for item in sessions:
        session(item)
        row = data["sessions"].get(item, dict(basis="judgment", evidence=[]))
        if row["basis"] == "recorded" and verdict != REMOVE:
            raise ValueError(f"{item} is recorded as part of this one. {row['evidence'][0]}")
        data["sessions"][item] = dict(row, verdict=verdict, evidence=[*row["evidence"], because])
    paths = [item for item in items if item not in sessions]
    if verdict == REMOVE:
        paths = [p for p in paths if check_path(case, p, machine or here)]
        for path, found in zip(paths, case.run_files(machine or here, describe=True, rows=[dict(path=p) for p in paths])):
            if found["state"] != "present":
                raise ValueError(f"{path} is {found['state']}")
            if found["tracked"]:
                raise ValueError(f"{path} is tracked by Git. Editing a repository's file does not make it a session's")
            if found["database"] and shared_state(case, path, machine or here):
                raise ValueError(f"{path} is a database that other sessions use")
            data["files"] = [r for r in data["files"] if (r["machine"], r["path"]) != (machine or here, path)]
            data["files"].append(dict(machine=machine or here, path=path, verdict=verdict, evidence=[because],
                                      **{k: found[k] for k in ("pin", "files", "bytes")}))
        return
    for path in paths:
        data["files"] = [r for r in data["files"] if (r["machine"], r["path"]) != (machine or here, path)]
        below = [lead for lead in data["leads"] if (machine or here) == here
                 and (lead == path or lead.startswith(path.rstrip("/") + "/"))]
        for lead in below:
            data["leads"][lead].update(verdict=verdict, because=because)
        if not below:
            data["files"].append(dict(machine=machine or here, path=path, verdict=verdict, evidence=[because]))


def shared_state(case, path, machine):
    if machine != case.config["machine"]:
        return False
    inside = [case.home / base for base in purge_sources.PER_THREAD]
    return (any(Path(path).is_relative_to(case.home / root) for root in purge_sources.STATE)
            and not any(Path(path).is_relative_to(folder) for folder in inside))


def check_path(case, name, machine):
    path = Path(name)
    if not path.is_absolute() or ".." in path.parts or len(path.parts) < 4:
        raise ValueError(f"Give the full path of one specific file or folder: {name}")
    if machine == case.config["machine"]:
        guarded = [case.home, case.folder, *(case.home / n for n in (*PLACES, *NATIVE, *HISTORIES, *purge_sources.STATE,
                                                                   *purge_sources.PER_THREAD, ".bb/bb.db"))]
        if any(path == g or path in g.parents for g in guarded):
            raise ValueError(f"{name} holds more than one session")
    return True


def main():
    parser = argparse.ArgumentParser(prog="removal", description=__doc__.split("\n")[0])
    parser.add_argument("--config", type=Path, required=True, help=argparse.SUPPRESS)
    parser.add_argument("--operator", required=True, help=argparse.SUPPRESS)
    ops = parser.add_subparsers(dest="op", required=True)

    def command(name, text):
        sub = ops.add_parser(name, help=text)
        if name != "new":
            sub.add_argument("case")
        return sub
    command("new", "open a case and follow every recorded link").add_argument("root", metavar="AGENT:ID")
    show = command("show", "print the case")
    show.add_argument("--leads", action="store_true", help="list only the files nobody has judged")
    find = command("search", "read every byte below some places for the listed IDs")
    find.add_argument("place", nargs="+")
    find.add_argument("--text", action="append", default=[], help="also look for this exact text")
    find.add_argument("--seconds", type=int, default=90, help="stop each place after this long; the same command continues")
    decide = command("judge", "record a decision and its reason")
    decide.add_argument("verdict", choices=(REMOVE, KEEP, UNSURE))
    decide.add_argument("item", nargs="+", help="AGENT:ID or a full path")
    decide.add_argument("--because", required=True)
    decide.add_argument("--machine", help="for a file on another lab machine")
    decide.add_argument("--member", help="with --pin, for a file in the archive")
    decide.add_argument("--pin")
    place = command("place", "say what was done about a place that `search` cannot read")
    place.add_argument("name")
    place.add_argument("state", choices=("searched", "not-searched", "none", "remains"),
                       help="none: there is no such place. remains: something here that this tool cannot remove")
    place.add_argument("--note", required=True)
    command("review", "check everything and write the list for approval")
    command("apply", "remove the approved list, or continue doing so")
    command("abandon", "delete a case that has removed nothing")
    args = parser.parse_args()
    if args.op == "new":
        args.case = uuid.uuid4().hex[:12]
    case = Case(args)
    case.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Hold one case through its journal update. Only destructive operations
    # serialize across cases. Reload after waiting so a stale plan cannot win.
    with case.path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        case = Case(args)
        if args.op == "new":
            session(args.root)
            case.data = dict(schema=1, root=args.root, sessions={}, files=[], archive=[], places={}, leads={})
            note(case, args.root, REMOVE, "recorded", "requested by name")
            refresh(case)
            case.save()
            answer = dict(case=case.name, sessions=case.data["sessions"], folders=bb_folders(case), to_search=required(case))
        elif case.data is None:
            raise ValueError("No such case, or it is complete")
        elif args.op == "show":
            answer = {path: case.data["leads"][path]["names"] for path in open_leads(case, case.data.get("handled", ()))} if args.leads else case.data
        elif args.op == "apply":
            with (case.folder / ".lock").open("a") as writer:
                fcntl.flock(writer, fcntl.LOCK_EX)
                answer = apply(case)
        elif "journal" in case.data:
            raise ValueError("This case is being removed. Only `apply` can continue")
        elif args.op == "abandon":
            case.path.unlink()
            case.path.with_suffix(".md").unlink(missing_ok=True)
            answer = dict(state="abandoned")
        else:
            case.data.pop("review", None)
            if args.op == "search":
                answer = []
                for name in args.place:
                    answer.append(search(case, name, args.text, args.seconds))
                    case.save()  # a long search must not be lost to a later one
            elif args.op == "judge":
                judge(case, args.verdict, args.item, args.machine, args.member, args.pin, args.because)
                answer = dict(state="recorded")
            elif args.op == "place":
                case.data["places"][args.name] = dict(state=args.state.replace("-", " "), note=args.note)
                answer = dict(state="recorded")
            else:
                thread = os.environ.get("BB_THREAD_ID")
                if not thread:
                    raise ValueError("Review from a BB thread. The owner approves in that thread")
                plan, stops, left, library, _ = inspect(case)
                if stops:
                    answer = dict(state="not ready", stops=stops)
                else:
                    code = digest(plan)[:12]
                    case.data["review"] = dict(digest=digest(plan), code=code, thread=thread, at=int(time.time() * 1000),
                                               left=left)
                    report = case.path.with_suffix(".md")
                    report.write_text(document(case, plan, left, library, code))
                    answer = dict(state="ready", review=str(report), approve=f"approve removal {code}", approve_in=f"bb:{thread}",
                                  remove=dict(sessions=len(case.sessions(REMOVE)), files=len(plan["files"]),
                                              provider_items=len(plan["sources"]), archived=library.get("observations", 0)),
                                  left=left)
            case.save()
    print(json.dumps(answer, indent=1))
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] == ["--read-batch"]:
        with suppress(PermissionError):  # a sandbox can forbid it
            os.nice(10)
        batch, listed = json.load(sys.stdin)
        search_for = finder([n.encode() for n in listed])
        json.dump([look((path, search_for)) for path in batch], sys.stdout)
        raise SystemExit
    try:
        raise SystemExit(main())
    except (ValueError, KeyError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        sys.exit(f"Removal: {error}")
