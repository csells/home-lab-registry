"""Private R3 rehearsal. Use a disposable, unswapped staging guest only."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile

from exporters.producer_witness import journal_original, offer, require
from evidence_journal import Journal


def qualify(authority, enrollment, scratch, tokens, original, idle, *, replay=None):
    require(os.geteuid() != 0 and not Path("/proc/swaps").read_text().splitlines()[1:])
    require(subprocess.check_output(["stat", "-f", "-c", "%T", scratch]).strip() == b"tmpfs")
    with tempfile.TemporaryDirectory(dir=scratch) as tmp:
        journal = Journal(Path(tmp), authority, enrollment)
        with journal.locked() as db:
            request = journal.request(db, "bb", "bb", 0, tokens)

        def transmit(raw, kind="bb", *, request=request):
            with ThreadPoolExecutor(max_workers=1) as pool:
                sender, receiver = socket.socketpair()
                worker = pool.submit(journal_original, receiver, journal, request, tokens)
                try:
                    offer(sender.detach(), kind, raw)
                except (OSError, ValueError):
                    try:
                        worker.result()
                    except (ValueError, FileNotFoundError):
                        return None
                    raise
                return worker.result()

        require(transmit(idle) is None and transmit(original, "native") is None)
        with journal.locked() as db:
            require(db.execute("SELECT count(*) FROM originals").fetchone() == (0,))
        ticket = transmit(original)
        require(ticket and ticket["raw"] == hashlib.sha256(original).hexdigest())
        require(transmit(original) == ticket)
        journal = Journal(Path(tmp), authority, enrollment)
        with journal.locked() as db:
            require(db.execute("PRAGMA integrity_check").fetchone() == ("ok",))
            require(db.execute("SELECT source FROM originals").fetchall() == [(original,)])
            require(db.execute("SELECT count(*) FROM acknowledgements").fetchone() == (0,))
            try:
                journal.request(db, "bb", "bb", 1, tokens)
            except ValueError as exc:
                require(str(exc) == "missing-previous-ack")
            else:
                raise ValueError("Custodian advanced without a receipt")
        result = dict(originals=1, exact_readback=True, retry_idempotent=True,
                    wrong_document_refused=True, wrong_kind_refused=True, premature_next_refused=True,
                    acknowledged=0, changed_members=len(json.loads(original)["files"]))
        if replay is not None:
            from qualify_witness_pair import pair
            result.update(pair(journal, tokens, original, idle, ticket, transmit, replay))
        return result


if __name__ == "__main__":
    import base64

    os.umask(0o077)
    try:
        packet = json.load(sys.stdin)
        print(json.dumps(qualify(*map(Path, sys.argv[1:]), set(packet["tokens"]),
                                 *(base64.b64decode(x, validate=True) for x in packet["originals"]),
                                 replay=packet.get("replay"))))
    except Exception as exc:
        sys.exit("Witness rehearsal stopped (" + type(exc).__name__ + ")")
