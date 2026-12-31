"""Bind an independently retained source journal to the R2 cut.

This is a detached witness. The encrypted controller marker and the independent
journal have distinct trust roots. Neither alone proves the other.
"""
import base64
from hourly_recovery import check,canonical,sha,pin
from evidence_checks import compare_admission
from protected_cut import controller_cut
from policy_witness import continuous
from producer_policy import digest

def verify_view(journal,db,view,kinds,tokens):
    journal.guard()
    cut=view['cut']
    meta=view['metadata']
    check(cut['version']==2 and cut['metadata']==cut['anchor']['metadata']==sha(canonical(meta)),
          'different-metadata')
    check(cut['ref']['policy']==cut['anchor']['policy']==journal.policy==digest(tokens),'wrong-policy')
    check(sorted(tokens)==meta['policy'],'wrong-policy')
    rows=journal.inventory(db,kinds,tokens)
    descriptors={row[0]:row for row in meta['history']}
    check(len(descriptors)==len(meta['history']) and set(descriptors)==set(rows),'unverified-history')
    check(not set(rows).intersection(r[0] for r in meta['commitments']),'retired-receipt')
    named={sid:[sid,t,m] for sid,t,m in meta['receipts']}
    attested={(sid,h) for sid,p,h in meta['attestations'] if p=='local'}
    chain=[]
    latest={}
    for sid,(ticket,proof,original) in rows.items():
        d=descriptors[sid]
        name=ticket['name']
        check(d[1:4]==[name,ticket['binding'],kinds[name]] and d[5]==journal.policy and
              d[6]==proof['envelope'] and d[7]==proof['admitted'] and d[9]==proof['record'],
              'history-binding')
        check(proof['publication']==named.get(sid) and bool(d[4])==(sid in named) and
              bool(d[4])==((sid,sid) in attested) and proof['local']==(sid if d[4] else None),
              'publication-binding')
        check(sha(original)==proof['original'],'original-digest')
        latest[name]=sid
        chain.append([name,ticket['seq'],sha(canonical(proof))])
    check(len(meta['sources'])==len(kinds)==len(latest),'incomplete-fleet')
    check({entry[0] for entry in meta['sources']}==set(kinds),'incomplete-fleet')
    for name,binding,sid,stamp,body,kind in meta['sources']:
        check(latest[name]==sid and kinds[name]==kind,'stale-head')
        ticket,proof,_=rows[sid]
        admitted=base64.b64decode(body,validate=True)
        check(binding==ticket['binding'] and sha(admitted)==proof['admitted'],'wrong-admission')
        compare_admission(name,kind,admitted,tokens,ticket)
    journal.guard()
    return dict(schema=1,cut=sha(canonical(cut)),enrollment=journal.anchor,policy=journal.policy,
                heads=sha(canonical(sorted(latest.items()))),chain=sha(canonical(sorted(chain))),
                records=len(chain),sources=len(latest))

def bind_review(journal,db,view,kinds,tokens,*,readback=False):
    proof=verify_view(journal,db,view,kinds,tokens)
    db.execute('CREATE TABLE IF NOT EXISTS cut_bindings(cut TEXT PRIMARY KEY, statement BLOB NOT NULL)')
    statement=canonical(proof)
    if not readback:
        db.execute('INSERT OR IGNORE INTO cut_bindings VALUES(?,?)',(proof['cut'],statement))
    check(db.execute('SELECT statement FROM cut_bindings WHERE cut=?',(proof['cut'],)).fetchone()==(statement,),
          'unwitnessed-view')
    return dict(statement=sha(statement),cut=proof['cut'],sources=proof['sources'],records=proof['records'])

def verify_controller(journal,db,view,kinds,tokens,authenticated_statement,recovery,marker,snapshot):
    """Readback only. Require the independently protected witness digest,
    recovered R2 marker and matching offline recovery. Never activate a writer.
    """
    with continuous(journal.authority,cut=journal.anchor):
        confirmed=controller_cut(recovery,marker,snapshot)
        check(canonical(view['cut'])==canonical(confirmed),'different-controller-cut')
        check(kinds=={'bb':'bb','native':'native'},'incomplete-fleet')
        result=bind_review(journal,db,view,kinds,tokens,readback=True)
        check(pin(authenticated_statement)==result['statement'],'different-witness')
        check(canonical(controller_cut(recovery,marker,snapshot))==canonical(confirmed),'controller-changed')
        return result
