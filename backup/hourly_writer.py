"""Controller admission for an isolated hourly tree. No destination discovery.

The operator supplies a private, exclusively managed spool, a separately
observed capture digest and a current policy reader. Only the two explicitly
supplied repository handles may append. No purge, retry or scheduling here.
"""
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import tempfile

import hourly_inventory
import hourly_readback
import hourly_retention
from hourly_recovery import canonical, check, parse, pin, sha
from session_seed import check_header


class WriterRepository(hourly_inventory.Repository):
    """Dedicated controller handles. Keep the ordinary browsing handles read-only."""

    def _backup(self, directory, args, guard, *, data=None):
        # Use normal repository locking. Never pass the browse helper's --no-lock
        # option to a writer. Neither secrets nor private progress reach argv/logs.
        env = {name: os.environ[name] for name in ("HOME", "LANG", "SSL_CERT_FILE", "SSL_CERT_DIR")
               if name in os.environ}
        for setting in self.entry.get("env", []):
            name, value = setting.split("=", 1)
            check(name.startswith("RCLONE_") and name not in env, "unsupported-transport")
            env[name] = value
        env.update(PATH="/usr/local/bin:/usr/bin:/bin", TMPDIR=str(directory),
                   RESTIC_REPOSITORY=self.entry["uri"], RESTIC_PASSWORD=self.entry["password"],
                   GOMAXPROCS="2", GOMEMLIMIT="160MiB")
        guard()
        check(self.read_json("cat", "config")["id"] == self.identity, "changed-repository")
        guard()
        command = ["/usr/bin/restic", "--no-cache", "--quiet", "--json", "backup", *args]
        with subprocess.Popen(command, cwd=directory, env=env, start_new_session=True,
                              stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            try:
                while True:
                    try:
                        raw, _ = proc.communicate(input=data, timeout=1)
                        break
                    except subprocess.TimeoutExpired:
                        data = None
                        guard()
            finally:
                if proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGINT)
                        try:
                            proc.communicate(timeout=10)
                        except subprocess.TimeoutExpired:
                            os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
        guard()
        check(proc.returncode == 0 and 0 < len(raw) <= 65536, "unconfirmed-write")
        result = json.loads(raw, object_pairs_hook=hourly_inventory.unique)
        check(result["message_type"] == "summary", "missing-summary")
        return pin(result["snapshot_id"])

    def append_payload(self, folder, parent, guard):
        check(folder.name == "hourly", "wrong-root")
        args = ["--tag", "hourly-originals", "--read-concurrency", "1"]
        if parent is not None:
            args.extend(["--parent", pin(parent)])
        return self._backup(folder.parent, [*args, "--", "hourly"], guard)

    def append_marker(self, directory, snapshot, expected, guard, verified):
        check(isinstance(verified, hourly_readback.Verified) and verified.snapshot == snapshot
              and verified.receipt == expected and verified.policy == guard(), "wrong-readback")
        marker = canonical(dict(schema=3, snapshot=pin(snapshot), capture_sha256=pin(expected),
                                kind="hourly-originals", source_times=hourly_inventory.source_times(verified.heads)))
        hourly_inventory.parse_marker(marker)
        return self._backup(directory, ["--tag", "verified-hourly", "--stdin",
                                        "--stdin-filename", "archive-verified.json"], guard, data=marker)


def _directory(path):
    info = path.lstat()
    check(path.is_absolute() and path.resolve(strict=True) == path and stat.S_ISDIR(info.st_mode)
          and info.st_uid == os.geteuid() and not info.st_mode & 0o077, "private-directory")
    return info.st_dev, info.st_ino, info.st_ctime_ns


@contextmanager
def exclusive(root):
    """The same private controller root must span all runs for this pair."""
    identity = _directory(root)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check(_directory(root) == identity, "changed-root")
        yield
    finally:
        os.close(fd)


def _identity(info):
    check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid()
          and not info.st_mode & 0o227, "unsafe-member")
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size


