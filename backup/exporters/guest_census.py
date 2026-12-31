"""Inspect eligible Linux homes through an enrolled, pinned SSH or guest-agent route."""
import argparse
import base64
import ipaddress
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
import zlib


def direct_census(machine, route):
    """A dedicated key runs only the installed census on this Linux producer."""
    if (not re.fullmatch(r"[A-Za-z0-9_-]+", machine)
            or not isinstance(route, dict)
            or set(route) != {"address", "user", "identity", "known_hosts"}
            or not all(isinstance(v, str) for v in route.values())
            or not re.fullmatch(r"[a-z_][a-z0-9_-]*", route["user"])
            or not all(Path(route[k]).is_absolute() for k in ("identity", "known_hosts"))
            or any(c in route["known_hosts"] for c in " %\t\r\n")):
        raise ValueError("Invalid direct census route")
    address = str(ipaddress.ip_address(route["address"]))
    command = ["ssh", "-F", "/dev/null", "-T", "-oBatchMode=yes",
               "-oStrictHostKeyChecking=yes", "-oIdentitiesOnly=yes", "-oIdentityAgent=none",
               "-oClearAllForwardings=yes", "-oConnectTimeout=10", "-oGlobalKnownHostsFile=/dev/null",
               "-oHostKeyAlias=" + machine, "-oUserKnownHostsFile=" + route["known_hosts"],
               "-i", route["identity"], "--", route["user"] + "@" + address, "session-census"]
    request = secrets.token_hex(16)
    raw = subprocess.check_output(command, input=request.encode("ascii"), timeout=75, stderr=subprocess.DEVNULL)
    return checked_report(machine, request, raw)


def checked_report(machine, request, raw):
    report = json.loads(raw)
    if (not isinstance(report, dict) or report.get("producer") != machine
            or report.get("request") != request or report.get("system_scope") is not True
            or type(report.get("homes")) is not int or report["homes"] < 1):
        raise ValueError("Census does not match the enrolled producer and request")
    return report


def serve(machine, stream):
    """Forced command. Accept no paths, policy or executable code from SSH."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", machine):
        raise ValueError("Invalid census enrollment")
    request = stream.read(33)
    if not re.fullmatch(rb"[0-9a-f]{32}", request):
        raise ValueError("Invalid census request")
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from session_census import system_homes
    return dict(system_homes(), producer=machine, request=request.decode("ascii"))


def payload(*, login_only=False):
    # Execute the same read-only inspection in memory, without installing
    # modules, copying configuration or exporting paths from the guest.
    lines = ["import sys,types,zlib,base64"]
    for name in ("mac_conversations", "session_files", "session_tree", "session_census"):
        code = Path(__file__).with_name(name + ".py").read_bytes()
        encoded = base64.b64encode(zlib.compress(code))
        lines.append(f"m=sys.modules[{name!r}]=types.ModuleType({name!r})")
        lines.append(f"exec(zlib.decompress(base64.b64decode({encoded!r})),vars(m))")
    reader = "login_home" if login_only else "system_homes"
    lines.append(f"import json;print(json.dumps(m.{reader}()))")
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
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("route", nargs="?", type=Path)
    mode.add_argument("--serve", metavar="PRODUCER")
    args = parser.parse_args()
    try:
        print(json.dumps(serve(args.serve, sys.stdin.buffer) if args.serve else inspect(json.loads(args.route.read_bytes()))))
    except Exception as exc:
        sys.exit(f"Guest census failed ({type(exc).__name__})")
