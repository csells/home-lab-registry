"""Private, fresh-directory-only recovery. No production listener or adoption."""
from contextlib import chdir,closing
import hashlib
import json
import os
import sqlite3
import stat
from pathlib import Path
from hourly_cut import reconstruct, fence, ORDER, checked_journal, screen_observation
from hourly_recovery import check, sha, canonical, parse, pin
from protected_cut import verify_private
from receive_exact import receive_exact
import prepare_session_archive as seed
from receive_search_receipt import require_populated_index
from export_source import readonly,describe


def restore(cut, catalog, payload, auxiliary, destination, observe, *, files_only=False, workers=1,
            retention=None):
    """The trusted cut and independent policy callback must come from outside
    the backup. Failures leave only an isolated, unadopted quarantine."""
    anchor=cut['anchor']
    def guard():
        fence(anchor,observe)
        return anchor['policy']
    guard()
    check(type(workers) is int and 1 <= workers <= 4, 'invalid-index-workers')
    check(("scope" in anchor) == files_only, 'wrong-recovery-scope')
    check(retention is None or files_only, 'wrong-retention-profile')
    if files_only:
        import published_files
        check(auxiliary is None and anchor["scope"] == published_files.SCOPE, 'unexpected-sidecar')
        # Reject invalid bindings and excluded versions before accepting bytes.
        with closing(sqlite3.connect(':memory:')) as review:
            counts,expected_sizes,_=published_files.reconstruct(catalog,cut,review,observe=observe)
            if retention is not None:
                import hourly_readback
                import hourly_retention
                view = hourly_readback.catalog_evidence(review, catalog, counts, expected_sizes,
                                                       guard(), sha(canonical(cut)), files_only=True)
                hourly_retention.verify(view, *retention, guard)
                del view
        catalog.seek(0)
    check(destination.resolve()==destination and not destination.exists(),'not-fresh')
    library=destination/'library'
    work=destination/'work'
    # Authenticate the complete table before using a size or reading a sidecar.
    from export_source import inventory_from_cut
    check(inventory_from_cut(catalog,cut)==cut['ref'],'bad-inventory')
    catalog.seek(0)
    meta=parse(catalog.readline(64*1024**2))
    side={row[7]:row[8] for row in meta['history']}
    if files_only:
        sizes={row[1]:row[2] for row in map(parse,catalog)}
        check(not side and sizes==expected_sizes,'changed-inventory')
    else:
        _,tokens=checked_journal(meta,anchor)
        check(side and all(type(n) is int and 0<n<=32*1024**2 for n in side.values()) and
              all(side[row[7]]==row[8] for row in meta['history']),'sidecars')
        sizes={}
        for i,row in enumerate(map(parse,catalog)):
            if i%1024==0:
                guard()
            screen_observation(row,tokens)
            sizes[row[1]]=row[2]
    guard()
    destination.mkdir(mode=0o700)
    work.mkdir(mode=0o700)
    receive_exact(payload,library,sizes,guard=guard)
    stage=destination/'auxiliary'
    if files_only:
        (library/'manifests').mkdir(mode=0o700)
    else:
        receive_exact(auxiliary,stage,side,guard=guard)
        (stage/'objects').rename(library/'manifests')
        stage.rmdir()
    catalog.seek(0)
    result=verify_private(cut,catalog,library,observe,files_only=files_only)
    check(result['counts']['objects']==len(sizes),'object-count')
    catalog.seek(0)
    def lookup(d,n):
        fence(anchor,observe)
        return (library/'manifests'/d).read_bytes()
    with closing(sqlite3.connect(work/'locations.db')) as db:
        if files_only:
            counts,objects,kinds=published_files.reconstruct(catalog,cut,db,observe=observe)
        else:
            counts,objects,kinds=reconstruct(catalog,cut,db,lookup,observe=observe)
        check(objects==sizes and counts==result['counts'],'changed-verification')
        with (library/'manifest.jsonl').open('xb') as out:
            for path,h,n,s,m,t,v,*_ in db.execute(ORDER):
                row=dict(path=path,hash=h,bytes=n,snapshot=s,member=m,stamp=t,manifest_sha256=v,origin='local')
                out.write(json.dumps(row).encode()+b'\n')
        with (library/'manifest.jsonl').open('rb') as stream:
            check(hashlib.file_digest(stream,'sha256').hexdigest()==anchor['published'],'publication-order')
        from restore_locations import initial
        preindex=initial(db,library,sizes,lambda:fence(anchor,observe))
        db.execute('CREATE INDEX by_hash ON files(hash)')
        db.execute('CREATE INDEX by_local ON files(local)')
        db.execute('CREATE TABLE seed(checksum TEXT)')
        db.execute('INSERT INTO seed VALUES(?)',(anchor['published'],))
        db.commit()
    # Keep received sidecars in private restore quarantine only. The
    # database is now the sole source of eligible producer history.
    (library/'manifests').rename(stage)
    # Rebuild using this installation's own mapping and Recoll code, only
    # after every object and producer byte has passed independent verification.
    fence(anchor,observe)
    with chdir(library):
        seed.metadata(work)
        ready=seed.prepare(work,workers,guard=guard)
        fence(anchor,observe)
        seed.finish(work,ready)
    pins, locations = verify_rebuilt(work, library, anchor, meta, kinds, observe, files_only=files_only)
    check(locations['rows']==counts['observations'] and locations['unique']==len(sizes),'local-coverage')
    return dict(preindex=preindex,locations=locations,pins=pins,observations=counts['observations'],objects=len(sizes),sidecars=len(side),
                integrity=True,identical=True,physical=True,adopted=False,files_only=files_only)


