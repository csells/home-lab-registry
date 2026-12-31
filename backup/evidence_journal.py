"""Independent producer journal. Restricted to an offline custodian process."""
from contextlib import closing,contextmanager
import sqlite3,os,time,base64
from hourly_recovery import sha,parse,pin,check,canonical
import receipt_history as rh
from producer_policy import references,digest
from policy_witness import current,continuous
from evidence_checks import external,source_document,compare_admission
from manifest_screen import screen

class Journal:
    def __init__(self,folder,authority,enrollment):
        self.path=folder/'originals.sqlite'
        info=folder.stat()
        check(folder.resolve(strict=True)==folder and info.st_uid==os.geteuid() and
              not info.st_mode&0o077 and not self.path.is_symlink(),'journal-root')
        self.authority=authority
        self.proofs=enrollment.parent/'approvals'
        self.enrollment=external(enrollment)
        check(set(self.enrollment)=={'kinds','policy'},'enrollment-schema')
        self.anchor=sha(canonical(self.enrollment))
        self.policy=pin(self.enrollment['policy'])

    def guard(self):
        check(current(self.authority,cut=self.anchor)==self.policy,'wrong-policy')
        return external(self.authority)['epoch']

    def allowed(self,name,seq,raw,previous):
        # No advance knowledge of future source digests is required. Only the
        # independent operator can deposit a new authenticated declaration.
        check(name in ('bb','native') and type(seq) is int and seq>=0,'source-kind')
        try:
            proof=external(self.proofs/(name+'-'+str(seq)))
        except FileNotFoundError:
            raise ValueError('no-independent-original') from None
        check(proof==dict(name=name,seq=seq,anchor=self.anchor,previous=previous,
              policy=self.policy,binding=self.enrollment['kinds'][name]['binding'],
              original=sha(raw)),'original-digest')
        return sha(canonical(proof))

    @contextmanager
    def locked(self):
        with continuous(self.authority,cut=self.anchor):
            self.guard()
            with closing(sqlite3.connect(self.path,timeout=0)) as db:
                db.execute('PRAGMA synchronous=FULL')
                db.execute('PRAGMA temp_store=MEMORY')
                db.execute('PRAGMA foreign_keys=ON')
                db.execute('BEGIN IMMEDIATE')
                db.execute('''CREATE TABLE IF NOT EXISTS originals(
                    name TEXT,seq INTEGER,source BLOB NOT NULL,ticket BLOB NOT NULL,
                    witnessed REAL NOT NULL,PRIMARY KEY(name,seq))''')
                db.execute('''CREATE TABLE IF NOT EXISTS acknowledgements(
                    name TEXT,seq INTEGER,receipt TEXT UNIQUE NOT NULL,proof BLOB NOT NULL,
                    committed REAL NOT NULL,PRIMARY KEY(name,seq),
                    FOREIGN KEY(name,seq) REFERENCES originals(name,seq))''')
                yield db
                self.guard()
                db.commit()
                fd=os.open(self.path.parent,os.O_RDONLY|os.O_DIRECTORY)
                try: os.fsync(fd)
                finally: os.close(fd)

    def request(self,db,name,kind,seq,tokens):
        """Authorize only the predecessor exchange. The next digest is unknown."""
        epoch=self.guard()
        check(digest(tokens)==self.policy and name==kind and name in self.enrollment['kinds'],'source-kind')
        check(type(seq) is int and seq>=0,'source-order')
        check(not db.execute('SELECT 1 FROM acknowledgements WHERE name=? AND seq>=?',(name,seq)).fetchone(),'retired-order')
        previous=base=None
        if seq:
            row=db.execute('SELECT receipt,proof FROM acknowledgements WHERE name=? AND seq=?',(name,seq-1)).fetchone()
            check(row,'missing-previous-ack')
            previous,proof=row
            proof=parse(proof)
            check(proof['policy']==self.policy and proof['receipt']==previous,'wrong-policy')
            base=pin(proof['admitted'])
        return dict(name=name,kind=kind,binding=self.enrollment['kinds'][name]['binding'],
                    seq=seq,policy=self.policy,epoch=epoch,anchor=self.anchor,previous=previous,base=base)

    def prepare(self,db,name,kind,seq,raw,tokens):
        epoch=self.guard()
        check(digest(tokens)==self.policy,'unsynchronized-policy')
        check(name in self.enrollment['kinds'] and name==kind and kind in ('bb','native'),'source-kind')
        binding=pin(self.enrollment['kinds'][name]['binding'])
        check(type(seq) is int and seq>=0,'source-order')
        previous=base=None
        before={}
        if seq:
            row=db.execute('''SELECT receipt,proof,source FROM acknowledgements JOIN originals USING(name,seq)
                           WHERE name=? AND seq=?''',(name,seq-1)).fetchone()
            check(row,'missing-previous-ack')
            previous,proof,old=row
            check(self.allowed(name,seq-1,old,parse(proof)['previous'])==parse(proof)['declaration'],'changed-predecessor')
            check(parse(proof)['policy']==self.policy,'wrong-policy')
            base=pin(parse(proof)['admitted'])
            before=references(source_document(name,kind,old,tokens),kind)
        declaration=self.allowed(name,seq,raw,previous)
        doc=source_document(name,kind,raw,tokens)
        refs=references(doc,kind)
        supplied={f['path'] for f in doc['files']}
        check({k for k,v in refs.items() if before.get(k)!=v}<=supplied,'incomplete-source')
        if not supplied:check(previous and before==refs,'idle-without-base')
        ticket=dict(request=sha(rh.canonical(self.request(db,name,kind,seq,tokens))),declaration=declaration,name=name,kind=kind,binding=binding,seq=seq,policy=self.policy,epoch=epoch,
                    anchor=self.anchor,raw=sha(raw),document=sha(rh.canonical(doc)),
                    changed=sha(rh.canonical(doc['files'])),previous=previous,base=base)
        check(not db.execute('SELECT 1 FROM acknowledgements WHERE name=? AND seq>=?',(name,seq)).fetchone(),'retired-order')
        old=db.execute('SELECT source,ticket FROM originals WHERE name=? AND seq=?',(name,seq)).fetchone()
        if old:
            check(old==(raw,canonical(ticket)),'changed-ticket')
        else:
            db.execute('INSERT INTO originals VALUES(?,?,?,?,?)',(name,seq,raw,canonical(ticket),time.time()))
        return ticket

    def confirm(self,db,incoming,tokens):
        check(digest(tokens)==self.policy,'unsynchronized-policy')
        epoch=self.guard()
        ticket=incoming['ticket']
        name,seq=ticket['name'],ticket['seq']
        match=db.execute('SELECT source,ticket FROM originals WHERE name=? AND seq=?',(name,seq)).fetchone()
        check(match and rh.canonical(parse(match[1]))==rh.canonical(ticket) and ticket['epoch']==epoch,'no-current-ticket')
        raw=match[0]
        check(sha(raw)==ticket['raw'] and self.allowed(name,seq,raw,ticket['previous'])==ticket['declaration'],'original-digest')
        doc=source_document(name,ticket['kind'],raw,tokens)
        env=base64.b64decode(incoming['envelope'],validate=True)
        admitted=base64.b64decode(incoming['checkpoint'],validate=True)
        check(len(env)<=65536 and base64.b64encode(env).decode()==incoming['envelope'],'envelope-size')
        screen(admitted,tokens)
        sid=pin(incoming['receipt'])
        cap,_=rh.verify(name,ticket['binding'],sid,admitted,env,ticket['kind'])
        compare_admission(name,ticket['kind'],admitted,tokens,ticket)
        changed=bool(doc['files'])
        pub=[sid,cap['stamp'],sid] if changed else None
        check(incoming['publication']==pub and incoming['local']==(sid if changed else None),'publication-proof')
        check(incoming['record']==('published' if changed else 'checkpoint'),'receipt-kind')
        check(incoming['policy']==ticket['policy']==self.policy,'wrong-policy')
        proof=dict(declaration=ticket['declaration'],original=sha(raw),policy=self.policy,previous=ticket['previous'],binding=ticket['binding'],
                   receipt=sid,record=incoming['record'],publication=pub,local=incoming['local'],
                   admitted=sha(admitted),envelope=incoming['envelope'],changed=ticket['changed'],
                   transport=pin(incoming['transport']),ticket=sha(match[1]))
        prior=db.execute('SELECT proof FROM acknowledgements WHERE name=? AND seq=?',(name,seq)).fetchone()
        if prior:check(prior[0]==canonical(proof),'divergent-retry')
        else:db.execute('INSERT INTO acknowledgements VALUES(?,?,?,?,?)',(name,seq,sid,canonical(proof),time.time()))
        return dict(completed=True,published=changed,replay=bool(prior),receipt=sid)

    def inventory(self,db,kinds,tokens):
        self.guard()
        check(digest(tokens)==self.policy,'unsynchronized-policy')
        check(db.execute('PRAGMA integrity_check').fetchone()==('ok',),'journal-integrity')
        check(not db.execute('PRAGMA foreign_key_check').fetchall(),'journal-joins')
        records={}
        for name,kind in kinds.items():
            rows=db.execute('''SELECT seq,source,ticket,receipt,proof FROM originals LEFT JOIN
                acknowledgements USING(name,seq) WHERE name=? ORDER BY seq''',(name,)).fetchall()
            check(rows,'missing-source')
            prior=base=None
            for position,(seq,raw,t,sid,p) in enumerate(rows):
                check(seq==position and p and sid,'uncommitted-original')
                ticket,proof=parse(t),parse(p)
                check(ticket['anchor']==self.anchor and ticket['kind']==kind and ticket['name']==name and
                      ticket['policy']==proof['policy']==self.policy and ticket['binding']==proof['binding']==self.enrollment['kinds'][name]['binding'],'ticket-binding')
                check(ticket['previous']==prior==proof['previous'] and ticket['base']==base,'broken-order')
                check(sha(raw)==ticket['raw']==proof['original'] and
                      self.allowed(name,seq,raw,prior)==ticket['declaration']==proof['declaration'],'original-digest')
                doc=source_document(name,kind,raw,tokens)
                check(ticket['document']==sha(rh.canonical(doc)) and ticket['changed']==proof['changed']==sha(rh.canonical(doc['files'])),'source-inventory')
                check(sha(t)==proof['ticket'] and proof['receipt']==sid and sid not in records,'receipt-chain')
                cap=rh.envelope(name,ticket['binding'],sid,proof['admitted'],base64.b64decode(proof['envelope'],validate=True),kind)
                check(proof['publication']==([sid,cap['stamp'],sid] if doc['files'] else None),'publication-proof')
                records[sid]=(ticket,proof,raw)
                prior,base=sid,proof['admitted']
        return records
