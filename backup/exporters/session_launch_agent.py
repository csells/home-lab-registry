"""Build a private per-user macOS schedule for an enrolled session sender."""
import argparse
import json
import os
from pathlib import Path
import plistlib
import re
import sys


def build(config, label):
    if not re.fullmatch(r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+", label):
        raise ValueError("Invalid launch agent label")
    if config.is_symlink() or config.stat().st_uid != os.getuid() or config.stat().st_mode & 0o077:
        raise ValueError("Use a private sender configuration")
    config = config.resolve(strict=True)
    state = Path(json.loads(config.read_bytes())["state"]).resolve(strict=True)
    if state.stat().st_uid != os.getuid() or state.stat().st_mode & 0o077:
        raise ValueError("Use a private sender state directory")
    sender = Path(__file__).resolve().with_name("fleet_sender.py")
    return dict(Label=label, ProgramArguments=[sys.executable, "-E", "-s", "-B", str(sender), str(config)],
                WorkingDirectory=str(state), Umask=0o077, RunAtLoad=True, StartInterval=300,
                EnvironmentVariables={"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"},
                StandardOutPath="/dev/null", StandardErrorPath="/dev/null",
                ProcessType="Background", ExitTimeOut=45)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("label")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    schedule = build(args.config, args.label)
    with args.output.open("xb") as file:
        plistlib.dump(schedule, file)
