"""Read-only, content-free producer inventory. No recursive scan of the home."""
from collections import Counter
import argparse
import json
from pathlib import Path
import sqlite3
import subprocess

if __package__:
    from . import mac_conversations, session_files, session_tree
else:
    import mac_conversations, session_files, session_tree


def inspect_home(root, rules):
    stores, profiles, issues, aliases, skipped, odd = mac_conversations.inventory(root, rules)
    labels = session_tree.matchers({}, "native")
    counts = Counter()
    rows = []
    seen = set()
    directory = session_files.relative_path(rules.get("worker_journal", ".local/share/ember/worker-transcripts"))
    journal = root / directory
    try:
        if "worker_journal" in rules or journal.exists() or journal.is_symlink():
            if journal.resolve(strict=True) != journal:
                raise ValueError("Invalid journal root")
            runs = [p.name for p in journal.iterdir()]
            rows.append(dict(provider="pi-worker", root=str(directory), sessions=len(runs),
                             inventory_stamp=session_files.inventory_stamp("pi-worker", directory, runs),
                             status="observed" if runs else "no-matches"))
    except (OSError, ValueError):
        rows.append(dict(provider="pi-worker", root=str(directory), status="inaccessible"))
    for profile in profiles:
        selected = set()
        reports = session_files.discover_profiles(root, [profile], selected, set(), mac_conversations.secret)
        agent = profile["agent"]
        owners = set()
        unknown = 0
        for path in selected:
            member = session_tree.identify(labels, str(path), session_tree.UNKNOWN_START)
            if member:
                owners.add(member[:2])
            else:
                unknown += 1
        seen.update(selected)
        state = "inaccessible" if any(r["status"] in ("symlink", "inaccessible") for r in reports) else (
            "unsupported" if unknown else "observed" if selected else "no-matches")
        rows.append(dict(provider=agent, root=profile["root"], status=state, files=len(selected),
                         inventory_stamp=session_files.inventory_stamp(agent, profile["root"], selected),
                         sessions=len(owners), unclassified=unknown))
    extra = mac_conversations.unmatched(root, profiles, seen, issues)
    sidecars = 0
    for path in extra:
        if (path.suffix == ".json" and path.is_relative_to(".claude/projects")
                and (root / path).resolve() == root / path):
            try:
                if (root / path).stat().st_size > 1024 * 1024:
                    continue
                record = json.loads((root / path).read_bytes())
                if isinstance(record, dict) and record.get("sessionId") == path.parent.name:
                    sidecars += 1
            except (OSError, ValueError):
                issues.append(str(path))
    for agent, store, query in [
        *(("goose", store, "SELECT id FROM sessions") for store in sorted(stores)),
        ("bb", Path(".bb/bb.db"), "SELECT id FROM threads WHERE deleted_at IS NULL"),
    ]:
        path = root / store
        try:
            if not path.exists() and agent == "bb":
                continue
            if path.resolve(strict=True) != path or not path.is_file():
                raise ValueError("Unsupported store")
            with session_files.readonly_store(path) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                session_files.check_store_schema(db, agent)
                ids = [row[0] for row in db.execute(query)]
                total = len(ids)
            rows.append(dict(provider=agent, root=str(store), sessions=total,
                             inventory_stamp=session_files.inventory_stamp(agent, store, ids),
                             status="observed" if total else "no-matches"))
        except session_files.UnsupportedStore:
            rows.append(dict(provider=agent, root=str(store), status="unsupported"))
        except (OSError, sqlite3.Error, ValueError, session_files.Changed):
            rows.append(dict(provider=agent, root=str(store), status="inaccessible"))
    for row in rows:
        counts[row["status"]] += 1
    return dict(profiles=rows, states=dict(counts), issues=len(issues), unmatched=len(extra | (odd - seen)),
                unclassified_claude_sidecars=sidecars,
                skipped=len(skipped), aliases=len(aliases))


def system_homes():
    """Count all regular Linux login homes and root, including missing or unreadable homes."""
    import os
    import pwd
    import sys
    if sys.platform != "linux" or os.getuid() != 0:
        raise ValueError("System census requires the enrolled Linux reader")
    roots = {Path("/root")}
    roots.update(Path(u.pw_dir) for u in pwd.getpwall() if 1000 <= u.pw_uid < 65534
                 and u.pw_dir.startswith("/home/"))
    return dict(_inspect_homes(roots), system_scope=True)


