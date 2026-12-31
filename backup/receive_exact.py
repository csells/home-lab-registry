"""Verify one *complete* restore using the shipped session_seed wire format.
The caller supplies the verified, complete object table from the ordered cut.
Receive to a fresh private directory only. Never publish or modify the sender.
"""
from contextlib import chdir
from pathlib import Path
import os
import stat

from hourly_recovery import audit_objects, pin, check
import session_seed


def receive_exact(stream, target, sizes, *, guard=None):
    # Do not trust an exhausted transport. An intentionally partial batch in
    # session_seed.receive() can end with required objects still outstanding.
    check(sizes and all(pin(k) and type(v) is int and v >= 0
                        for k, v in sizes.items()), 'invalid-table')
    parent = target.parent
    info = parent.lstat()
    check(target.name not in ('', '.', '..') and target.is_absolute() and
          parent.resolve(strict=True) == parent and stat.S_ISDIR(info.st_mode)
          and info.st_uid == os.geteuid() and info.st_mode & 0o077 == 0,
          'unsafe-parent')
    target.mkdir(mode=0o700)
    # Failure leaves a quarantined, never-adopted tree for scoped cleanup.
    with chdir(target):
        session_seed.receive(stream, sizes)
        audit_objects(target / 'objects', sizes, guard=guard)
    return dict(objects=len(sizes), total=sum(sizes.values()))


def recover(expected, meta, policy, manifest, stream, target):
    """Unredacted offline recovery only. Current denial and ownership checks,
    checkpoint context and search rebuild remain mandatory before adoption.
    """
    from hourly_recovery import inventory, ledger
    receipts = ledger(expected, meta, policy)
    sizes, _, counts = inventory(expected, receipts, manifest, projected=False)
    receive_exact(stream, target, sizes)
    return dict(**counts, verifiedRestore=False, published=False)