def _inspect(path, limit, guard, digest=None):
    guard()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
        identity = _identity(os.fstat(source.fileno()))
        check(identity[-1] <= limit, "member-size")
        if digest is None:
            result = source.read(limit + 1)
            check(len(result) == identity[-1], "member-changed")
        else:
            check(identity[-1] == limit, "member-size")
            first = source.read(32)
            check_header(first)
            checksum = hashlib.sha256(first)
            for chunk in iter(lambda: source.read(8 << 20), b""):
                guard()
                checksum.update(chunk)
            check(checksum.hexdigest() == pin(digest), "payload-digest")
            result = None
        check(_identity(path.lstat()) == identity, "member-changed")
    return identity, result


def _layout(folder):
    check(folder.name == "hourly", "wrong-root")
    root = _directory(folder)
    check({p.name for p in folder.iterdir()} == {"objects", "manifests", "capture.json", "cut.z"},
          "wrong-layout")
    return root, _directory(folder / "objects"), _directory(folder / "manifests")


def _members(folder, sizes):
    check({p.name for p in folder.iterdir()} == sizes.keys(), "payload-members")
    result = {}
    for digest, size in sizes.items():
        identity = _identity((folder / pin(digest)).lstat())
        check(identity[-1] == size, "member-size")
        result[digest] = identity
    return result


@dataclass(frozen=True)
class Seal:
    """In-process cache identities only. Never deserialize from a sender."""
    receipt: str
    policy: str
    objects: dict
    hashed: int


def _check_retained_predecessor(previous, retention, current_policy):
    # The next cut could restore a missing reference and hide a gap in
    # the predecessor. Check the committed view before opening the source.
    if previous is not None and retention is not None:
        hourly_retention.verify(previous, *retention, current_policy)


def preflight(folder, expected, current_policy, previous=None, cached=None, *, files_only, retention=None):
    """Withhold the entire directory until the catalog and exact payload agree."""
    _check_retained_predecessor(previous, retention, current_policy)
    return _prepare(folder, expected, current_policy, previous, cached, files_only, None, None, retention=retention)


@dataclass(frozen=True)
class ViewResult:
    """Transfer counters only. Never mix virtual inodes with cached file seals."""
    hashed: int
    transfers: int
    peak: int


def _prepare(folder, expected, current_policy, previous, cached, files_only, stack, fetch, *, retention=None):
    policy = pin(current_policy())

    def guard():
        check(current_policy() == policy, "changed-policy")

    dirs = _layout(folder)
    capture_id, raw = _inspect(folder / "capture.json", 8 << 20, guard)
    check(sha(raw) == pin(expected), "wrong-receipt")
    packed_id, packed = _inspect(folder / "cut.z", 385 << 20, guard)
    sidecars = {}

    def manifest(digest, size):
        check(0 < size <= 32 << 20, "manifest-size")
        identity, data = _inspect(folder / "manifests" / pin(digest), size, guard)
        sidecars[digest] = identity
        return data

    review = hourly_readback.review_catalog(raw, packed, expected, current_policy, manifest, previous,
                                             files_only=files_only)
    guard()
    check(review.policy == policy, "changed-policy")
    if retention is not None:
        hourly_retention.verify(review, *retention, current_policy)
    check(_members(folder / "manifests", review.manifests) == sidecars, "changed-manifests")
    if fetch is not None:
        from hourly_view import mounted

        check(cached is None, "unexpected-cache")
        prior = previous.objects if previous else {}
        check(all(review.sizes.get(d) == n for d, (n, _) in prior.items()), "changed-object-size")
        view = stack.enter_context(mounted(folder / "objects", review.sizes, prior, fetch, guard, expected))
        mounted_dirs = _layout(folder)
        check(mounted_dirs[::2] == dirs[::2], "changed-spool")
        dirs = mounted_dirs
        members = _members(folder / "objects", review.sizes)
        result = view
    else:
        members = _members(folder / "objects", review.sizes)
        reusable = {}
        if cached is not None:
            check(isinstance(cached, Seal) and isinstance(previous, hourly_readback.Predecessor)
                  and cached.policy == policy and cached.receipt == previous.receipt
                  and cached.objects.keys() == previous.objects.keys(), "unbound-cache")
            reusable = cached.objects
        hashed = 0
        for digest, identity in members.items():
            if reusable.get(digest) != identity:
                observed, _ = _inspect(folder / "objects" / digest, review.sizes[digest], guard, digest)
                check(observed == identity, "member-changed")
                hashed += 1
        result = Seal(expected, policy, members, hashed)

    def unchanged():
        guard()
        check(_layout(folder) == dirs and _identity((folder / "capture.json").lstat()) == capture_id
              and _identity((folder / "cut.z").lstat()) == packed_id
              and _members(folder / "manifests", review.manifests) == sidecars
              and _members(folder / "objects", review.sizes) == members, "changed-spool")
        guard()

    unchanged()
    return result, unchanged


