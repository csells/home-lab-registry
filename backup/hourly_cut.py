"""Private staging only. No repository access, automatic scheduling or publication.
Receipts used on recovery must come from outside the recovery payload.
"""
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import zlib
from contextlib import closing
from datetime import datetime
from hourly_recovery import (canonical as encode,check,sha,pin,parse,date,ledger,
                             inventory,audit_objects)
from receipt_history import canonical,verify
import session_seed
import producer_policy as pp
import receipt_history as rh

ORDER = """SELECT f.path,f.hash,f.bytes,f.snapshot,f.member,p.stamp,p.manifest,
o.original,s.owner,s.links FROM files f JOIN publications p USING(snapshot)
JOIN session_objects s USING(path,member,hash,snapshot)
LEFT JOIN origins o USING(snapshot,member)
ORDER BY f.path,p.stamp DESC,f.snapshot DESC,coalesce(o.original,f.member)"""
PREFIX='/.session-search/claude-prompts/'

def b64(b):
    return base64.b64encode(b).decode()

def raw(s):
    return base64.b64decode(s,validate=True)

def source_metadata(db,kinds):
    """Read under the same short snapshot as ORDER. No settings, payload or index."""
    tokens={r[0] for r in db.execute('SELECT token FROM thread_exclusions')}
    check(db.execute("SELECT 1 FROM sqlite_master WHERE name='fleet_policy'").fetchone(), 'unproved-policy')
    prior=db.execute('SELECT tokens FROM fleet_policy WHERE singleton=1').fetchone()
    check(prior and sorted(tokens)==parse(prior[0]), 'stale-history')
    current=pp.digest(tokens)
    sources=[]
    for n,b,r,t,m in db.execute('SELECT source,binding,receipt,stamp,manifest FROM fleet_sources ORDER BY source'):
        check(n in kinds and r and m, 'unproved-checkpoint')
        row=db.execute('SELECT source,binding,kind,digest,policy FROM fleet_history WHERE receipt=?',(r,)).fetchone()
        check(row==(n,b,kinds[n],sha(m),current),'unbound-checkpoint')
        sources.append([n,b,r,t,b64(m),kinds[n]])
    check(set(kinds)=={s[0] for s in sources} and sources,'coverage')
    history=[]
    # A description runs on each fence. Retain only authenticated
    # descriptors here. Screen the exact payload immediately before emission.
    descriptors="""SELECT receipt,source,binding,kind,published,policy,envelope,
                   length(manifest),digest,evidence FROM fleet_history ORDER BY receipt"""
    for sid,n,b,k,a,d,c,z,m,how in db.execute(descriptors):
        check(d==current and n in kinds and k==kinds[n], 'stale-history')
        cap=rh.envelope(n,b,sid,m,c,k)
        row=db.execute('SELECT stamp,manifest FROM publications WHERE snapshot=?',(sid,)).fetchone()
        check(0<z<=32*1024**2 and a in (0,1) and
              how==('published' if a else 'checkpoint') and
              row==((cap['stamp'],sid) if a else None),'auxiliary-reference')
        history.append([sid,n,b,k,a,d,b64(c),m,z,how])
    refs=list(db.execute('SELECT receipt,policy,digest FROM fleet_commitments ORDER BY receipt'))
    check(not {s for s,_,_ in refs}.intersection(r[0] for r in history),'retired-replay')
    for s,p,d in refs:
        check(pin(s) and pin(p)!=current and pin(d),'invalid-commitment')
    return dict(receipts=list(db.execute('SELECT snapshot,stamp,manifest FROM publications ORDER BY snapshot')),
                attestations=list(db.execute('SELECT snapshot,proof,manifest FROM attestations ORDER BY snapshot,proof')),
                policy=[r[0] for r in db.execute('SELECT token FROM thread_exclusions ORDER BY token')],
                sources=sources,history=history,commitments=refs)

