"""Maintain the cumulative ordinary-file session tree inside a capture generation."""
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from datetime import datetime, timezone
from urllib.parse import quote


# Thread IDs can occur under different providers. Keep source-specific formats
# as distinct members when a projection and native stream identify the same session.
UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
NATIVE_RULES = [
    ("claude-code", rf"(?:.*/)?(?:\.claude/(?:profiles/[^/]+/)?|config/)projects/[^/]+/(?P<id>{UUID})/precompact\.json", "precompact.json"),
    ("claude-code", rf"claude-prompts/(?P<id>{UUID})/prompts\.jsonl", "prompts.jsonl"),
    ("pi-worker", rf"(?:.*/)?worker-transcripts/(?P<id>{UUID})/(?P<member>launch\.json|events\.jsonl|exit\.json)", None),
    *[(agent, rf"(?:.*/)?native-retention/{agent}/(?P<id>[a-zA-Z0-9_-]+)/(?P<member>(?:subagents/[a-zA-Z0-9_-]+/)?(?:latest|hooks|[a-f0-9]{{64}})\.jsonl)", None)
      for agent in ("codex", "claude-code")],
    ("t3-code", r"t3-code/threads/(?P<id>[^/]+)/(?P<member>[a-z0-9_]+\.jsonl|attachments/[^/]+)", None),
    ("codex", rf"(?:.*/)?(?:sessions/|archived_sessions/)(?:.*/)?rollout-(?P<date>\d{{4}}-\d{{2}}-\d{{2}})T[^/]*-(?P<id>{UUID})\.jsonl", "rollout.jsonl"),
    ("codex", rf"codex-projection/(?P<id>{UUID})/(?P<member>streams/[0-9a-f]{{64}}-[0-9a-f]{{16}}-[0-9a-f]{{16}}\.jsonl|projection\.jsonl|transcript\.md|metadata\.json|prompts\.jsonl|session-index\.jsonl)", None),
    ("claude-code", rf"(?:.*/)?\.claude/(?:profiles/[^/]+/)?projects/[^/]+/(?P<id>{UUID})\.jsonl", "session.jsonl"),
    ("claude-code", rf"(?:.*/)?(?:\.claude|config)/projects/[^/]+/(?P<id>{UUID})/subagents/(?P<member>agent-[\w-]+\.jsonl)", None),
    ("claude-code", rf"(?:.*/)?config/projects/[^/]+/(?P<id>{UUID})\.jsonl", "session.jsonl"),
    ("pi", rf"(?:.*/)?(?:provider-pi/bridge-data/sessions|pi-bridge-sessions)/pi_(?P<id>{UUID})\.jsonl", "session.jsonl"),
    ("pi", rf"(?:.*/)?[^/]*pi[^/]*/sessions/[^/]+_(?P<id>{UUID})\.jsonl", "session.jsonl"),
    ("vscode-chat", rf"(?:.*/)?chatSessions/(?P<id>{UUID})\.(?P<member>json|jsonl)", None),
    ("goose", r"(?:.*/)?goose/sessions/(?P<id>[^/]+)/(?P<member>.+)", None),
    ("pi", rf"(?:.*/)?(?:\.(?:pi|omp|prime)/(?:profiles/[^/]+/)?agent/sessions|pi-bridge-sessions)/(?:.*/)?(?:[^/]+_)?(?P<id>{UUID})\.jsonl", "session.jsonl"),
    ("pi", r"\.bb/pi-bridge-sessions/(?P<id>thr_[A-Za-z0-9_-]+)\.jsonl", "session.jsonl"),
    ("pi", rf"\.local/share/[^/]+/native/[^/]+/agent/sessions/(?:.*/)?(?:[^/]+_)?(?P<id>{UUID})\.jsonl", "session.jsonl"),
    ("spork", rf"(?:.*/)?spork/bridge-data/(?P<id>spork_{UUID})\.json", "session.json"),
    ("claude-code", rf"(?:.*/)?projects/[^/]+/(?P<id>{UUID})/(?P<member>(?:subagents|workflows|tool-results)/.+)", None),
    ("vscode-chat", rf"(?:.*/)?(?:emptyWindow|transferred)ChatSessions/(?P<id>{UUID})\.(?P<member>json|jsonl)", None),
    ("gemini", r"\.gemini/(?:profiles/[^/]+/)?tmp/[^/]+/chats/(?P<id>session-[\w.-]+)\.json", "session.json"),
    ("continue", rf"\.continue/(?:profiles/[^/]+/)?sessions/(?P<id>{UUID})\.json", "session.json"),
    ("copilot", r"(?:.*/)?\.copilot/(?:profiles/[^/]+/)?session-state/(?P<id>[^/]+)/(?P<member>events\.jsonl)", None),
]
BB_RULES = [("bb", r"(?P<id>thr_[A-Za-z0-9_-]+)/(?P<member>.+)", None)]


