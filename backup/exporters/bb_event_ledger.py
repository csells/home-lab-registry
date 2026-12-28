"""Compare BB event identities, ordering and payloads between SQLite and readable archives."""
import hashlib
import json


# BB prunes these itself once a later event settles or replaces them.
REPLACED = {"provider/rateLimits/updated", "thread/tokenUsage/updated", "thread/contextWindowUsage/updated",
            "turn/diff/updated", "item/backgroundTask/progress"}
TRIMMED = {"commandExecution", "delegation", "fileChange", "fileRead", "imageGeneration", "imageView",
           "toolCall", "webFetch", "webSearch"}


def transient(kind):
    return kind in REPLACED or kind.casefold().endswith("delta")


def lasting(kind, data):
    """BB trims diffs, environment values and stored tool output in place.
    For those events only the presence and order can be compared."""
    if kind == "provider.env-resolved":
        return None
    if kind.startswith("item/"):
        item = data.get("item") if isinstance(data, dict) else None
        if kind == "item/started" or not isinstance(item, dict) or item.get("type") in TRIMMED:
            return None
    return data


def encoded(*fields):
    return json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


class Ledger:
    """Every archived event is verified. Only lasting ones have to stay in BB."""

    def __init__(self, previous=None):
        self.previous = (previous or {}).get("durable")
        self.continuous = not self.previous or self.previous["events"] == 0
        self.digest, self.durable = hashlib.sha256(), hashlib.sha256()
        self.count = self.kept = 0

    def add(self, identity, seq, kind, data):
        raw = encoded(identity, seq, kind, data)
        self.digest.update(len(raw).to_bytes(8, "big"))
        self.digest.update(raw)
        self.count += 1
        if transient(kind):
            return
        kept = lasting(kind, data)
        if kept is not data:
            raw = encoded(identity, seq, kind, kept)
        self.durable.update(len(raw).to_bytes(8, "big") + raw)
        self.kept += 1
        if self.previous and self.previous["events"] == self.kept:
            self.continuous = self.receipt()["durable"] == self.previous

    def receipt(self):
        return {"events": self.count, "sha256": self.digest.hexdigest(),
                "durable": {"events": self.kept, "sha256": self.durable.hexdigest()}}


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
    observed = ledger.receipt()
    if {"events", "sha256"} - set(expected) or any(observed.get(key) != value for key, value in expected.items()):
        raise ValueError("BB timeline differs from the source event ledger")
