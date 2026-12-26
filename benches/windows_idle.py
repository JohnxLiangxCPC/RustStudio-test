"""Windows x64 private working set, CPU time and visible client size."""
import ctypes as c
from ctypes import wintypes as w


class Process(c.Structure):
    # Prefix of SYSTEM_PROCESS_INFORMATION on 64-bit Windows 10 and later.
    _fields_ = [
        ("next", c.c_uint32), ("threads", c.c_uint32), ("private_ws", c.c_int64),
        ("reserved", c.c_byte * 16), ("created", c.c_int64),
        ("user", c.c_int64), ("kernel", c.c_int64), ("image", c.c_byte * 16),
        ("priority", c.c_int32), ("pid", c.c_void_p), ("parent", c.c_void_p),
    ]


def processes():
    if c.sizeof(c.c_void_p) != 8 or Process.pid.offset != 80:
        raise RuntimeError("64-bit Windows required")
    query = c.windll.ntdll.NtQuerySystemInformation
    size = 1 << 20
    while size <= 128 << 20:
        raw = c.create_string_buffer(size)
        used = w.ULONG()
        status = query(5, raw, size, c.byref(used)) & 0xffffffff
        if status == 0xc0000004:  # STATUS_INFO_LENGTH_MISMATCH
            size = max(size * 2, used.value)
            continue
        if status:
            raise OSError(f"process counters failed ({status:#x})")
        offset = 0
        while offset + c.sizeof(Process) <= used.value:
            row = Process.from_buffer(raw, offset)
            yield row
            if row.next == 0:
                return
            if row.next < c.sizeof(Process):
                break
            offset += row.next
        raise RuntimeError("truncated process counters")
    raise RuntimeError("process counter table too large")


def snapshot(pid):
    table = {}
    children = {}
    for p in processes():
        table[p.pid] = (p.created, (p.user + p.kernel) * 100, p.private_ws)
        children.setdefault(p.parent, []).append(p.pid)
    if pid not in table:
        raise RuntimeError("target exited")
    result = {}
    stack = [pid]
    while stack:
        current = stack.pop()
        created, cpu, private = table[current]
        if current in result or created <= 0 or private <= 0:
            raise RuntimeError("invalid Windows process sample")
        result[current] = (created, cpu, private)
        # Ignore stale parent IDs belonging to an earlier owner of this PID.
        stack.extend(child for child in children.get(current, []) if table[child][0] >= created)
    return result


def window(pid):
    user = c.windll.user32
    sizes = []

    @c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def visit(handle, param):
        hwnd = w.HWND(handle)
        owner = w.DWORD()
        user.GetWindowThreadProcessId(hwnd, c.byref(owner))
        if owner.value == pid and user.IsWindowVisible(hwnd) and not user.IsIconic(hwnd):
            rect = w.RECT()
            if user.GetClientRect(hwnd, c.byref(rect)) and rect.right > 0 and rect.bottom > 0:
                sizes.append((rect.right, rect.bottom))
        return True

    if not user.EnumWindows(visit, 0):
        raise OSError("could not enumerate visible windows")
    return max(sizes, key=lambda pair: pair[0] * pair[1], default=None)
