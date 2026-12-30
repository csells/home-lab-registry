"""Render a source-specific upload socket, worker and restricted SSH authorization."""
import argparse
import base64
import json
import os
from pathlib import Path
import re

from session_fleet import binding


def render(config, source, public_key, writer, login, directory):
    config = config.resolve(strict=True)
    receiver = Path(__file__).resolve().with_name("session_fleet.py")
    settings = json.loads(config.read_bytes())
    binding(settings, source)
    if not re.fullmatch("[a-zA-Z0-9_-]{1,40}", source):
        raise ValueError("Invalid socket name")
    if writer == login or "root" in (writer, login) or not all(
            re.fullmatch("[a-z_][a-z0-9_-]{0,30}", user) for user in (writer, login)):
        raise ValueError("Use separate, unprivileged writer and SSH accounts")
    locations = [receiver, config, *(Path(settings[k]).resolve(strict=True) for k in ("work", "library"))]
    if any(not re.fullmatch(r"/[a-zA-Z0-9_./-]+", str(p)) or p == Path("/") for p in locations):
        raise ValueError("Unsafe systemd path")
    # Separate ReadWritePaths become distinct bind mounts. The indexer
    # needs a hard link from the library into work, including on first append.
    root = locations[2].parent
    if (locations[3].parent != root or config.parent != root
            or locations[2:] != [root / "work", root / "library"]
            or len(root.parts) < 4 or receiver.is_relative_to(root)
            or locations[2].stat().st_dev != locations[3].stat().st_dev):
        raise ValueError("Use dedicated sibling work and library directories beside the receiver config")
    algorithm, key, *_ = public_key.read_text().split()
    if algorithm != "ssh-ed25519" or len(base64.b64decode(key, validate=True)) != 51:
        raise ValueError("Expected a dedicated public key")
    name = "session-export-" + source
    socket = "/run/" + name + ".sock"
    directory.mkdir(mode=0o700)
    (directory / (name + ".socket")).write_text(f"""[Unit]
Description=Private session upload for {source}

[Socket]
ListenStream={socket}
SocketUser={login}
SocketMode=0600
Accept=yes
MaxConnections=1
RemoveOnStop=yes

[Install]
WantedBy=sockets.target
""")
    (directory / (name + "@.service")).write_text(f"""[Unit]
Description=Receive session changes from {source}
RequiresMountsFor={root}

[Service]
User={writer}
UMask=0077
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ReadWritePaths={root}
ReadOnlyPaths={config}
RestrictAddressFamilies=AF_UNIX
LimitNOFILE=4096
StandardInput=socket
StandardOutput=socket
StandardError=null
RuntimeMaxSec=2h
ExecStart=/usr/bin/python3 -E -s -B {receiver} {config} {source}
""")
    command = (r'test \"$SSH_ORIGINAL_COMMAND\" = session-export && '
               f'exec /usr/bin/socat -t 7200 STDIO UNIX-CONNECT:{socket}')
    (directory / "authorized_keys").write_text(f'restrict,command="{command}" {algorithm} {key}\n')


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("source")
    parser.add_argument("public_key", type=Path)
    parser.add_argument("writer")
    parser.add_argument("login")
    parser.add_argument("directory", type=Path)
    os.umask(0o077)
    render(**vars(parser.parse_args()))