def protect(root, folder, expected, current_policy, payload, witness, ledger, prior, pairs,
            *, files_only, previous=None, cached=None, on_pending=None, fetch=None, channel=None, retention=None,
            scratch=None):
    """Advance an explicitly provisioned pair under the operator's writer lock.

    The prior head and capture digest must come from independent custody.
    Neither a failed append nor a lost response starts a second backup.
    """
    with exclusive(root):
        return _protect(root, folder, expected, current_policy, payload, witness, ledger, prior, pairs,
                        files_only=files_only, previous=previous, cached=cached, on_pending=on_pending,
                        fetch=fetch, channel=channel, retention=retention, scratch=scratch)


def _protect(root, folder, expected, current_policy, payload, witness, ledger, prior, pairs,
             *, files_only, previous=None, cached=None, on_pending=None, fetch=None, lease=None, channel=None,
             retention=None, scratch=None):
    check(folder.is_relative_to(root) and folder != root, "outside-spool")
    if scratch is not None:
        _directory(scratch)
        check(not scratch.is_relative_to(folder), "scratch-inside-payload")
    pairs = tuple(tuple(row) for row in pairs)
    policy = pin(current_policy())
    authority = (payload.identity, witness.identity, policy)
    initial = hourly_inventory.start_chain(*authority)
    check(pin(expected) not in {r[2] for r in pairs}, "duplicate-receipt")
    check(ledger("basis") == pin(prior), "changed-controller")

    def guard():
        check(current_policy() == policy, "changed-policy")
        return policy

    if pairs:
        tip = hourly_inventory.pinned_tip(payload, witness, guard, pairs, prior)
        check(isinstance(previous, hourly_readback.Predecessor)
              and previous.repository == payload.identity and previous.policy == policy
              and previous.files_only is files_only and tip["files_only"] is files_only
              and (previous.snapshot, previous.receipt) == (tip["snapshot"], tip["receipt"]),
              "wrong-predecessor")
        _check_retained_predecessor(previous, retention, guard)
    else:
        check(prior == initial and previous is None and cached is None, "missing-predecessor")

    def membership(pending=()):
        check(payload.listing().keys() == {r[0] for r in pairs}.union(pending)
              and witness.listing().keys() == {r[1] for r in pairs}, "uncommitted-generation")
        guard()

    membership()
    with ExitStack() as stack, ExitStack() as source:
        if channel is not None:
            check(fetch is None, "multiple-transports")
            fetch = source.enter_context(channel)
        result, unchanged = _prepare(folder, expected, guard, previous, cached, files_only, stack, fetch,
                                     retention=retention)
        membership()
        unchanged()
        sid = pin(payload.append_payload(folder, previous.snapshot if previous else None, guard))
        if fetch is not None:
            result.complete()
            seal = ViewResult(len(result.verified), result.transfers, result.peak)
        else:
            seal = result
        # Require the exact final count, EOF and clean exit before witnessing.
        source.close()
        membership([sid])
        if on_pending:
            on_pending()
        verified = hourly_readback.verify(payload, sid, expected, guard, previous, files_only=files_only,
                                           scratch=scratch)
        if retention is not None:
            hourly_retention.verify(verified, *retention, guard)
        if fetch is None:
            check(verified.objects.keys() == seal.objects.keys(), "wrong-readback")
        else:
            check(verified.objects.keys() == result.sizes.keys(), "wrong-readback")
        check(ledger("basis") == prior, "changed-controller")
        membership([sid])
        unchanged()
    if lease is not None:
        check(lease.current(force=True) == policy, "changed-grant")
    guard()
    mid = pin(witness.append_marker(folder.parent, sid, expected, guard, verified))
    guard()
    chain = hourly_inventory.advance_chain(prior, sid, mid, expected)
    check(ledger("prepare", prior, sid, mid, expected) == chain, "prepare-mismatch")
    row = _finish(payload, witness, guard, ledger, prior, expected,
                  (*pairs, (sid, mid, expected)), chain, files_only=files_only, pending=True)
    return row, verified, seal


