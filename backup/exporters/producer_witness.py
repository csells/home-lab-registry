"""Private local handoff of the exact session manifest before wire encoding.

Only use an inherited, dedicated Unix socket pair from a trusted launcher.
The custodian owns authorization and storage. Never carry the original on
the ordinary delivery channel or accept the receiver as its own witness.
"""
import hashlib
import json
import socket

LIMIT = 32 << 20
KINDS = {"bb": b"B", "native": b"N"}


def require(value):
    if not value:
        raise ValueError("Original session manifest was not witnessed")


def exact(sock, size):
    data = bytearray()
    while len(data) < size:
        block = sock.recv(min(65536, size - len(data)))
        require(block)
        data.extend(block)
    return bytes(data)


def private(sock):
    require(sock.family == socket.AF_UNIX and sock.type == socket.SOCK_STREAM)
    require(not sock.getsockname() and not sock.getpeername())
    sock.settimeout(60)


def offer(fd, kind, raw):
    """Stop before sending a tar if custody is unavailable or refused."""
    require(fd > 2 and kind in KINDS and 0 < len(raw) <= LIMIT)
    with socket.socket(fileno=fd) as sock:
        private(sock)
        pin = hashlib.sha256(raw).digest()
        sock.sendall(KINDS[kind] + len(raw).to_bytes(4, "big") + pin)
        require(exact(sock, 33) == b"+" + pin)
        sock.sendall(raw)
        sock.shutdown(socket.SHUT_WR)
        require(exact(sock, 33) == b"=" + pin and not sock.recv(1))


def accept(sock, kind, authorized_digest, commit):
    """One independent declaration per socket. Never trust a producer-supplied pin.

    commit must screen against current exclusions, verify the binding, policy,
    sequence and predecessor, and return the original digest only after durable
    commit. The transport acknowledgment does not certify downstream delivery.
    """
    with sock:
        private(sock)
        require(kind in KINDS)
        header = exact(sock, 37)
        size = int.from_bytes(header[1:5], "big")
        pin = header[5:]
        require(header[:1] == KINDS[kind] and 0 < size <= LIMIT and pin.hex() == authorized_digest)
        sock.sendall(b"+" + pin)
        raw = exact(sock, size)
        require(not sock.recv(1) and hashlib.sha256(raw).digest() == pin)
        doc = json.loads(raw)
        field = "session_export" if kind == "bb" else "session_members"
        require(doc["schema"] == 1 and doc["coverage"].get(field) is True)
        require(not {"session_delta", "bb_suffixes", "bb_splices", "event_blocks"} & doc.keys())
        require(commit(raw) == authorized_digest)
        sock.sendall(b"=" + pin)


def declaration(journal, request):
    from evidence_checks import external

    kind, sequence = request["kind"], request["seq"]
    require(kind in KINDS and type(sequence) is int and sequence >= 0)
    proof = external(journal.proofs / (kind + "-" + str(sequence)))
    require(proof == dict(name=kind, seq=sequence, anchor=journal.anchor,
                          previous=request["previous"], policy=request["policy"],
                          binding=request["binding"], original=proof["original"]))
    require(len(proof["original"]) == 64 and bytes.fromhex(proof["original"]).hex() == proof["original"])
    return proof["original"]


def journal_original(sock, journal, request, tokens):
    """Commit a preauthorized original through the independent R3 custodian.

    Run in the custodian process only. A ticket is not a receipt. Publication
    or idle acknowledgment still requires a separate journal confirmation.
    """
    from policy_witness import continuous

    kind, sequence = request["kind"], request["seq"]
    require(kind in KINDS and type(sequence) is int and sequence >= 0)
    ticket = None

    def check_request(db):
        require(journal.request(db, kind, kind, sequence, tokens) == request)

    def commit(raw):
        nonlocal ticket
        with journal.locked() as db:
            check_request(db)
            ticket = journal.prepare(db, kind, kind, sequence, raw, tokens)
        journal.guard()
        return ticket["raw"]

    with sock, continuous(journal.authority, cut=journal.anchor):
        with journal.locked() as db:
            check_request(db)
        accept(sock, kind, declaration(journal, request), commit)
    return ticket
