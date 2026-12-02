"""Secure provisioning helpers for the remote shell bearer token.

The remote shell endpoint consumes a bearer token from (in order) an in-memory
value, ``ZELYR_REMOTE_SHELL_TOKEN``, ``ZELYR_REMOTE_SHELL_TOKEN_FILE``, or the
default ``state_file("remote_shell.token")`` path.  This module only owns the
default-file provisioning path so operators never have to pass a secret on a
command line, paste it into a service unit, or create a world-readable file by
hand.

The token is generated with :mod:`secrets`, written with ``O_EXCL`` and mode
``0600``, and never printed by this module.  Operators can read the file with
their own account when configuring a client.
"""

from __future__ import annotations

import os
import secrets
import stat
from pathlib import Path
from typing import Optional

DEFAULT_REMOTE_SHELL_TOKEN_FILENAME = "remote_shell.token"
MIN_REMOTE_SHELL_TOKEN_LENGTH = 16
GENERATED_TOKEN_BYTES = 32
PRIVATE_DIRECTORY_MODE = 0o700
PRIVATE_FILE_MODE = 0o600


def resolve_remote_shell_token_path(path: Optional[str | Path] = None) -> Path:
    """Return the configured/default token path without creating anything."""
    if path is not None:
        return Path(path).expanduser()
    # Import lazily so the helper stays usable in minimal install/bootstrap
    # contexts that only need path resolution.
    from zelyr.compat import state_file

    return state_file(DEFAULT_REMOTE_SHELL_TOKEN_FILENAME)


def _ensure_private_parent_directory(directory: Path) -> Path:
    """Create or tighten the token directory so it is owner-only.

    Existing directories are accepted only when they are real directories owned
    by the current user.  Group/world permissions are tightened to ``0700`` so a
    freshly provisioned token can never inherit a permissive parent.  The
    resolved real directory is returned so callers write through the validated
    path rather than an unvalidated symlink.
    """
    directory.mkdir(mode=PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True)
    try:
        st = os.lstat(directory)
    except OSError as exc:
        raise PermissionError(f"Unable to inspect token directory {directory}: {exc}") from exc

    if stat.S_ISLNK(st.st_mode):
        # Resolve a user-controlled symlink (for example a state directory that
        # points at another disk) and validate the real directory instead.
        try:
            directory = directory.resolve(strict=True)
            st = os.stat(directory)
        except OSError as exc:
            raise PermissionError(f"Unable to resolve token directory {directory}: {exc}") from exc

    if not stat.S_ISDIR(st.st_mode):
        raise PermissionError(f"Token path parent is not a directory: {directory}")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise PermissionError(f"Token directory is owned by another user: {directory}")
    if (st.st_mode & 0o077) != 0:
        try:
            os.chmod(directory, PRIVATE_DIRECTORY_MODE)
        except OSError as exc:
            raise PermissionError(f"Unable to tighten token directory permissions: {exc}") from exc
    return directory


def provision_remote_shell_token(
    path: Optional[str | Path] = None,
    *,
    overwrite: bool = False,
) -> Path:
    """Create a strong token file with owner-only permissions.

    Args:
        path: Optional explicit path. Defaults to ``state_file("remote_shell.token")``.
        overwrite: Replace an existing token. Off by default so re-running the
            installer cannot silently invalidate already-configured clients.

    Returns:
        The absolute path of the token file.

    Raises:
        FileExistsError: A token already exists and ``overwrite`` is false.
        PermissionError: The parent directory is not private or not owned by
            the current user.
    """
    target = resolve_remote_shell_token_path(path)
    if target.name in ("", ".", ".."):
        raise ValueError("Token path must include a file name.")
    target = target.absolute()
    parent = _ensure_private_parent_directory(target.parent)
    target = parent / target.name

    if not hasattr(os, "O_NOFOLLOW"):
        raise PermissionError(
            "This platform cannot guarantee symlink-safe remote shell token creation."
        )

    flags = os.O_RDWR | os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NONBLOCK"):
        # Prevent a pre-existing FIFO from blocking forever before fstat can
        # reject it as a non-regular file.
        flags |= os.O_NONBLOCK

    created = False
    if overwrite:
        try:
            fd = os.open(target, flags | os.O_CREAT | os.O_EXCL, PRIVATE_FILE_MODE)
            created = True
        except FileExistsError:
            try:
                fd = os.open(target, flags, PRIVATE_FILE_MODE)
            except OSError as exc:
                raise PermissionError(
                    f"Unable to open existing remote shell token at {target}: {exc}"
                ) from exc
        except OSError as exc:
            raise PermissionError(f"Unable to create remote shell token at {target}: {exc}") from exc
    else:
        try:
            fd = os.open(target, flags | os.O_CREAT | os.O_EXCL, PRIVATE_FILE_MODE)
            created = True
        except FileExistsError:
            raise FileExistsError(
                f"Refusing to overwrite existing remote shell token at {target}; "
                "use --force only if you intend to invalidate configured clients."
            ) from None
        except OSError as exc:
            raise PermissionError(f"Unable to create remote shell token at {target}: {exc}") from exc

    try:
        file_stat = os.fstat(fd)
        if not stat.S_ISREG(file_stat.st_mode):
            raise PermissionError(f"Refusing non-regular remote shell token path: {target}")
        if hasattr(os, "getuid") and file_stat.st_uid != os.getuid():
            raise PermissionError(f"Refusing remote shell token owned by another user: {target}")

        os.fchmod(fd, PRIVATE_FILE_MODE)
        if overwrite and not created:
            os.ftruncate(fd, 0)

        token = secrets.token_urlsafe(GENERATED_TOKEN_BYTES)
        payload = memoryview((token + "\n").encode("utf-8"))
        while payload:
            written = os.write(fd, payload)
            if written <= 0:
                raise OSError("short write while provisioning remote shell token")
            payload = payload[written:]
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        if created:
            try:
                target.unlink()
            except OSError:
                pass
        raise
    else:
        os.close(fd)

    return target
