"""Private readback of the available portion of a real published inventory.

Never write a verification marker. Never serve a partial index as a receiver.
Only the disposable guest's unswapped memory may contain rehearsal bytes.
"""
from collections import Counter, defaultdict
from contextlib import chdir, closing, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import tempfile

import archive_index
import hourly_cut
import hourly_readback
from hourly_recovery import audit_objects, canonical, check, parse, pin, sha
import policy_witness
import prepare_session_archive as seed
import published_files
from qualify_hourly_recovery import TemporaryRepository
from receive_search_receipt import require_populated_index
import restore_locations


def available(folders, sizes):
    found = {}
    for folder in folders:
        check(folder.resolve(strict=True) == folder and folder.name == "objects", "unknown-cache")
        check(folder.parent.stat().st_uid == os.geteuid() and not folder.parent.stat().st_mode & 0o077,
              "shared-input-root")
        for path in folder.iterdir():
            if path.name not in sizes:
                continue
            info = path.lstat()
            check(stat.S_ISREG(info.st_mode) and info.st_size == sizes[path.name] and
                  not info.st_mode & 0o002 and info.st_uid == os.geteuid(), "unsafe-input")
            found.setdefault(path.name, path)
    check(0 < len(found) < len(sizes) and sum(sizes[h] for h in found) <= 32 << 20, "sample-bound")
    return found


def encrypt(root, source, package, packed, sizes, guard):
    # The whole catalog travels unchanged. Deliberately withhold a marker for
    # the incomplete repository, even after all the available objects match.
    repo = TemporaryRepository(root / "repository")
    with tempfile.TemporaryDirectory(dir=root) as outgoing:
        folder = Path(outgoing) / "hourly"
        objects = folder / "objects"
        objects.mkdir(mode=0o700, parents=True)
        (folder / "manifests").mkdir(mode=0o700)
        (folder / "capture.json").write_bytes(canonical(package))
        (folder / "cut.z").write_bytes(packed)
        for i, (digest, path) in enumerate(source.items()):
            if i % 128 == 0:
                guard()
            with os.fdopen(os.open(path, os.O_NOFOLLOW | os.O_RDONLY | os.O_NONBLOCK), "rb") as stream:
                before = os.fstat(stream.fileno())
                check(stat.S_ISREG(before.st_mode) and before.st_uid == os.geteuid()
                      and not before.st_mode & 0o002, "unsafe-input")
                data = stream.read(sizes[digest] + 1)
                after = path.lstat()
                check((before.st_dev, before.st_ino, before.st_ctime_ns) ==
                      (after.st_dev, after.st_ino, after.st_ctime_ns), "changed-input")
            check(len(data) == sizes[digest] and sha(data) == digest, "source-hash")
            target = objects / digest
            target.write_bytes(data)
            # Match session_seed.receive and the archive reader group contract.
            target.chmod(0o440)
        guard()
        sid = repo.append("--tag", "private-partial-review", "hourly", cwd=outgoing)
    guard()
    check(len(repo.listing()) == 1 and repo.listing()[sid]["tags"] == ["private-partial-review"], "scope")
    return repo, sid