def fence(anchor,observe):
    # The independent controller policy must not be obtained from the package.
    live,independent=observe()
    check(live==anchor,'generation-changed')
    check(pin(independent)==live['policy'],'superseded-policy')

def buffered(db,meta,anchor):
    """Only the bounded SQLite read runs under the writer's shared lock."""
    check(anchor['metadata']==sha(encode(meta)),'changed-metadata')
    check(anchor['counts']['files']==anchor['counts']['session_objects'],'missing-observations')
    data=[]
    size=0
    for row in db.execute(ORDER):
        cost=sum(len(value) for value in row if isinstance(value,str))
        size+=cost
        check(cost<=65536 and size<=256*1024**2 and len(data)<300000,'snapshot-limit')
        data.append(row)
    check(len(data)==anchor['counts']['files'],'missing-observations')
    return data


def journal_heads(meta):
    """An old admission can still resolve every file after an idle hour."""
    newest, times = {}, set()
    for sid, name, binding, kind, _, _, wire, digest, *_ in meta["history"]:
        cap = rh.envelope(name, binding, sid, digest, raw(wire), kind)
        stamp = datetime.fromisoformat(cap["stamp"])
        check((name, stamp) not in times, "ambiguous-source-time")
        times.add((name, stamp))
        prior = newest.get(name)
        if prior:
            check(prior[1:3] == (binding, kind), "changed-source")
        if prior is None or stamp > prior[0]:
            newest[name] = (stamp, binding, kind, sid)
    check(len(newest) == len(meta["sources"]) and newest.keys() == {r[0] for r in meta["sources"]}
          and newest, "source-coverage")
    for name, binding, sid, stamp, _, kind in meta["sources"]:
        check(name in newest and newest[name][1:] == (binding, kind, sid), "stale-source")
        check(datetime.fromisoformat(stamp) >= newest[name][0], "early-checkpoint")
    return {sha(n.encode()): (b, sid, stamp) for n, (stamp, b, _, sid) in newest.items()}


def checked_journal(meta,anchor):
    """Check admissions before exporting or receiving any journal payload."""
    tokens=set(meta['policy'])
    check(pp.digest(tokens)==anchor['policy'],'policy')
    check(all(row[5]==anchor['policy'] for row in meta['history']),'stale-history')
    header=encode(meta)
    check(sha(header)==anchor['metadata'] and len(header)<64*1024**2,'metadata-bound')
    journal_heads(meta)
    descriptors={row[0]:row for row in meta['history']}
    check(not any(r in descriptors for r,_,_ in meta['commitments']),'retired-replay')
    for n,b,r,t,m,k in meta['sources']:
        descriptor=descriptors[r]
        payload=raw(m)
        check(descriptor[1:4]==[n,b,k] and descriptor[7:9]==[sha(payload),len(payload)],'unbound-checkpoint')
        _,doc=rh.verify(n,b,r,payload,raw(descriptor[6]),k)
        check(int(bool(doc['files']))==descriptor[4],'inconsistent-publication')
        pp.eligible(n,k,payload,tokens)
    return header,tokens

def checked_snapshot(meta,rows,anchor):
    """Validate the immutable in-memory rows before any output or transport."""
    header,tokens=checked_journal(meta,anchor)
    checkpoint_rows(meta,((r[4],r[1],r[5],r[3],r[2]) for r in rows))
    return encode_observations(header,rows,anchor,tokens)

def screen_observation(row,tokens):
    path,p,size,_,member,_,_,origin,owner,links=row
    allowed(path,member,p,size,origin,owner,tokens)
    pp.validate_links(links,tokens,owner)

