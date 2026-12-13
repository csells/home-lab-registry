"""Content-addressed recovery of the local library and its original receipts."""
from contextlib import closing
import json
import os
import sqlite3

from archive_index import HEX
from browse import absolute
from index_archive_receipts import checked, component
from local_archive import file_under
from prompt_history import location

MAP = "archive-map.json"
PREFIX = "payload/"


def plan(work, library):
    """Walk trusted locator rows and verified manifests, never arbitrary work files."""
    objects, raw, sources = set(), {}, {}
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        for pin, member in db.execute("SELECT hash,member FROM files"):
            objects.add(pin)
            if projection := location(member):
                objects.add(projection["source_pin"])
        receipts = dict(db.execute("SELECT snapshot,manifest FROM attestations WHERE proof='local'"))
    for pin in sorted(objects):
        if not HEX.fullmatch(pin):
            raise ValueError("Invalid archive object")
        sources[pin] = file_under(library / "objects", "/" + pin)

    def include(name, pin):
        if not HEX.fullmatch(pin) or name in raw:
            raise ValueError("Invalid or repeated capture member")
        path = file_under(work / "mount", "/" + name)
        raw[name] = pin
        sources.setdefault(pin, path)
        return path

    head = key = json.loads((work / "local-capture.json").read_bytes())["capture"]
    while key:
        if not HEX.fullmatch(key) or receipts.pop(key, None) != key:
            raise ValueError("Invalid capture chain")
        root = key + "/capture/"
        receipt = checked(include(root + "capture.json", key).read_bytes(), key)
        for source, entry in receipt["sources"].items():
            folder = root + component(source) + "/"
            manifest = include(folder + "manifest.json", entry["sha256"])
            for item in checked(manifest.read_bytes(), entry["sha256"])["files"]:
                path = include(folder + item["path"], item["sha256"])
                if path.stat().st_size != item["bytes"]:
                    raise ValueError("Capture input size mismatch")
        key = receipt.get("parent")
    if receipts:
        raise ValueError("Incomplete capture chain")
    if not objects or not raw:
        raise ValueError("Expected a populated archive with local captures")
    return dict(schema=1, capture=head, objects=sorted(objects), raw=raw), sources


def validate(mapping, digests):
    """A raw member may have no session mapping. It still needs its bytes."""
    head = mapping["capture"]
    raw = mapping["raw"]
    objects = set(mapping["objects"])
    if (mapping["schema"] != 1 or not objects or not HEX.fullmatch(head)
            or raw.get(head + "/capture/capture.json") != head):
        raise ValueError("Invalid archive recovery map")
    for name in raw:
        key, _, rest = absolute("/" + name)[1:].partition("/")
        if not HEX.fullmatch(key) or not rest.startswith("capture/"):
            raise ValueError("Invalid raw archive path")
    expected = objects.union(raw.values())
    if any(not HEX.fullmatch(pin) for pin in expected) or digests != {pin: pin for pin in expected}:
        raise ValueError("Recovery payload differs from its content digests")


def materialize(mapping, sources, mount, objects):
    """Link verified content into fresh private directories on the same filesystem."""
    mount.mkdir()
    objects.mkdir()
    for pin in mapping["objects"]:
        os.link(sources[pin], objects / pin)
    for name, pin in mapping["raw"].items():
        target = mount / name
        target.parent.mkdir(parents=True, exist_ok=True)
        os.link(sources[pin], target)