def subset(db, selected, work, library, guard):
    # Exclude a path entirely if any of its versions are absent. Otherwise
    # an old version could be presented as current in the diagnostic index.
    histories = defaultdict(set)
    for path, digest in db.execute("SELECT path,hash FROM files"):
        histories[path].add(digest)
    paths = {path for path, hashes in histories.items() if hashes <= selected.keys()}
    partial = sum(bool(hashes & selected.keys()) and not hashes <= selected.keys() for hashes in histories.values())
    kept = {digest: selected[digest] for path in paths for digest in histories[path]}
    work.mkdir(mode=0o700)
    library.mkdir(mode=0o700)
    (library / "objects").mkdir(mode=0o700)
    for i, digest in enumerate(kept):
        if i % 128 == 0:
            guard()
        (library.parent / "hourly/objects" / digest).rename(library / "objects" / digest)
    with closing(sqlite3.connect(work / "locations.db")) as out, out:
        hourly_cut.schema(out)
        out.executemany("INSERT INTO thread_exclusions VALUES(?)", db.execute("SELECT token FROM thread_exclusions"))
        used = set()
        hasher = hashlib.sha256()
        with (library / "manifest.jsonl").open("xb") as manifest:
            for path, h, n, sid, member, stamp, m, origin, owner, links in db.execute(hourly_cut.ORDER):
                if path not in paths:
                    continue
                used.add(sid)
                out.execute("INSERT INTO files VALUES(?,?,?,?,?,?)", (path, h, n, sid, member, ""))
                out.execute("INSERT INTO session_objects VALUES(?,?,?,?,?,?)", (path, member, h, sid, owner, links))
                if origin is not None:
                    out.execute("INSERT INTO origins VALUES(?,?,?)", (sid, member, origin))
                row = dict(path=path, hash=h, bytes=n, snapshot=sid, member=member, stamp=stamp,
                           manifest_sha256=m, origin="local")
                raw = json.dumps(row).encode() + b"\n"
                manifest.write(raw)
                hasher.update(raw)
        for table in ("publications", "attestations"):
            out.executemany("INSERT INTO " + table + " VALUES(?,?,?)",
                            (row for row in db.execute("SELECT * FROM " + table) if row[0] in used))
        out.execute("CREATE TABLE seed(checksum TEXT)")
        out.execute("INSERT INTO seed VALUES(?)", (hasher.hexdigest(),))
        out.execute("CREATE INDEX by_hash ON files(hash)")
        out.execute("CREATE INDEX by_local ON files(local)")
        restore_locations.initial(out, library, kept, guard)
    return dict(incomplete_paths_omitted=partial, indexed_scope_objects=len(kept), scope_paths=len(paths))


def rebuild(work, library, guard):
    guard()
    with chdir(library), redirect_stdout(io.StringIO()):
        seed.metadata(work)
        guard()
        ready = seed.prepare(work, 1)
        guard()
        seed.finish(work, ready)
    guard()
    require_populated_index(work, physical=True)
    bound = restore_locations.establish(work, library, guard)
    return dict(bound_rows=bound["rows"], bound_objects=bound["unique"])


def run(review, folders, root, authority):
    check(os.geteuid() != 0 and not Path("/proc/swaps").read_text().splitlines()[1:], "unswapped-guest")
    check(subprocess.check_output(["stat", "-f", "-c", "%T", root]).strip() == b"tmpfs", "memory-only")
    check(root.is_absolute() and root.resolve(strict=True) == root and root.stat().st_uid == os.geteuid()
          and not root.stat().st_mode & 0o077 and not any(root.iterdir()), "fresh-private-scratch")
    os.environ.update(HOME=str(root), TMPDIR=str(root), XDG_CACHE_HOME=str(root), XDG_CONFIG_HOME=str(root))
    tempfile.tempdir = str(root)
    with (review / "package.z").open("rb") as source:
        package = parse(source.readline(65536))["package"]
        packed = source.read(385 << 20)
    expected = sha(canonical(package))
    anchor = parse((review / "sourceAnchor").read_bytes())
    check(anchor == package["anchor"] and anchor["scope"] == published_files.SCOPE, "unbound-review")

    def policy():
        return policy_witness.current(authority, cut=expected)

    def guard():
        check(policy() == anchor["policy"], "policy-changed")

    def observe():
        return anchor, policy()

    with policy_witness.continuous(authority, cut=expected):
        guard()
        with closing(sqlite3.connect(":memory:")) as db:
            stream = hourly_readback.catalog(packed, package["ref"]["observations"])
            _, sizes, _ = published_files.reconstruct(stream, package, db, observe=observe)
            del stream
        source = available(folders, sizes)
        selected = {h: sizes[h] for h in source}
        repo, sid = encrypt(root, source, package, packed, sizes, guard)
        del source, packed
        try:
            hourly_readback.verify(repo, sid, expected, policy, files_only=True)
        except ValueError as exc:
            check(str(exc) == "wrong-members", "unexpected-refusal")
        else:
            raise ValueError("partial-accepted")
        guard()
        repo.execute("restore", sid, "--target", str(root))
        folder = root / "hourly"
        check({x.name for x in folder.iterdir()} == {"capture.json", "cut.z", "objects", "manifests"}
              and not any((folder / "manifests").iterdir()), "wrong-layout")
        check((folder / "capture.json").read_bytes() == canonical(package), "wrong-package")
        audit_objects(folder / "objects", selected, guard=guard)
        guard()
        work, library = root / "work", root / "library"
        with closing(sqlite3.connect(":memory:")) as db:
            restored = hourly_readback.catalog((folder / "cut.z").read_bytes(), package["ref"]["observations"])
            _, again, _ = published_files.reconstruct(restored, package, db, observe=observe)
            check(again == sizes, "inventory-mismatch")
            del restored
            evidence = subset(db, selected, work, library, guard)
        evidence.update(rebuild(work, library, guard))
        check(evidence["bound_objects"] == evidence["indexed_scope_objects"], "incomplete-bind")
        evidence["search"] = search(work, guard)
        return dict(rehashed=len(selected), bytes=sum(selected.values()), total=len(sizes),
                    full_restore_refused=True, offsite=False, **evidence)