def _finish(payload, witness, guard, ledger, prior, expected, pairs, chain, *, files_only, pending):
    """Finish from independent custody only. Never append to either repository."""
    policy = pin(guard())
    if len(pairs) == 1:
        check(hourly_inventory.start_chain(payload.identity, witness.identity, policy) == prior,
              "wrong-predecessor")
    else:
        hourly_inventory.require_chain(payload.identity, witness.identity, policy, pairs[:-1], prior)
    sid, mid, receipt = pairs[-1]
    check(receipt == pin(expected) and hourly_inventory.advance_chain(prior, sid, mid, receipt) == chain,
          "wrong-receipt")
    row = hourly_inventory.pinned_tip(payload, witness, guard, pairs, chain, check_transition=True)
    check(row["files_only"] is files_only, "wrong-scope")
    marker = hourly_readback.tree(witness, mid, "/")
    check(marker.keys() == {"archive-verified.json"} and marker["archive-verified.json"]["type"] == "file",
          "wrong-witness")
    hourly_inventory.require_membership(pairs, payload.listing().keys(), witness.listing().keys())
    check(guard() == policy, "changed-policy")
    if pending:
        check(ledger("commit", prior, sid, mid, expected) == chain, "commit-mismatch")
    else:
        check(ledger("head") == chain, "changed-head")
    check(guard() == policy, "changed-policy")
    return row


def _writer_root(history):
    check("hourly_history" in history, "unconfigured-hourly")
    config = history["hourly_history"]
    check(config.get("writer_scope") == "published-files" and config.get("spool"), "writer-disabled")
    root = Path(config["spool"])
    _directory(root)
    check(not Path(config["ledger"]).is_relative_to(root), "ledger-in-spool")
    return root


@contextmanager
def streaming_folder(root):
    """Own only this invocation's metadata. Never recurse into a mounted view."""
    from hourly_transport import CATALOG_FILES

    _directory(root)
    with ExitStack() as cleanup:
        scratch = Path(tempfile.mkdtemp(dir=root, prefix=".incoming-"))
        cleanup.callback(scratch.rmdir)
        folder = scratch / "hourly"
        for path in (folder, folder / "objects", folder / "manifests"):
            path.mkdir(mode=0o700)
            cleanup.callback(path.rmdir)
        for name, _ in CATALOG_FILES:
            cleanup.callback((folder / name).unlink, missing_ok=True)
        yield folder


def protect_configured(expected, prior, *, cached=None):
    """Local controller entry point. No caller-selected paths or destinations.

    Both pins must come from the independent operator. Refuse to create any
    repository, change a schedule or initialize a lost ledger.
    """
    return _configured(expected, prior, cached=cached, reconcile=False)


def reconcile_configured(expected, prior):
    """Resolve an interrupted marker confirmation without starting another capture."""
    return _configured(expected, prior, cached=None, reconcile=True)


def request_bytes(authority, prior, expected):
    payload, witness, policy = map(pin, authority)
    check(payload != witness, "same-repository")
    return canonical(dict(version=1, payload=payload, witness=witness, policy=policy,
                          previous=pin(prior), capture=pin(expected)))


def request_pins(raw, authority):
    doc = parse(raw)
    expected, prior = pin(doc["capture"]), pin(doc["previous"])
    check(raw == request_bytes(authority, prior, expected), "wrong-admission")
    return expected, prior


def scheduled_request(path, root, ledger, authority):
    """Consume only independent, private controller input, never a sender path."""
    import hourly_ledger

    _directory(path.parent)
    info = path.lstat()
    check(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o400
          and not path.is_relative_to(root) and not path.samefile(ledger), "request-location")
    identity, raw = _inspect(path, 2048, lambda: None)
    check(_identity(info) == identity, "changed-admission")
    expected, prior = request_pins(raw, authority)
    action = hourly_ledger.scheduled_action(ledger, authority, prior, expected)

    def unchanged():
        check(_identity(path.lstat()) == identity, "changed-admission")

    unchanged()
    return expected, prior, action, unchanged


def scheduled():
    """One timer activation. No automatic bootstrap, alternate inputs or retries."""
    return _configured(None, None, cached=None, reconcile=False, schedule=True)


