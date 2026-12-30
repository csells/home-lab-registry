"""Transport only changed map entries against a collector-supplied checkpoint."""
import hashlib
import json
import os
import re
import shutil
import tempfile

if __package__:
    from . import session_files
else:
    import session_files


MAPS = ("revisions", "codex_fingerprints", "codex_rollouts", "member_generations", "goose_stores")


def log_names(previous):
    return sorted(k for k in previous["revisions"] if k.endswith(".jsonl"))


def offer_logs(previous, objects):
    """Send lengths in deterministic checkpoint order without repeating file names."""
    sizes = []
    for name in log_names(previous):
        pin = previous["revisions"][name]
        if not re.fullmatch("[a-f0-9]{64}", pin):
            raise ValueError("Invalid log checkpoint")
        obj = objects / pin
        sizes.append(obj.stat().st_size if obj.is_file() and not obj.is_symlink() else 0)
    return sizes


def log_bases(previous):
    if "accept_log_prefix" not in previous:
        return {}
    return dict(zip(log_names(previous), previous["accept_log_prefix"], strict=True))


def append_offsets(root, manifest, previous):
    """Only omit a prefix that exactly reproduces the prior object."""
    bases = log_bases(previous)
    offsets = {}
    for item in manifest["files"]:
        name = item["path"]
        size = bases.get(name, 0)
        if type(size) is not int or not 0 < size < item["bytes"]:
            continue
        digest = hashlib.sha256()
        with (root / session_files.relative_path(name)).open("rb") as src:
            left = size
            while left:
                block = src.read(min(left, 1024**2))
                if not block:
                    raise ValueError("Short log")
                digest.update(block)
                left -= len(block)
        if digest.hexdigest() == previous["revisions"][name]:
            offsets[name] = size
    return offsets


def restore_logs(root, manifest, previous, objects, offsets, reserve):
    """Reassemble in scratch. Normal payload verification still checks the entire result."""
    if __package__:
        from . import session_copy
    else:
        import session_copy
    if not isinstance(offsets, dict):
        raise ValueError("Invalid log append proof")
    bases = log_bases(previous)
    sizes = {item["path"]: item["bytes"] for item in manifest["files"]}
    for name, offset in offsets.items():
        if (type(offset) is not int or offset <= 0 or bases.get(name) != offset
                or sizes.get(name, 0) <= offset or objects is None):
            raise ValueError("Unrequested log append")
        tail = root / session_files.relative_path(name)
        pin = previous["revisions"][name]
        obj = objects / pin
        if (not tail.is_file() or tail.resolve(strict=True) != tail or not obj.is_file()
                or obj.resolve(strict=True) != obj or obj.stat().st_size != offset
                or tail.stat().st_size != sizes[name] - offset):
            raise ValueError("Invalid log append length or location")
        session_files.require_space(root, reserve, sizes[name])
        with tempfile.NamedTemporaryFile(dir=root) as tmp:
            digest = hashlib.sha256()
            with obj.open("rb") as src:
                cloned = session_copy.clone(src, tmp)
                while block := src.read(1024**2):
                    digest.update(block)
                    if not cloned:
                        tmp.write(block)
            if digest.hexdigest() != pin:
                raise ValueError("Different log append base")
            if cloned:
                tmp.seek(offset)
            with tail.open("rb") as src:
                shutil.copyfileobj(src, tmp, 1024**2)
            tmp.flush()
            tail.unlink()
            os.link(tmp.name, tail)
    return sum(offsets.values())


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def section(data, key):
    return data if key == "revisions" else data.get("coverage", {})


def encode(manifest, previous):
    result = dict(manifest, coverage=dict(manifest["coverage"]))
    remove = {}
    for key in MAPS:
        fields = section(result, key)
        if key in fields:
            prior = section(previous, key).get(key, {})
            remove[key] = sorted(prior.keys() - fields[key].keys())
            fields[key] = {k: v for k, v in fields[key].items() if prior.get(k) != v}
    result["session_delta"] = dict(base=digest(previous), result=digest(manifest), removed=remove)
    return result


def decode(data, previous):
    proof = data.pop("session_delta")
    if digest(previous) != proof["base"]:
        raise ValueError("Different session delta checkpoint")
    for key, removed in proof["removed"].items():
        if key not in MAPS:
            raise ValueError("Invalid session delta field")
        fields = section(data, key)
        prior = section(previous, key).get(key, {}).copy()
        for name in removed:
            del prior[name]
        fields[key] = prior | fields[key]
    if digest(data) != proof["result"]:
        raise ValueError("Session delta reconstruction failed")
    return data
