#!/usr/bin/env python3
"""Recoll input filter: index what a session says, not how its file is encoded.

Native files stay untouched. Every field name and value is indexed once per file,
including identifiers, numbers and times. Only encoded images and ciphertext are
left out, recognized by content and never by field name.
"""
from hashlib import blake2b
import json
from pathlib import Path
import re
import sys

PAGE = 1_000_000  # Characters. Matches the page size Recoll used for native text.
WINDOW = 1 << 20
# Indexed after the last word of every file. Recoll lists a file it could not
# read, so only this term proves that its text reached the index.
COMPLETE = "archivesearchabletext1complete"
RUN = re.compile(r"(?:data:[\w.+/-]+;base64,)?[A-Za-z0-9+/=_-]{200,}")
ESCAPE = re.compile(r"\\[nrt](?=\w)")
ELEMENT = json.JSONDecoder()


def array(stream):
    """Decode a top-level JSON array one element at a time."""
    text, at, size, ended = "", 0, WINDOW, False
    while True:
        while at < len(text) and text[at] in " \t\r\n,":
            at += 1
        if at < len(text):
            if text[at] == "]" and not text[at + 1:].strip() and not stream.read(1):
                return
            try:
                value, end = ELEMENT.raw_decode(text, at)
                # A number cut by the window also decodes. Accept it once more follows.
                if end < len(text) or ended:
                    yield value
                    at, size = end, WINDOW
                    continue
            except json.JSONDecodeError:
                pass
        if ended:
            raise ValueError("Unfinished JSON array")
        more = stream.read(size)
        size *= 2
        ended = not more
        text, at = text[at:] + more, 0


def records(path):
    with open(path, "rb") as stream:
        head = stream.read(8192)
        if b"\0" in head or head.startswith(b"%PDF"):
            return  # An image or another binary attachment.
    with open(path, encoding="utf-8", errors="replace") as stream:
        head = stream.read(WINDOW).lstrip()
        stream.seek(0)
        if path.lower().endswith(".json"):
            if head.startswith("["):
                while stream.read(1) != "[":
                    pass
                yield from array(stream)
            else:
                yield json.load(stream)
        elif path.lower().endswith((".jsonl", ".ndjson")):
            for line in stream:
                try:
                    yield json.loads(line)
                except ValueError:
                    yield line  # A torn or foreign line is still evidence.
        else:
            yield from stream


def encoded(run):
    """Tell images and ciphertext from long readable runs, such as paths and rules."""
    if run.startswith("data:") or len(run) >= 4096:
        return True
    # Random base64 switches between cases and digits at about 6 of 10 characters.
    kinds = ["A" if c.isupper() else "a" if c.islower() else "0" if c.isdigit() else "" for c in run]
    changes = sum(a != b for a, b in zip(kinds, kinds[1:]))
    return {"A", "a", "0"} <= set(kinds) and changes * 2 > len(run)


def readable(text):
    return RUN.sub(lambda m: " " if encoded(m[0]) else m[0], text) if len(text) >= 200 else text


def fields(value):
    """Visit every name and value in recorded order without recursion limits."""
    stack = [("", value)]
    while stack:
        key, value = stack.pop()
        if isinstance(value, str) and value.lstrip()[:1] in ("{", "["):
            # Tool arguments are often JSON inside a string.
            try:
                value = json.loads(value)
            except (ValueError, RecursionError):
                pass
        if isinstance(value, dict):
            yield key, None
            stack.extend(reversed(value.items()))
        elif isinstance(value, list):
            yield key, None
            stack.extend((key, item) for item in reversed(value))
        else:
            yield key, value if isinstance(value, str) else json.dumps(value)


def pieces(path):
    for record in records(path):
        for key, value in fields(record):
            if value is None:
                yield key
                continue
            if len(value) < 32:
                value = f"{key} {value}"  # A phrase can match "exit_code 1".
            else:
                yield key
                value = readable(value)
            yield value
            if ESCAPE.search(value):
                # Printed escapes hide the first word of each line. Keep both readings.
                yield ESCAPE.sub(" ", value)


def texts(path):
    seen = set()
    try:
        for piece in pieces(path):
            digest = blake2b(piece.encode("utf-8", "replace"), digest_size=8).digest()
            if digest not in seen:
                seen.add(digest)
                if piece and not piece.isspace():
                    yield piece
    except (ValueError, RecursionError):
        # Never lose a file to an unknown layout. Index it as plain text instead.
        with open(path, encoding="utf-8", errors="replace") as stream:
            for line in stream:
                yield readable(line)


def pages(path):
    page, size = [], 0
    for value in texts(path):
        start = 0
        while start < len(value):
            end = start + PAGE
            if end < len(value):
                # Split an oversized value between words.
                end = max(value.rfind("\n", start, end), value.rfind(" ", start, end)) + 1 or end
                end = end if end > start else start + PAGE
            part = value[start:end]
            if size and size + len(part) > PAGE:
                yield "\n".join(page)
                page, size = [], 0
            page.append(part)
            size += len(part)
            start = end
    yield "\n".join(page)  # An empty session still needs an indexed location.


def serve(filters="/usr/share/recoll/filters"):
    sys.path.insert(0, filters)
    import rclexecm

    class Session:
        def openfile(self, params):
            self.pages = enumerate(pages(params["filename"].decode()), 1)
            self.page = next(self.pages)
            return True

        def getnext(self, params):
            number, text = self.page
            self.page = next(self.pages, None)
            if not self.page:
                text += "\n" + COMPLETE
            protocol.setmimetype("text/plain")
            return (True, text.encode("utf-8", "replace"), str(number).encode(),
                    rclexecm.RclExecM.noteof if self.page else rclexecm.RclExecM.eofnext)

        def getipath(self, params):
            self.openfile(params)
            wanted = int(params["ipath"])
            while self.page and self.page[0] != wanted:
                self.page = next(self.pages, None)
            return self.getnext(params) if self.page else (False, b"", b"", rclexecm.RclExecM.eofnow)

    protocol = rclexecm.RclExecM()
    protocol.mainloop(Session())


def settings(current):
    """Recoll drops words over 40 characters by default. Keep whole digests."""
    return re.sub(rb"(?im)^\s*maxtermlength\s*=.*\n?", b"", current).rstrip() + b"\nmaxtermlength = 80\n"


def configure(scratch, current):
    """Bind this release's filter, whatever the installed query configuration names."""
    command = f"execm {sys.executable} {Path(__file__).resolve()}"
    (scratch / "mimeconf").write_text(f"[index]\ntext/plain = {command}\napplication/json = {command}\n")
    (scratch / "recoll.conf").write_bytes(settings(current))


if __name__ == "__main__":
    serve()
