"""Generate a private query socket for a staged combined archive."""
import argparse
import os
from pathlib import Path
import re


def render(writer, login, directory, independent=False):
    if writer == login or "root" in (writer, login) or not all(
            re.fullmatch("[a-z_][a-z0-9_-]{0,30}", user) for user in (writer, login)):
        raise ValueError("Require separate non-root writer and review accounts")
    code = Path(__file__).resolve().parent
    name = "session-independent" if independent else "session-review"
    mode = "--independent" if independent else "--unified"
    target = code.parent / ("standalone/archive" if independent else "unified")
    if independent and (any((target / p).exists() for p in (".materializing", ".shared-rehearsal"))
                        or not (target / "library/current").is_symlink()
                        or not (target / "work/drive-index.json").is_file()):
        raise ValueError("Require a published independent archive")
    mounts = [code, target / "work", target / "library"]
    if any(not re.fullmatch(r"/home/[a-zA-Z0-9_.-]+/[a-zA-Z0-9_./-]+", str(p))
           or p.resolve(strict=True) != p for p in mounts):
        raise ValueError("Expected a private candidate under /home")
    directory.mkdir(mode=0o700)
    (directory / f"{name}.socket").write_text(f"""[Unit]
Description=Private session review
Wants={name}-catalog.service
RequiresMountsFor={target}

[Socket]
ListenStream=/run/{name}.sock
SocketUser={login}
SocketMode=0600
Accept=yes
MaxConnections=4
RemoveOnStop=yes

[Install]
WantedBy=sockets.target
""")
    # On the last writable close SQLite normally unlinks the WAL and
    # shared-memory files. A reader with a read-only mount cannot create them.
    (directory / f"{name}-catalog.service").write_text(f"""[Unit]
Description=Keep the session catalog available to read-only queries
PartOf={name}.socket
RequiresMountsFor={target}

[Service]
User={writer}
Type=notify
UMask=0077
NoNewPrivileges=yes
PrivateTmp=yes
PrivateDevices=yes
PrivateNetwork=yes
ProtectSystem=strict
ProtectHome=tmpfs
BindReadOnlyPaths={code}
BindPaths={target}/work
RestrictAddressFamilies=AF_UNIX
Restart=on-failure
RestartSec=3s
ExecStart=/usr/bin/python3 -I -B {code}/session_review_catalog.py {mode}
""")
    (directory / f"{name}@.service").write_text(f"""[Unit]
Description=Read-only session query
Requires={name}-catalog.service
After={name}-catalog.service

[Service]
User={writer}
UMask=0077
NoNewPrivileges=yes
PrivateTmp=yes
PrivateNetwork=yes
PrivateDevices=yes
ProtectSystem=strict
ProtectHome=tmpfs
BindReadOnlyPaths={' '.join(map(str, mounts))}
RestrictAddressFamilies=AF_UNIX
LimitNOFILE=8192
StandardInput=socket
StandardOutput=socket
StandardError=null
RuntimeMaxSec=3min
Environment=SSH_ORIGINAL_COMMAND=session-query HOME=/tmp
ExecStart=/usr/bin/python3 -I -B {code}/review_session_seed.py {mode}
""")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("writer")
    parser.add_argument("login")
    parser.add_argument("directory", type=Path)
    parser.add_argument("--independent", action="store_true")
    os.umask(0o077)
    render(**vars(parser.parse_args()))
