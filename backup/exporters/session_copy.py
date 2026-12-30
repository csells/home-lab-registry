"""Share unchanged file extents where available, with independent inodes."""
import errno
import fcntl
import os


def clone(source, dest):
    """Both streams must be fresh. Callers still verify the destination pin."""
    if not hasattr(fcntl, "FICLONE") or os.fstat(source.fileno()).st_dev != os.fstat(dest.fileno()).st_dev:
        return False
    try:
        fcntl.ioctl(dest.fileno(), fcntl.FICLONE, source.fileno())
    except OSError as exc:
        if exc.errno not in (errno.EOPNOTSUPP, errno.EXDEV, errno.ENOTTY, errno.EINVAL, errno.ENOSYS):
            raise
        dest.seek(0)
        dest.truncate()
        return False
    return True
