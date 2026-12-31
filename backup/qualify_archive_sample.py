"""Repeatable checks of a sealed publication. Report counts, never session data."""
from collections import defaultdict
from contextlib import closing
from hashlib import sha256
import math
import random
import re
import sqlite3

from archive_index import PAGE, describe_sessions, session_key
from hourly_recovery import canonical, check, pin


def growth(raw, receipt, policy, publications, objects):
    """Measure the live inventory beyond an externally pinned published cut.

    Inputs are metadata projections of one read-only transaction. Never treat
    the result as proof of an upload, current coverage or original receipts.
    """
    import hourly_inventory
    from hourly_recovery import parse

    summary = hourly_inventory.inspect_capture(raw, receipt, policy)
    check(summary["files_only"], "wrong-scope")
    ref = parse(raw)["ref"]
    prior = []
    seen = set()
    added_bytes = added = observations = earlier = 0
    for digest, smallest, largest, count, baseline in objects:
        check(smallest == largest and type(smallest) is int and smallest >= 0
              and type(count) is int and type(baseline) is int and 0 <= baseline <= count
              and count > 0, "invalid-object-summary")
        check(pin(digest) not in seen, "duplicate-object")
        seen.add(digest)
        observations += count
        earlier += baseline
        if baseline:
            prior.append((digest, smallest))
        else:
            added += 1
            added_bytes += smallest
    check(earlier == summary["observations"] and len(prior) == summary["objects"]
          and sum(n for _, n in prior) == summary["size"]
          and sha256(canonical(sorted(prior))).hexdigest() == ref["objectTable"], "baseline-drift")
    before, total, at_head, rows = publications
    check(at_head == 1 and before == ref["nreceipt"] and total >= before and rows == observations,
          "publication-drift")
    return dict(added_publications=total - before, added_observations=observations - earlier,
                added_objects=added, added_bytes=added_bytes)


def design(receipt, observations, *, rate=0.01, confidence=0.95, supplement=12):
    """One uniformly chosen revision per sampled machine/provider/session.

    Freeze the population and selection before opening any session file.
    Separate supplemental draws never count toward the random sample size.
    """
    check(0 < rate < 1 and 0 < confidence < 1 and type(supplement) is int
          and supplement >= 0, "sampling-parameters")
    population = defaultdict(set)
    versions = defaultdict(set)
    by_provider = defaultdict(set)
    linked = set()
    for path, digest, size, links in observations:
        item = (path, pin(digest), size)
        owner = session_key(path)
        population[owner].add(item)
        versions[path].add(item)
        by_provider[path.split('/')[2]].add(item)
        if links and links not in ('[]', '{}', 'null'):
            linked.add(item)
    check(population, "no-members")
    rng = random.Random("published-session-sample-v1/" + pin(receipt))
    n = min(len(population), math.ceil(math.log1p(-confidence) / math.log1p(-rate)))
    owners = rng.sample(sorted(population), n)
    selected = {rng.choice(sorted(population[key])) for key in owners}
    check(len(selected) == n, "duplicate-sample")
    random_members = frozenset(selected)
    groups = [by_provider[key] for key in sorted(by_provider)]
    groups.append({item for items in versions.values() if len(items) > 1 for item in items})
    groups.append(linked)
    for group in groups:
        options = sorted(group - selected)
        selected.update(rng.sample(options, min(len(options), supplement)))
    return random_members, sorted(selected), dict(population=len(population), random_sessions=n,
        additional_members=len(selected) - n, providers=len(by_provider),
        linked_members=len(selected & linked),
        multiversion_members=sum(len(versions[p]) > 1 for p, _, _ in selected))


def catalog_sample(db, receipt):
    observations = db.execute("""SELECT f.path,f.hash,f.bytes,s.links
        FROM files f JOIN session_objects s USING(path,hash,member,snapshot)""")
    return design(receipt, observations)


