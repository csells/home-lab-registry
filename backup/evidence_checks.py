"""Evidence is authenticated out of band. The receiver can only consume a ticket."""
import os,stat
from pathlib import Path
from hourly_recovery import check,parse,sha,pin
from receipt_history import canonical
from manifest_screen import screen
from producer_policy import eligible, references
from policy_witness import current

def external(path):
    path=Path(path)
    check(path.is_absolute() and path.resolve(strict=True)==path,'external-root')
    for directory in path.parents:
        info=directory.stat()
        check(info.st_uid==0 and not info.st_mode&0o022,'external-owner')
    with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as source:
        info=os.fstat(source.fileno())
        check(stat.S_ISREG(info.st_mode) and info.st_uid==0 and not info.st_mode&0o222 and
              info.st_nlink==1 and 0<info.st_size<=1024*1024,'external-file')
        return parse(source.read(1024*1024+1))


def source_document(name,kind,raw,tokens):
    screen(raw,tokens)
    parsed=parse(raw)
    check(kind in ('bb','native') and parsed.get('coverage',{}).get(
          'session_export' if kind=='bb' else 'session_members') is True,'source-kind')
    doc=eligible(name,kind,raw,tokens)
    check(doc.get('schema')==1 and doc['coverage'].get('session_export' if kind=='bb' else 'session_members') is True,'source-kind')
    check(not {'bb_suffixes','bb_splices','session_delta','event_blocks'}.intersection(doc),'transport-is-not-original')
    return doc


def compare_admission(name,kind,admitted,tokens,authorization):
    screen(admitted,tokens)
    doc=eligible(name,kind,admitted,tokens)
    if kind=='bb':
        doc.pop('event_blocks',None)
    check(sha(canonical(doc))==pin(authorization['document']),'different-source-document')
    check(sha(canonical(doc['files']))==pin(authorization['changed']),'different-file-set')


def authorize(config,name,kind,binding,prior,prior_receipt,*,request_only=False):
    path=config.get('evidence_request' if request_only else 'evidence_ticket')
    check(path,'no-witness')
    grant=external(path)
    authority=config['independent_policy']
    policy=current(authority,cut=pin(grant['anchor']))
    epoch=external(authority)['epoch']
    check(policy==grant['policy'] and epoch==grant['epoch'],'superseded-witness')
    check(grant['name']==name and grant['kind']==kind and grant['binding']==binding,'wrong-witness')
    check(grant['previous']==prior_receipt and grant['base']==(sha(prior) if prior else None),
          'unproved-predecessor')
    check((prior is None)==(prior_receipt is None),'unproved-predecessor')
    if request_only:
        check('raw' not in grant and 'document' not in grant,'not-request')
    else:
        request=authorize(config,name,kind,binding,prior,prior_receipt,request_only=True)
        check(sha(canonical(request))==grant['request'],'different-request')
        pin(grant['raw'])
    return grant
