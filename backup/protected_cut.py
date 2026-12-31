"""Offline consistency checks. No repository key, capture, upload, index or adoption.
The controller alone reads authenticated material with its normal recovery client.
A provisional export, even if complete, cannot authorize its own recovery.
"""
from contextlib import closing
import hashlib
import sqlite3
from hourly_recovery import check,parse,pin,sha,canonical,audit_objects
from hourly_cut import reconstruct,fence

def controller_cut(recovery,marker_id,snapshot_id):
    """recovery must be the independent controller recovery route, never a
    file reader under the restore root. Only authenticated completed reads
    are allowed. A daily or search-index marker cannot witness an hourly cut.
    """
    check(recovery is not None,'no-independent-receipt')
    check(pin(marker_id)!=pin(snapshot_id),'same-snapshot')
    from hourly_inventory import parse_marker
    marker=parse_marker(recovery(marker_id,'/archive-verified.json'))
    check(marker['snapshot']==snapshot_id,'not-hourly')
    data=recovery(snapshot_id,'/hourly/capture.json')
    check(sha(data)==pin(marker['capture_sha256']),'capture-digest')
    cut=parse(data)
    check(data==canonical(cut) and set(cut)=={'version','anchor','metadata','ordered','ref'}
          and cut['version']==2,'cut-version')
    return cut

def verify_private(cut,stream,quarantine,observe,*,files_only=False,guard=None):
    """Never discover the expected root in the files being verified.
    observe obtains the independently restored original anchor and current
    exclusion policy. It does not consult the original search reader.
    """
    header=cut['anchor']
    fence(header,observe)
    if guard is None:
        def guard():
            fence(header,observe)
    aux=quarantine/'manifests'
    check(quarantine.is_absolute() and quarantine.resolve(strict=True)==quarantine
          and quarantine.stat().st_mode&0o077==0,'unsafe-recovery')
    check({p.name for p in quarantine.iterdir()}=={'objects','manifests'},'unexpected-restore')
    check(aux.resolve(strict=True)==aux,'untrusted-path')
    def manifest(d,n):
        path=aux/pin(d)
        check(path.resolve(strict=True)==path and path.is_file() and path.stat().st_size==n,'manifest')
        return path.read_bytes()
    with closing(sqlite3.connect(':memory:')) as db:
        if files_only:
            import published_files
            counts,sizes,_=published_files.reconstruct(stream,cut,db,observe=observe)
        else:
            counts,sizes,_=reconstruct(stream,cut,db,manifest,observe=observe)
        refs=dict(db.execute('SELECT digest,length(manifest) FROM fleet_history'))
        audit_objects(aux,refs,guard=guard)
        fence(header,observe)
        audit_objects(quarantine/'objects',sizes,guard=guard)
        fence(header,observe)
    return dict(counts=counts,cut=sha(canonical(cut)),published=False,searchVerified=False)

def verify_offline(recovery,marker_id,snapshot_id,stream,quarantine,current_policy,*,files_only=False):
    cut=controller_cut(recovery,marker_id,snapshot_id)
    def observe():
        # Never accept the in-band token list as current authority.
        return controller_cut(recovery,marker_id,snapshot_id)['anchor'],current_policy()
    def guard():
        check(current_policy()==cut['anchor']['policy'],'superseded-policy')
    return verify_private(cut,stream,quarantine,observe,files_only=files_only,guard=guard)
