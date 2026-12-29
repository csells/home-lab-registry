"""Bind a rewritten capture to the receipt the search library already applied."""
import json
import re


def receipt(staging, snapshot):
    if not re.fullmatch("[0-9a-f]{64}", snapshot):
        raise ValueError("Invalid committed snapshot")
    path = staging / ("purge-delivery-" + snapshot)
    if not path.exists():
        return None
    proof = json.loads(path.read_bytes())
    if (proof["replacement"] != snapshot or proof["original"] == snapshot or
            not all(re.fullmatch("[0-9a-f]{64}", proof[k]) for k in ("original", "marker"))):
        raise ValueError("Invalid purge receipt")
    return proof
