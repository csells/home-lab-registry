"""Compare BB event identities, ordering and payloads between SQLite and readable archives."""
import hashlib
import json


class Ledger:
    def __init__(self, previous=None):
        self.previous = previous
        self.continuous = not previous or previous["events"] == 0
        self.digest = hashlib.sha256()
        self.count = 0

    def add(self, identity, seq, kind, data):
        raw = json.dumps([identity, seq, kind, data], ensure_ascii=False,
                         sort_keys=True, separators=(",", ":")).encode()
        self.digest.update(len(raw).to_bytes(8, "big"))
        self.digest.update(raw)
        self.count += 1
        if self.previous and self.previous["events"] == self.count:
            self.continuous = self.receipt() == self.previous

    def receipt(self):
        return {"events": self.count, "sha256": self.digest.hexdigest()}


def read_events(path):
    """Stream a JSON array, including timelines emitted by older BB readers."""
    decoder = json.JSONDecoder()
    with path.open(encoding="utf-8") as stream:
        buffer = ""
        eof = False

        def fill(size=65536):
            nonlocal buffer, eof
            block = stream.read(size)
            buffer += block
            eof = not block

        def next_token():
            nonlocal buffer
            while True:
                buffer = buffer.lstrip()
                if buffer or eof:
                    return buffer[:1]
                fill()

        if next_token() != "[":
            raise ValueError("Missing BB event array")
        buffer = buffer[1:]
        if next_token() != "]":
            while True:
                if next_token() != "{":
                    raise ValueError("Expected a BB event object")
                while True:
                    try:
                        value, length = decoder.raw_decode(buffer)
                        break
                    except json.JSONDecodeError:
                        if eof:
                            raise
                        fill(max(65536, len(buffer)))
                yield value
                buffer = buffer[length:]
                token = next_token()
                if token == "]":
                    break
                if token != ",":
                    raise ValueError("Invalid BB event separator")
                buffer = buffer[1:]
        buffer = buffer[1:]
        if next_token():
            raise ValueError("Trailing BB event data")


def verify(path, thread, expected):
    ledger = Ledger()
    for event in read_events(path):
        if event["threadId"] != thread:
            raise ValueError("BB event belongs to another thread")
        ledger.add(event["id"], event["seq"], event["type"], event["data"])
    if ledger.receipt() != expected:
        raise ValueError("BB timeline differs from the source event ledger")