def primary_stream(provider, identity, leaf):
    """Native discovery members, relative to one captured session folder."""
    if provider == "goose":
        return leaf == identity + ".jsonl"
    if provider in {"claude-code", "codex", "pi"}:
        return (leaf.endswith(".jsonl") and Path(leaf).name != "hooks.jsonl"
                and ("/" not in leaf or leaf.startswith(("streams/", "subagents/"))))
    return leaf in {
        "bb": {"events.json"},
        "gas-city": {"raw.json"},
        "worker-recorder": {"records.jsonl"},
        "spork": {"session.json"},
        "vscode-chat": {"session.json", "session.jsonl"},
        "gemini": {"session.json"},
        "continue": {"session.json"},
        "copilot": {"events.jsonl"},
        "pi-worker": {"events.jsonl"},
    }.get(provider, {"messages.jsonl"})


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def link_or_copy(source, target):
    try:
        os.link(source, target)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        shutil.copyfile(source, target)


def component(value):
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,239}", value):
        raise ValueError(f"Invalid session path component: {value!r}")
    return value


def extends(old, new):
    if old.stat().st_size > new.stat().st_size:
        return False
    with old.open("rb") as before, new.open("rb") as after:
        while block := before.read(1024 * 1024):
            if after.read(len(block)) != block:
                return False
    return True


def add(root, catalog, machine, agent, identity, day, member, source, checksum):
    key = "/".join(component(value) for value in (machine, agent, identity))
    # This is a temporary location inside an unpublished generation.
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise ValueError("Invalid session date")
    parts = member.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("Invalid session member path")
    member = "/".join(quote(part, safe="._-") for part in parts)
    session = catalog.setdefault(key, {"date": day, "members": {}, "revisions": {}})
    base = root / machine / agent / session["date"]
    base.mkdir(parents=True, exist_ok=True)
    folder = base / identity
    members = session["members"]
    if members.get(member) == checksum:
        return
    session.pop("date_basis", None)
    if digest(source) != checksum:
        raise ValueError("Session input differs from the captured manifest")
    single = session.get("single")
    if not members and Path(member).suffix:
        single = session["single"] = identity + Path(member).suffix
    if single and members:
        previous = next(iter(members))
        old = base / single
        if digest(old) != members[previous]:
            raise ValueError("Archived session differs from its catalog")
        if previous != member or not extends(old, source):
            folder.mkdir()
            target = folder / "current" / previous
            target.parent.mkdir(parents=True)
            old.rename(target)
            del session["single"]
            single = None
    target = base / single if single else folder / "current" / member
    target.parent.mkdir(parents=True, exist_ok=True)
    if member in members:
        if digest(target) != members[member]:
            raise ValueError("Archived member differs from its catalog")
        if not single and not extends(target, source):
            old_hash = members[member]
            saved = folder / "versions" / old_hash / member
            saved.parent.mkdir(parents=True, exist_ok=True)
            if not saved.exists():
                os.link(target, saved)
            revisions = session["revisions"].setdefault(member, [])
            if old_hash not in revisions:
                revisions.append(old_hash)
            session.setdefault("rewrites", []).append({
                "member": member, "previous_sha256": old_hash, "observed_sha256": checksum,
                "previous_bytes": target.stat().st_size, "observed_bytes": source.stat().st_size,
            })
    elif target.exists():
        raise ValueError("Conflicting archive identities")
    # Never modify an inode shared with a verified or in-flight generation.
    target.unlink(missing_ok=True)
    link_or_copy(source, target)
    members[member] = checksum


