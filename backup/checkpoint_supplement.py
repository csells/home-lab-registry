"""Locate older revisions in one newer daily increment, before any remote read.

The controller tests only declared, screened standalone exports. A local
match is a hint until the same complete source is rehashed from the encrypted
repository. Never return names, payloads, or a claim of original delivery.
"""
from collections import defaultdict
import hashlib
import io

import checkpoint_batches as batches
import checkpoint_codex as codex
from checkpoint_prefixes import MAX_THREAD, project
from checkpoint_proofs import digest, policy_digest, read
from checkpoint_refresh import confirm
from drive_inventory import pin, require


def plan(folder, package, metadata, outstanding):
    capture = package["capture"]
    require(metadata["policy"] == package["policy"] and metadata["snapshot"] == capture["snapshot"])
    observed, by_member = set(), defaultdict(dict)
    for name in ("published", "direct1015"):
        with (folder / name).open("rb") as stream:
            head, rows = read(stream)
        require(head["policy"] == package["policy"])
        observed.update(rows)
        for _, key, h, n, _ in rows:
            if h in outstanding:
                require(outstanding[h] == n)
                by_member[key][h] = n
    mapping = batches.decode((folder / "codexScope2").read_bytes())
    indexes, spans = codex.targets(mapping, observed, outstanding)
    with (folder / "codexReadback").open("rb") as stream:
        checked = {row["source"] for row in map(batches.decode, stream) if "source" in row}
    with (folder / "freshPlans").open("rb") as stream:
        for batch in batches.decode(stream.read()):
            _, group = batches.validate(batch)
            checked.update(h for h, _ in group.values())
    choices = {}
    for key, h, length, aliases, index, stream in metadata["rows"]:
        require(capture["members"][pin(key)] == pin(h) and capture["files"][h] == length)
        require(type(length) is int and type(index) is bool and not (index and stream))
        if h in checked or not length:
            continue
        if index:
            targets = indexes
            kind = "index"
        elif stream in spans:
            targets = {p: row for p, row in spans[stream].items() if row[-1] <= length}
            kind = "span"
        else:
            targets = {p: n for alias in aliases for p, n in by_member[pin(alias)].items()
                       if 0 < n <= length or (length <= MAX_THREAD and n == length + 55)}
            kind = "prefix"
        if targets:
            require(key not in choices)
            choices[key] = dict(source=h, length=length, kind=kind, stream=stream, targets=targets)
    return dict(snapshot=metadata["snapshot"], policy=metadata["policy"], choices=choices)


def added_prefixes(review, evidence, package, metadata, guard):
    """Find whole-session prefix candidates outside the earlier comparison.

    A member alias is only a hint. Bind each target to the admitted owner
    and require that owner again when opening the encrypted source.
    """
    from exporters import purge_filter

    guard()
    capture = package["capture"]
    sid = pin(capture["snapshot"])
    require(hashlib.sha256(batches.canonical(package)).hexdigest() == evidence["refresh_digest"])
    require(review.files_only and review.policy == evidence["policy"] == package["policy"] == metadata["policy"])
    require(metadata["snapshot"] == sid and capture["stamp"] == evidence["stamp"])
    require(capture["files"] == evidence["declarations"][sid])
    require(evidence["baseline"].items() <= review.sizes.items())
    missing = review.sizes.keys() - evidence["baseline"].keys()
    for table in evidence["declarations"].values():
        missing.difference_update(table)
    by_member = defaultdict(dict)
    for i, (_, member, _, h, n, original, owner, _) in enumerate(review.observations):
        if i % 2048 == 0:
            guard()
        if original is not None or h not in missing or not n:
            continue
        require(review.sizes[h] == n)
        tag = purge_filter.session_token(*owner.split(":", 1))
        require(by_member[digest(member)].setdefault(h, (n, tag)) == (n, tag))
    choices, seen = {}, set()
    for key, h, length, aliases, index, stream in metadata["rows"]:
        require(pin(key) not in seen and capture["members"][key] == pin(h) and capture["files"][h] == length)
        seen.add(key)
        if index or stream or not length:
            continue
        # Do not apply whole-file logic to an aggregate or guess offsets.
        matches = {target: row for alias in aliases for target, row in by_member[pin(alias)].items()
                   if row[0] <= length or (length <= MAX_THREAD and row[0] == length + 55)}
        if matches:
            owners = {owner for _, owner in matches.values()}
            require(len(owners) == 1)
            choices[key] = dict(source=h, length=length, kind="prefix", stream=None,
                                owner=owners.pop(), targets={t: n for t, (n, _) in matches.items()})
    guard()
    return dict(snapshot=sid, policy=review.policy, choices=choices)