def encode_observations(header,rows,anchor,tokens):
    check(sha(header)==anchor['metadata'] and pp.digest(tokens)==anchor['policy'],'metadata-binding')
    out=io.BytesIO()
    out.write(header+b'\n')
    digest=hashlib.sha256()
    published=hashlib.sha256()
    for row in rows:
        path,p,size,sid,member,stamp,manifest,origin,owner,links=row
        screen_observation(row,tokens)
        line=encode(row)+b'\n'
        check(len(line)<=65536 and out.tell()+len(line)<=384*1024**2,'snapshot-limit')
        digest.update(line)
        out.write(line)
        published.update(json.dumps(dict(path=path,hash=p,bytes=size,snapshot=sid,member=member,
                                         stamp=stamp,manifest_sha256=manifest,origin='local')).encode()+b'\n')
    check(len(rows)==anchor['counts']['files'] and published.hexdigest()==anchor['published'],'published')
    return out,dict(version=2,anchor=anchor,metadata=sha(header),ordered=digest.hexdigest())


def schema(db):
    db.execute('PRAGMA temp_store=MEMORY')
    db.executescript("""
    CREATE TABLE publications(snapshot TEXT PRIMARY KEY, manifest TEXT NOT NULL, stamp TEXT NOT NULL);
    CREATE TABLE attestations(snapshot TEXT NOT NULL,proof TEXT NOT NULL,manifest TEXT NOT NULL,PRIMARY KEY(snapshot,proof));
    CREATE TABLE thread_exclusions(token TEXT PRIMARY KEY);
    CREATE TABLE fleet_sources(source TEXT PRIMARY KEY,binding TEXT,receipt TEXT,stamp TEXT,manifest BLOB);
    CREATE TABLE files(path TEXT NOT NULL, hash TEXT NOT NULL, bytes INTEGER NOT NULL,
        snapshot TEXT NOT NULL, member TEXT NOT NULL, local TEXT NOT NULL, PRIMARY KEY(path,snapshot,member));
    CREATE TABLE origins(snapshot TEXT,member TEXT,original TEXT,PRIMARY KEY(snapshot,member));
    CREATE TABLE session_objects(path TEXT,member TEXT,hash TEXT,snapshot TEXT,owner TEXT,links TEXT,
        PRIMARY KEY(path,snapshot,member)) WITHOUT ROWID;
    CREATE TABLE objects(pin TEXT PRIMARY KEY,bytes INTEGER);
    CREATE TABLE fleet_history(receipt TEXT PRIMARY KEY,source TEXT,binding TEXT,kind TEXT,
        published INTEGER,policy TEXT,envelope BLOB,manifest BLOB,digest TEXT,evidence TEXT);
    """)

