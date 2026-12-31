"""Replay retained native versions only inside a private Linux staging guest."""
from contextlib import closing
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import traceback

from exporters import session_delta, session_files


def require(ok):
    if not ok:
        raise ValueError("Profile rehearsal failed")


ROOTS = {"claude-code": ".claude/projects/", "pi": ".pi/agent/sessions/", "codex": ".codex/sessions/"}


def pair(root, agent="claude-code", *, library=None, guard=None):
    prefix = ROOTS[agent]
    objects = (library or root) / "objects"
    with closing(sqlite3.connect((root / "work/locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        previous = {}
        candidates = []
        repeated = []
        for stamp, path, pin, size, original in db.execute("""
            SELECT stamp,path,hash,bytes,original FROM files
            JOIN origins USING(snapshot,member) JOIN publications USING(snapshot)
            WHERE path LIKE ? AND original LIKE ?
            ORDER BY stamp,snapshot,member""", ("%/" + agent + "/%", "%/" + prefix + "%.jsonl")):
            name = session_files.relative_path(prefix + original.split("/" + prefix, 1)[1])
            if (path, name) in previous:
                then, old, length = previous[path, name]
                if then < stamp and 0 < length < size <= 32 << 20:
                    candidates.append((size, length, name, old, pin))
                elif agent == "pi" and then < stamp and old == pin and 0 < length == size <= 32 << 20:
                    repeated.append((size, length, name, old, pin))
            previous[path, name] = stamp, pin, size
    # Read only plausible pairs, smallest first, with a fixed upper bound.
    for size, length, name, old, pin in sorted(candidates)[:32] + sorted(repeated)[:1]:
        for key, expected in ((old, length), (pin, size)):
            if guard:
                guard()
            src = objects / key
            require(src.is_file() and src.resolve() == src and src.stat().st_size == expected)
            with src.open("rb") as stream:
                require(hashlib.file_digest(stream, "sha256").hexdigest() == key)
        with (objects / pin).open("rb") as stream:
            data = stream.read(length)
            if hashlib.sha256(data).hexdigest() == old and (agent != "codex" or data.endswith(b"\n")):
                return name, old, pin, length, size
    raise ValueError("No verified append pair")


def exercise(root, agent="claude-code", *, library=None, guard=None):
    require(os.geteuid() != 0 and not Path("/proc/swaps").read_text().splitlines()[1:])
    name, old, new, length, size = pair(root, agent, library=library, guard=guard)
    objects = (library or root) / "objects"
    rules = dict(session_members=True, minimum_free_bytes=32 << 20,
                 agent_profiles=[dict(agent=agent, root=name.parts[0], files=["**/*.jsonl"])])
    with tempfile.TemporaryDirectory(dir=root) as d:
        scratch = Path(d)
        home = scratch / "producer"
        target = home / name
        target.parent.mkdir(parents=True)
        shutil.copyfile(objects / old, target)
        original = session_files.capture(home, scratch / "first", rules)
        require(original["revisions"] == {str(name): old} and not original["sqlite_databases"])
        previous = dict(original, accept_log_prefix=session_delta.offer_logs(original, objects))
        profile = home / name.parts[0]
        try:
            profile.chmod(0)
            denied = session_files.capture(home, scratch / "denied", rules)
            require(not denied["files"] and not denied["deferred"])
            require(session_files.coverage_marks(session_files.coverage_problems({"id": "native"}, denied)))
        finally:
            profile.chmod(0o700)
        if guard:
            guard()
        if old == new:
            idle = session_files.capture(home, scratch / "idle", rules, original["revisions"],
                                         prior_coverage=original["coverage"])
            require(not idle["files"] and not idle["deferred"] and idle["revisions"] == original["revisions"])
            return dict(verified=size, inaccessible_alert=True, append_verified=False, unchanged_files=0,
                        native_original_verified=False)
        if agent == "codex":
            check_spans(home, name, scratch, objects / new, length, size, new)
        else:
            shutil.copyfile(objects / new, target)
        changed = scratch / "changed"
        update = session_files.capture(home, changed, rules, original["revisions"], prior_coverage=original["coverage"])
        require(not update["sqlite_databases"] and not update["deferred"])
        require(not session_files.coverage_problems({"id": "native"}, update))
        if guard:
            guard()
        require(update["revisions"] == {str(name): new})
        offsets = session_delta.append_offsets(changed, update, previous)
        require(offsets == {str(name): length})
        packet = session_delta.encode(update, previous)
        restored = session_delta.decode(json.loads(json.dumps(packet)), previous)
        require(restored == update)
        dest = scratch / "received"
        tail = dest / name
        tail.parent.mkdir(parents=True)
        with (changed / name).open("rb") as source, tail.open("xb") as out:
            source.seek(length)
            shutil.copyfileobj(source, out)
        require(tail.stat().st_size == size - length)
        # The same valid tail is unusable while its immutable base is missing.
        unavailable = scratch / "unavailable"
        unavailable.mkdir()
        try:
            session_delta.restore_logs(dest, restored, previous, unavailable, offsets, 32 << 20)
        except ValueError:
            require(tail.stat().st_size == size - length)
        else:
            raise ValueError("Missing prefix was accepted")
        session_delta.restore_logs(dest, restored, previous, objects, offsets, 32 << 20)
        with tail.open("rb") as stream:
            require(hashlib.file_digest(stream, "sha256").hexdigest() == new)
        idle = session_files.capture(home, scratch / "idle", rules, restored["revisions"],
                                     prior_coverage=restored["coverage"])
        require(not idle["files"] and not idle["deferred"] and idle["revisions"] == update["revisions"])
        return dict(base=length, appended=size-length, verified=size, inaccessible_alert=True, missing_base_refused=True,
                    append_verified=True, projected_spans_verified=agent == "codex",
                    unchanged_files=0, native_original_verified=False)


def exercise_omissions(root, library, guard):
    """Remove and return disposable copies of two actual provider roots.

    Run the command-line exporter, checkpoint decoder and local warning
    delivery together. The private mailbox never contacts a mail server.
    """
    require(os.geteuid() != 0 and not Path("/proc/swaps").read_text().splitlines()[1:])
    sys.path.insert(0, str(Path(session_files.__file__).parent))
    try:
        import collect_plan
        return _exercise_omissions(root, library, guard, collect_plan)
    finally:
        sys.path.pop(0)


def _exercise_omissions(root, library, guard, collect_plan):
    from contextlib import contextmanager, redirect_stdout
    from functools import partial
    from io import StringIO
    from mailbox import Maildir
    from types import SimpleNamespace
    from exporters import archive_alert, fleet_inventory, session_census

    guard()
    pairs = [pair(root, agent, library=library, guard=guard) for agent in ("claude-code", "codex")]
    with tempfile.TemporaryDirectory(dir="/dev/shm") as tmp, redirect_stdout(StringIO()):
        scratch = Path(tmp)
        require(shutil.disk_usage(scratch).free > (128 << 20) + 8 * sum(p[-1] for p in pairs))
        home = scratch / "producer"
        directories = []
        for name, old, *_ in pairs:
            target = home / name
            target.parent.mkdir(parents=True)
            shutil.copyfile(library / "objects" / old, target)
            directories.append(home / name.parts[0])
        require(len(set(directories)) == 2)
        rules = dict(session_members=True, mac_conversations=True, minimum_free_bytes=32 << 20)
        config = scratch / "rules"
        config.write_text(json.dumps(rules))
        source = dict(id="native", kind="native", incremental=True, session_delta=True,
                      command=["/usr/bin/env", f"TMPDIR={scratch}", sys.executable, "-B",
                               session_files.__file__, "--root", str(home), "--config", str(config),
                               "--since", "-"])
        args = SimpleNamespace(local=True, state=scratch / "state", test=True, recipient="postmaster@localhost")
        checkpoint = None

        @contextmanager
        def deliver(args):
            with closing(Maildir(scratch / "inbox")) as box:
                yield args.recipient, box.add

        def observe(absent, *, updated=False):
            nonlocal checkpoint
            guard()
            census = session_census.inspect_home(home, rules)
            measured = fleet_inventory.census_measurement(census)
            require(len(measured["stamps"]) == len(pairs) - len(absent))
            require(census["states"].get("observed", 0) == len(pairs) - len(absent))
            with tempfile.TemporaryDirectory(dir=scratch) as step:
                incoming = Path(step)
                stats = collect_plan.collect_one(source, incoming, checkpoint, objects=library / "objects",
                    transport=partial(collect_plan.capture_stream, typed_status=True, diagnostic={}, timeout=45))
                checkpoint = (incoming / "native" / "manifest.json").read_bytes()
            guard()
            doc = json.loads(checkpoint)
            require(not doc["sqlite_databases"] and not doc["deferred"])
            require(doc["revisions"] == {str(row[0]): row[2 if updated else 1]
                                        for i, row in enumerate(pairs) if i not in absent})
            mac = doc["coverage"]["mac_conversations"]
            require(set(mac["lost_members"]) == {str(pairs[i][0]) for i in absent})
            problems = session_files.coverage_problems(source, doc)
            marks = set(session_files.coverage_marks(problems))
            archive_alert.notify(args, archive_alert.local_problems(problems) if problems else set(),
                                 deliver, details=marks)
            with closing(Maildir(scratch / "inbox")) as box:
                require(all(not any(mark in message.as_string() for mark in marks) for message in box))
                return marks, len(box), stats["files"]

        # Both provider roots begin unreviewed. Their enrollment warning
        # must not suppress a later disappearance, or silently enroll them.
        baseline, alerts, sent = observe(set())
        require(baseline and alerts == 1 and sent == 2)
        for i, directory in enumerate(directories):
            directory.rename(scratch / directory.name)
            missing = set(range(i + 1))
            marks, alerts, sent = observe(missing)
            require(alerts == i + 2 and not sent)
            require(observe(missing) == (marks, alerts, 0))
        for directory in directories:
            (scratch / directory.name).rename(directory)
        restored, alerts, sent = observe(set())
        require(restored == baseline and alerts == 3 and sent == 2)
        for name, _, new, *_ in pairs:
            shutil.copyfile(library / "objects" / new, home / name)
        require(observe(set(), updated=True) == (baseline, alerts, 2))
        require(observe(set(), updated=True) == (baseline, alerts, 0))
        directories[0].rename(scratch / directories[0].name)
        reopened, count, sent = observe({0}, updated=True)
        require(reopened - baseline and count == alerts + 1 and not sent)
        (scratch / directories[0].name).rename(directories[0])
        require(observe(set(), updated=True) == (baseline, 4, 1))
        # Change only the locations of the two real disposable copies. A
        # launcher alias must neither duplicate a session nor hide a gap.
        guard()
        profiles = directories[0] / "profiles"
        profiles.mkdir()
        link = profiles / scratch.name
        link.symlink_to(directories[0], target_is_directory=True)
        alias = session_census.inspect_home(home, rules)
        require(alias["aliases"] == 1 and not alias["issues"] and alias["states"] == {"observed": 2})
        require(observe(set(), updated=True) == (baseline, 4, 0))
        link.unlink()
        link.symlink_to(directories[1], target_is_directory=True)
        wrong = session_census.inspect_home(home, rules)
        require(wrong["issues"] and not wrong["aliases"])
        link.unlink()

        # os.walk will enter a linked top directory even with followlinks
        # disabled. Neither the selector nor the unmatched-file census may
        # inspect the target through that link.
        projects = directories[0] / "projects"
        outside = scratch / projects.name
        projects.rename(outside)
        projects.symlink_to(outside, target_is_directory=True)
        closed = session_census.inspect_home(home, rules)
        require(closed["states"].get("inaccessible") == 1 and closed["issues"] and not closed["unmatched"])
        projects.unlink()
        link.mkdir()
        outside.rename(link / "projects")
        moved = session_census.inspect_home(home, rules)
        require(not moved["issues"] and moved["states"].get("observed") == 2)
        require(len(fleet_inventory.census_measurement(moved)["stamps"]) == 2)
        # Withhold evidence or mislabel an occupied root as empty. Neither
        # may turn the observed source into an inspected-empty host.
        unsigned = dict(alias, profiles=[dict(p) for p in alias["profiles"]])
        unsigned["profiles"][0].pop("inventory_stamp")
        mislabeled = dict(moved, profiles=[dict(p, status="no-matches") for p in moved["profiles"]])
        # Removing rows must not turn an occupied account into a verified
        # empty result while the producer still reports occupied profiles.
        stripped = dict(moved, profiles=[])
        shortened = dict(moved, profiles=moved["profiles"][:-1])
        inflated = dict(moved, profiles=moved["profiles"] + moved["profiles"][:1])
        substituted = dict(moved, profiles=moved["profiles"][:1] * len(moved["profiles"]))
        uncounted = {k: v for k, v in moved.items() if k != "states"}
        invalid_reports = (closed, wrong, unsigned, mislabeled, stripped, shortened, inflated,
                           substituted, uncounted)
        for invalid in invalid_reports:
            try:
                fleet_inventory.census_measurement(invalid)
            except ValueError:
                continue
            raise ValueError("Accepted incomplete census")
        observed = {p["root"] for p in moved["profiles"] if p["status"] == "observed"}
        review = session_files.mac_preflight(observed, {}, {}, {})
        require(str(link.relative_to(home)) in review["unreviewed_roots"] and not review["preflight"])
        (link / "projects").rename(projects)
        link.rmdir()
        require(observe(set(), updated=True) == (baseline, 4, 0))
        guard()
        # Replay the earlier Claude revision under the same relative path
        # alongside the current pair. Its membership stamp legitimately
        # repeats across homes, never twice within the first home.
        peer = scratch / "peer"
        name, old, *_ = pairs[0]
        (peer / name).parent.mkdir(parents=True)
        shutil.copyfile(library / "objects" / old, peer / name)
        combined = session_census._inspect_homes({home, peer})
        stamps = fleet_inventory.census_measurement(combined)["stamps"]
        require(len(stamps) == 3 and len(set(stamps)) == 2)
        require(all("root" not in p for p in combined["profiles"]))
        rows = combined["profiles"].copy()
        sizes = combined["home_counts"]
        start = sum(sizes[:sizes.index(2)])
        rows[start + 1] = rows[start]
        missing_counts = {k: v for k, v in combined.items() if k != "home_counts"}
        broken = (dict(combined, profiles=rows), missing_counts,
                  dict(combined, home_counts=combined["home_counts"][:-1]))
        for invalid in broken:
            try:
                fleet_inventory.census_measurement(invalid)
            except ValueError:
                continue
            raise ValueError("Accepted ambiguous multi-home census")
        guard()
        return dict(omissions=2, reopened=1, updated=2, idle_files=0, duplicate_warnings=0,
                    alerts_before_recovery=count, alias_checks=2, linked_root_rejected=1,
                    moved_profiles=1, census_rejections=len(invalid_reports) + len(broken),
                    multi_home_profiles=len(stamps))


def check_spans(home, name, scratch, source, length, size, new):
    """Codex emits complete ranges instead of a replacement log."""
    sys.path.insert(0, str(Path(session_files.__file__).parent))
    try:
        import codex_sessions
    finally:
        sys.path.pop(0)

    def rollout(stage, prior):
        output = scratch / stage
        output.mkdir()
        result = dict(files=[], revisions={}, coverage={})
        require(codex_sessions.rollout(home, output, name, result, prior.get("revisions", {}),
                                       prior.get("coverage", {}), 32 << 20, False, set()))
        return result

    previous = rollout("base-spans", {})
    shutil.copyfile(source, home / name)
    update = rollout("new-spans", previous)
    restored = session_delta.decode(session_delta.encode(update, previous), previous)
    require(restored == update and len(update["files"]) == 1 and len(update["revisions"]) == 2)
    suffix, = update["files"]
    first, = previous["revisions"]
    require(update["revisions"][first] == previous["revisions"][first])
    require(suffix["path"].endswith(f"-{length:016x}-{size:016x}.jsonl"))
    head = (scratch / "base-spans" / session_files.relative_path(first)).read_bytes()
    tail = (scratch / "new-spans" / session_files.relative_path(suffix["path"])).read_bytes()
    require(len(head) == length and len(tail) == size - length)
    require(hashlib.sha256(tail).hexdigest() == update["revisions"][suffix["path"]])
    require(hashlib.sha256(head + tail).hexdigest() == new)
    idle = rollout("idle-spans", restored)
    require(not idle["files"] and idle["revisions"] == update["revisions"])


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--agent", choices=sorted(ROOTS), default="claude-code")
    args = parser.parse_args()
    try:
        print(json.dumps(exercise(args.root.resolve(strict=True), args.agent)))
    except Exception as exc:
        print(type(exc).__name__, [f.lineno for f in traceback.extract_tb(exc.__traceback__)])
        sys.exit(1)