def matchers(profile, kind):
    defaults = BB_RULES if kind == "bb" else NATIVE_RULES
    rules = profile.get("rules", [{"agent": agent, "path": path, "member": member}
                                  for agent, path, member in defaults])
    return [(re.compile(rule["path"]), rule) for rule in rules]


def scoped_identity(path, identity):
    # Keep existing default identities and distinguish parallel producer roots.
    profile = re.match(r"(.+?/profiles/[^/]+|\.local/share/[^/]+/native/[^/]+|"
                       r"\.bb/plugins/environment-personal-workspace/host-data/workspaces/[^/]+"
                       r"/private/codex-home|\.bb/pi-bridge-sessions|\.(?:omp|prime)/agent|"
                       r"Library/Application Support/Cursor/User)/", path)
    if profile:
        return hashlib.sha256(profile[1].encode()).hexdigest() + "." + identity
    return identity


def identify(rules, path, day):
    for pattern, rule in rules:
        match = pattern.fullmatch(path)
        if match:
            fields = match.groupdict()
            member = rule.get("member") or fields.get("member") or Path(path).name
            if rule["agent"] == "vscode-chat" and member in ("json", "jsonl"):
                member = "session." + member
            identity = fields.get("id") or rule["identity"]
            if rule["agent"] != "goose":
                identity = scoped_identity(path, identity)
            return (rule["agent"], identity, fields.get("date") or day, member)
    return None


CLAUDE_HISTORY = ".claude/history.jsonl"
CODEX_HISTORY = {".codex/history.jsonl", ".codex/session_index.jsonl"}


def claude_prompt_id(line):
    try:
        row = json.loads(line)
    except (ValueError, UnicodeError, RecursionError):
        return None
    if isinstance(row, dict) and isinstance(row.get("display"), str):
        identity = row.get("sessionId")
        if isinstance(identity, str) and re.fullmatch(UUID, identity):
            return identity
    return None


def claude_census(source, pin):
    valid = invalid = 0
    with source.open("rb") as stream:
        for line in stream:
            if claude_prompt_id(line):
                valid += 1
            else:
                invalid += 1
    return dict(sha256=pin, valid=valid, invalid=invalid)


def stream_identity(row):
    """The session a native record says it belongs to, whatever its file is called."""
    kind = row.get("type")
    if kind == "thread.started":
        agent, identity = "codex", row.get("thread_id")
    elif kind == "session_meta" and isinstance(row.get("payload"), dict):
        agent, identity = "codex", row["payload"].get("id")
    elif kind == "session" and "version" in row and "cwd" in row:
        agent, identity = "pi", row.get("id")
    elif kind == "system" and row.get("subtype") == "init":
        agent, identity = "claude-code", row.get("session_id")
    elif kind in ("user", "assistant", "last-prompt", "mode") and "sessionId" in row:
        agent, identity = "claude-code", row["sessionId"]
    else:
        return None
    if not isinstance(identity, str) or not re.fullmatch(UUID, identity):
        return None
    return agent, identity


