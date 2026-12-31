"""Bind producer bytes at admission. Never relabel a previous generation."""
import json
from hourly_recovery import check, pin, sha as digest, parse, date
from producer_policy import active, eligible, digest as policy, references, reconcile


def canonical(obj):
    return json.dumps(obj,sort_keys=True).encode()


def envelope(name,binding,sid,checksum,raw,kind):
    cap = parse(raw)
    check(kind in ('bb','native') and canonical(cap)==raw and digest(raw)==pin(sid)
          and cap==dict(stamp=cap['stamp'],binding=pin(binding),
                        sources={name:dict(kind=kind,sha256=pin(checksum))}), 'unbound-source')
    date(cap['stamp'])
    return cap


def verify(name,binding,sid,data,raw,kind):
    cap=envelope(name,binding,sid,digest(data),raw,kind)
    m = parse(data)
    check(m['schema']==1 and not m['coverage'].get('purge_unresolved') and
          m['coverage'].get('session_export' if kind=='bb' else 'session_members') is True,
          'ineligible-source')
    return cap,m


def schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS fleet_sources(
        source TEXT PRIMARY KEY,binding TEXT,receipt TEXT,stamp TEXT,manifest BLOB)''')
    db.execute('''CREATE TABLE IF NOT EXISTS fleet_history(
        receipt TEXT PRIMARY KEY,source TEXT NOT NULL,binding TEXT NOT NULL,
        kind TEXT NOT NULL,published INTEGER NOT NULL,policy TEXT NOT NULL,
        envelope BLOB NOT NULL,manifest BLOB NOT NULL,digest TEXT NOT NULL,evidence TEXT NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS fleet_commitments(
        receipt TEXT PRIMARY KEY, policy TEXT NOT NULL, digest TEXT NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS fleet_resume(
        source TEXT PRIMARY KEY,binding TEXT NOT NULL,policy TEXT NOT NULL,digest TEXT NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS fleet_policy(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), tokens TEXT NOT NULL)''')


def transition(db, independent):
    """Only inside the receiver transaction under the writer lock."""
    check(db.in_transaction, 'transaction')
    tokens=active(db,independent)
    restrict_history(db)
    return tokens


def restrict_history(db):
    """Apply a local restriction in the same transaction as the token change.
    This can only withhold bytes. A new receipt requires separate authority.
    """
    check(db.in_transaction, 'transaction')
    tokens={pin(t) for t, in db.execute('SELECT token FROM thread_exclusions')}
    independent=policy(tokens)
    schema(db)
    prior=db.execute('SELECT tokens FROM fleet_policy WHERE singleton=1').fetchone()
    previous=set(parse(prior[0])) if prior else None
    if previous is not None:
        check(previous <= tokens, 'policy-rollback')
    if previous != tokens:
        # Any original with unknown epoch is ineligible. A legacy checkpoint
        # without a trusted publication proof cannot be used as a delta base.
        reconcile(db,tokens)
        # Reuse only a verified predecessor's screened revision map. No
        # publication, raw envelope or producer receipt is assigned to a hint.
        hints=[]
        if previous is not None:
            from producer_policy import resume
            for n,b,r,m in db.execute('SELECT source,binding,receipt,manifest FROM fleet_sources'):
                proof=db.execute('SELECT binding,kind,envelope,digest,policy FROM fleet_history WHERE receipt=? AND source=?',(r,n)).fetchone()
                if not m or not proof or proof[0]!=b or proof[3:]!=(digest(m),policy(previous)):
                    continue
                verify(n,b,r,m,proof[2],proof[1])
                clean=resume(n,proof[1],parse(m),tokens)
                if clean:
                    hints.append((n,b,clean))
        for r,d,p in db.execute('SELECT receipt,digest,policy FROM fleet_history'):
            if previous is not None:
                check(p==policy(previous), 'stale-history')
            db.execute('INSERT INTO fleet_commitments VALUES(?,?,?)',(pin(r),pin(p),pin(d)))
        db.execute('DELETE FROM fleet_history')
        db.execute('UPDATE fleet_sources SET manifest=NULL,receipt=NULL')
        db.execute('DELETE FROM fleet_resume')
        for n,b,clean in hints:
            db.execute('INSERT INTO fleet_resume VALUES(?,?,?,?)',(n,b,independent,digest(clean)))
            db.execute('UPDATE fleet_sources SET manifest=? WHERE source=?',(clean,n))
        db.execute('INSERT OR REPLACE INTO fleet_policy VALUES(1,?)',(json.dumps(sorted(tokens)),))
    # Discard an unproved delta hint, including a scrubbed checkpoint that
    # still shares the old receipt. A subsequent full increment may replace it.
    for n,b,r,m in db.execute('SELECT source,binding,receipt,manifest FROM fleet_sources').fetchall():
        if r is None:
            if m is None or db.execute("SELECT binding,policy,digest FROM fleet_resume WHERE source=?",(n,)).fetchone()==(b,independent,digest(m)):
                continue
        proof=db.execute('SELECT source,binding,policy,digest FROM fleet_history WHERE receipt=?',(r,)).fetchone()
        if not m or proof!=(n,b,independent,digest(m)):
            db.execute('UPDATE fleet_sources SET manifest=NULL,receipt=NULL WHERE source=?',(n,))


def check_source(db,name,binding,kind,tokens):
    prior=db.execute('SELECT binding,receipt,manifest FROM fleet_sources WHERE source=?',(name,)).fetchone()
    if prior is None:
        return None
    b,r,data=prior
    check(b==binding,'changed-binding')
    if r is None:
        if data is not None:
            proof=db.execute('SELECT binding,policy,digest FROM fleet_resume WHERE source=?',(name,)).fetchone()
            check(proof==(b,policy(tokens),digest(data)),'unproved-resume')
            eligible(name,kind,data,tokens)
        return data
    old=db.execute('SELECT source,binding,kind,policy,envelope,manifest FROM fleet_history WHERE receipt=?',(r,)).fetchone()
    check(old and old[:4]==(name,binding,kind,policy(tokens)) and old[5]==data, 'unbound-predecessor')
    verify(name,binding,r,data,old[4],kind)
    eligible(name,kind,data,tokens)
    return data


def admit(db,name,binding,sid,data,raw,kind,tokens):
    cap,m=verify(name,binding,sid,data,raw,kind)
    eligible(name,kind,data,tokens)
    check(not db.execute('SELECT 1 FROM fleet_commitments WHERE receipt=?',(sid,)).fetchone(), 'retired-replay')
    old=check_source(db,name,binding,kind,tokens)
    if not m['files']:
        check(old is not None and references(parse(old),kind)==references(m,kind),'idle-scope-drift')
    elif not old:
        check(set(references(m,kind))=={f['path'] for f in m['files']},'full-increment-required')
    else:
        before=references(parse(old),kind)
        after=references(m,kind)
        required={p for p,h in after.items() if before.get(p)!=h}
        check(required<={f['path'] for f in m['files']},'incomplete-increment')
    return cap,m


def record(db,name,binding,sid,stamp,data,raw,kind,independent):
    date(stamp)
    tokens=transition(db,independent)
    cap,m=admit(db,name,binding,sid,data,raw,kind,tokens)
    published=int(bool(m['files']))
    row=db.execute('SELECT stamp,manifest FROM publications WHERE snapshot=?',(sid,)).fetchone()
    check(row==((cap['stamp'],sid) if published else None),'missing-publication')
    evidence='published' if published else 'checkpoint'
    values=(sid,name,binding,kind,published,independent,raw,data,digest(data),evidence)
    db.execute('INSERT INTO fleet_history VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(receipt) DO NOTHING',values)
    check(db.execute('SELECT * FROM fleet_history WHERE receipt=?',(sid,)).fetchone()==values,'changed-history')
    db.execute('DELETE FROM fleet_resume WHERE source=?',(name,))
    db.execute('INSERT OR REPLACE INTO fleet_sources VALUES(?,?,?,?,?)',(name,binding,sid,stamp,data))
