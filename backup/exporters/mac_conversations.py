"""Bounded per-capture Mac producer census. Never search the home recursively."""
from fnmatch import fnmatchcase
import os
from pathlib import Path
import re
import stat

STANDARD = Path(".local/share/goose/sessions/sessions.db")
# Each root is a producer data layout, not an application or operator name.
ROOTS = (
    ".local/share/goose", ".config/goose", ".goose",
    "Library/Application Support/Block/goose", "Library/Application Support/goose",
    ".local/share/goose/profiles/*", ".config/goose/*", ".goose/*",
    ".local/share/*/native/*", ".local/share/*/native", ".local/share/*",
    ".local/share/*/*/agent", ".local/share/*/agent", ".local/share/*/goose",
    ".local/share/*/profiles/*", ".local/share/*/native/*/profiles/*",
    ".local/share/*/profiles/*/native/*", ".config/goose/profiles/*",
    ".goose/profiles/*", "Library/Application Support/Block/goose/profiles/*",
)
# Only these conversation files are added to the existing private selectors.
FILES = {
    "codex": ("sessions/**/rollout-*.jsonl", "archived_sessions/**/rollout-*.jsonl"),
    "claude-code": ("projects/*/*.jsonl", "projects/*/*/precompact.json", "projects/*/*/subagents/*.jsonl",
                    "projects/*/*/subagents/workflows/*/*.jsonl",
                    "projects/*/*/tool-results/*.txt", "projects/*/*/workflows/**/*.jsonl",
                    "projects/*/*/workflows/**/*.json", "projects/*/*/workflows/**/*.md"),
    "pi": ("sessions/**/*.jsonl",),
    "pi-bridge": ("**/*.jsonl",),
    "spork": ("spork_*.json",),
    "vscode-chat": tuple(f"{folder}/*.{ext}" for folder in (
        "workspaceStorage/*/chatSessions", "globalStorage/emptyWindowChatSessions",
        "globalStorage/transferredChatSessions") for ext in ("json", "jsonl")),
    "copilot": ("session-state/*/events.jsonl",),
    "gemini": ("tmp/*/chats/session-*.json",),
    "continue": ("sessions/*.json",),
}
PROFILES = {
    "codex": (".codex", ".codex/profiles/*", ".local/share/*/native/*/codex-home",
              ".local/share/*/profiles/*/codex-home", ".local/share/*/native/*/.codex",
              ".bb/plugins/environment-personal-workspace/host-data/workspaces/*/private/codex-home"),
    "claude-code": (".claude", ".claude/profiles/*", ".local/share/*/native/*/config",
                    ".local/share/*/profiles/*/config", ".local/share/*/native/*/.claude"),
    "pi": (".pi/agent", ".pi/profiles/*/agent", ".bb/plugins/provider-pi/bridge-data",
           ".omp/agent", ".prime/agent", ".local/share/*/native/*/agent"),
    "pi-bridge": (".bb/pi-bridge-sessions",),
    "spork": (".bb/plugins/spork/bridge-data",),
    "copilot": (".copilot", ".copilot/profiles/*"),
    "gemini": (".gemini", ".gemini/profiles/*"),
    "continue": (".continue", ".continue/profiles/*"),
    "vscode-chat": ("Library/Application Support/Code/User", "Library/Application Support/Code/User/profiles/*",
                    ".config/Code/User", ".config/Code/User/profiles/*",
                    ".config/Cursor/User", ".config/Cursor/User/profiles/*",
                    ".config/Code - OSS/User", ".config/Code - OSS/User/profiles/*",
                    "Library/Application Support/Cursor/User", "Library/Application Support/Cursor/User/profiles/*"),
}


# Directories that hold the sessions of each producer, relative to its root.
SESSION_DIRS = {"codex": ("sessions", "archived_sessions"), "claude-code": ("projects",), "pi": ("sessions",),
                "pi-bridge": (".",), "spork": (".",), "copilot": ("session-state",), "gemini": ("tmp",),
                "continue": ("sessions",), "vscode-chat": ("workspaceStorage", "globalStorage")}
# These producers keep other data beside their transcripts.
TRANSCRIPT_FOLDERS = {"gemini": {"chats"}, "vscode-chat": {"chatSessions", "emptyWindowChatSessions",
                                                           "transferredChatSessions"}}
TRANSCRIPT = re.compile(r"\.(jsonl|ndjson|json)(\.(zst|gz|br|xz))?$", re.I)
SIDECARS = ("sessions-index.json", "*.meta.json")


SECRET_WORDS = r"credentials?|creds?|secrets?|tokens?|passwords?|cookies?|api[-_]?keys?|oauth"