def identify_stream(path, source, day):
    """Recognize a retained provider stream even when another tool renamed it."""
    if path == CLAUDE_HISTORY or path in CODEX_HISTORY or not path.endswith(".jsonl"):
        return None
    with source.open("rb") as stream:
        first = stream.readline(1024 * 1024)
    try:
        row = json.loads(first)
    except (ValueError, UnicodeError, RecursionError):
        return None
    if not isinstance(row, dict):
        return None
    found = stream_identity(row)
    if not found:
        return None
    agent, identity = found
    stamp = row.get("timestamp")
    if isinstance(stamp, str) and re.match(r"^\d{4}-\d{2}-\d{2}T", stamp):
        day = stamp[:10]
    # Different runtime exports of the same session can contain different turns.
    provenance = hashlib.sha256(path.encode()).hexdigest()
    return agent, scoped_identity(path, identity), day, f"streams/{provenance}/{Path(path).name}"


def add_prompt_history(root, catalog, machine, name, source, day, checksum):
    """Preserve exact per-session records from a multi-session CLI history file."""
    basename = Path(name).name
    if basename not in ("history.jsonl", "session_index.jsonl"):
        return []
    if digest(source) != checksum:
        raise ValueError("Prompt history differs from its capture manifest")
    member = "session-index.jsonl" if basename == "session_index.jsonl" else "prompt-history.jsonl"
    observed = {}
    with tempfile.TemporaryDirectory(dir=root.parent) as tmp:
        with source.open("rb") as stream:
            for raw in stream:
                try:
                    row = json.loads(raw)
                except (ValueError, UnicodeError, RecursionError):
                    continue
                if not isinstance(row, dict):
                    continue
                if basename == "session_index.jsonl" and "thread_name" in row:
                    agent, identity = "codex", row.get("id")
                elif "display" in row and name not in CODEX_HISTORY:
                    agent, identity = "claude-code", row.get("sessionId")
                elif "text" in row and name != CLAUDE_HISTORY:
                    agent, identity = "codex", row.get("session_id")
                else:
                    continue
                if not isinstance(identity, str) or not re.fullmatch(UUID, identity):
                    continue
                key = (agent, identity)
                part = Path(tmp) / (agent + "-" + identity)
                with part.open("ab") as dest:
                    dest.write(raw)
                observed[key] = part
        result = []
        for (agent, identity), part in observed.items():
            part_hash = digest(part)
            add(root, catalog, machine, agent, identity, day, member, part, part_hash)
            result.append({"agent": agent, "id": identity, "member": member,
                           "sha256": part_hash, "bytes": part.stat().st_size})
    return result


def flatten_singletons(root, catalog):
    """Upgrade unmodified single transcripts captured under a nested source name."""
    for key, session in catalog.items():
        if ("single" in session or len(session["members"]) != 1 or session["revisions"]
                or session.get("rewrites")):
            continue
        member, checksum = next(iter(session["members"].items()))
        extension = Path(member).suffix
        if not extension:
            continue
        machine, agent, identity = key.split("/")
        base = root / machine / agent / session["date"]
        folder = base / identity
        old = folder / "current" / member
        flat = base / (identity + extension)
        if flat.exists() or digest(old) != checksum:
            raise ValueError("Conflicting or damaged single session file")
        old.rename(flat)
        parent = old.parent
        while parent != base:
            parent.rmdir()
            parent = parent.parent
        session["single"] = flat.name


def timestamp_day(value):
    try:
        if type(value) in (float, int):
            stamp = datetime.fromtimestamp(value / 1000 if abs(value) >= 10**11 else value, timezone.utc)
        elif isinstance(value, str) and re.match(r"^\d{4}-\d{2}-\d{2}(?:T| |$)", value):
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if stamp.tzinfo:
                stamp = stamp.astimezone(timezone.utc)
        else:
            return None
        return stamp.date().isoformat()
    except (ValueError, OverflowError, OSError):
        return None


UNKNOWN_START = "unknown-start"


