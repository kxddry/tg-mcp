"""Handle-based file access for Windows, where os.open lacks O_NOFOLLOW and dir_fd."""

from __future__ import annotations

import ntpath
import os
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path, PurePath
from typing import Any, Literal


def valid_path(path: PurePath) -> bool:
    """Exclude UNC and device namespaces, drive-relative paths and alternate streams."""
    if path.drive and (len(path.drive) != 2 or not path.is_absolute()):
        return False
    return not ntpath.isreserved(path)


if os.name == "nt":
    import msvcrt

    import ntsecuritycon
    import win32api
    import win32con
    import win32file
    import win32security

    @contextmanager
    def _file_errors() -> Generator[None]:
        # pywintypes.error isn't an OSError. Keep the same error handling as os.open.
        try:
            yield
        except win32file.error as exc:
            raise OSError("Windows file operation failed.") from exc

    @contextmanager
    def pinned_directory(directory: Path, *, create: bool = False) -> Generator[None]:
        """Hold every component without FILE_SHARE_DELETE until the operation completes."""
        directory = directory.absolute()
        if not valid_path(directory):
            raise OSError("Expected a local Windows directory.")
        with _file_errors(), ExitStack() as stack:
            if win32file.GetDriveType(directory.anchor) == win32file.DRIVE_REMOTE:
                raise OSError("Expected a local Windows directory.")
            current = Path(directory.anchor)
            for part in directory.parts[1:]:
                current /= part
                if create and not current.exists():
                    current.mkdir(mode=0o700, exist_ok=True)
                handle = win32file.CreateFile(
                    str(current),
                    ntsecuritycon.FILE_LIST_DIRECTORY | ntsecuritycon.FILE_READ_ATTRIBUTES,
                    win32file.FILE_SHARE_READ | win32file.FILE_SHARE_WRITE,
                    None,
                    win32file.OPEN_EXISTING,
                    win32file.FILE_FLAG_OPEN_REPARSE_POINT | win32file.FILE_FLAG_BACKUP_SEMANTICS,
                    None,
                )
                stack.callback(handle.Close)
                attrs = win32file.GetFileInformationByHandle(int(handle))[0]
                if (
                    attrs & win32con.FILE_ATTRIBUTE_REPARSE_POINT
                    or not attrs & win32con.FILE_ATTRIBUTE_DIRECTORY
                ):
                    raise OSError("Expected an ordinary directory.")
            yield

    def _restrict_access(handle: int) -> None:
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            user = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        finally:
            win32api.CloseHandle(token)
        acl = win32security.ACL()
        acl.AddAccessAllowedAce(win32security.ACL_REVISION, ntsecuritycon.FILE_ALL_ACCESS, user)
        # SetSecurityInfo accepts None for untouched owner, group and SACL, unlike its stubs.
        unchanged: Any = None
        win32security.SetSecurityInfo(
            handle,
            win32security.SE_FILE_OBJECT,
            win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
            unchanged,
            unchanged,
            acl,
            unchanged,
        )

    def open_fd(path: Path, mode: Literal["rb", "a", "xb"]) -> int:
        """Open an upload, audit log or new staging file in its pinned parent."""
        if not valid_path(path):
            raise OSError("Expected a local Windows file.")
        dispositions = {"rb": win32file.OPEN_EXISTING, "a": win32file.OPEN_ALWAYS, "xb": win32file.CREATE_NEW}
        access = win32file.GENERIC_READ
        flags = os.O_BINARY | os.O_NOINHERIT
        if mode != "rb":
            if not win32api.GetVolumeInformation(path.absolute().anchor)[3] & win32con.FILE_PERSISTENT_ACLS:
                raise OSError("The volume must support file permissions.")
            access = win32file.GENERIC_WRITE | ntsecuritycon.FILE_READ_ATTRIBUTES | win32con.WRITE_DAC
            flags |= os.O_WRONLY
            if mode == "a":
                flags |= os.O_APPEND
        handle = win32file.CreateFile(
            str(path),
            access,
            win32file.FILE_SHARE_READ if mode == "rb" else 0,
            None,
            dispositions[mode],
            win32file.FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        try:
            raw = int(handle)
            if win32file.GetFileType(raw) != win32file.FILE_TYPE_DISK:
                raise OSError("Expected a disk file.")
            info = win32file.GetFileInformationByHandle(raw)
            if info[0] & (win32con.FILE_ATTRIBUTE_DIRECTORY | win32con.FILE_ATTRIBUTE_REPARSE_POINT):
                raise OSError("Expected a regular file.")
            final = win32file.GetFinalPathNameByHandle(raw, 0).removeprefix("\\\\?\\")
            if Path(final) != path.absolute():
                raise OSError("File path changed during open.")
            if mode != "rb":
                if info[7] != 1:  # BY_HANDLE_FILE_INFORMATION.nNumberOfLinks
                    raise OSError("Expected a file with one link.")
                _restrict_access(raw)
            fd = msvcrt.open_osfhandle(raw, flags)
        except BaseException:
            handle.Close()
            raise
        handle.Detach()  # The CRT descriptor now owns the handle.
        return fd
