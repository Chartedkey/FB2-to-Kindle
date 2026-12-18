"""Filesystem identity and comparable paths for comics sources."""

from __future__ import annotations

import ctypes
import ntpath
import os
import re
import stat
from contextlib import contextmanager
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
    windows_paths = all(VOLUME_PATH.match(path) or windows_unc_path(path) for path in (first, second))
    parse = PureWindowsPath if windows_paths else PurePath
    left, right = parse(first), parse(second)
    return left.is_relative_to(right) or right.is_relative_to(left)


def _windows_location(path: Path, resolved: str) -> Location:
    if windows_unc_path(resolved):
        return _windows_network_location(path, resolved)
    try:
        volume_path = _windows_volume_path(path)
    except OSError:
        volume_path = ""
    if not VOLUME_PATH.match(volume_path):
        return _windows_network_location(path, resolved) if os.name == "nt" else Location(resolved, "", "")
    volume_path = ntpath.normcase(ntpath.normpath(volume_path))
    return Location(resolved, volume_path, volume_path)


def windows_unc_path(path: str) -> str:
    if path.lower().startswith("\\\\?\\unc\\"):
        path = "\\\\" + path[8:]
    if not path.startswith("\\\\") or path.startswith(("\\\\?\\", "\\\\.\\")):
        return ""
    drive = PureWindowsPath(path).drive
    share = drive[2:].split("\\")
    if len(share) != 2 or not all(share):
        return ""
    return ntpath.normpath(path).rstrip("\\")


def _windows_network_location(path: Path, resolved: str) -> Location:
    try:
        with _windows_directory_handle(path, read_attributes=True) as handle:
            unc = windows_unc_path(windows_handle_path(handle, network=True))
            if unc:
                serial, file_id = _windows_file_id(handle)
                if serial and file_id:
                    key = ntpath.normcase(unc)
                    return Location(key, unc, f"smb:{serial:x}:{file_id:x}:{key}")
    except OSError:
        pass
    return Location(resolved, "", "")


def _windows_file_id(handle: int) -> tuple[int, int]:
    from ctypes import wintypes

    class FileIdInfo(ctypes.Structure):
        _fields_ = [("volume", ctypes.c_uint64), ("file_id", ctypes.c_ubyte * 16)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    extended = kernel.GetFileInformationByHandleEx
    extended.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    extended.restype = wintypes.BOOL
    info = FileIdInfo()
    if extended(handle, 18, ctypes.byref(info), ctypes.sizeof(info)):  # FileIdInfo
        file_id = int.from_bytes(bytes(info.file_id), "little")
        if info.volume and file_id:
            return info.volume, file_id

    # Older SMB servers may only provide BY_HANDLE_FILE_INFORMATION.
    basic = kernel.GetFileInformationByHandle
    basic.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
    basic.restype = wintypes.BOOL
    # Attributes, three FILETIMEs, volume serial, size, links and file index.
    fields = (wintypes.DWORD * 13)()
    if not basic(handle, ctypes.byref(fields)):
        return 0, 0
    return fields[7], (fields[11] << 32) | fields[12]


def _windows_volume_path(path: Path, *, network: bool = False) -> str:
    with _windows_directory_handle(path) as handle:
        return windows_handle_path(handle, network=network)


@contextmanager
def _windows_directory_handle(path: Path, *, read_attributes: bool = False):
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
    access = 0x80 if read_attributes else 0  # FILE_READ_ATTRIBUTES
    handle = open_directory(_windows_extended_path(path), access, 7, None, 3, 0x02000000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield handle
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


def windows_handle_path(handle: int, *, network: bool = False) -> str:
    """Return the normalized path of an open Windows handle."""
    from ctypes import wintypes

    final_path = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
    final_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    final_path.restype = wintypes.DWORD
    flags = 0 if network else 1  # VOLUME_NAME_DOS or VOLUME_NAME_GUID
    size = final_path(handle, None, 0, flags)
    if not size:
        return ""
    buffer = ctypes.create_unicode_buffer(size)
    written = final_path(handle, buffer, size, flags)
    return buffer.value if 0 < written < size else ""


def windows_source_path(actual: str, network: bool) -> str:
    return ntpath.normcase(windows_unc_path(actual) if network else actual)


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