def _configured(expected, prior, *, cached, reconcile, schedule=False):
    import hourly_ledger
    from browse import CONFIG

    history_path = Path("/etc/agent-conversation-archive/history.json")
    original = history_path.read_bytes()
    history = json.loads(original, object_pairs_hook=hourly_inventory.unique)
    root = _writer_root(history)
    config = history["hourly_history"]
    mode = config.get("writer_input", "spool")
    check((mode == "spool" and "source" not in config and "grant" not in config) or
          (mode in ("bounded", "stream") and "source" in config and "grant" in config and cached is None),
          "wrong-writer-input")
    with exclusive(root), ExitStack() as lifetime:
        retention = hourly_retention.configured(config)
        settings = sha(CONFIG.read_bytes())
        data, proof, policy, ledger = hourly_inventory._settings(config, history["purge_policy"], dedicated=True)
        authority = (pin(config["payload"]["id"]), pin(config["witness"]["id"]), pin(policy()))
        if schedule:
            check(mode == "stream" and "scheduled_request" in config, "schedule-disabled")
            expected, prior, action, unchanged = scheduled_request(
                Path(config["scheduled_request"]), root, ledger, authority)
            reconcile = action != "append"
        folder = root / pin(expected) / "hourly"
        if not reconcile:
            if mode == "stream":
                folder = lifetime.enter_context(streaming_folder(root))
            _directory(folder.parent)
            _directory(folder)

        def local():
            if schedule:
                unchanged()
            check(history_path.read_bytes() == original and sha(CONFIG.read_bytes()) == settings, "changed-config")
            check(policy() == authority[2], "changed-policy")
            return authority[2]

        lease = None

        def current():
            observed = local()
            if lease is not None:
                check(lease.current() == observed, "changed-grant")
            return observed

        def exchange(operation, *values):
            if operation in ("prepare", "commit") and lease is not None:
                lease.current(force=True)
            current()
            return hourly_ledger.exchange(ledger, [operation, *authority, *values])

        if reconcile:
            pairs, chain, pending = hourly_ledger.resolution(ledger, authority, prior, expected)
            if schedule:
                check(pending == (action == "reconcile"), "changed-admission")
        else:
            check(exchange("basis") == pin(prior), "changed-controller")
            pairs = []
        role = hourly_inventory.Repository if reconcile else WriterRepository
        payload = role(data, authority[0])
        witness = role(proof, authority[1])
        previous = None
        if not reconcile and prior != hourly_inventory.start_chain(*authority):
            saved = hourly_ledger.export_receipts(ledger, authority, prior)
            pairs = json.loads(saved, object_pairs_hook=hourly_inventory.unique)["receipts"]
            previous = hourly_readback.resume(payload, witness, current, lambda: exchange("head"), pairs,
                                              files_only=True)
        channel = None
        if mode in ("bounded", "stream"):
            import hourly_grant
            from hourly_transport import transport
            grant = config["grant"]
            source = config["source"]
            check(set(grant) == {"user", "identity"} and grant["user"] != source["user"]
                  and not Path(grant["identity"]).samefile(source["identity"]), "shared-grant-role")
            if not reconcile:
                check(expected not in {r[2] for r in pairs}, "duplicate-receipt")
            lease = lifetime.enter_context(hourly_grant.configured(dict(source, **grant), expected, local))
            if not reconcile:
                channel = transport(source, expected, current, epoch=lease.epoch,
                                    catalog_folder=folder if mode == "stream" else None)
        if reconcile:
            if retention is not None:
                hourly_readback.audit_retained(payload, witness, current, lambda: chain, pairs,
                                               files_only=True, retention=retention)
            result = _finish(payload, witness, current, exchange, prior, expected,
                             pairs, chain, files_only=True, pending=pending)
        else:
            result = _protect(root, folder, expected, current, payload, witness, exchange, prior, pairs,
                              files_only=True, previous=previous, cached=cached, channel=channel, lease=lease,
                              retention=retention, scratch=Path(config["readback_scratch"])
                              if "readback_scratch" in config else None)
        return action if schedule else result


if __name__ == "__main__":
    import sys

    os.umask(0o077)
    try:
        check(sys.argv[1:] == ["--scheduled"], "wrong-operation")
        print(json.dumps(dict(operation=scheduled())))
    except Exception:
        raise SystemExit("Hourly protection could not be confirmed") from None
