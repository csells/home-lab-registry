"""Exercise a real family only in an isolated, temporary archive and repository."""
from collections import defaultdict
from contextlib import chdir, closing, redirect_stdout
import ctypes
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import select
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

import archive_index
import index_maintenance
import latest_search
import prepare_session_archive as seed
import removal_case
import thread_purge
from exporters import session_links
from purge_history import inventory, run


def family(db):
    sizes = dict(db.execute("""SELECT owner,sum(bytes) FROM session_objects
                        JOIN files USING(hash,snapshot,path,member) GROUP BY owner"""))
    edges = [e for raw, in db.execute("SELECT DISTINCT links FROM session_objects WHERE links<>'[]'")
             for e in json.loads(raw)]
    claims = defaultdict(set)
    children = set()
    forks = set()
    for e in edges:
        if e["relation"] == "started-by" and e["parent"].startswith("bb:"):
            children.add(e["parent"])
        if e["relation"] == "copied-from":
            forks.add(e["child"])
        if e["relation"] == "provider-claim":
            for provider in ("codex", "claude-code", "pi"):
                name = provider + ":" + e["session"].removeprefix("pi_")
                if name in sizes:
                    claims["bb:" + e["thread"]].add(name)
    choices = []
    for parent in children & claims.keys():
        group = {parent}
        while True:
            more = session_links.below(edges, *group) | {owner for n in group for owner in claims.get(n, ())}
            if more <= group:
                break
            group |= more
        if group - sizes.keys() or any(v & group for n,v in claims.items() if n not in group):
            continue
        if any(n.startswith("pi:") for n in group):
            continue
        choices.append((sum(sizes[n] for n in group), parent, group))
    size, parent, group = min(choices)
    neighbor = min((forks & sizes.keys()) - group, key=sizes.get)
    if size + sizes[neighbor] > 256 * 1024**2:
        raise ValueError("No bounded family for the private drill")
    return parent, group, neighbor, min(claims[parent])


def watch_payloads(objects, pins):
    """Linux reports reads of a watched inode through any of its hard links."""
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
    if fd < 0:
        raise OSError(ctypes.get_errno(), "Cannot observe reads")
    for pin in pins:
        if libc.inotify_add_watch(fd, os.fsencode(objects / pin), 1) < 0:  # IN_ACCESS
            os.close(fd)
            raise OSError(ctypes.get_errno(), "Cannot observe survivor")
    return fd


@unittest.skipUnless(os.getenv("SESSION_FAMILY_REVIEW") and shutil.which("restic"),
                     "needs the isolated replacement and a disposable encrypted repository")