def inspect_objects(db, objects, receipt, guard, *, indexed=False, search_work=None):
    """Use search_work on a locked, restored reader to verify one draw end to end.

    Keep inspect_search for a later, separately built index where the selection
    must be reconstructed and compared with the original commitment.
    """
    guard()
    if search_work is not None:
        check(db.in_transaction and (search_work / "locations.db").samefile(
            db.execute("PRAGMA database_list").fetchone()[2]), "different-reader")
    base, sample, result = catalog_sample(db, receipt)
    measured = {}
    for path, digest, size in sample:
        guard()
        if digest in measured:
            check(measured[digest] == size, "size-disagreement")
            continue
        source = objects / digest
        check(source.resolve(strict=True) == source and source.is_file()
              and not source.stat().st_mode & 0o222 and source.stat().st_size == size, "unsafe-sample")
        hashed = sha256()
        with source.open("rb") as stream:
            while block := stream.read(8 << 20):
                guard()
                hashed.update(block)
        check(hashed.hexdigest() == digest, "sample-mismatch")
        measured[digest] = size
    if search_work is not None:
        check_index(search_work, db, objects, base, sample, guard, result)
    elif indexed:
        check_locations(db, objects, sample, guard, result)
    guard()
    return dict(result, unique_objects=len(measured), sampled_bytes=sum(measured.values()),
                random_passed=len(base), selection=sha256(canonical(sample)).hexdigest())


def check_locations(db, objects, sample, guard, result):
    # Seek by the leading column of the files primary key. This also works
    # under PRAGMA query_only, which prohibits creating temporary tables.
    for path, digest, size in sample:
        guard()
        found = False
        for local, recorded in db.execute("SELECT local,bytes FROM files WHERE path=? AND hash=?",
                                          (path, digest)):
            guard()
            check(recorded == size and local and (objects / digest).samefile(local), "wrong-local-object")
            found = True
        check(found, "missing-local-object")
    result["locations"] = len(sample)


def check_index(work, db, objects, base, sample, guard, result):
    check_locations(db, objects, sample, guard, result)
    searchable = []
    for path, digest, size in sample:
        if not db.execute("SELECT 1 FROM revision_info WHERE path=? AND pin=?",
                          (path, digest)).fetchone():
            check(not size or db.execute("SELECT 1 FROM session_media WHERE hash=? AND plain_text=0",
                                        (digest,)).fetchone(), "missing-index-revision")
            continue
        searchable.append((path, digest, size))
    result["nontext_or_empty"] = len(sample) - len(searchable)
    result["random_searchable"] = len(base.intersection(searchable))
    result.update(check_search(work, db, searchable, guard))


def inspect_search(work, objects, receipt, selection, guard):
    """Test the original draw without reading the corpus again or accepting substitutions."""
    guard()
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        base, sample, result = catalog_sample(db, receipt)
        check(sha256(canonical(sample)).hexdigest() == pin(selection), "changed-sample")
        check_index(work, db, objects, base, sample, guard, result)
    guard()
    return result


def check_search(work, db, sample, guard):
    """Page directly to sampled hits. Batch metadata to avoid repeating fleet-wide counts."""
    from archive_query import query

    def lookup(path, digest, **filters):
        machine, provider, identity = session_key(path).split("/", 2)
        request = dict(op="collection-search", path=path.rsplit("/", 1)[0],
                       query="mime:*", history=True, machine=machine, provider=provider,
                       session_id=identity, **filters)
        offset = 0
        while True:
            guard()
            reply = query(work, dict(request, offset=offset))
            for hit in reply["entries"]:
                if (hit["path"], hit["pin"]) == (path, digest):
                    return hit
            offset += len(reply["entries"])
            if offset >= reply["total"]:
                return None
            check(reply["entries"], "empty-page")

    def fields(sql, args):
        values = defaultdict(set)
        for name, value in db.execute(sql, args):
            values[name].add(value)
        return values

    current = undated = 0
    controls = {}
    providers = set()
    check(sample, "no-searchable-members")
    for start in range(0, len(sample), PAGE):
        hits = []
        for path, digest, size in sample[start:start + PAGE]:
            hit = lookup(path, digest)
            check(hit and hit["bytes"] == size, "missing-sample-hit")
            hits.append(hit)
        describe_sessions(db, hits)
        for hit in hits:
            pair = hit["path"], hit["pin"]
            owner = session_key(pair[0])
            info = hit["session"]
            check([info[k] for k in ("machine", "provider", "id")] == owner.split("/", 2), "identity")
            providers.add(info["provider"])
            head = bool(db.execute("SELECT 1 FROM search_files WHERE path=? AND hash=?", pair).fetchone())
            current += head
            check(info["metadata_scope"] == ("current" if head else "revision"), "scope")
            observed, day = db.execute("SELECT observed,started_day FROM revision_info WHERE path=? AND pin=?",
                                       pair).fetchone()
            check((info["observed_at"], info["started_day"]) == (observed, day), "dates")
            undated += not day
            if day:
                controls.setdefault("date", (pair, dict(started_from=day, started_through=day)))
            now = fields("SELECT field,value FROM session_fields WHERE owner=?", (owner,))
            then = fields("SELECT field,value FROM revision_fields WHERE path=? AND pin=?", pair)
            for key, expected in (("current_fields", now), ("revision_fields", then)):
                check({k: set(v) for k,v in info[key].items()} == expected, "fields")
            for key in ("model", "parent_thread_id", "child_thread_id"):
                values = (now if head else then).get(key)
                if values:
                    controls.setdefault(key, (pair, {key: min(values)}))
    for pair, filters in controls.values():
        hit = lookup(*pair, include_sessions=True, **filters)
        check(hit and "session" in hit, "filter-mismatch")
    guard()
    return dict(current=current, historical=len(sample) - current, undated=undated,
                searched_providers=len(providers), filter_checks=len(controls))