def member_start(path, agent, member, identity):
    """Return a UTC day only for evidence of the start of this transcript."""
    identity = re.sub(r"^[a-f0-9]{64}\.", "", identity)
    metadata = {
        ("codex", "metadata.json"): ("thread", "created_at"),
        ("pi-worker", "launch.json"): (None, "started_at"),
        ("bb", "thread.json"): ("thread", "createdAt"),
        ("t3-code", "threads.jsonl"): (None, "created_at"),
        ("goose", "session.json"): ("session", "created_at"),
        ("vscode-chat", "session.json"): (None, "creationDate"),
    }
    fields = metadata.get((agent, member))
    if fields:
        try:
            with path.open("rb") as stream:
                row = json.load(stream)
        except (ValueError, RecursionError):
            return None
        parent, field = fields
        if parent and isinstance(row, dict):
            row = row.get(parent)
        return timestamp_day(row.get(field)) if isinstance(row, dict) else None

    native = member in ("session.jsonl", "rollout.jsonl", "latest.jsonl") or (
        member.startswith("streams/") and member.endswith(".jsonl"))
    worker = agent == "worker-recorder" and member == "records.jsonl"
    if not worker and not (native and agent in ("claude-code", "codex", "pi", "vscode-chat")
                           or agent == "copilot" and member == "events.jsonl"):
        return None
    with path.open("rb") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                return None
            if not isinstance(row, dict):
                return None
            kind = row.get("type")
            if worker:
                if row.get("table") == "fleet_model_attempts" and isinstance(row.get("row"), dict):
                    return timestamp_day(row["row"].get("started"))
                continue
            if agent == "codex" and kind == "session_meta":
                header = row.get("payload")
                if isinstance(header, dict) and header.get("id") == identity:
                    return timestamp_day(header.get("timestamp")) or timestamp_day(row.get("timestamp"))
            if agent == "codex" and kind == "thread.started" and row.get("thread_id") == identity:
                return timestamp_day(row.get("timestamp"))
            if agent == "pi" and kind == "session" and row.get("id") == identity:
                return timestamp_day(row.get("timestamp"))
            if agent == "copilot" and kind == "session.start":
                data = row.get("data")
                if isinstance(data, dict) and data.get("sessionId") == identity:
                    return timestamp_day(data.get("startTime")) or timestamp_day(row.get("timestamp"))
            if agent == "vscode-chat" and row.get("kind") == 0:
                value = row.get("v")
                if isinstance(value, dict):
                    return timestamp_day(value.get("creationDate"))
            if agent == "claude-code":
                if kind == "system" and row.get("subtype") == "init" and row.get("session_id") == identity:
                    return timestamp_day(row.get("timestamp"))
                if kind in ("user", "assistant"):
                    if (kind == "user" and row.get("sessionId") == identity and "parentUuid" in row
                            and row["parentUuid"] is None and not row.get("isSidechain")
                            and not row.get("isCompactSummary")):
                        return timestamp_day(row.get("timestamp"))
                    return None
                if row.get("subtype") == "compact_boundary" or kind == "summary":
                    return None
                continue
            return None
    return None


def date_sessions(root, catalog):
    """Migrate legacy buckets and reconsider changed sessions across retained versions."""
    for key, session in catalog.items():
        machine, agent, identity = key.split("/")
        if session.get("date_basis") in ("transcript-start", "unknown-start"):
            continue
        base = root / machine / agent / session["date"]
        name = session.get("single", identity)
        dates = set()
        for member in session["members"]:
            paths = [base / name if "single" in session else base / identity / "current" / member]
            paths.extend(base / identity / "versions" / sha / member for sha in session["revisions"].get(member, []))
            for path in paths:
                day = member_start(path, agent, member, identity)
                if day:
                    dates.add(day)
        day = min(dates) if dates else UNKNOWN_START
        if day != session["date"]:
            dest = base.parent / day / name
            if dest.exists():
                raise ValueError("Conflicting dated archive paths")
            dest.parent.mkdir(exist_ok=True)
            (base / name).rename(dest)
            if not any(base.iterdir()):
                base.rmdir()
            session["date"] = day
        session["date_basis"] = "transcript-start" if dates else UNKNOWN_START


