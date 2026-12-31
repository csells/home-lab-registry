"""Read-only, on-demand view of a controller-admitted content table.

The transport supplies the existing framed handoff, never a pathname.
Only a single verified batch occupies private scratch at a time.
"""
from contextlib import contextmanager
from contextvars import copy_context
import errno
import hashlib
import os
import stat
import tempfile
import threading

import pyfuse3 as fuse
import trio

from hourly_cut import batches
from hourly_recovery import canonical, check, pin, sha
from session_seed import check_header


class _Sink:
    def __init__(self, stream, size, guard):
        self.stream, self.remaining, self.guard = stream, size, guard

    def write(self, data):
        self.guard()
        check(len(data) <= self.remaining, "extra-handoff")
        self.remaining -= len(data)
        return self.stream.write(data)


class BatchReader:
    """Release no bytes until the entire requested batch and its fence pass."""
    def __init__(self, directory, sizes, previous, fetch, guard, expected, *, limit=256 << 20):
        self.directory, self.fetch, self.guard = directory, fetch, guard
        self.expected = pin(expected)
        check(type(limit) is int and 0 < limit <= 256 << 20, "batch-limit")
        # Restic need not issue a read for an empty file. Its entire content
        # is already determined by the size and the empty-string digest.
        check(all(n or d == hashlib.sha256(b"").hexdigest() for d, n in sizes.items()), "empty-digest")
        pending = {d: n for d, n in sizes.items() if n and d not in previous}
        self.groups = {d: group for group in batches(pending, limit) for d in group}
        self.sizes = sizes
        self.stream = None
        self.offsets = {}
        self.verified = set()
        self.peak = self.transfers = 0
        self.failed = False

    def close(self):
        self.offsets.clear()
        if self.stream is not None:
            self.stream.close()
            self.stream = None

    def _fill(self, digest):
        self.close()
        # If Restic cannot reuse an older file, request that file alone.
        group = self.groups.get(digest, {digest: self.sizes[digest]})
        self.stream = stream = tempfile.TemporaryFile(dir=self.directory)
        limit = sum(group.values()) + 65 * len(group)
        sink = _Sink(stream, limit, self.guard)
        receipt = self.fetch(dict(group), sink)
        self.guard()
        check(sink.remaining == 0 and stream.tell() == limit, "short-handoff")
        expected = dict(cut=self.expected, objects=sha(canonical(sorted(group.items()))),
                        count=len(group), length=sum(group.values()))
        check(isinstance(receipt, dict) and receipt == expected, "unbound-handoff")
        stream.seek(0)
        offsets = {}
        for _ in group:
            header = stream.readline(66)
            check(len(header) == 65 and header.endswith(b"\n"), "bad-frame")
            name = pin(header[:-1].decode("ascii"))
            check(name in group and name not in offsets, "wrong-handoff")
            offsets[name] = stream.tell()
            remaining = group[name]
            head = stream.read(min(32, remaining))
            check_header(head)
            hasher = hashlib.sha256(head)
            remaining -= len(head)
            while remaining:
                self.guard()
                block = stream.read(min(8 << 20, remaining))
                check(block, "short-handoff")
                remaining -= len(block)
                hasher.update(block)
            check(hasher.hexdigest() == name, "payload-digest")
        check(not stream.read(1) and offsets.keys() == group.keys(), "extra-handoff")
        self.guard()
        self.offsets = offsets
        self.verified.update(offsets)
        self.transfers += len(group)
        self.peak = max(self.peak, limit)

    def read(self, digest, offset, length):
        check(not self.failed, "failed-handoff")
        try:
            self.guard()
            if digest not in self.offsets:
                self._fill(digest)
            count = min(length, max(0, self.sizes[digest] - offset))
            data = os.pread(self.stream.fileno(), count, self.offsets[digest] + offset)
            check(len(data) == count, "short-read")
            self.guard()
            return data
        except Exception:
            self.failed = True
            self.close()
            raise

    def complete(self):
        self.guard()
        check(not self.failed and self.groups.keys() <= self.verified, "unread-handoff")


