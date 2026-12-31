"""Source side of a single frozen, unpublished export. Only the external operator
may supply the live observation and separately authorized policy callbacks.
A candidate receipt stays provisional until controller protection and readback.
"""
from contextlib import closing,contextmanager
from pathlib import Path
import fcntl
import io
import hashlib
import json
import os
import signal
import sqlite3
import stat
import time

from hourly_cut import encode,check,fence,sha,source_metadata,buffered,checked_snapshot,parse,send_batch
from hourly_recovery import pin,project
from receipt_history import policy, verify
import producer_policy as pp

@contextmanager
def readonly(work,library):
    """Fail instead of waiting for a writer. No copying, hashing of payloads or
    downstream traffic while the source lock is held. Single-process CLI only.
    """
    def expired(sig,frame):
        raise TimeoutError('snapshot')
    check(not signal.getitimer(signal.ITIMER_REAL)[0],'active-deadline')
    with (work/'locations.lock').open('rb') as lock:
        fcntl.flock(lock,fcntl.LOCK_SH|fcntl.LOCK_NB)
        old=signal.signal(signal.SIGALRM,expired)
        signal.setitimer(signal.ITIMER_REAL,8)
        try:
            for pending in ('fleet-pending','pending','drive-pending.json','thread-purge.pending'):
                check(not os.path.lexists(work/pending),'pending')
            head=parse((work/'drive-index.json').read_bytes())
            maintenance=head['maintenance']
            if maintenance['state']!='idle':
                check(maintenance['state']=='completed' and maintenance.get('reason')=='incremental segments'
                      and maintenance.get('purged_locations')==0 and maintenance.get('merged_segments')==8
                      and not (work/'config/xapiandb/.folded-segments').exists()
                      and not list((work/'config').glob('.fold-*')),'maintenance')
            with closing(sqlite3.connect((work/'locations.db').as_uri()+'?mode=ro',uri=True,timeout=0)) as db:
                db.execute('PRAGMA query_only=ON')
                db.execute('PRAGMA temp_store=MEMORY')
                db.execute('BEGIN')
                if maintenance['state']=='completed':
                    count=db.execute('SELECT count(distinct segment) FROM search_segments').fetchone()[0]
                    check(count==maintenance.get('remaining_segments'),'unverified-maintenance')
                current=(library/'current').resolve(strict=True)
                check(current.is_relative_to(library.resolve(strict=True)),'outside-library')
                yield db,head,current
        finally:
            signal.setitimer(signal.ITIMER_REAL,0)
            signal.signal(signal.SIGALRM,old)

def describe(db,head,manifest,kinds):
    return describe_metadata(db,head,manifest,source_metadata(db,kinds))


def describe_metadata(db,head,manifest,meta):
    cp=[[sha(n.encode()),b,r,s,sha(__import__('base64').b64decode(m))] for n,b,r,s,m,k in meta['sources']]
    return dict(head=head['snapshot'],stamp=head['stamp'],published=sha(manifest.read_bytes()),
                generation=manifest.stat().st_ino,cp=sha(encode(cp)),policy=policy(meta['policy']),
                metadata=sha(encode(meta)),counts={k:db.execute('SELECT count(*) FROM '+k).fetchone()[0]
                for k in 'files origins session_objects publications attestations thread_exclusions'.split()})

def snapshot(work,library,kinds,sink,anchor,observe):
    fence(anchor,observe)
    with readonly(work,library) as (db,head,generation):
        meta=source_metadata(db,kinds)
        check(describe_metadata(db,head,generation/'manifest.jsonl',meta)==anchor,'generation')
        rows=buffered(db,meta,anchor)
    # No SQL cursor, database or shared lock survives a slow consumer.
    tentative,cut=checked_snapshot(meta,rows,anchor)
    fence(anchor,observe)
    with tentative.getbuffer() as view:
        check(sink.write(view)==len(view),'short-snapshot')
    fence(anchor,observe)
    return cut


