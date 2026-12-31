"""Private two-guest rehearsal of scheduled status checks against a reviewed round."""
from contextlib import closing, contextmanager, redirect_stdout
from hashlib import sha256
import io
import json
from mailbox import Maildir
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace


def projection(path):
    """Re-evaluate the real clocks on every poll. Never update a saved receipt."""
    from archive_operator import summarize_fleet
    from archive_query import watch_status
    from exporters.session_files import coverage_marks, coverage_problems

    data = json.loads(path.read_bytes())
    policy, report = data["policy"], data["report"]
    if not report["finished"] or set(report["receipts"]) != set(data["evidence"]):
        raise ValueError("Incomplete review")
    # This projection has stripped deployment paths and names. Its revision
    # binds that smaller policy only, as in the scheduled recovery test.
    report["revision"] = sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()
    for name, receipt in report["receipts"].items():
        marks = coverage_marks(coverage_problems({"id": name}, data["evidence"][name]))
        receipt.update(coverage_marks=marks[:512], coverage_overflow=len(marks) > 512)
    return watch_status(summarize_fleet(policy, report))


def probe():
    """Run the standard watcher with an isolated mailbox and ephemeral SSH identity."""
    from exporters.archive_alert import run
    from hourly_transport import _command

    root = Path(os.environ["RUNTIME_DIRECTORY"]).resolve(strict=True)
    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
    route = json.loads((credentials / "route").read_bytes())
    expected = route.pop("expected_cohort")
    config = root / "config"
    args = SimpleNamespace(local=False, hourly=True, state=root / "notice.json", config=config,
                           delivery=None, recipient="postmaster@localhost", test=True)

    @contextmanager
    def transport(args):
        with closing(Maildir(root / "inbox")) as box:
            yield args.recipient, box.add

    # systemd can present credentials as 0440. Scope this rehearsal's
    # disposable key to the invoking UID for the duration of one call.
    with tempfile.TemporaryDirectory(dir=root) as folder, redirect_stdout(io.StringIO()):
        identity = Path(folder) / "reader"
        identity.write_bytes((credentials / "reader").read_bytes())
        route.update(identity=str(identity), known_hosts=str(credentials / "known"))
        command = _command(route, operation="session-fleet-watch")
        config.write_text(json.dumps(dict(archive_status_command=command, expected_cohort=expected)))
        run(args, transport=transport)
    with closing(Maildir(root / "inbox")) as box:
        count = len(box)
    state = json.loads(args.state.read_bytes()) if args.state.exists() else {}
    with (root / "checks").open("a") as stream:
        stream.write(json.dumps(dict(delivered=count, marks=len(state.get("details", [])),
                                     active=state.get("active", []))) + "\n")


if __name__ == "__main__":
    os.umask(0o077)
    if os.geteuid() == 0:
        raise SystemExit(1)
    if sys.argv[1:] == ["probe"]:
        probe()
    elif len(sys.argv) == 3 and sys.argv[1] == "serve" and os.getenv("SSH_ORIGINAL_COMMAND") == "session-fleet-watch":
        print(json.dumps(projection(Path(sys.argv[2]))))
    else:
        raise SystemExit(1)
