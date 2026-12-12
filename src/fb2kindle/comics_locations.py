"""Filesystem identity and comparable paths for comics sources."""

from __future__ import annotations

import ctypes
import ntpath
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path, PurePath, PureWindowsPath

VOLUME_PATH = re.compile(r"^(\\\\\?\\Volume\{[0-9a-f-]+\})(\\.*)$", re.IGNORECASE)


@dataclass(frozen=True)
class Location:
    resolved: str
    volume_path: str
    identity: str


def path_key(path: str) -> str:
    if os.name == "nt":
        if path.lower().startswith("\\\\?\\unc\\"):
            path = "\\\\" + path[8:]
        elif path.startswith("\\\\?\\") and ntpath.splitdrive(path[4:])[0].endswith(":"):
            path = path[4:]
        return ntpath.normcase(ntpath.normpath(path))
    return os.path.normpath(path)


def overlaps(first: str, second: str) -> bool:
    # GUID paths always use Windows semantics, including in mocked checks on Linux.
    parse = PureWindowsPath if VOLUME_PATH.match(first) and VOLUME_PATH.match(second) else PurePath
    left, right = parse(first), parse(second)
    return left.is_relative_to(right) or right.is_relative_to(left)


def _windows_location(path: Path, resolved: str) -> Location:
    try:
        volume_path = _windows_volume_path(path)
    except OSError:
        volume_path = ""
    if not VOLUME_PATH.match(volume_path):
        return Location(resolved, "", "")
    volume_path = ntpath.normcase(ntpath.normpath(volume_path))
    return Location(resolved, volume_path, volume_path)


def _windows_volume_path(path: Path) -> str:
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_directory = kernel.CreateFileW
    open_directory.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                               wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    open_directory.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL

    # Open only the directory, sharing writes and deletes so it doesn't block other apps.
    handle = open_directory(_windows_extended_path(path), 0, 7, None, 3, 0x02000000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return windows_handle_path(handle)
    finally:
        close(handle)


def _windows_extended_path(path: Path) -> str:
    name = str(path)
    if name.startswith("\\\\?\\"):
        return name
    return "\\\\?\\UNC\\" + name[2:] if name.startswith("\\\\") else "\\\\?\\" + name


def windows_open_readonly(path: Path):
    """Open a file without preventing moves or replacements during background reads."""
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    open_file.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    # GENERIC_READ, share read/write/delete, OPEN_EXISTING.
    handle = open_file(_windows_extended_path(path), 0x80000000, 7, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        close(handle)
        raise
    try:
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def windows_handle_path(handle: int) -> str:
    """Return the normalized GUID path of an open Windows handle."""
    from ctypes import wintypes

    final_path = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
    final_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    final_path.restype = wintypes.DWORD
    size = final_path(handle, None, 0, 1)  # VOLUME_NAME_GUID
    if not size:
        return ""
    buffer = ctypes.create_unicode_buffer(size)
    written = final_path(handle, buffer, size, 1)
    return buffer.value if 0 < written < size else ""


def locate(root: str) -> Location:
    path = Path(root).resolve(strict=True)
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(root)
    resolved = path_key(str(path))
    if os.name == "nt":
        return _windows_location(path, resolved)
    identity = f"{info.st_dev}:{info.st_ino}" if info.st_ino else ""
    return Location(resolved, "", identity)
