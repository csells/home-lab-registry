"""Bind recovered observations on this receiver only, after object verification."""
from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import stat
from hourly_recovery import check,pin


def initial(db,library,verified,guard):
    """Every received row starts with its verified object, before Recoll.

    Called only after receive_exact and the independent whole-package audit.
    There is no need to guess a mount or the eventual posting selection.
    """
    guard()
    objects=library/'objects'
    check(objects.resolve(strict=True)==objects,'object-root')
    sizes=dict(db.execute('SELECT hash,bytes FROM files GROUP BY hash,bytes'))
    check(sizes==verified and sizes,'inventory')
    for i,(digest,length) in enumerate(sizes.items()):
        if i%256==0:
            guard()
        entry=objects/pin(digest)
        info=entry.lstat()
        check(stat.S_ISREG(info.st_mode) and info.st_size==length and not info.st_mode&0o222,'initial-object')
    check(not db.execute("SELECT 1 FROM files WHERE local IS NULL OR local<>'' LIMIT 1").fetchone(),'not-fresh')
    rows=db.execute("UPDATE files SET local=?||hash",(str(objects)+'/',)).rowcount
    check(rows and not db.execute("SELECT 1 FROM files WHERE local<>?||hash LIMIT 1",(str(objects)+'/',)).fetchone(),
          'preindex-mapping')
    guard()
    return dict(directRows=rows,verifiedObjects=len(sizes))


def establish(work,library,guard,*,snapshot=None):
    """Use a physical index hard link or an immutable, unindexed object.

    The caller has just verified the posting inventory and all delivered pins.
    A metadata projection cannot satisfy this check. Only received object
    paths and links on the new machine are allowed. No original host path is
    carried into the recovery format.
    """
    guard()
    with closing(sqlite3.connect(work/'locations.db')) as db,db:
        db.execute('PRAGMA temp_store=MEMORY')
        db.execute('BEGIN IMMEDIATE')
        stats=bind(db,work,library,snapshot=snapshot,guard=guard)
        guard()
        return stats


def bind(db,work,library,*,snapshot=None,guard):
    check(db.in_transaction,'locations-transaction')
    objects=library/'objects'
    mount=work/'mount'
    check(objects.resolve(strict=True)==objects and mount.resolve(strict=True)==mount,'local-root')
    posts=set(db.execute('SELECT path,hash,local FROM search_files UNION ALL SELECT path,hash,local FROM search_versions'))
    targets={}
    for path,h,local in posts:
        check(local and targets.setdefault(pin(h),local)==local,'ambiguous-index')
    seen=set()
    checked=set()
    changes=[]
    links=direct=0
    query='SELECT rowid,path,hash,bytes,local,member,snapshot FROM files'
    records=db.execute(query) if snapshot is None else db.execute(query+' WHERE snapshot=?',(pin(snapshot),))
    for rowid,path,h,size,local,member,sid in records:
        if (links+direct)%1024==0:
            guard()
        obj=objects/pin(h)
        if (h,size) not in seen:
            info=obj.lstat()
            check(stat.S_ISREG(info.st_mode) and info.st_size==size and not info.st_mode&0o222,'immutable-object')
            seen.add((h,size))
        # A live handoff can leave a non-indexed member pointing into
        # its already-moved staging folder. Match the exact staging name.
        transient=mount/pin(sid)/member.lstrip('/')
        staged=snapshot is not None and local==str(transient) and not transient.exists()
        check(local is not None,'null-local')
        if local=='' or staged or local==str(obj):
            check(h not in targets,'missing-index-location')
            if h not in checked:
                with obj.open('rb') as f:
                    check(hashlib.file_digest(f,'sha256').hexdigest()==h,'unverified-object')
                checked.add(h)
            direct+=1
            if local!=str(obj):changes.append((str(obj),rowid))
        else:
            link=Path(local)
            check(link.is_absolute() and link.is_relative_to(mount) and link.resolve(strict=True)==link and
                  link.is_file() and link.samefile(obj),'incorrect-object-link')
            check(h not in targets or targets[h]==local,'different-index-location')
            links+=1
        posts.discard((path,h,local))
    check(snapshot is not None or not posts,'unjoined-search')
    db.executemany('UPDATE files SET local=? WHERE rowid=?',changes)
    return dict(indexLinks=links,directObjects=direct,rebound=len(changes),unique=len(seen),
                directPins=len(checked),rows=links+direct)