def login_home():
    """Report a single login without claiming coverage of other accounts."""
    return dict(_inspect_homes({Path.home()}), system_scope=False)


def _inspect_homes(roots):
    reports = []
    for root in sorted(roots):
        if root.resolve(strict=True) != root or not root.is_dir():
            raise ValueError("Unverified home")
        report = inspect_home(root, {})
        for row in report["profiles"]:
            row.pop("root")
        reports.append(report)
    counts = {k: sum(r[k] for r in reports) for k in
              ("issues", "unmatched", "skipped", "unclassified_claude_sidecars")}
    states = Counter()
    for report in reports:
        states.update(report["states"])
    return dict(homes=len(roots), states=dict(states),
                home_counts=[len(r["profiles"]) for r in reports],
                profiles=[row for r in reports for row in r["profiles"]], **counts)


def _fleet(registry, policy):
    if policy is None:
        return {row["id"]: dict(active=True, status="unknown") for row in registry["services"]
                if row["spec"]["lifecycle"] == "active" and "machine" in row["spec"]["capabilities"]}
    if policy.get("all_machines") is not True:
        raise ValueError("Expected all-machine inventory")
    if __package__:
        from .fleet_inventory import registry_inventory
    else:
        from fleet_inventory import registry_inventory
    return registry_inventory(dict(policy, census_bindings=True), registry["services"])


def _eligible(row):
    return row.get("active") is True and row["status"] in ("enrolled", "unknown")


def reconcile(registry, reports, *, producer_inventory=None):
    """Keep configured guests, exclusions and unexamined machines visible."""
    inventory = _fleet(registry, producer_inventory)
    eligible = {name for name, row in inventory.items() if _eligible(row)}
    if not eligible or reports.keys() - eligible:
        raise ValueError("Missing fleet or unexpected producer report")
    result = {}
    for machine, row in sorted(inventory.items()):
        if machine not in eligible:
            status = row["status"] if row["status"] != "unknown" else "unexamined"
            result[machine] = dict(status=status, action="review registry binding")
            continue
        report = reports.get(machine)
        if report is None:
            result[machine] = dict(status="unexamined", action="collect a producer census")
        elif report.get("status") in ("unreachable", "excluded", "unsupported"):
            if not report.get("reason") or not report.get("action"):
                raise ValueError("Explain the missing census and next check")
            result[machine] = report
        else:
            gaps = (report["issues"] + report["unmatched"] + report["skipped"] +
                    sum(p["status"] not in ("observed", "no-matches") for p in report["profiles"]))
            action = "review unclassified sources" if gaps else "compare with receipt"
            if report.get("system_scope") is not True:
                gaps += 1
                action = "verify all eligible homes"
            elif not gaps:
                if __package__:
                    from .fleet_inventory import census_measurement
                else:
                    from fleet_inventory import census_measurement
                try:
                    census_measurement(report)
                except ValueError:
                    gaps += 1
                    action = "verify producer census"
            result[machine] = dict(status="incomplete" if gaps else "inspected", gaps=gaps,
                                   action=action, profiles=len(report["profiles"]))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.home())
    parser.add_argument("--config", type=Path)
    parser.add_argument("--registry-client", type=Path)
    parser.add_argument("--machine")
    parser.add_argument("--producer-inventory", type=Path, help="Hourly producer inventory policy, without routes")
    parser.add_argument("--private", action="store_true", help="Include private profile roots and machine IDs")
    args = parser.parse_args()
    if bool(args.registry_client) != bool(args.machine):
        parser.error("Supply the registered machine with the registry client")
    if args.producer_inventory and not args.registry_client:
        parser.error("Supply the registry client and machine for inventory reconciliation")
    policy = json.loads(args.producer_inventory.read_bytes()) if args.producer_inventory else None
    if args.registry_client:
        import sys
        registry = json.loads(subprocess.check_output([sys.executable, args.registry_client, "list"], timeout=60))
        if not _eligible(_fleet(registry, policy).get(args.machine, {})):
            parser.error("Producer is outside active census scope")
    source = inspect_home(args.root.resolve(strict=True), json.loads(args.config.read_bytes()) if args.config else {})
    if args.registry_client:
        fleet = reconcile(registry, {args.machine: source}, producer_inventory=policy)
        source["machines"] = fleet if args.private else dict(Counter(row["status"] for row in fleet.values()))
    if not args.private:
        for profile in source["profiles"]:
            profile.pop("root")
    print(json.dumps(source))
