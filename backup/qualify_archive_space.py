"""Read-only staging measurement. Report counts and byte totals, never archive paths."""
import argparse
from collections import Counter
from contextlib import closing
import ctypes as c
import fcntl
import hashlib
import json
from pathlib import Path
import re
import sqlite3

BLOCK = 128 * 1024
SECTOR = 4096


class Blocks:
    """Model independent level-1 zstd blocks and hypothetical exact block reuse."""

    def __init__(self):
        self.seen = set()
        self.encoded = c.create_string_buffer(BLOCK * 2)
        self.decoded = c.create_string_buffer(BLOCK)
        self.lib = c.CDLL("libzstd.so.1")
        buffer_args = [c.c_void_p, c.c_size_t, c.c_void_p, c.c_size_t]
        self.lib.ZSTD_compress.argtypes = buffer_args + [c.c_int]
        self.lib.ZSTD_decompress.argtypes = buffer_args
        self.lib.ZSTD_compress.restype = self.lib.ZSTD_decompress.restype = c.c_size_t

    def measure(self, paths, *, pinned=False):
        totals = Counter()
        for path in paths:
            if not path.is_file() or path.is_symlink():
                raise ValueError("Unexpected non-file")
            totals.update(files=1, allocated=path.stat().st_blocks * 512)
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                while data := stream.read(BLOCK):
                    digest.update(data)
                    size = len(data)
                    n = self.lib.ZSTD_compress(self.encoded, len(self.encoded), data, size, 1)
                    if n > len(self.encoded):
                        raise ValueError("Compression failed")
                    decoded = self.lib.ZSTD_decompress(self.decoded, BLOCK, self.encoded, n)
                    if decoded != size or self.decoded[:size] != data:
                        raise ValueError("Block round trip failed")
                    stored = ((min(size, n) + SECTOR - 1) // SECTOR) * SECTOR
                    pin = hashlib.sha256(data).digest()
                    totals.update(raw=size, zstd=stored, unique_zstd=0 if pin in self.seen else stored)
                    self.seen.add(pin)
            if pinned and digest.hexdigest() != path.name:
                raise ValueError("Content digest mismatch")
        return totals


def qualify(config):
    work = Path(config["work"]).resolve(strict=True)
    library = Path(config["library"]).resolve(strict=True)
    with (work / "locations.lock").open("r") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        capture = json.loads((work / "local-capture.json").read_bytes())["capture"]
        if (work / "pending").exists() or json.loads((work / "local-index.json").read_bytes())["capture"] != capture:
            raise ValueError("Require a complete indexed capture")
        with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
            selected = {p for p, in db.execute("SELECT DISTINCT hash FROM search_files")}
            versions = {p for p, in db.execute("SELECT DISTINCT hash FROM files")}
        heads = {}
        with (library / "current/manifest.jsonl").open() as stream:
            for line in stream:
                row = json.loads(line)
                heads.setdefault(row["path"], row["hash"])
        current = set(heads.values())
        objects = {p.name: p for p in (library / "objects").iterdir()
                   if re.fullmatch(r"[0-9a-f]{64}", p.name)}
        if not (selected | current) <= versions <= objects.keys():
            raise ValueError("Incomplete object set")
        blocks = Blocks()
        seen = set()

        def distinct(paths):
            for path in paths:
                st = path.stat()
                identity = st.st_dev, st.st_ino
                if identity not in seen:
                    seen.add(identity)
                    yield path

        def report(label, paths, pinned=False):
            result = blocks.measure(distinct(paths), pinned=pinned)
            print(json.dumps(dict(group=label, **result)), flush=True)

        for label, keys in (("search", selected), ("other_heads", current - selected),
                            ("history", versions - current - selected), ("extra_objects", objects.keys() - versions)):
            report(label, (objects[k] for k in sorted(keys)), pinned=True)
        raw = sorted(p for p in (work / "mount").rglob("*") if p.is_file())
        report("sqlite", (p for p in raw if p.suffix in (".sqlite", ".sqlite-wal")))
        report("other_inputs", raw)
        # Keep index estimates independent of the archive's block set.
        blocks = Blocks()
        report("index", sorted((work / "config/xapiandb").iterdir()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    qualify(json.loads(parser.parse_args().config.read_bytes()))