def verify_rebuilt(work, library, anchor, meta, kinds, observe, *, files_only):
    """Finish an isolated rebuild under the caller's exclusive recovery lock."""
    import time
    from restore_locations import establish

    def guard():
        fence(anchor, observe)

    guard()
    require_populated_index(work,physical=True)
    locations = establish(work, library, guard)
    # A full SQLite scan can take minutes. Keep the eight-second source
    # lock for the short anchor check, and reject a concurrent change.
    path = work / "locations.db"
    info = path.stat()
    deadline = time.monotonic() + 900

    def progress():
        guard()
        return int(time.monotonic() >= deadline)

    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)) as audit:
        version = audit.execute("PRAGMA data_version").fetchone()
        audit.set_progress_handler(progress, 1000000)
        check(audit.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "integrity")
        audit.set_progress_handler(None, 0)
        guard()
        with readonly(work, library) as (db, head, generation):
            pins = _verify_anchor(db, head, generation, anchor, meta, kinds, files_only)
            check(os.path.samestat(info, path.stat()) and
                  audit.execute("PRAGMA data_version").fetchone() == version, "changed-index")
    guard()
    return pins, locations


def _verify_anchor(db, head, g, anchor, meta, kinds, files_only):
    import published_files
    if files_only:
        restored=published_files.metadata(db,meta["checkpoint_pins"])
        if "idle_pins" in meta:
            restored["idle_pins"]=meta["idle_pins"]
        recovered=published_files.anchor(db,head,g/'manifest.jsonl',restored)
        check(not db.execute('SELECT 1 FROM fleet_sources').fetchone(),'unexpected-resume-state')
    else:
        recovered=describe(db,head,g/'manifest.jsonl',kinds)
    check(all(v==recovered[k] for k,v in anchor.items() if k!='generation'),'changed-anchor')
    pins=db.execute('SELECT count(*) FROM search_files').fetchone()[0]
    check(pins>0,'unpopulated-search')
    return pins


class CheckedWire:
    """Stop a stalled delivery before passing any late bytes to storage."""
    def __init__(self, wire, guard):
        self.wire=wire
        self.guard=guard

    def read(self,n):
        self.guard()
        data=self.wire.read(n)
        self.guard()
        return data

    def readline(self,n):
        self.guard()
        data=self.wire.readline(n)
        self.guard()
        return data


class _RestoredObjects:
    """Expose private Restic output through the same exact receiver as the wire."""

    def __init__(self, folder):
        check(folder.resolve(strict=True) == folder and folder.is_dir(), 'object-root')
        self.folder = folder
        self.names = iter(sorted(p.name for p in folder.iterdir()))
        self.stream = None

    def close(self):
        if self.stream is not None:
            self.stream.close()
            self.stream = None

    def readline(self, limit):
        if self.stream is not None:
            check(not self.stream.read(1), 'extra-object-bytes')
            self.close()
        name = next(self.names, None)
        if name is None:
            return b''
        line = pin(name).encode() + b'\n'
        check(len(line) <= limit, 'object-header')
        fd = os.open(self.folder / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        self.stream = os.fdopen(fd, 'rb')
        info = os.fstat(fd)
        check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and
              not info.st_mode & 0o222, 'unsafe-object')
        return line

    def read(self, n):
        return self.stream.read(n)


def rebuild_published(folder, destination, expected, authority, *, retention, workers=1):
    """Rebuild only from a witnessed cut, without a live source or repository key.

    The caller supplies the independently committed receipt and policy grant.
    Keep the restore intact and build the index in a new private directory.
    """
    import hourly_inventory
    import hourly_readback
    import policy_witness

    expected = pin(expected)

    def current():
        return policy_witness.current(authority, cut=expected)

    def data(name, limit):
        path = folder / name
        info = path.lstat()
        check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and
              0 < info.st_size <= limit, 'unsafe-catalog')
        return path.read_bytes()

    with policy_witness.continuous(authority, cut=expected):
        policy = current()
        check(folder.resolve(strict=True) == folder and folder.is_dir()
              and not folder.stat().st_mode & 0o077 and folder.stat().st_uid == os.geteuid()
              and {p.name for p in folder.iterdir()} == {'objects','manifests','capture.json','cut.z'},
              'invalid-restore-root')
        manifests = folder / 'manifests'
        check(manifests.resolve(strict=True) == manifests and not any(manifests.iterdir()),
              'unexpected-manifests')
        raw = data('capture.json', 8 << 20)
        summary = hourly_inventory.inspect_capture(raw, expected, policy)
        check(summary['files_only'], 'wrong-scope')
        cut = parse(raw)
        with hourly_readback.catalog(data('cut.z', 385 << 20), summary['observations']) as catalog, \
                closing(_RestoredObjects(folder / 'objects')) as source:
            return restore(cut, catalog, CheckedWire(source, current), None, destination,
                           lambda: (cut['anchor'], current()), files_only=True, workers=workers,
                           retention=retention)


def restore_bound(cut,catalog,payload,auxiliary,destination,authority,*,files_only=False):
    """Require independent receipt identity and fresh policy at every fence."""
    import producer_policy as pp
    def observe():
        return cut['anchor'],pp.authority(authority,cut=sha(canonical(cut)))
    def guard():
        fence(cut['anchor'],observe)
    from policy_witness import continuous
    with continuous(authority,cut=sha(canonical(cut))):
        sidecar=None if auxiliary is None else CheckedWire(auxiliary,guard)
        return restore(cut,catalog,CheckedWire(payload,guard),sidecar,destination,observe,files_only=files_only)