def inspect_member(file, rel, identity, choice, tokens, guard):
    """A span must match its exact owner and offsets, including the end."""
    from exporters import purge_filter
    h, n = pin(choice["source"]), choice["length"]
    targets = choice["targets"]
    require(targets and type(n) is int and n > 0)
    require(all(purge_filter.source_token(pin(t)) not in tokens for t in targets))
    guard()
    if choice["kind"] == "prefix":
        if "owner" in choice:
            require(identity and purge_filter.session_token(*identity[:2]) == pin(choice["owner"])
                    and choice["owner"] not in tokens)
        return project(file, rel.name, h, n, targets, guard)
    if choice["kind"] == "index":
        require(str(rel) == ".codex/session_index.jsonl" and n <= 16 << 20)
        raw = file.read(n + 1)
        require(len(raw) == n and hashlib.sha256(raw).hexdigest() == h)
        return {t: "index" for t, size, owner in codex.parts(raw, tokens)
                if targets.get(t) == [size, owner]}
    require(choice["kind"] == "span" and identity and identity[0] == "codex"
            and identity[3] == "rollout.jsonl" and digest(str(rel)) == pin(choice["stream"]))
    pieces = {}
    for t, (size, owner, start, end) in targets.items():
        require(owner == digest(identity[1]) and 0 <= start < end <= n and end - start == size)
        pieces[t] = hashlib.sha256()
    whole = hashlib.sha256()
    offset = 0
    while block := file.read(1 << 20):
        guard()
        whole.update(block)
        limit = offset + len(block)
        require(limit <= n)
        for t, part in pieces.items():
            _, _, start, end = targets[t]
            if start < limit and end > offset:
                part.update(memoryview(block)[max(start - offset, 0):end - offset])
        offset = limit
    require(offset == n and whole.hexdigest() == h)
    return {t: "span" for t, part in pieces.items() if part.hexdigest() == t}


def screen(request, policy, candidates, guard):
    """Controller-local pass. Caller binds candidates to signed capture manifests."""
    from exporters import purge_filter
    initial = policy.read_bytes()
    tokens = set(map(pin, batches.decode(initial)))
    require(tokens and policy_digest(tokens) == pin(request["policy"]))
    pending = dict(request["choices"])
    results = {}

    def check():
        guard()
        require(policy.read_bytes() == initial)

    check()
    for path, rel, identity, source, size in candidates:
        key = digest(str(path))
        if key not in pending:
            continue
        choice = pending.pop(key)
        require(choice["source"] == source and choice["length"] == size)
        require(path.resolve(strict=True) == path and path.is_file() and path.stat().st_size == size)
        require(rel.suffix in {".json", ".jsonl", ".md"} and (identity or choice["kind"] == "index"))
        require(purge_filter.source_token(source) not in tokens
                and purge_filter.observation_token(str(path), source) not in tokens)
        if identity:
            require(purge_filter.session_token(*identity[:2]) not in tokens)
        with path.open("rb") as f:
            results[key] = inspect_member(f, rel, identity, choice, tokens, check)
        check()
    require(not pending)
    check()
    return dict(request=hashlib.sha256(batches.canonical(request)).hexdigest(), results=results)


def positives(request, response):
    """Require complete screening, then choose one whole input for each target."""
    require(response["request"] == hashlib.sha256(batches.canonical(request)).hexdigest())
    require(response["results"].keys() == request["choices"].keys())
    selected, matched = {}, {}
    for key, item in sorted(request["choices"].items(), key=lambda pair: (pair[1]["length"], pair[0])):
        for target, method in response["results"][key].items():
            require(target in item["targets"])
            allowed = ("prefix", "bb-events", "bb-null-overrides") if item["kind"] == "prefix" else (item["kind"],)
            require(method in allowed)
            if target not in matched:
                selected[key] = [item["source"], item["length"]]
                matched[target] = method
    return dict(policy=request["policy"], scope={request["snapshot"]: selected}), matched