def search(work, guard):
    """Compare the rebuilt physical index and paged results with the restored catalog."""
    guard()
    database = work / "locations.db"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        heads = set(db.execute("SELECT path,hash FROM search_files"))
        prior = set(db.execute("SELECT path,hash FROM search_versions"))
        dates = {(p, h): (obs, day) for p, h, obs, day in db.execute(
            "SELECT path,pin,observed,started_day FROM revision_info")}
        check(heads and prior and heads.isdisjoint(prior) and heads | prior == dates.keys(), "catalog")
        actual = {p for p, in archive_index.search_paths(work / "config", "mime:*", archive_index.segments(db))}
        check(actual == archive_index.published_locations(db), "physical")
        fields = defaultdict(lambda: defaultdict(set))
        for key, field, value in db.execute("SELECT owner,field,value FROM session_fields"):
            fields[key][field].add(value)
        for p, h, field, value in db.execute("SELECT path,pin,field,value FROM revision_fields"):
            fields[p, h][field].add(value)

    dated = {k: d for k, (_, d) in dates.items() if d}

    def pages(expected, **filters):
        ordered = sorted(expected)
        # Provider facets describe the pool before provider selection.
        pool = dates if "provider" in filters else expected
        counts = Counter(p.split("/")[2] for p, _ in pool)
        seen = set()
        while True:
            guard()
            req = dict(op="collection-search", path="/", include_providers=True, offset=len(seen),
                       query="mime:*", **filters)
            reply = archive_index.indexed(req, database, None, work / "config")
            check(reply["total"] == len(expected) and reply["providers"] == counts, "total")
            if "started_from" in filters:
                check(reply["limitations"]["before_date_filter"] == dict(
                    matching_revisions=len(dates), undated_revisions=len(dates) - len(dated)), "date-coverage")
            check([(e["path"], e["pin"]) for e in reply["entries"]] ==
                  ordered[len(seen):len(seen) + archive_index.PAGE], "inventory-order")
            for hit in reply["entries"]:
                pair = hit["path"], hit["pin"]
                check(pair in expected and pair not in seen, "unexpected-hit")
                seen.add(pair)
                s = hit["session"]
                key = archive_index.session_key(pair[0])
                check([s["machine"], s["provider"], s["id"]] == key.split("/", 2), "identity")
                check((s["observed_at"], s["started_day"]) == dates[pair], "dates")
                check(s["metadata_scope"] == ("current" if pair in heads else "revision"), "scope")
                for attr, index in (("current_fields", key), ("revision_fields", pair)):
                    check({k: set(v) for k, v in s[attr].items()} == fields[index], "metadata")
            if seen == expected:
                break
            check(reply["entries"], "missing-page")

    pages(heads)
    pages(heads | prior, history=True)
    providers = {p.split("/")[2] for p, h in dates}
    for provider in providers:
        pages({pair for pair in dates if pair[0].split("/")[2] == provider}, provider=provider, history=True)
    checked = 0
    for field in ("model", "parent_thread_id", "child_thread_id"):
        by_value = defaultdict(set)
        for pair in dates:
            key = archive_index.session_key(pair[0]) if pair in heads else pair
            for value in fields[key].get(field, ()):
                by_value[value].add(pair)
        if by_value:
            value = min(by_value, key=lambda v: (len(by_value[v]), v))
            pages(by_value[value], history=True, **{field: value})
            checked += 1
    check(dated, "no-dated-evidence")
    day = min(dated.values())
    pages({k for k, d in dated.items() if d == day}, history=True, started_from=day, started_through=day)
    # Cover all known days, including both boundaries. Missing dates must
    # remain searchable without a date filter and never pass a bounded one.
    pages(set(dated), history=True, started_from=day, started_through=max(dated.values()))
    guard()
    return dict(current=len(heads), historical=len(prior), providers=len(providers),
                locations=len(actual), field_filters=checked, date_filter=True, undated=len(dates) - len(dated))
