"""Inspect eligible Linux homes through an enrolled, pinned SSH or guest-agent route."""
import argparse
import base64
import ipaddress
import json
from pathlib import Path
import re
import subprocess
import sys
import zlib


def payload():
    # Execute the same read-only inspection in memory, without installing
    # modules, copying configuration or exporting paths from the guest.
    lines = ["import sys,types,zlib,base64"]
    for name in ("mac_conversations", "session_files", "session_tree", "session_census"):
        code = Path(__file__).with_name(name + ".py").read_bytes()
        encoded = base64.b64encode(zlib.compress(code))
        lines.append(f"m=sys.modules[{name!r}]=types.ModuleType({name!r})")
        lines.append(f"exec(zlib.decompress(base64.b64decode({encoded!r})),vars(m))")
    lines.append("import json;print(json.dumps(m.system_homes()))")
    return "\n".join(lines).encode()


def inspect(route):
    mode = route["transport"]
    ssh = route["ssh"]
    if (not isinstance(ssh, list) or not ssh or not all(isinstance(v, str) for v in ssh)
            or Path(ssh[0]).name != "ssh" or "-oStrictHostKeyChecking=yes" not in ssh
            or "-oBatchMode=yes" not in ssh or not any(v.startswith("-oUserKnownHostsFile=") for v in ssh)):
        raise ValueError("Use the pinned operator SSH route")

    def run(command, data=b""):
        return json.loads(subprocess.check_output([*ssh, command], input=data, timeout=50, stderr=subprocess.DEVNULL))

    python = "/usr/bin/python3 -I -B -"
    if mode == "direct":
        return run("sudo -n " + python, payload())
    guest = str(route["guest_id"])
    if not re.fullmatch("[1-9][0-9]{1,8}", guest):
        raise ValueError("Invalid guest identifier")
    expected = str(ipaddress.ip_address(route["address"]))
    if mode == "qemu":
        interfaces = run(f"sudo -n qm guest cmd {guest} network-get-interfaces")
        if not any(ip.get("ip-address") == expected for net in interfaces for ip in net.get("ip-addresses", [])):
            raise ValueError("Guest binding changed")
        reply = run(f"sudo -n qm guest exec {guest} --pass-stdin 1 --timeout 40 -- " + python, payload())
        if reply.get("exitcode") != 0 or reply.get("out-truncated"):
            raise ValueError("Incomplete guest census")
        return json.loads(reply["out-data"])
    if mode == "lxc":
        prefix = f"sudo -n pct exec {guest} -- "
        if not any(ip.get("local") == expected for net in run(prefix + "ip -j addr") for ip in net["addr_info"]):
            raise ValueError("Container binding changed")
        return run(prefix + python, payload())
    raise ValueError("Unknown guest transport")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("route", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(inspect(json.loads(args.route.read_bytes()))))
    except Exception as exc:
        sys.exit(f"Guest census failed ({type(exc).__name__})")