def restore_meta(db,meta,ref,aux,*,legacy=False):
    if legacy:
        # Only the separate, externally bound, metadata-only checker may
        # consume a pre-history cut. Never use a general fallback here.
        check(set(meta)=={'sources','history','attestations','policy','receipts'}
              and meta['history']==[] and aux is None,'legacy-shape')
        meta=dict(meta,commitments=[])
    check(set(meta)=={'sources','history','attestations','policy','receipts','commitments'},'shape')
    if not legacy:
        journal_heads(meta)
    rh.schema(db)
    tokens=set(meta['policy'])
    check(pp.digest(tokens)==ref['policy'], 'superseded-policy')
    db.execute('INSERT INTO fleet_policy VALUES(1,?)',(json.dumps(sorted(tokens)),))
    for r,p,m in meta['commitments']:
        check(pin(p)!=ref['policy'],'invalid-commitment')
        db.execute('INSERT INTO fleet_commitments VALUES(?,?,?)',(pin(r),p,pin(m)))
    cp=[[sha(n.encode()),b,r,t,sha(raw(m))] for n,b,r,t,m,k in meta['sources']]
    rows={key:meta[key] for key in ('receipts','attestations','policy')}
    idle={pin(sid) for sid,n,b,k,a,d,c,m,z,how in meta['history'] if a==0}
    pubs=ledger(ref,dict(rows,cp=cp),ref['policy'],idle=idle)
    db.executemany('INSERT INTO publications(snapshot,stamp,manifest) VALUES(?,?,?)',rows['receipts'])
    db.executemany('INSERT INTO attestations VALUES(?,?,?)',rows['attestations'])
    db.executemany('INSERT INTO thread_exclusions VALUES(?)',[(x,) for x in rows['policy']])
    kinds={}
    stored=set()
    # Historical immutable increments and idle checkpoints are different.
    for sid,n,b,k,a,d,c,m,z,how in meta['history']:
        check(how in ('published','checkpoint') and (how=='checkpoint')==(a==0),'history-source')
        check(pin(d)==ref['policy'],'stale-history')
        check(aux is not None and type(z) is int and 0<z<=32*1024**2,'auxiliary-required')
        check(not db.execute('SELECT 1 FROM fleet_commitments WHERE receipt=?',(sid,)).fetchone(),'retired-replay')
        payload=aux(pin(m),z)
        pp.eligible(n,k,payload,tokens)
        check(len(payload)==z and sha(payload)==m,'auxiliary-payload')
        cap,doc=verify(n,pin(b),pin(sid),payload,raw(c),k)
        check(type(a) is int and a==int(bool(doc['files'])) and
              (pubs.get(sid)==((cap['stamp'],sid) if a else None)),'history-receipt')
        db.execute('INSERT INTO fleet_history VALUES(?,?,?,?,?,?,?,?,?,?)',(sid,n,b,k,a,d,raw(c),payload,m,how))
        stored.add(sid)
    for n,b,r,t,m,k in meta['sources']:
        check(re.fullmatch('[a-zA-Z0-9_.-]+',n) and n not in ('.','..'),'name')
        data=raw(m)
        if r in stored:
            row=db.execute('SELECT source,binding,kind,manifest FROM fleet_history WHERE receipt=?',(r,)).fetchone()
            check(row==(n,b,k,data),'checkpoint-history')
        elif legacy:
            check(pubs[r][1]==r and any(s==r and a=='local' and d==r for s,a,d in rows['attestations']),
                  'legacy-receipt')
            supplied=rh.canonical(dict(binding=b,stamp=pubs[r][0],sources={n:dict(kind=k,sha256=sha(data))}))
            _,manifest=verify(n,b,r,data,supplied,k)
            check(manifest['files'],'legacy-idle')
            pp.eligible(n,k,data,tokens)
            # Neither the inferred envelope nor the raw input is retained.
            # Only a re-screened delta hint may cross this boundary.
            data=pp.resume(n,k,manifest,tokens)
            r=None
            if data is not None:
                db.execute('INSERT INTO fleet_resume VALUES(?,?,?,?)',(n,b,ref['policy'],sha(data)))
        else:
            raise ValueError('unproved-checkpoint')
        db.execute('INSERT INTO fleet_sources(source,binding,receipt,stamp,manifest) VALUES(?,?,?,?,?)',(n,b,r,t,data))
        kinds[n]=k
    check(kinds and all(kinds.get(n)==k for _,n,_,k,*_ in meta['history']), 'source-coverage')
    return kinds,pubs

def identity(path):
    parts=path[1:].split('/')
    name=Path(parts[3]).stem if len(parts)==4 else parts[3]
    return parts[1],re.sub(r'^[a-f0-9]{64}\.(?=.)','',name)

def allowed(path,member,p,n,original,owner,tokens):
    session_seed.checked(dict(path=path,hash=p,bytes=n))
    check(member.startswith('/sessions/'),'outside-export')
    check(pp.pf.source_token(p) not in tokens,'excluded-source')
    provider,name=identity(path)
    check(owner==provider+':'+name,'owner')
    check(sha(encode(('session',(provider,name)))) not in tokens,'excluded-owner')
    for location in (member,original):
        if location is None:
            continue
        check(location.startswith('/') and len(location)<=4096 and '\0' not in location
              and all(v not in ('','.','..') for v in location[1:].split('/'))
              and not session_seed.BLOCKED.search(location),'location')
        check(sha(encode(('observation',location,p))) not in tokens,'excluded-member')
        if location.startswith(PREFIX):
            group=pin(location.split('/')[4])
            check(sha(encode(('source',group))) not in tokens,'excluded-group')

