"""One private, authenticated full-duplex channel per enrolled source."""
from contextlib import contextmanager
import sys

BLOCK = 1024 * 1024


def send(out, data):
    out.write(len(data).to_bytes(8, "big"))
    out.write(data)
    out.flush()


def receive(stream, limit):
    header = stream.read(8)
    if len(header) != 8:
        raise EOFError("Incomplete exporter handoff")
    size = int.from_bytes(header, "big")
    if size > limit:
        raise ValueError("Oversized frame")
    data = stream.read(size)
    if len(data) != size:
        raise EOFError("Interrupted export")
    return data


class Reader:
    def __init__(self, stream):
        self.stream = stream
        self.total = self.last_data = 0
        self.buffer = b""
        self.done = False

    def read(self, size):
        if not self.buffer and not self.done:
            self.buffer = receive(self.stream, BLOCK)
            self.done = not self.buffer
        block, self.buffer = self.buffer[:size], self.buffer[size:]
        if data := block.rstrip(b"\0"):
            self.last_data = self.total + len(data)
        self.total += len(block)
        return block


@contextmanager
def upload(argv, incoming, request, reserve, name):
    send(sys.stdout.buffer, request)
    reader = Reader(sys.stdin.buffer)
    yield reader
    while reader.read(BLOCK):
        pass
    if reader.stream.read(1):
        raise ValueError("Trailing exporter data")
