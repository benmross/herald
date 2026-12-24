"""Space for another managed model, including the server's shared work slice."""
from pathlib import Path

from . import config

MIB = 1024 ** 2


def headroom():
    """Return MiB available after reserving space for interactive work."""
    available = []
    try:
        fields = Path("/proc/meminfo").read_text().splitlines()
        free = next(int(line.split()[1]) for line in fields if line.startswith("MemAvailable:"))
        available.append(free // 1024 - 2048)
    except (OSError, ValueError, IndexError, StopIteration):
        pass
    try:
        group = Path("/proc/self/cgroup").read_text().split("0::", 1)[1].strip()
        user = next(p for p in Path(group).parents if p.name.startswith("user@"))
        work = Path("/sys/fs/cgroup") / user.relative_to("/") / "herald.slice/herald-work.slice"
        used = int((work / "memory.current").read_text())
        for filename in ("memory.high", "memory.max"):
            value = (work / filename).read_text().strip()
            if value != "max":
                available.append((int(value) - used) // MIB - 1024)
    except (OSError, ValueError, IndexError, StopIteration):
        pass
    return min(available) if available else None


def limit():
    return max(0, int(config.get("engines.delegation.max_workers", 0)))


def pressure():
    room = headroom()
    return room is not None and room < 768