def checkpoints(db,meta):
    return checkpoint_rows(meta,db.execute("""SELECT member,hash,stamp,snapshot,bytes FROM files
                                            JOIN publications USING(snapshot)"""))


def checkpoint_rows(meta,source):
    # An archive can have several legitimate pins at the same latest time.
    active={}
    delta=set()
    for member,p,t,sid,n in source:
        if member not in active or t>active[member][0]:
            active[member]=(t,set())
        if t==active[member][0]:
            active[member][1].add(p)
        delta.add((sid,member,p,n))
    counts={}
    for name,b,r,stamp,encoded,kind in meta['sources']:
        m=parse(raw(encoded))
        check(not m.get('deferred') and not m.get('missing_attachments'),'coverage-debt')
        prefix='/sessions/'+name+'/'
        for f in m['files']:
            check((r,prefix+f['path'],f['sha256'],f['bytes']) in delta,'checkpoint-delta')
        if kind=='bb':
            refs=[(thread+'/'+leaf,p) for key in ('member_pins','attachment_ledgers')
                  for thread,members in m[key].items() for leaf,p in members.items()]
        else:
            refs=list(m['revisions'].items())
        for path,p in refs:
            check(prefix+path in active and pin(p) in active[prefix+path][1],'checkpoint-member')
        groups={}
        for leaf,(version,digest) in m['coverage'].get('codex_groups',{}).items():
            rows=sorted((k,v) for k,v in refs if k.startswith('codex-projection/') and k.endswith('/'+leaf))
            check(rows and all(pin(x) for x in (version if isinstance(version,list) else [version])) and sha(json.dumps(rows).encode())==digest,'group')
            groups[leaf]=len(rows)
        counts[kind]=dict(members=len(refs),delta=len(m['files']),groups=groups)
    return counts

def reconstruct(stream,expected,db,aux=None,*,observe):
    return _reconstruct(stream,expected,db,aux,observe=observe,legacy=False)


def verify_legacy_projection(stream,expected,db,authority):
    """Load a verified descriptor set only into a fresh private memory DB.
    Neither the restored receiver nor its search library may adopt this DB.
    """
    def witness():
        return expected["anchor"],pp.authority(authority,cut=sha(encode(expected)))
    fence(expected['anchor'],witness)
    check(db.execute('PRAGMA database_list').fetchall()==[(0,'main','')] and
          not db.execute('SELECT 1 FROM sqlite_master').fetchone(),'memory-only')
    result=_reconstruct(stream,expected,db,None,observe=witness,legacy=True)
    check(not db.execute('SELECT 1 FROM fleet_history').fetchone() and
          not db.execute('SELECT 1 FROM fleet_sources WHERE receipt IS NOT NULL').fetchone(),'legacy-proof')
    fence(expected['anchor'],witness)
    return result


