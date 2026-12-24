"""Install DLite's bundled recorder on the login host. Stream with Python 3.9+."""

import fcntl
import hashlib
import os
from pathlib import Path
import pwd
import stat
import tempfile


# Append the SHA-256 of each released dlite_submit.py, oldest first. Only exact
# earlier releases may be replaced. The remote file is never imported or run.
RECORDER_RELEASES = (
    "d87e6aeb1576d02eb37be9faadc101d30eb6b4c248ebab7b0e6473eedf573f85",  # 780854f
    "576dc070135e8573844b4718ecb1aa37bfb5ca3b9321a47d02ac3bde58428626",  # 9e62079, 12c06e7
    "670f73ddcdc0d9d6dfad285c80a3065f10dbaacbc73ff81a4823f02fb5ebe804",
)


def _installed_digest(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("The recorder path is not a regular file. Leave it unchanged.")
    digest = hashlib.sha256()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        for block in iter(lambda: stream.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def _publish_recorder(path, data, previous):
    staged = tempfile.NamedTemporaryFile(dir=path.parent, prefix=".dlite_submit.", delete=False)
    try:
        with staged:
            staged.write(data)
            staged.flush()
            os.fchmod(staged.fileno(), 0o700)
            os.fsync(staged.fileno())
        if previous is None:
            os.link(staged.name, path)  # Never clobber a concurrently created file.
        elif _installed_digest(path) == previous:
            os.replace(staged.name, path)
        else:
            raise ValueError("The recorder changed during installation. Retry after checking the file.")
    finally:
        Path(staged.name).unlink(missing_ok=True)


def ensure_recorder(source: str, site: str, expected_owner: str) -> dict:
    """Initialize the configured ledger and install only the bundled DLite release."""
    owner = pwd.getpwuid(os.getuid()).pw_name
    if not expected_owner or owner != expected_owner:
        raise ValueError("The login account differs from the expected DLite recorder owner.")
    data = source.encode("utf-8")
    if hashlib.sha256(data).hexdigest() != RECORDER_RELEASES[-1]:
        raise ValueError("The bundled recorder does not match this installer.")

    home = Path.home() / ".dlite"
    path = home / "bin" / "dlite_submit.py"
    tool = {"__name__": "dlite_submit", "__file__": str(path)}
    exec(compile(source, str(path), "exec"), tool)
    if not isinstance(site, str) or site not in tool["SITES"]:
        raise ValueError("Unsupported DLite recorder site.")

    home.mkdir(mode=0o700, exist_ok=True)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    # Serialize cooperating installers without leaving lock files behind.
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        previous = _installed_digest(path)
        if previous is None:
            state = "installed"
        elif previous == RECORDER_RELEASES[-1]:
            state = "current"
        elif previous in RECORDER_RELEASES[:-1]:
            state = "updated"
        else:
            raise ValueError("The installed recorder may be custom or newer. It was left unchanged.")
        tool["record"]()  # Create any missing tables before publishing the helper.
        if state != "current":
            _publish_recorder(path, data, previous)
    finally:
        os.close(directory)
    return {"state": state, "owner": owner, "machine": site}
