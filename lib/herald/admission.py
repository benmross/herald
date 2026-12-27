"""Space for another managed model, including the server's shared work slice."""
from pathlib import Path

from . import config

MIB = 1024 ** 2


NEED = 768  # MiB for one more worker to start


def headroom():
    """(MiB left after reserving space for interactive work, what sets that
    limit), or None if nothing could be measured."""
    available = []
    try:
        fields = Path("/proc/meminfo").read_text().splitlines()
        free = next(int(line.split()[1]) for line in fields if line.startswith("MemAvailable:"))
        available.append((free // 1024 - 2048, f"{free / 1024 ** 2:.1f} GB available on the machine, 2 GB of it kept for chats"))
    except (OSError, ValueError, IndexError, StopIteration):
        pass
    try:
        group = Path("/proc/self/cgroup").read_text().split("0::", 1)[1].strip()
        user = next(p for p in Path(group).parents if p.name.startswith("user@"))
        work = Path("/sys/fs/cgroup") / user.relative_to("/") / "herald.slice/herald-work.slice"
        used = _held(work)
        for filename in ("memory.high", "memory.max"):
            value = (work / filename).read_text().strip()
            if value != "max":
                available.append(((int(value) - used) // MIB - 1024, f"Herald's work holds {used / 1024 ** 3:.1f} of its {int(value) / 1024 ** 3:.1f} GB, 1 GB of it kept for chats"))
    except (OSError, ValueError, IndexError, StopIteration):
        pass
    return min(available) if available else None


def _held(group):
    """Bytes the group cannot give back. memory.current also counts clean file
    cache, which the kernel drops on demand: on 26 December 2026 it held five
    workers back with 10 GB available. Files in /tmp are memory (shmem) and stay
    counted, since they sit on neither file list."""
    current = int((group / "memory.current").read_text())
    try:
        stat = {k: int(v) for k, v in (line.split() for line in (group / "memory.stat").read_text().splitlines())}
        clean = stat["active_file"] + stat["inactive_file"] - stat["file_dirty"] - stat["file_writeback"]
        return current - max(0, clean) - stat["slab_reclaimable"]
    except (OSError, ValueError, KeyError):
        return current


def limit():
    return max(0, int(config.get("engines.delegation.max_workers", 0)))


def pressure():
    """Why another worker has no room now, or None."""
    room = headroom()
    if room is None or room[0] >= NEED:
        return None
    return f"low available memory: {room[1]}, and a worker needs {NEED} MB more"