class _Objects(fuse.Operations):
    """Stable inode and timestamps allow Restic to reuse the explicit parent."""
    def __init__(self, reader):
        super().__init__()
        self.reader = reader
        self.names = sorted(reader.sizes)
        self.inodes = {int(pin(d)[:15], 16) + 2: d for d in self.names}
        check(len(self.inodes) == len(self.names), "inode-collision")
        self.by_name = {d.encode("ascii"): i for i, d in self.inodes.items()}

    def attributes(self, inode):
        item = fuse.EntryAttributes()
        item.st_ino = inode
        item.st_uid, item.st_gid = os.geteuid(), os.getegid()
        item.st_atime_ns = item.st_mtime_ns = item.st_ctime_ns = 946684800 * 10**9
        if inode == fuse.ROOT_INODE:
            item.st_mode, item.st_nlink = stat.S_IFDIR | 0o500, 2
        elif inode in self.inodes:
            item.st_mode, item.st_nlink = stat.S_IFREG | 0o400, 1
            item.st_size = self.reader.sizes[self.inodes[inode]]
            item.st_blocks = (item.st_size + 511) // 512
        else:
            raise fuse.FUSEError(errno.ENOENT)
        return item

    async def lookup(self, parent_inode, name, ctx=None):
        if parent_inode != fuse.ROOT_INODE or name not in self.by_name:
            raise fuse.FUSEError(errno.ENOENT)
        return self.attributes(self.by_name[name])

    async def getattr(self, inode, ctx=None):
        return self.attributes(inode)

    async def opendir(self, inode, ctx):
        if inode != fuse.ROOT_INODE:
            raise fuse.FUSEError(errno.ENOTDIR)
        return inode

    async def readdir(self, fh, start_id, token):
        for offset in range(start_id, len(self.names)):
            name = self.names[offset].encode("ascii")
            if not fuse.readdir_reply(token, name, self.attributes(self.by_name[name]), offset + 1):
                break

    async def open(self, inode, flags, ctx):
        if flags & os.O_ACCMODE != os.O_RDONLY or inode not in self.inodes:
            raise fuse.FUSEError(errno.EACCES)
        return fuse.FileInfo(fh=inode, direct_io=True)

    async def read(self, fh, off, size):
        # The single Trio loop serializes access to the anonymous scratch file.
        try:
            return self.reader.read(self.inodes[fh], off, size)
        except Exception:
            raise fuse.FUSEError(errno.EIO) from None


_mount_lock = threading.Lock()


@contextmanager
def mounted(directory, sizes, previous, fetch, guard, expected):
    """One private mount per controller process. Never mount over a cache."""
    check(not os.path.ismount(directory) and not any(directory.iterdir()), "nonempty-mount")
    reader = BatchReader(directory.parent.parent, sizes, previous, fetch, guard, expected)
    operations = _Objects(reader)
    check(_mount_lock.acquire(blocking=False), "busy-view")
    try:
        errors = []
        ready = threading.Event()

        async def serve():
            ready.set()
            await fuse.main()

        def run():
            try:
                trio.run(serve)
            except BaseException:
                errors.append(True)
            finally:
                ready.set()

        # Keep the same pinned policy epoch in callbacks as in the writer.
        worker = threading.Thread(target=copy_context().run, args=(run,), daemon=True)
        fuse.init(operations, str(directory), fuse.default_options | {"ro", "nosuid", "nodev", "noexec"})
        try:
            worker.start()
            check(ready.wait(10) and worker.is_alive(), "view-start")
            check(os.path.ismount(directory), "missing-view")
            yield reader
            check(worker.is_alive() and not errors, "view-stopped")
        finally:
            try:
                if worker.is_alive():
                    trio.from_thread.run_sync(fuse.terminate, trio_token=fuse.trio_token)
                    worker.join()
            finally:
                fuse.close(unmount=True)
                reader.close()
        check(not errors and not os.path.ismount(directory), "view-cleanup")
    finally:
        _mount_lock.release()