def build(incoming, current, sources, day, seed=None, expected_sources=(), inventory=None):
    root = incoming / "agent-sessions"
    catalog_path = current / "session-catalog.json"
    if seed and not catalog_path.exists():
        if (current / "agent-sessions").exists():
            raise ValueError("Session tree missing catalog")
        directory = Path(seed["generation"])
        if not directory.is_absolute() or directory.is_symlink():
            raise ValueError("A pinned replay generation directory is required")
        current = directory.resolve(strict=True)
        verify(current, seed["catalog_sha256"])
        catalog_path = current / "session-catalog.json"
    if catalog_path.exists():
        catalog = json.loads(catalog_path.read_bytes())
        shutil.copytree(current / "agent-sessions", root, copy_function=link_or_copy)
        flatten_singletons(root, catalog)
    else:
        if (current / "agent-sessions").exists():
            raise ValueError("Session tree missing catalog")
        catalog = {}
        root.mkdir()
    coverage = {}
    for source in sources:
        profile = source.get("session_layout")
        if not profile:
            continue
        capture = incoming / source["id"]
        manifest = json.loads((capture / "manifest.json").read_bytes())
        rules = matchers(profile, source["kind"])
        report = coverage[source["id"]] = {"session_files": 0, "other_files": [],
                                         "discovery": manifest.get("coverage", {}),
                                         "deferred": manifest.get("deferred", [])}
        for file in manifest["files"]:
            session = identify(rules, file["path"], day)
            if session is None and source["kind"] != "bb" and "rules" not in profile:
                session = identify_stream(file["path"], capture / file["path"], day)
            if session is not None:
                report["session_files"] += 1
                add(root, catalog, profile["machine"], *session,
                    capture / file["path"], file["sha256"])
            elif ("rules" not in profile and add_prompt_history(root, catalog, profile["machine"], file["path"],
                                                                 capture / file["path"], day, file["sha256"])):
                report["session_files"] += 1
            else:
                report["other_files"].append(file["path"])
        progress = report["reconciliation"] = {"source": source["id"], "day": day,
            "measurement": "No independent transcript count", "partial": len(manifest.get("deferred", []))}
        if "t3_v2_rows" in manifest.get("coverage", {}):
            counts = manifest["coverage"]["t3_v2_rows"]
            progress.update(measurement="T3 projection", observed=counts["threads"], messages=counts["messages"],
                            missing_attachments=manifest.get("missing_attachments", 0))
        if "worker_runs" in manifest.get("coverage", {}):
            runs = manifest["coverage"]["worker_runs"].values()
            sealed = sum(run["status"] == "sealed" for run in runs)
            progress.update(measurement="Worker launch journals", observed=len(runs), verified=sealed,
                            partial=len(runs) - sealed)
        if "event_ledgers" in manifest:
            import bb_event_ledger
            for thread, expected in manifest["event_ledgers"].items():
                session = catalog.get("/".join((profile["machine"], "bb", component(thread))))
                if session is None or "events.json" not in session["members"]:
                    raise ValueError("An observed BB thread has no retained timeline")
                folder = root / profile["machine"] / "bb" / session["date"]
                path = folder / session["single"] if "single" in session else folder / thread / "current/events.json"
                bb_event_ledger.verify(path, thread, expected)
                for member, checksum in manifest.get("attachment_ledgers", {}).get(thread, {}).items():
                    if session["members"].get(member) != checksum:
                        raise ValueError("A BB attachment differs from its source inventory")
            report["verified_event_streams"] = len(manifest["event_ledgers"])
            report["verified_events"] = sum(v["events"] for v in manifest["event_ledgers"].values())
            progress.update(measurement="BB ordered event streams", observed=len(manifest["event_ledgers"]),
                            verified=report["verified_event_streams"], events=report["verified_events"],
                            missing_attachments=manifest.get("missing_attachments", 0))
    for name, producer in (inventory or {}).items():
        if producer["status"] == "retired":
            continue
        if producer["status"] == "enrolled":
            expected_sources = set(expected_sources) | set(producer["sources"])
        else:
            coverage["producer:" + name] = {"reconciliation": {"source": name, "day": day,
                "status": producer["status"], "measurement": producer.get("reason") or producer["status"]}}
    for name in set(expected_sources) - coverage.keys():
        coverage[name] = {"reconciliation": {"source": name, "day": day, "measurement": "No source capture in this generation"}}
    (incoming / "session-coverage.json").write_text(json.dumps(coverage, sort_keys=True) + "\n")
    date_sessions(root, catalog)
    out = incoming / "session-catalog.json"
    out.write_text(json.dumps(catalog, sort_keys=True, separators=(",", ":")) + "\n")
    return digest(out)


