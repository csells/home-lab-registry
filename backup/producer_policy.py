"""Shared checks for admission, restart, export and private cold recovery."""
import io
import json
from pathlib import Path

from exporters import bb_history, purge_filter as pf, session_members
from hourly_recovery import check, pin, parse, sha, canonical


def digest(tokens):
    return sha(canonical(sorted(tokens)))


def authority(path, *, cut=None):
    from policy_witness import current
    return current(path,cut=cut)


def active(db, independent):
    tokens = {x for x, in db.execute('SELECT token FROM thread_exclusions')}
    check(digest(tokens) == pin(independent), 'unsynchronized-policy')
    return tokens


def references(doc, kind):
    if kind == 'bb':
        bb_history.verify_members(doc, doc['files'])
        keys = set(doc['member_pins'])
        check(all(set(doc[k]) == keys for k in ('attachment_ledgers','event_pins','event_ledgers')),
              'incomplete-bb-inventory')
        return {owner+'/'+leaf:value for owner,files in doc['member_pins'].items()
                for leaf,value in files.items()}
    check(kind == 'native', 'kind')
    session_members.inventory(doc)
    return doc['revisions']


def eligible(source, kind, data, tokens):
    check(isinstance(data, bytes) and 0 < len(data) <= 32*1024**2, 'manifest-bound')
    check(not pf.mentions_in(io.BytesIO(data), tokens), 'session-denied')
    doc = parse(data)
    check(not doc.get('deferred') and not doc.get('missing_attachments') and
          not doc['coverage'].get('purge_unresolved'), 'unresolved-ownership')
    refs = references(doc, kind)
    root = Path('/sessions') / source
    check(root.parent == Path('/sessions') and root.name == source and source not in ('.','..'), 'source')
    for member, checksum in refs.items():
        path = root / member
        check(str(path) == str(root)+'/'+member and '..' not in path.parts, 'member')
        check(pf.observation_token(path, pin(checksum)) not in tokens, 'observation-denied')
        check(pf.source_token(checksum) not in tokens, 'source-denied')
        owner = ('bb',member.split('/')[0]) if kind == 'bb' else pf.path_identity(member)
        check(not owner or pf.session_token(*owner) not in tokens, 'session-denied')
    seen = set()
    for f in doc['files']:
        name = f['path']
        check(name not in seen and refs.get(name) == pin(f['sha256']), 'unbound-file')
        seen.add(name)
    return doc


def resume(source, kind, doc, tokens):
    # A transformed map may only be used as a delta hint. If even one
    # observation is still barred, require a new complete source inventory.
    pf.scrub_manifest(doc, Path('/sessions')/source, kind, tokens, [], set(), {}, [])
    body = json.dumps(doc, sort_keys=True, separators=(',', ':')).encode()
    try:
        eligible(source,kind,body,tokens)
    except (ValueError, KeyError, TypeError):
        return None
    return body


def reconcile(db, tokens):
    from thread_purge import excluded
    for path, member, value, original in db.execute(
        'SELECT path,member,hash,original FROM files LEFT JOIN origins USING(snapshot,member)'):
        check(not excluded(tokens,path,member,value) and
              (original is None or not excluded(tokens,path,original,value)) and
              pf.source_token(value) not in tokens, 'unreconciled-history')

    if db.execute("SELECT 1 FROM sqlite_master WHERE name='session_objects'").fetchone():
        for owner,links in db.execute('SELECT owner,links FROM session_objects'):
            check(owner and ':' in owner and pf.session_token(*owner.split(':',1)) not in tokens, 'owner-denied')
            check(links is not None, 'missing-links')
            validate_links(links, tokens, owner)


def _check_claim(link, owner, tokens):
    """A BB provider claim is a reference, never permission to erase a session."""
    thread, value = link.get("thread"), link.get("session")
    check(isinstance(thread, str) and thread and owner == "bb:" + thread, "claim-owner")
    check(isinstance(value, str) and value, "claim-session")
    # BB events can store a bare UUID without recording the provider. Refuse
    # conflicting exports without guessing which provider owns that UUID.
    if value.startswith("pi_"):
        candidates = (("pi", value[3:]),)
    elif value.startswith("spork_"):
        candidates = (("spork", value),)
    else:
        candidates = ((provider, value) for provider in ("bb", *pf.PROVIDERS))
    check(all(pf.session_token(*candidate) not in tokens for candidate in candidates),
          "linked-session-denied")


def validate_links(edges, tokens, owner):
    links = parse(edges)
    check(isinstance(links, list), "invalid-links")
    if not links:
        return
    children = {owner}
    for link in links:
        check(isinstance(link, dict), "invalid-link")
        if link.get("relation") == "bridge-alias":
            native = link.get("native")
            check(link.get("owner") == owner and owner.startswith("pi:") and
                  isinstance(native, str) and native.startswith("pi:") and len(native) > 3, "bridge-owner")
            children.add(native)
    for link in links:
        relation = link.get("relation")
        if relation == "provider-claim":
            _check_claim(link, owner, tokens)
        elif relation in ("started-by", "copied-from", "ran-in", "resumed-by"):
            check(link.get("child") in children, "child-owner")
            check(isinstance(link.get("parent"), str) and ":" in link["parent"], "parent-session")
        else:
            check(relation in ("bridge-alias", "rendered-from"), "unknown-link")
        for key, value in link.items():
            if not isinstance(value,str):
                continue
            if key in ('source_pin','pin'):
                check(pf.source_token(pin(value)) not in tokens, 'link-denied')
            if ':' in value:
                check(pf.session_token(*value.split(':',1)) not in tokens, 'linked-owner-denied')
            elif key == 'thread':
                check(pf.session_token('bb',value) not in tokens, 'linked-owner-denied')
