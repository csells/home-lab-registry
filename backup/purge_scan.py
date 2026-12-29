"""Private, disposable scan index. Only immutable inputs and hashed identifiers belong here."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import tempfile
import zlib


def pin(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def publish(path, value):
    """An acknowledged queue entry must survive a controller restart."""
    publish_text(path, json.dumps(value, sort_keys=True))


def publish_text(path, text):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as out:
        out.write(text)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Probe:
    """Record every membership decision. Reuse only if every answer stays identical."""

    # Legacy snapshots can contain millions of distinct event IDs. Once the
    # index gets this large, reuse the verdict only for the exact same policy.
    MAX_QUERIES = 65536

    def __init__(self, tokens):
        self.tokens = tokens
        self.queries = set()
        self.opaque = False

    def __contains__(self, token):
        if not self.opaque:
            self.queries.add(token)
            if len(self.queries) >= self.MAX_QUERIES:
                self.opaque = True
                self.queries.clear()
        return token in self.tokens

    def __iter__(self):
        # A shared database can compute a transitive closure over the entire policy.
        self.opaque = True
        return iter(self.tokens)

    def __bool__(self):
        return bool(self.tokens)


class Index:
    def __init__(self, config):
        # Bump the version for changes to any ownership predicate or archive layout.
        namespace = pin([2, config["repository_id"], config["capture_root"]])
        self.root = Path(config["purge_policy"]).parent / "history-index" / namespace
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.hits = self.scanned = 0

    @contextmanager
    def lookup(self, identity, tokens):
        """Yield (cached verdict, probe, record). A failed or partial read is never published."""
        if not tokens:
            raise ValueError("Missing exclusions")
        path = self.root / pin(identity)
        try:
            raw = zlib.decompress(path.read_bytes())
            if hashlib.sha256(path.name.encode() + raw[32:]).digest() != raw[:32]:
                raise ValueError("Invalid scan record")
            record = json.loads(raw[32:])
        except (FileNotFoundError, zlib.error, ValueError):
            record = None
        if record is not None:
            if (record["policy"] == pin(sorted(tokens)) if record["policy"] else
                    tokens.intersection(record["queries"]) == set(record["matches"])):
                self.hits += 1
                yield record["result"], None, None
                return
        probe = Probe(tokens)
        result = []
        yield None, probe, result.append
        if not result:
            return
        verdict, = result
        self.store(path, probe, verdict)

    def checkpoint(self, snapshot, rows):
        """Index the verified locator during normal backup, before any case exists."""
        from thread_purge import exclusion_tokens

        probe = Probe(set())
        for row in rows:
            probe.queries.update(exclusion_tokens(*row))
        self.store(self.root / pin(["checkpoint", snapshot]), probe, False)

    def store(self, path, probe, verdict):
        tokens = probe.tokens
        data = json.dumps(dict(policy=pin(sorted(tokens)) if probe.opaque else None,
                               queries=[] if probe.opaque else sorted(probe.queries),
                               matches=[] if probe.opaque else sorted(tokens & probe.queries),
                               result=verdict)).encode()
        with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as out:
            out.write(zlib.compress(hashlib.sha256(path.name.encode() + data).digest() + data, level=1))
        os.replace(out.name, path)
        self.scanned += 1