def inspect_terms(work, objects, receipt, guard):
    """Compare complete small session hit sets with independent reads of restored bytes.

    Targeted controls only. Prefer a term distinguishing historical content.
    Numeric edits and ambiguous word boundaries still get exact inventory checks.
    """
    from archive_query import query

    guard()
    groups = defaultdict(lambda: defaultdict(list))
    with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
        for path, digest, size, latest in db.execute("""
                SELECT path,hash,bytes,1 FROM search_files UNION ALL
                SELECT path,hash,bytes,0 FROM search_versions ORDER BY 1,2"""):
            machine, provider, identity = session_key(path).split("/", 2)
            groups[provider][machine, identity].append((path, pin(digest), size, latest))

    def verify(request, history, term, expected):
        guard()
        # Sessions are bounded to one page. Check omissions, duplicates and extras.
        reply = query(work, dict(request, history=history, query=term))
        guard()
        check(reply["total"] == len(reply["entries"]) == len(expected)
              and {(h["path"], h["pin"], h["bytes"]) for h in reply["entries"]} == expected,
              "inventory-hit-set" if term == "mime:*" else "text-hit-set")

    rng = random.Random("session-term-controls-v1/" + pin(receipt))
    inventory = text = differing = members = historical_only = 0
    for provider, sessions in sorted(groups.items()):
        # A retired label may have only historical pins. Its current query
        # must succeed with an empty set, even for text found in history.
        eligible = [key for key, rows in sessions.items()
                    if len(rows) <= PAGE and sum(row[2] for row in rows) <= (2 << 20)]
        rng.shuffle(eligible)
        eligible.sort(key=lambda key: all(row[3] for row in sessions[key]))
        check(eligible, "no-bounded-session")
        for machine, identity in eligible[:4]:
            rows = sessions[machine, identity]
            request = dict(op="collection-search", path="/", machine=machine,
                           provider=provider, session_id=identity)
            current = {(p,h,n) for p,h,n,head in rows if head}
            all_pins = {(p,h,n) for p,h,n,_ in rows}
            verify(request, False, "mime:*", current)
            verify(request, True, "mime:*", all_pins)
            inventory += 1
            historical_only += not current
            members += len(rows)
            plain = {}
            terms = defaultdict(set)
            for item in sorted(all_pins):
                guard()
                path, digest, size = item
                source = objects / digest
                check(source.resolve(strict=True) == source and source.stat().st_size == size,
                      "invalid-term-member")
                data = source.read_bytes()
                check(sha256(data).hexdigest() == digest, "term-member-mismatch")
                value = plain[item] = data.decode("utf-8", "replace").lower()
                for word in re.findall(r"(?<!\S)[a-z]{7,24}(?!\S)", value):
                    terms[word].add(item)
            if not terms:
                # Compact JSON can have no whitespace at all. Use complete
                # string values, avoiding escaped quotes and schema keys.
                for item, value in plain.items():
                    for word in re.findall(r'(?<!\\)"([a-z]{5,24})"(?=\s*[,}\]])', value):
                        terms[word].add(item)
            # A substring in a different member might be tokenized differently
            # by Xapian. Use only unambiguous positives.
            def priority(word):
                hits = terms[word]
                return (bool(hits & current), len(hits) == len(rows), -len(word), word)

            for word in sorted(terms, key=priority)[:128]:
                hits = terms[word]
                if any(word in plain[item] for item in all_pins - hits):
                    continue
                verify(request, False, f'"{word}"', hits & current)
                verify(request, True, f'"{word}"', hits)
                text += 1
                differing += bool(hits - current)
                break
            else:
                continue
            break
    guard()
    check(groups, "empty-index")
    return dict(providers=len(groups), inventories=inventory, members=members,
                historical_only=historical_only,
                text_providers=text, historical_text_controls=differing)
