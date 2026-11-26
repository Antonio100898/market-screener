"""How many derive processes this machine can carry right now.

The owner's machine is shared (16 GB, other programs running), so the batch jobs
size their process pools from the memory that is actually free, not from the
core count alone.
"""
from __future__ import annotations

import ctypes
import os
from collections import deque
from concurrent.futures import ProcessPoolExecutor

# Peak working set of one worker process: 127 MB deriving every dashboard filer,
# about 220 MB auditing EDINET rows (local/speedup-2026-11-26/profile.md).
WORKER_PEAK_MB = 300
# The whole run, all processes together, stays under this.
MEMORY_BUDGET_MB = 6000
# Left free for everything else on the machine.
RESERVE_MB = 512


def available_mb() -> int:
    """Physical memory the OS can hand out now, in MB."""
    if os.name == "nt":
        class Status(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        status = Status()
        status.dwLength = ctypes.sizeof(Status)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
        return status.ullAvailPhys // 2**20
    return os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // 2**20


def current_mb() -> int:
    """This process's working set, in MB."""
    if os.name == "nt":
        class Counters(ctypes.Structure):
            _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        *((f"pad{i}", ctypes.c_size_t) for i in range(6))]
        counters = Counters()
        counters.cb = ctypes.sizeof(Counters)
        kernel32 = ctypes.windll.kernel32
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi = ctypes.windll.psapi
        psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
        psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters),
                                   counters.cb)
        return counters.WorkingSetSize // 2**20
    import resource
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024


def worker_count(requested: int | None = None) -> int:
    """Processes that fit in free memory and the budget, leaving two cores idle.

    The budget counts what the calling process already holds.
    """
    if requested:
        return max(1, requested)
    budget = min(MEMORY_BUDGET_MB - current_mb(), available_mb() - RESERVE_MB)
    return max(1, min((os.cpu_count() or 3) - 2, budget // WORKER_PEAK_MB))


def ordered_map(function, chunks, workers: int, *args):
    """``function(chunk, *args)`` for each chunk in worker processes, results in order.

    Only about two chunks per worker are in flight, so a long input never sits
    in memory twice.
    """
    with ProcessPoolExecutor(max_workers=workers) as pool:
        pending = deque()
        for chunk in chunks:
            pending.append(pool.submit(function, list(chunk), *args))
            if len(pending) >= workers * 2:
                yield pending.popleft().result()
        while pending:
            yield pending.popleft().result()
