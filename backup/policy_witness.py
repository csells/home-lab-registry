"""Read-only receiver view of an authenticated, short-lived controller delivery."""
from pathlib import Path
import os
import stat
import time
from hourly_recovery import check,parse,pin

MAX_TTL = 180
SKEW = 5


def boot():
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def elapsed():
    return time.clock_gettime(time.CLOCK_BOOTTIME)


from contextvars import ContextVar
from contextlib import contextmanager

_run=ContextVar('authority_run',default=None)


def epoch():
    """Return the epoch of this reader's already authenticated grant."""
    run = _run.get()
    check(run and len(run) == 1, 'authority-unavailable')
    return run[0][-1]


@contextmanager
def continuous(path, *, cut=None):
    # Every call revalidates the root-owned grant. The first observation
    # additionally pins a continuity epoch across an arbitrarily long job.
    if _run.get() is not None:
        current(path,cut=cut)
        yield
        current(path,cut=cut)
        return
    token=_run.set([])
    try:
        current(path,cut=cut)
        yield
        current(path,cut=cut)
    finally:
        _run.reset(token)


def current(path, *, cut=None):
    source=Path(path)
    # No receiver-supplied settings can turn an ordinary digest file into a
    # trusted witness. The relay alone can update the root-owned directory.
    check(source.is_absolute() and source.name=='current' and source.resolve()==source,'authority-path')
    try:
        for p in source.parents:
            info=p.stat()
            check(info.st_uid==0 and (info.st_mode & 0o022)==0,'authority-parent')
        for attempt in range(2):
            with os.fdopen(os.open(source,os.O_RDONLY|os.O_CLOEXEC|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as f:
                info=os.fstat(f.fileno())
                # Atomic renewal can unlink the old inode between open and fstat.
                # Never consume the detached grant. Reopen the live path once,
                # retaining all owner, expiry, cut and continuity checks.
                if info.st_nlink == 0 and attempt == 0:
                    continue
                check(stat.S_ISREG(info.st_mode) and info.st_uid==0 and info.st_nlink==1 and
                      not info.st_mode & 0o222 and 0<info.st_size<=2048,'authority-owner')
                doc=parse(f.read(2049))
                break
    except FileNotFoundError:
        raise ValueError('authority-unavailable') from None
    check(doc['version']==2 and doc['boot']==boot() and doc['path']==str(source),'authority-binding')
    check(type(doc['ttl']) is int and 0<doc['ttl']<=MAX_TTL,'authority-ttl')
    age=elapsed()-doc['start']
    wall=time.time()-doc['observed']
    check(0<=age<doc['ttl'] and -SKEW<=wall<doc['ttl'] and abs(age-wall)<=SKEW,'authority-expired')
    check(pin(doc['challenge']) and pin(doc['controller']),'authority-id')
    if cut is not None:
        check(pin(cut)==doc['cut'],'unwitnessed-cut')
    identity=(str(source),doc['boot'],pin(doc['controller']),pin(doc['cut']),pin(doc['policy']),pin(doc['epoch']))
    run=_run.get()
    if run is not None:
        if not run:
            run.append(identity)
        check(run==[identity],'authority-interrupted')
    return identity[4]
