"""Offline audit of a restored hourly seed. No network, writer, index or publisher.

A separate trusted receipt must bind both the expected cut and the current
exclusion digest. Do not use values learned only from the restored files.
A projected inventory can disprove recovery, never attest recovered bytes.
"""
import hashlib
import json
from datetime import datetime
import os
from pathlib import Path
import re
import stat
import sys

PIN = re.compile('[0-9a-f]{64}')


def check(condition, reason):
    if not condition:
        raise ValueError(reason)


def canonical(row):
    return json.dumps(row, separators=(',', ':')).encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def pin(value):
    check(isinstance(value, str) and PIN.fullmatch(value), 'digest')
    return value


def date(stamp):
    check(datetime.fromisoformat(stamp).utcoffset() is not None, 'timestamp')


def unique(pairs):
    result = dict(pairs)
    check(len(result) == len(pairs), 'duplicate-field')
    return result


def parse(raw):
    return json.loads(raw, object_pairs_hook=unique)


def ledger(expected, meta, current_policy, *, idle=frozenset()):
    check(set(meta) == {'receipts','attestations','policy','cp'}, 'metadata-shape')
    for field, count in (('receipts','nreceipt'), ('attestations','nattest'),
                         ('policy','policies'), ('cp','ncp')):
        rows = meta[field]
        check(type(rows) is list and len(rows) == expected[count]
              and sha(canonical(rows)) == pin(expected[field]), field)
    check(expected['policy'] == pin(current_policy), 'superseded-policy')
    check(meta['policy'] == sorted(set(map(pin, meta['policy']))), 'duplicate-policy')
    receipts = {}
    for sid, stamp, digest in meta['receipts']:
        check(pin(sid) not in receipts, 'duplicate-receipt')
        date(stamp)
        receipts[sid] = (stamp, pin(digest))
    check(pin(expected['head']) in receipts, 'missing-head')
    provenance = {}
    for sid, kind, digest in meta['attestations']:
        check(sid in receipts and (sid, kind) not in provenance, 'attestation-key')
        provenance[sid,kind] = pin(digest)
    for sid, (_, digest) in receipts.items():
        check(provenance.get((sid,'local')) == digest, 'broken-attestation')
    sources = set()
    for source, binding, sid, stamp, digest in meta['cp']:
        check(pin(source) not in sources and (pin(sid) in receipts or sid in idle), 'source-checkpoint')
        sources.add(source)
        pin(binding)
        pin(digest)
        date(stamp)
    return receipts


def project(row):
    for k in ('path','member'):
        path = row[k]
        check(path.startswith('/') and len(path) <= 4096 and '\0' not in path
              and all(v not in ('','.','..') for v in path[1:].split('/')), 'member-path')
    check(row['origin']=='local', 'provenance')
    return [sha(row['path'].encode()),row['hash'],row['bytes'],row['snapshot'],
            sha(row['member'].encode()),row['stamp'],row['manifest_sha256']]


def inventory(expected, receipts, stream, *, projected):
    digest, full = hashlib.sha256(), hashlib.sha256()
    keys, paths, versions, pubs, latest = set(), set(), set(), set(), set()
    objects = {}
    while line := stream.readline(65537):
        check(len(line) <= 65536 and line.endswith(b'\n'), 'record-length')
        full.update(line)
        row = parse(line)
        if not projected:
            row = project(row)
        name, checksum, size, sid, member, stamp, manifest = row
        check(type(size) is int and size >= 0, 'object-size')
        check(receipts.get(sid) == (stamp,manifest), 'receipt-join')
        key = (pin(name),sid,pin(member))
        check(key not in keys, 'duplicate-observation')
        keys.add(key)
        check(len(keys) <= expected['observations'], 'extra-observation')
        check(objects.setdefault(pin(checksum),size) == size, 'inconsistent-length')
        if name not in paths:
            latest.add(checksum)
        paths.add(name)
        pubs.add(sid)
        versions.add((name,checksum))
        digest.update(canonical(row) + b'\n')
    check(digest.hexdigest() == pin(expected['manifestOrdered']), 'ordered-manifest')
    if not projected:
        check(full.hexdigest() == pin(expected['originalManifest']), 'source-manifest')
    check(pubs == receipts.keys(), 'unrepresented-receipt')
    check(sha(canonical(sorted(objects.items()))) == pin(expected['objectTable']), 'object-table')
    counts = dict(observations=len(keys),paths=len(paths),versionCount=len(versions),
                  objects=len(objects),bytes=sum(objects.values()))
    check(all(expected[k] == v for k,v in counts.items()), 'totals')
    return objects,latest,counts


def audit_objects(folder, objects, *, guard=None):
    """On private recovery media only. Reject extra, linked or mutable payloads."""
    if guard is not None:
        guard()
    check(folder.resolve(strict=True) == folder, 'indirect-object-root')
    with os.scandir(folder) as files:
        check({f.name for f in files} == objects.keys(), 'payload-members')
    # Recheck the independent grant even during a long local rehash.
    # Bound work for both very large objects and runs of small files.
    remaining = 8 << 20
    for i,(digest,size) in enumerate(objects.items()):
        if guard is not None and i % 256 == 0:
            guard()
        path = folder / pin(digest)
        with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as f:
            before = os.fstat(f.fileno())
            check(stat.S_ISREG(before.st_mode) and not before.st_mode & 0o222
                  and before.st_nlink == 1 and before.st_size == size, 'unsafe-object')
            checksum = hashlib.sha256()
            while block := f.read(min(remaining, 1 << 20)):
                checksum.update(block)
                remaining -= len(block)
                if not remaining:
                    if guard is not None:
                        guard()
                    remaining = 8 << 20
            check(checksum.hexdigest() == digest, 'payload-digest')
            after = path.lstat()
            check((before.st_dev,before.st_ino,before.st_ctime_ns) ==
                  (after.st_dev,after.st_ino,after.st_ctime_ns), 'object-changed')
    if guard is not None:
        guard()


def audit(expected, meta, policy, stream, *, projected, payload=None):
    receipts = ledger(expected, meta, policy)
    objects,latest,counts = inventory(expected,receipts,stream,projected=projected)
    if not projected:
        check(payload is not None, 'no-payload')
        audit_objects(payload, objects)
    return dict(**counts,head=expected['head'],historicalOnly=len(objects.keys()-latest),
                receipts=len(receipts),inventory=True,objectsRead=0 if projected else len(objects),
                verifiedRestore=False,searchTested=False)


if __name__ == '__main__':
    # Only the privacy-preserving projection is accepted on this diagnostic CLI.
    try:
        _, cut_pin, policy_pin = sys.argv
        stream = sys.stdin.buffer
        raw = stream.readline(262145)
        check(sha(raw) == pin(cut_pin), 'untrusted-cut')
        meta = stream.readline(262145)
        print(json.dumps(audit(parse(raw),parse(meta),policy_pin,stream,projected=True)))
    except Exception as exc:
        print(json.dumps(dict(accepted=False,reason=str(exc) if type(exc) is ValueError and
                              re.fullmatch('[a-z-]+',str(exc)) else type(exc).__name__)))
        sys.exit(2)