def secret(name):
    """Credentials only. Project folders carry ordinary words such as auth or test."""
    lower = name.casefold()
    # A database journal or an unfinished replacement holds the same secrets.
    base = re.sub(r"(-wal|-shm|-journal|~|[-_.](tmp|temp|swp|bak|backup|old|orig|new|copy)[-_.\w]*|\.\d+)$", "", lower)
    if base != lower and secret(base):
        return True
    return bool(
        lower in {".ssh", ".aws", ".gnupg", ".netrc", ".npmrc", ".pypirc", "keychains", "credentials", "secrets",
                  "settings.json", "google_accounts.json", "hosts.yml"}
        or lower.startswith(".env") or lower.endswith((".pem", ".p12", ".pfx", ".key", ".keychain-db"))
        or re.fullmatch(r"id_(rsa|dsa|ecdsa|ed25519)([-_.].*)?", lower)
        or re.search(r"service[-_]?account.*\.json$", lower)
        or re.fullmatch(rf"\.?([a-z]+[-_])*({SECRET_WORDS})(\.(txt|csv|env))?", lower)
        or re.search(rf"(^|[-_.])({SECRET_WORDS}|auth)([-_.].*)?"
                     r"\.(json|ya?ml|toml|ini|cfg|conf|env|db|sqlite3?|bak|backup|old|orig)$", lower))


def protected(name):
    """Also leave test and backup copies out of the wildcard search for producers."""
    lower = name.casefold()
    return bool(secret(name) or re.search(r"(^|[-_.])(credential[s]?|secret[s]?|tokens?|keychain|passwords?|auth)([-_.]|$)", lower)
            or "warp" in lower
            or re.search(r"(^|[-_.])(stage|staging|test|scratch|backup|temp)([-_.]|$)", name, re.I)
            or lower in {"agent-conversation-archive", "agent-archive", "home-lab"})


def excluded(name):
    return name.startswith(".") or protected(name)


def lacks_agent_directory(link):
    """Check a local version alias without following it into a producer tree."""
    # A wildcard may encounter an application's current release pointer.
    # Only inspect directory metadata below the same application directory.
    # Fail closed on broken links, competing changes and unexpected layouts.
    from contextlib import ExitStack

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = link.parent
    if excluded(parent.name) or excluded(link.name):
        return False
    try:
        with ExitStack() as stack:
            base = os.open(parent, flags)
            stack.callback(os.close, base)
            seen = {}
            name = link.name
            for _ in range(3):
                before = os.stat(name, dir_fd=base, follow_symlinks=False)
                if not stat.S_ISLNK(before.st_mode):
                    return False
                seen[name] = before
                target = Path(os.readlink(name, dir_fd=base))
                parts = target.relative_to(parent).parts
                if not parts or any(p == ".." or excluded(p) for p in parts):
                    return False
                if len(parts) == 1 and stat.S_ISLNK(os.stat(parts[0], dir_fd=base, follow_symlinks=False).st_mode):
                    name = parts[0]
                    continue
                folder = base
                for piece in parts:
                    folder = os.open(piece, flags, dir_fd=folder)
                    stack.callback(os.close, folder)
                try:
                    os.stat("agent", dir_fd=folder, follow_symlinks=False)
                except FileNotFoundError:
                    return all(os.path.samestat(info, os.stat(k, dir_fd=base, follow_symlinks=False))
                               for k, info in seen.items())
                return False
    except (OSError, ValueError):
        return False
    return False


def candidates(root, pattern, issues, links, skipped):
    """Descend literal components directly. Never follow a link into another root."""
    paths = [root]
    doubtful = set()
    for part in Path(pattern).parts:
        next_paths = []
        for parent in paths:
            try:
                if part == "*":
                    with os.scandir(parent) as entries:
                        children = [parent / e.name for e in entries]
                else:
                    children = [parent / part]
                for path in children:
                    try:
                        mode = path.lstat().st_mode
                    except (FileNotFoundError, NotADirectoryError):
                        continue
                    if stat.S_ISLNK(mode):
                        if (pattern.startswith(".local/share/*/*/agent/") and part == "*"
                                and len(path.relative_to(root).parts) == 4 and lacks_agent_directory(path)):
                            continue
                        links.add(path)
                    elif stat.S_ISDIR(mode):
                        next_paths.append(path)
                        if parent in doubtful or (part == "*" and excluded(path.name)):
                            doubtful.add(path)
            except PermissionError:
                issues.add(str(parent.relative_to(root)))
        paths = next_paths
    # Name the producers this search leaves out. A silent skip looks like coverage.
    skipped.update(p for p in paths if p in doubtful)
    return [p for p in paths if p not in doubtful]