def measure(repo, policy, request, response, plans, candidates):
    """Recompute the selected projections from encrypted input alone."""
    from browse import complete, restic
    from checkpoint_groups import topology
    from exporters import purge_filter
    initial = policy.read_bytes()
    tokens = set(map(pin, batches.decode(initial)))
    require(tokens and policy_digest(tokens) == pin(request["policy"]))
    scope, _ = positives(request, response)
    sid, wanted = batches.combine(plans, request["policy"])
    require(scope["scope"] == {sid: wanted})

    def guard():
        require(policy.read_bytes() == initial)

    resolved = {}
    for path, rel, identity, source, n in candidates:
        key = digest(str(path))
        if key not in wanted:
            continue
        require(key not in resolved and wanted[key] == [source, n])
        choice = request["choices"][key]
        require(rel.suffix in {".json", ".jsonl", ".md"} and (identity or choice["kind"] == "index"))
        require(purge_filter.source_token(source) not in tokens
                and purge_filter.observation_token(str(path), source) not in tokens)
        if identity:
            require(purge_filter.session_token(*identity[:2]) not in tokens)
        resolved[key] = (path, rel, identity)
    require(resolved.keys() == wanted.keys())
    found = set()
    for path, n in topology(repo, sid):
        key = digest(str(path))
        if key in wanted:
            require(key not in found and n == wanted[key][1] and path == resolved[key][0])
            found.add(key)
    require(found == wanted.keys())
    for batch in plans:
        for key, (source, n) in batch["scope"][sid].items():
            guard()
            path, rel, identity = resolved[key]
            with restic(repo, "dump", sid, "--", str(path)) as proc:
                hits = inspect_member(proc.stdout, rel, identity, request["choices"][key], tokens, guard)
                complete(proc)
            guard()
            require(hits == response["results"][key])
            yield dict(snapshot=sid, member=key, checksum=source, size=n, policy=request["policy"], hits=hits)
        yield dict(complete=hashlib.sha256(batches.canonical(batch)).hexdigest())
    guard()


def verify(request, response, plans, journal, outstanding):
    scope, hits = positives(request, response)
    inputs = {h: n for h, n in scope["scope"][request["snapshot"]].values()}
    records = io.BytesIO()
    for line in journal:
        row = batches.decode(line)
        if "member" in row:
            require(row.pop("hits", None) == response["results"][row["member"]])
        records.write(batches.canonical(row) + b"\n")
    records.seek(0)
    require(confirm(scope, plans, records, inputs) == inputs and hits.keys() <= outstanding.keys())
    return hits


def verify_additions(folder, operation, review, evidence, guard):
    """Bind additional readbacks to this cut and the exact signed daily operation."""
    guard()

    def read(name):
        return batches.decode((folder / name).read_bytes())

    package = read(f"refresh{operation}")
    require(package["verified"]["operation"] == operation)
    request = added_prefixes(review, evidence, package, read("freshMeta"), guard)
    require(request == read(f"extraPrefix{operation}"))
    response = read(f"extraHints{operation}")
    selection, _ = positives(request, response)
    plans = batches.series(selection, request["snapshot"], set())
    with (folder / f"extraJournal{operation}").open("rb") as stream:
        matches = verify(request, response, plans, stream, review.sizes)
    guard()
    return matches


def reconcile(folder, witness, operation, now, *, evidence=None):
    from collections import Counter
    from checkpoint_refresh import compare

    def get(name):
        return batches.decode((folder / name).read_bytes())

    result, outstanding = compare(folder, witness, operation, now, evidence=evidence)
    request = plan(folder, get(f"refresh{operation}"), get("freshMeta"), outstanding)
    require(request == get("suppRequest"))
    with (folder / "suppJournal").open("rb") as stream:
        hits = verify(request, get("suppHints"), get("suppPlans"), stream, outstanding)
    result["projections"] = dict(objects=len(hits), bytes=sum(outstanding.pop(h) for h in hits),
                                 methods=dict(Counter(hits.values())))
    result["remaining"] = dict(objects=len(outstanding), bytes=sum(outstanding.values()))
    for field in ("objects", "bytes"):
        require(sum(result[k][field] for k in ("additional", "projections", "remaining"))
                == result["previous"][field])
    if evidence is not None:
        evidence["witnessed"].update(hits)
    return result, outstanding


if __name__ == "__main__":
    from datetime import datetime, timezone
    from pathlib import Path
    import sys

    try:
        summary, _ = reconcile(Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]), datetime.now(timezone.utc))
        print(batches.canonical(summary).decode())
    except Exception as exc:
        sys.exit(f"Daily projection refused ({type(exc).__name__})")