def inventory_from_cut(source,cut):
    """Compute the recovery inventory without trusting lengths from a stream."""
    source.seek(0)
    meta=parse(source.readline(64*1024**2))
    check(sha(encode(meta))==cut['metadata'],'metadata-changed')
    header=cut['anchor']
    digest=hashlib.sha256()
    published=hashlib.sha256()
    ordered=hashlib.sha256()
    paths=set()
    versions=set()
    sizes={}
    for _ in range(header['counts']['files']):
        line=source.readline(65537)
        check(line.endswith(b'\n') and len(line)<=65536,'length')
        digest.update(line)
        path,p,n,sid,member,stamp,m,original,owner,links=parse(line)
        row=dict(path=path,hash=p,bytes=n,snapshot=sid,member=member,stamp=stamp,manifest_sha256=m,origin='local')
        published.update(json.dumps(row).encode()+b'\n')
        ordered.update(encode(project(row))+b'\n')
        paths.add(path)
        versions.add((path,p))
        check(sizes.setdefault(pin(p),n)==n and type(n) is int and n>=0,'sizes')
    check(not source.read(1) and digest.hexdigest()==cut['ordered'],'ordered')
    check(published.hexdigest()==header['published'],'manifest')
    return dict(head=header['head'],originalManifest=header['published'],
                manifestOrdered=ordered.hexdigest(),policy=header['policy'],cp=header['cp'],
                observations=header['counts']['files'],paths=len(paths),versionCount=len(versions),
                objects=len(sizes),bytes=sum(sizes.values()),objectTable=sha(encode(sorted(sizes.items()))),
                nreceipt=len(meta['receipts']),nattest=len(meta['attestations']),
                ncp=len(meta.get('checkpoint_pins',meta['sources'])),policies=len(meta['policy']),
                receipts=sha(encode(meta['receipts'])),attestations=sha(encode(meta['attestations'])))

def handoff(batch,sizes,cut,observe,sink,*,generation=None,publication=None):
    # Destination is private quarantine. Never send the batch further if any
    # validation or generation comparison raises. Rechecks occur outside lock.
    check(sha(encode(sorted(sizes.items())))==cut['ref']['objectTable'],'object-table')
    send_batch(batch,sizes,cut['anchor'],observe,sink,generation=generation,publication=publication)
    return dict(cut=sha(encode(cut)),objects=sha(encode(sorted(batch.items()))),
                count=len(batch),length=sum(batch.values()))

def auxiliary(work,library,kinds,cut,observe,sid,output):
    """One immutable producer manifest per bounded seed handoff, by receipt.
    The actual independent controller policy and the source epoch must still
    agree after transport. No external I/O or compression under the read lock.
    """
    anchor=cut['anchor']
    fence(anchor,observe)
    with readonly(work,library) as (db,head,generation):
        check(describe(db,head,generation/'manifest.jsonl',kinds)==anchor,'generation')
        row=db.execute('SELECT digest,length(manifest),policy,source,binding,kind,envelope,published FROM fleet_history WHERE receipt=?',
                       (pin(sid),)).fetchone()
        check(row and 0<row[1]<=32*1024**2 and row[2]==anchor['policy'],'missing-source')
        tokens=pp.active(db,anchor['policy'])
        data=db.execute('SELECT manifest FROM fleet_history WHERE receipt=?',(sid,)).fetchone()[0]
    check(sha(data)==pin(row[0]) and len(data)==row[1],'source-manifest')
    fence(anchor,observe)
    _,doc=verify(row[3],row[4],sid,data,row[6],row[5])
    check(bool(doc['files'])==row[7],'publication')
    pp.eligible(row[3],row[5],data,tokens)
    fence(anchor,observe)
    output.write(row[0].encode()+b'\n')
    output.write(data)
    fence(anchor,observe)
    return row[:2]