class Family(unittest.TestCase):
    def test_family_and_encrypted_copy(self):
        self.exercise(False)

    def test_retain_native_mirror(self):
        self.exercise(True)

    def exercise(self, keep_mirror):
        source = Path(os.environ["SESSION_FAMILY_REVIEW"]).resolve(strict=True)
        with closing(sqlite3.connect((source / "replacement/locations.db").as_uri() + "?mode=ro", uri=True)) as db:
            parent, targets, neighbor, mirror = family(db)
        spared = {neighbor}
        if keep_mirror:
            targets.remove(mirror)
            spared.add(mirror)
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()) as output:
            base = Path(tmp).resolve()
            work, library = base / "work", base / "library"
            work.mkdir()
            library.mkdir()
            objects = library / "objects"
            objects.mkdir()
            kept = set()
            with (library / "manifest.jsonl").open("x") as dest, (source / "seed/current/manifest.jsonl").open() as src:
                for line in src:
                    row = json.loads(line)
                    owner = ":".join(thread_purge.identity(row["path"]))
                    if owner not in targets and owner not in spared:
                        continue
                    dest.write(line)
                    pin = row["hash"]
                    if owner in spared:
                        kept.add((row["path"], pin))
                    if not (objects / pin).exists():
                        shutil.copyfile(source / "seed/objects" / pin, objects / pin)
                        (objects / pin).chmod(0o440)
            with chdir(library):
                seed.catalog(work)
                seed.metadata(work)
                seed.finish(work, seed.prepare(work, 2, 12))
            conf = work / "config"
            with closing(sqlite3.connect(work / "locations.db")) as db:
                active = archive_index.segments(db)
                physical = latest_search.physical_locations(conf, iter(active))
                self.assertTrue(physical == latest_search.recoll_files(conf, active))
                self.assertTrue(physical == archive_index.published_locations(db))
            copy = base / "cloned"
            if index_maintenance.clone_segment(conf / "xapiandb", copy):
                for entry in copy.iterdir():
                    self.assertFalse(entry.samefile(conf / "xapiandb" / entry.name))
                shutil.rmtree(copy)
            config = dict(work=str(work), library=str(library))
            request = dict(root=parent, sessions=[parent], include_history=True)
            self.assertEqual(thread_purge.purge(config, request)["state"], "incomplete")
            request.update(sessions=sorted(targets), kept=sorted(spared))
            password = base / "secret"
            password.write_bytes(os.urandom(32).hex().encode())
            cmd = ["restic", "-q", "--no-cache", "--repo", str(base / "repo"), "--password-file", str(password)]
            run(cmd, "init")
            run(cmd, "backup", str(objects))
            old, = inventory(cmd)
            # The test drives the replica contract against real local storage.
            # It never opens a live case, contacts BB or invokes a live operator.
            def archive(*, replica, apply=None, backups=False):
                if not backups:
                    return thread_purge.purge(config, dict(request, apply=apply))
                self.assertEqual(thread_purge.purge(config, dict(request, apply=apply))["state"], "already_purged")
                self.assertFalse(select.select([watched], [], [], 0)[0], "Removal read unrelated payload")
                # Restic may reuse every survivor now that their links and
                # ctimes stay intact. Exercise the watcher explicitly.
                control = next(objects / pin for _, pin in kept if (objects / pin).stat().st_size)
                with control.open("rb") as stream:
                    self.assertTrue(stream.read(1))
                self.assertTrue(select.select([watched], [], [], 1)[0], "Observer missed a known read")
                run(cmd, "backup", str(objects))
                new, = inventory(cmd).keys() - {old}
                run(cmd, "forget", old)
                run(cmd, "prune", "--max-unused", "0")
                run(cmd, "check", "--read-data")
                self.assertTrue(set(inventory(cmd)) == {new})
                actual = {r["name"] for r in map(json.loads, run(cmd, "ls", "--json", new).splitlines())
                          if r.get("type") == "file" and archive_index.HEX.fullmatch(r["name"])}
                self.assertTrue(actual == {pin for _, pin in kept})
                return dict(encrypted_history="purged")

            routes = {"private":dict(operator=str(Path(thread_purge.__file__)), encrypted=True)}
            watched = watch_payloads(objects, {pin for _, pin in kept})
            self.addCleanup(os.close, watched)
            if keep_mirror:
                # A cleared optimization cache must never turn an erasure
                # into a read of every retained conversation.
                (objects / ".verified.json").unlink()
            previews = removal_case.review_replicas(routes, archive)
            self.assertFalse(select.select([watched], [], [], 0)[0], "Preview read unrelated payload")
            with closing(sqlite3.connect(work / "locations.db")) as db:
                # Selecting one of the already covered observations must
                # preserve the exact rows and stay on the ownership index.
                item = db.execute("SELECT path,member,hash FROM session_objects WHERE owner=? LIMIT 1",
                                  (parent,)).fetchone()
                selected = thread_purge.purge(config, dict(request, observations=[item]))
                self.assertTrue(sorted(selected["files"]) == previews["private"]["files"])
                self.assertTrue(selected["digest"] != previews["private"]["digest"])
                with self.assertRaisesRegex(ValueError, "scope changed"):
                    thread_purge.purge(config, dict(request, apply=selected["digest"]))
                db.execute("DELETE FROM session_objects WHERE owner=?", (neighbor,))
                with self.assertRaisesRegex(ValueError, "Incomplete session ownership"):
                    thread_purge.plan(db, library, parent, sorted(targets), spared)
                db.rollback()
            self.assertFalse(select.select([watched], [], [], 0)[0], "Extra review read unrelated payload")
            journal = dict(plan=dict(replicas=previews, encrypted_history_replica="private"))
            case = removal_case.Case.__new__(removal_case.Case)
            case.config = dict(archive_replicas=routes, encrypted_history_replica="private")
            case.data = dict(journal=journal)
            self.assertEqual(removal_case.history_result(case)["encrypted_history"], "unchecked")
            with self.assertRaises(ValueError):
                removal_case.history_replica(dict(case.config, encrypted_history_replica=None))
            with self.assertRaises(ValueError):
                removal_case.reconcile_replicas(journal, {"private":dict(routes["private"], encrypted=False)},
                                                archive, lambda: None)
            start = time.monotonic()
            if keep_mirror:
                # Fail after the browse manifest and links have changed but
                # before the membership cache is committed. Replay the journal.
                import receive_search_receipt
                save = receive_search_receipt.save
                def interrupt(path, data):
                    if path == objects / ".verified.json":
                        raise InterruptedError
                    save(path, data)
                with patch.object(receive_search_receipt, "save", side_effect=interrupt):
                    with self.assertRaises(InterruptedError):
                        thread_purge.purge(config, dict(request, apply=previews["private"]["digest"]))
                self.assertEqual(thread_purge.purge(config, request)["state"], "pending")
            pending = removal_case.reconcile_replicas(journal, routes, archive,
                                                       lambda: (base / "journal").write_text(json.dumps(journal)))
            self.assertFalse(pending)
            self.assertEqual(journal["encrypted_receipts"], journal["replica_receipts"])
            self.assertEqual(removal_case.history_result(case)["encrypted_history"], "purged")
            with patch.dict(routes["private"], operator=str(Path(removal_case.__file__))):
                with self.assertRaisesRegex(ValueError, "list changed"):
                    removal_case.history_result(case)
            if keep_mirror:
                cache = json.loads((objects / ".verified.json").read_bytes())
                self.assertTrue(set(cache) == {pin for _, pin in kept})
                self.assertTrue(all(value is None for value in cache.values()))
            case.config.pop("encrypted_history_replica")
            with self.assertRaises(ValueError):
                removal_case.history_result(case)
            elapsed = time.monotonic() - start
            self.assertLess(elapsed, 300)
            report = latest_search.publish_latest(work / "locations.db", work / "config", work / "mount",
                                                  objects=objects, segmented=True, rebuild=True)
            index_maintenance.consolidate(work, report, 0, "verify removal after rebuild")
            with closing(sqlite3.connect(work / "locations.db")) as db:
                self.assertTrue(set(db.execute("SELECT path,hash FROM files")) == kept)
                self.assertTrue(archive_index.published_locations(db) == latest_search.recoll_files(
                    work / "config", archive_index.segments(db)))
            self.assertTrue(kept)
            for path,pin in kept:
                with (objects / pin).open("rb") as stream:
                    self.assertTrue(hashlib.file_digest(stream, "sha256").hexdigest() == pin)
        print("Disposable family", len(targets), "sessions and encrypted copy seconds", round(elapsed, 2))
