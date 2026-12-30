import os
from pathlib import Path


QUOTA_FIELDS = ("nr_periods", "nr_throttled", "throttled_usec")


def current_group(*members):
    """Verify membership rather than silently falling back to the mount root."""
    unified, = [row[3:] for row in Path("/proc/self/cgroup").read_text().splitlines()
                if row.startswith("0::/")]
    if ".." in Path(unified).parts:
        raise ValueError("unavailable cgroup namespace")
    group = Path("/sys/fs/cgroup") / unified.lstrip("/")
    processes = set((group / "cgroup.procs").read_text().splitlines())
    if any(str(pid) not in processes for pid in (os.getpid(), *members)):
        raise ValueError("different CPU groups")
    return group


def quota_values(text):
    values = dict(line.split() for line in text.splitlines())
    result = {key: int(values[key]) for key in QUOTA_FIELDS}
    if min(result.values()) < 0:
        raise ValueError("invalid quota counters")
    return result
