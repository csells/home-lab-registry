"""Transport only changed map entries against a collector-supplied checkpoint."""
import hashlib
import json


MAPS = ("revisions", "codex_fingerprints", "codex_rollouts")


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