def inventory(root, rules):
    issues, stores, profiles, links = set(), set(), [], set()
    skipped, folders, odd = set(), set(), set()
    profile_links = {agent: set() for agent in PROFILES}
    for agent, patterns in PROFILES.items():
        for pattern in patterns:
            for directory in candidates(root, pattern, issues, profile_links[agent], skipped):
                profiles.append(dict(agent=agent, root=str(directory.relative_to(root)),
                                     literal_root=True, files=list(FILES[agent])))
    roots = list(ROOTS)
    for relative in rules.get("goose_path_roots", []):
        path = Path(relative)
        if (path.is_absolute() or not path.parts or ".." in path.parts
                or any(c in relative for c in "*?[") or any(
                    excluded(p.lstrip(".")) or p in {".bb", ".ssh", ".aws", "Keychains"}
                    for p in path.parts)):
            raise ValueError("Expected an enrolled home-relative Goose root")
        roots.append(relative)
    for pattern in roots:
        for suffix in ("data/sessions", "sessions"):
            for directory in candidates(root, f"{pattern}/{suffix}", issues, links, folders):
                try:
                    with os.scandir(directory) as entries:
                        for entry in entries:
                            relative = Path(entry.path).relative_to(root)
                            if entry.name == "sessions.db" and entry.is_file(follow_symlinks=False):
                                stores.add(relative)
                            elif entry.name.endswith((".sqlite", ".db", ".sqlite3")):
                                issues.add(str(relative))
                            elif entry.name.endswith(".jsonl"):
                                # Goose wrote one stream per session before its database.
                                odd.add(relative)
                except PermissionError:
                    issues.add(str(directory.relative_to(root)))
    for relative in rules.get("goose_path_roots", []):
        if not any(db.is_relative_to(relative) for db in stores):
            issues.add(relative)
    # Some launchers expose an alternate data link to an already
    # discovered store. Compare the link text only, never traverse it.
    known = {root / store for store in stores}
    skipped.update(folder / "sessions.db" for folder in folders if (folder / "sessions.db").is_file())
    aliases = []
    for link in sorted(links):
        target = Path(os.path.abspath(link.parent / os.readlink(link)))
        if any(target in path.parents for path in known):
            aliases.append(str(link.relative_to(root)))
        else:
            issues.add(str(link.relative_to(root)))
    # A store beside a linked profile does not account for the profile's sessions.
    for agent, linked in profile_links.items():
        captured = {root / profile["root"] for profile in profiles if profile["agent"] == agent}
        for link in sorted(linked):
            target = Path(os.path.abspath(link.parent / os.readlink(link)))
            (aliases.append if target in captured else issues.add)(str(link.relative_to(root)))
    return stores, profiles, sorted(issues), sorted(set(aliases)), sorted(str(p.relative_to(root)) for p in skipped), odd


def unmatched(root, profiles, known, issues):
    """Transcript-like files in a session directory that no rule selects."""
    found = set()

    def unreadable(error):
        if not isinstance(error, FileNotFoundError):
            issues.append(str(Path(error.filename).relative_to(root)))

    for profile in profiles:
        for folder in SESSION_DIRS.get(profile["agent"], ()):
            holders = TRANSCRIPT_FOLDERS.get(profile["agent"])
            start = root / profile["root"] / folder
            # os.walk follows its top argument even when followlinks is false.
            try:
                if start.is_symlink():
                    issues.append(str(start.relative_to(root)))
                    continue
            except OSError as error:
                unreadable(error)
                continue
            for parent, _, names in os.walk(start, onerror=unreadable):
                if holders and not holders & set(Path(parent).relative_to(root).parts):
                    continue
                for name in names:
                    relative = (Path(parent) / name).relative_to(root)
                    if (TRANSCRIPT.search(name) and relative not in known
                            and not any(fnmatchcase(name, pattern) for pattern in SIDECARS)):
                        found.add(relative)
    return found


EXACT = ("issues", "lost_members", "missing", "regressed", "rewritten")
PATTERNS = ("protected_files", "skipped", "unclassified", "unmatched")


def validate_reviewed(reviewed):
    if (not isinstance(reviewed, dict) or set(reviewed) - {*EXACT, *PATTERNS}
            or not all(isinstance(names, list) and all(isinstance(n, str) and n for n in names)
                       for names in reviewed.values())):
        raise ValueError("Invalid reviewed coverage list")
    # The exact kinds are compared literally: a wildcard there accepts nothing.
    # Each pattern names at least one folder, or one exact file.
    for name in (name for kind in PATTERNS for name in reviewed.get(kind, [])):
        parts = Path(name).parts
        literal = [part for part in parts if not any(c in part for c in "*?[")]
        if not literal or (literal == [parts[-1]] and len(parts) > 1):
            raise ValueError("Unbounded reviewed pattern")
    return reviewed


def accepted(name, patterns):
    return any(fnmatchcase(name, pattern) for pattern in patterns)


def outstanding(report):
    """What a person still has to look at, after the reviewed list."""
    reviewed = report.get("reviewed", {})
    result = {kind: sorted(set(report.get(kind, ())) - set(reviewed.get(kind, ()))) for kind in EXACT}
    # A reviewed path issue cannot approve a different database at that path.
    if report.get("changed_stores"):
        result["issues"] = sorted(set(result["issues"]) | set(report["changed_stores"]))
    result.update({kind: sorted(n for n in report.get(kind, ()) if not accepted(n, reviewed.get(kind, ())))
                   for kind in PATTERNS})
    return {kind: names for kind, names in result.items() if names}
