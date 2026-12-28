"""Bounded per-capture Mac producer census. Never search the home recursively."""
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
    "claude-code": ("projects/*/*.jsonl", "projects/*/*/subagents/*.jsonl",
                    "projects/*/*/tool-results/*.txt", "projects/*/*/workflows/**/*.jsonl",
                    "projects/*/*/workflows/**/*.json", "projects/*/*/workflows/**/*.md"),
    "pi": ("sessions/**/*.jsonl",),
    "pi-bridge": ("**/*.jsonl",),
    "spork": ("*.json",),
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
                    "Library/Application Support/Cursor/User", "Library/Application Support/Cursor/User/profiles/*"),
}


def protected(name):
    lower = name.casefold()
    return (lower in {".ssh", ".aws", ".gnupg", "keychains", "credentials", "secrets",
                      "auth.json", "credentials.json", "secrets.json", "tokens.json", "settings.json"}
            or lower.startswith(".env") or lower.endswith((".pem", ".p12", ".key"))
            or re.search(r"(^|[-_.])(credential[s]?|secret[s]?|tokens?|keychain|passwords?|auth)([-_.]|$)", lower)
            or "warp" in lower
            or re.search(r"(^|[-_.])(stage|staging|test|scratch|backup|temp)([-_.]|$)", name, re.I)
            or lower in {"agent-conversation-archive", "agent-archive", "home-lab"})


def excluded(name):
    return name.startswith(".") or protected(name)


def candidates(root, pattern, issues, links):
    """Descend literal components directly. Never follow a link into another root."""
    paths = [root]
    for part in Path(pattern).parts:
        next_paths = []
        for parent in paths:
            try:
                if part == "*":
                    with os.scandir(parent) as entries:
                        children = [parent / e.name for e in entries if not excluded(e.name)]
                else:
                    children = [parent / part]
                for path in children:
                    try:
                        mode = path.lstat().st_mode
                    except (FileNotFoundError, NotADirectoryError):
                        continue
                    if stat.S_ISLNK(mode):
                        links.add(path)
                    elif stat.S_ISDIR(mode):
                        next_paths.append(path)
            except PermissionError:
                issues.add(str(parent.relative_to(root)))
        paths = next_paths
    return paths


def inventory(root, rules):
    issues, stores, profiles, links = set(), set(), [], set()
    for agent, patterns in PROFILES.items():
        for pattern in patterns:
            for directory in candidates(root, pattern, issues, links):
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
            for directory in candidates(root, f"{pattern}/{suffix}", issues, links):
                try:
                    with os.scandir(directory) as entries:
                        for entry in entries:
                            relative = Path(entry.path).relative_to(root)
                            if entry.name == "sessions.db" and entry.is_file(follow_symlinks=False):
                                stores.add(relative)
                            elif entry.name.endswith((".sqlite", ".db", ".sqlite3")):
                                issues.add(str(relative))
                except PermissionError:
                    issues.add(str(directory.relative_to(root)))
    for relative in rules.get("goose_path_roots", []):
        if not any(db.is_relative_to(relative) for db in stores):
            issues.add(relative)
    # Some launchers expose an alternate data link to an already
    # discovered store. Compare the link text only, never traverse it.
    known = {root / store for store in stores}
    aliases = []
    for link in sorted(links):
        target = Path(os.path.abspath(link.parent / os.readlink(link)))
        if any(target in path.parents for path in known):
            aliases.append(str(link.relative_to(root)))
        else:
            issues.add(str(link.relative_to(root)))
    return stores, profiles, sorted(issues), aliases