def _reconstruct(stream,expected,db,aux,*,observe,legacy,files_only=False):
    # Reject a superseded cut before the first read, including its sidecars.
    fence(expected['anchor'],observe)
    ref=expected['ref']
    check(expected['version']==2 and ref['head']==expected['anchor']['head'] and
          ref['policy']==expected['anchor']['policy'] and ref['originalManifest']==expected['anchor']['published']
          and ref['cp']==expected['anchor']['cp'] and expected['metadata']==expected['anchor']['metadata'],'binding')
    schema(db)
    meta=parse(stream.readline(64*1024**2))
    check(sha(encode(meta))==expected['metadata'],'metadata')
    if files_only:
        from published_files import check_latest, restore_metadata
        check(not legacy and aux is None,'file-only-scope')
        kinds,pubs=restore_metadata(db,meta,ref)
    else:
        check('scope' not in expected['anchor'],'unsupported-scope')
        kinds,pubs=restore_meta(db,meta,ref,aux,legacy=legacy)
    tokens=set(meta['policy'])
    catalogue=io.BytesIO()
    sequence=hashlib.sha256()
    unresolved=set()
    rawpins=set()
    projections=links=origins=0
    direct=set()
    for i in range(ref['observations']):
        line=stream.readline(65537)
        check(line.endswith(b'\n') and len(line)<=65536,'truncated')
        sequence.update(line)
        observation=parse(line)
        path,p,n,sid,member,t,m,o,owner,edges=observation
        check(pubs[sid]==(t,m),'receipt')
        screen_observation(observation,tokens)
        db.execute('INSERT INTO files(path,hash,bytes,snapshot,member,local) VALUES(?,?,?,?,?,?)',(path,p,n,sid,member,''))
        if o is not None:
            db.execute('INSERT INTO origins VALUES(?,?,?)',(sid,member,o))
            origins+=1
            if o.startswith(PREFIX):
                projections+=1
                unresolved.add(o.split('/')[4])
        else:
            direct.add(sid)
        db.execute('INSERT INTO session_objects VALUES(?,?,?,?,?,?)',(path,member,p,sid,owner,edges))
        for edge in parse(edges):
            links+=1
            if edge['relation']=='rendered-from':
                check(edge['pin']==p,'link-pin')
                rawpins.add(pin(edge['source_pin']))
        row=dict(path=path,hash=p,bytes=n,snapshot=sid,member=member,stamp=t,manifest_sha256=m,origin='local')
        catalogue.write(json.dumps(row).encode()+b'\n')
    check(stream.read(1)==b'' and sequence.hexdigest()==expected['ordered'],'sequence')
    check(origins==expected['anchor']['counts']['origins'],'origins')
    catalogue.seek(0)
    sizes,latest,summary=inventory(ref,pubs,catalogue,projected=False)
    check(rawpins<=sizes.keys(),'missing-raw')
    db.executemany('INSERT INTO objects VALUES(?,?)',sizes.items())
    if files_only:
        check_latest(meta, db.execute("SELECT snapshot,member FROM files LEFT JOIN origins USING(snapshot,member) "
                                      "WHERE original IS NULL"), expected["anchor"]["head"])
    cp=checkpoints(db,meta)
    fence(expected["anchor"],observe)
    check(db.execute('PRAGMA integrity_check').fetchone()==('ok',),'sqlite')
    present={r[2] for r in meta['sources']}|{r[0] for r in meta['history']}
    return dict(**summary,links=links,historicalOnly=len(sizes.keys()-latest),origins=origins,
                directPublications=len(direct),unavailableDirectManifests=len(direct-present),
                projected=projections,absentAggregates=len(unresolved-sizes.keys()),
                checkpoints=cp,rawReferences=len(rawpins)),sizes,kinds

def batches(sizes,limit=256*1024**2):
    batch={}
    used=0
    for p,n in sorted(sizes.items()):
        check(0<=n<=3*1024**3,'oversize')
        if batch and (used+n>limit or len(batch)>=256):
            yield batch
            batch={}
            used=0
        batch[p]=n
        used+=n
    if batch:
        yield batch

def send_batch(batch,sizes,anchor,observe,output,*,generation=None,publication=None):
    """The caller provides the pinned private generation and a quarantine sink."""
    check(batch and len(batch)<=256 and (sum(batch.values())<=256*1024**2 or
          (len(batch)==1 and sum(batch.values())<=3*1024**3)),'bounds')
    check(all(sizes.get(p)==n for p,n in batch.items()),'not-in-cut')
    fence(anchor,observe)
    if publication is None:
        session_seed.emit(list(batch),output,generation=generation)
    else:
        check(publication.sizes is sizes and generation == publication.generation, 'wrong-publication')
        publication.emit(batch,output)
    fence(anchor,observe)

def complete(folder,sizes,anchor,observe):
    fence(anchor,observe)
    audit_objects(folder,sizes)
    fence(anchor,observe)
