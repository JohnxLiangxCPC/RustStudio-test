"""Measure only the files belonging to one Windows Installer product."""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import stat


def cached_package(product):
    """Query the exact trial product without listing other installed applications."""
    query = ctypes.WinDLL("msi", winmode=0x800).MsiGetProductInfoW
    query.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
    query.restype = wintypes.UINT
    buffer = ctypes.create_unicode_buffer(32768)
    length = wintypes.DWORD(len(buffer))
    status = query(product, "LocalPackage", buffer, ctypes.byref(length))
    if status == 1605:  # ERROR_UNKNOWN_PRODUCT
        return None
    if status:
        raise ctypes.WinError(status)
    path = Path(buffer.value)
    if not path.is_absolute() or path.suffix.lower() != ".msi":
        raise ValueError("Invalid Windows Installer cache path")
    return path


class FileStandardInfo(ctypes.Structure):
    _fields_ = [("allocation", ctypes.c_int64), ("end", ctypes.c_int64),
                ("links", wintypes.DWORD), ("pending", ctypes.c_ubyte), ("directory", ctypes.c_ubyte)]


def allocation(file, length):
    import msvcrt

    query = ctypes.WinDLL("kernel32", use_last_error=True, winmode=0x800).GetFileInformationByHandleEx
    query.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    query.restype = wintypes.BOOL
    info = FileStandardInfo()
    # FILE_INFO_BY_HANDLE_CLASS.FileStandardInfo = 1
    if not query(msvcrt.get_osfhandle(file.fileno()), 1, ctypes.byref(info), ctypes.sizeof(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    if info.directory or info.pending or info.links != 1 or info.end != length or info.allocation < 0:
        raise ValueError("Unstable or shared installed file")
    return info.allocation


def measure(msi, payload, shortcut, cache):
    if cache is None:
        raise ValueError("Missing registered MSI cache")
    if cache.samefile(msi):
        raise ValueError("Source installer is not an independent cache file")
    paths = {**payload, "shortcut": shortcut, "cache": cache}
    sizes = {}
    for name, path in paths.items():
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError(f"Expected a regular {name} file")
        with path.open("rb") as file:
            info = os.fstat(file.fileno())
            if info.st_nlink != 1 or info.st_size <= 0:
                raise ValueError(f"Expected an independent nonempty {name} file")
            sizes[name] = dict(logical=info.st_size, allocated=allocation(file, info.st_size))
    totals = {key: sum(row[key] for row in sizes.values()) for key in ("logical", "allocated")}
    return dict(files=sizes, total=totals)


def check_removed(product, cache):
    if cached_package(product) is not None:
        raise ValueError("Windows Installer registration remains after removal")
    try:
        cache.lstat()
    except FileNotFoundError:
        return
    raise ValueError("Windows Installer cache remains after removal")
