"""Container memory readings from cgroups and the controllable memory leak for fault F8."""

import threading
import time
from pathlib import Path

# ============= Constants =============

CGROUP_V2_ROOT = Path("/sys/fs/cgroup")
CGROUP_V1_MEMORY = Path("/sys/fs/cgroup/memory")
UNLIMITED_THRESHOLD_BYTES = 2**60
LEAK_CHUNK_INTERVAL_SECONDS = 1.0


# ============= cgroup readers =============


def read_int_file(path: Path) -> int | None:
    """One-line helper reading an integer file, None when absent or `max`."""
    try:
        text = path.read_text().strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None


def container_memory(
    root_v2: Path = CGROUP_V2_ROOT, root_v1: Path = CGROUP_V1_MEMORY
) -> tuple[int | None, int | None]:
    """
    Read container memory usage and limit, cgroup v2 first, then v1.

    Parameters
    ----------
    root_v2 : Path
        cgroup v2 mount point.
    root_v1 : Path
        cgroup v1 memory controller mount point.

    Returns
    -------
    usage_bytes : int | None
        Current usage.
    limit_bytes : int | None
        Limit, None when unlimited or unreadable.
    """
    usage = read_int_file(root_v2 / "memory.current")
    limit = read_int_file(root_v2 / "memory.max")
    if usage is None:
        usage = read_int_file(root_v1 / "memory.usage_in_bytes")
        limit = read_int_file(root_v1 / "memory.limit_in_bytes")
    if limit is not None and limit >= UNLIMITED_THRESHOLD_BYTES:
        limit = None
    return usage, limit


# ============= Leak =============


class MemoryLeak:
    """
    Background allocation of `rate_mb_per_second` until usage reaches `ceiling_fraction` of
    the container limit, then hold. A ceiling above 1 leaks until the kernel OOM-kills.
    """

    def __init__(self):
        """Create an inactive leak."""
        self.rate_mb_per_second = 0.0
        self.ceiling_fraction = 0.95
        self.retained_list: list[bytearray] = []
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    @property
    def active(self) -> bool:
        """Whether the leak is enabled."""
        return self.rate_mb_per_second > 0

    @property
    def retained_bytes(self) -> int:
        """Bytes currently held by the leak."""
        return sum(len(chunk) for chunk in self.retained_list)

    def enable(self, rate_mb_per_second: float, ceiling_fraction: float = 0.95) -> None:
        """
        Start or retune the leak.

        Parameters
        ----------
        rate_mb_per_second : float
            Allocation rate.
        ceiling_fraction : float
            Stop growing at this fraction of the limit.
        """
        with self._lock:
            self.rate_mb_per_second = rate_mb_per_second
            self.ceiling_fraction = ceiling_fraction
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, daemon=True)
                self._thread.start()

    def disable(self) -> None:
        """Stop the leak and release what it holds."""
        with self._lock:
            self.rate_mb_per_second = 0.0
            self.retained_list.clear()

    def _below_ceiling(self) -> bool:
        """Whether usage is below the ceiling; unknown limits always allow growth."""
        usage, limit = container_memory()
        if usage is None or limit is None:
            return True
        return usage < self.ceiling_fraction * limit

    def _run(self) -> None:
        """Allocation loop; touches every page so the memory is actually resident."""
        while True:
            time.sleep(LEAK_CHUNK_INTERVAL_SECONDS)
            with self._lock:
                rate = self.rate_mb_per_second
            if rate <= 0:
                continue
            if not self._below_ceiling():
                continue
            chunk = bytearray(int(rate * 1024 * 1024))
            for offset in range(0, len(chunk), 4096):
                chunk[offset] = 1
            with self._lock:
                if self.rate_mb_per_second > 0:
                    self.retained_list.append(chunk)