def catalog_files(catalog, root):
    files = {}
    for key, session in catalog.items():
        machine, agent, identity = key.split("/")
        base = root / machine / agent / session["date"]
        folder = base / identity
        for member, checksum in session["members"].items():
            loc = base / session["single"] if "single" in session else folder / "current" / member
            if loc in files:
                raise ValueError("Conflicting archive identities")
            files[loc] = checksum
        for member, revisions in session["revisions"].items():
            for checksum in revisions:
                files[folder / "versions" / checksum / member] = checksum
    return files


def verify(generation, expected):
    path = generation / "session-catalog.json"
    if digest(path) != expected:
        raise ValueError("Session catalog differs from capture receipt")
    root = generation / "agent-sessions"
    files = catalog_files(json.loads(path.read_bytes()), root)
    actual = set()
    for item in root.rglob("*"):
        if item.is_symlink() or not (item.is_dir() or item.is_file()):
            raise ValueError("Unexpected link or special file in session tree")
        if item.is_file():
            actual.add(item)
    if root.is_symlink() or not root.is_dir() or actual != set(files):
        raise ValueError("Session tree differs from catalog")
    for loc, checksum in files.items():
        if loc.resolve() != loc or digest(loc) != checksum:
            raise ValueError("Archived session bytes differ from catalog")


def publish_verified(staging, snapshot, generation, expected):
    """Expose a whole, read-back generation for the dashboard after verification."""
    base = staging / "verified-session-files"
    base.mkdir(exist_ok=True, mode=0o700)
    current = base / "current"
    previous = os.readlink(current) if current.is_symlink() else None
    dest = base / snapshot
    if dest.exists():
        verify(dest, expected)
    else:
        with tempfile.TemporaryDirectory(dir=base) as tmp:
            next_gen = Path(tmp) / "ready"
            next_gen.mkdir()
            shutil.copytree(generation / "agent-sessions", next_gen / "agent-sessions", copy_function=link_or_copy)
            shutil.copyfile(generation / "session-catalog.json", next_gen / "session-catalog.json")
            if (generation / "session-coverage.json").is_file():
                shutil.copyfile(generation / "session-coverage.json", next_gen / "session-coverage.json")
            next_gen.rename(dest)
    with tempfile.TemporaryDirectory(dir=base) as tmp:
        receipt = Path(tmp) / "verification.json"
        receipt.write_text(json.dumps({"schema": 1, "snapshot": snapshot, "catalog_sha256": expected}) + "\n")
        receipt.replace(dest / "verification.json")
        link = Path(tmp) / "next"
        link.symlink_to(dest.name)
        link.replace(current)
    # Already-open file handles survive rotation. Keep the previous tree for readers.
    for generation_dir in base.iterdir():
        if (generation_dir.name not in (previous, snapshot) and re.fullmatch("[a-f0-9]{64}", generation_dir.name)
                and not generation_dir.is_symlink() and (generation_dir / "session-catalog.json").is_file()):
            shutil.rmtree(generation_dir)
