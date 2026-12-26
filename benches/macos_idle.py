"""macOS process tree counters and onscreen window bounds without capturing pixels."""
import ctypes as c
from functools import lru_cache


class Usage(c.Structure):
    # rusage_info_v0 in sys/resource.h
    _fields_ = [("uuid", c.c_ubyte * 16)] + [
        (field, c.c_uint64) for field in (
            "user", "system", "idle", "wakeups", "pageins", "wired", "resident",
            "footprint", "started", "exited")
    ]


@lru_cache(maxsize=1)
def timebase():
    rate = (c.c_uint32 * 2)()
    if c.CDLL(None).mach_timebase_info(rate) or not all(rate):
        raise RuntimeError("cannot read Mach clock frequency")
    return tuple(rate)


def snapshot(pid):
    lib = c.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    numerator, denominator = timebase()
    result = {}
    stack = [pid]
    while stack:
        current = stack.pop()
        row = Usage()
        if lib.proc_pid_rusage(current, 0, c.byref(row)) != 0:
            raise OSError(c.get_errno(), "cannot read process usage")
        if current in result or not row.started or row.exited or not row.footprint:
            raise RuntimeError("invalid macOS process sample")
        cpu = (row.user + row.system) * numerator // denominator
        result[current] = (row.started, cpu, row.footprint)
        children = (c.c_int * 1024)()
        count = lib.proc_listchildpids(current, children, c.sizeof(children))
        if count < 0 or count >= len(children):
            raise RuntimeError("incomplete macOS child list")
        stack.extend(children[:count])
    return result


@lru_cache(maxsize=1)
def graphics():
    cg = c.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    cf = c.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    ptr = c.c_void_p
    for function, restype, args in [
        (cg.CGWindowListCopyWindowInfo, ptr, [c.c_uint32, c.c_uint32]),
        (cg.CGRectMakeWithDictionaryRepresentation, c.c_bool, [ptr, ptr]),
        (cf.CFArrayGetCount, c.c_long, [ptr]),
        (cf.CFArrayGetValueAtIndex, ptr, [ptr, c.c_long]),
        (cf.CFDictionaryGetValue, ptr, [ptr, ptr]),
        (cf.CFNumberGetValue, c.c_bool, [ptr, c.c_long, ptr]),
        (cf.CFRelease, None, [ptr]),
    ]:
        function.restype = restype
        function.argtypes = args
    return cg, cf, [ptr.in_dll(cg, "kCGWindow" + key) for key in ("OwnerPID", "Layer", "Bounds")]


def window(pid):
    cg, cf, (owner, layer, bounds) = graphics()
    windows = cg.CGWindowListCopyWindowInfo(1 | 16, 0)  # onscreen, exclude desktop
    if not windows:
        raise RuntimeError("missing WindowServer session")

    def number(item, key):
        value = cf.CFDictionaryGetValue(item, key)
        result = c.c_int32()
        if value and cf.CFNumberGetValue(value, 3, c.byref(result)):
            return result.value
        return None

    sizes = []
    try:
        for index in range(cf.CFArrayGetCount(windows)):
            item = cf.CFArrayGetValueAtIndex(windows, index)
            if number(item, owner) != pid or number(item, layer) != 0:
                continue
            size = cf.CFDictionaryGetValue(item, bounds)
            rect = (c.c_double * 4)()
            if size and cg.CGRectMakeWithDictionaryRepresentation(size, rect):
                sizes.append((int(rect[2]), int(rect[3])))
    finally:
        cf.CFRelease(windows)
    return max(sizes, key=lambda pair: pair[0] * pair[1], default=None)
