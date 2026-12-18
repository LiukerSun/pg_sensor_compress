"""Local process memory sampling. Read only PIDs belonging to the test sessions."""
from pathlib import Path
import sys
import threading
import time


def _linux(pid):
    base = Path("/proc") / str(pid)
    stats = {}
    for row in (base / "smaps_rollup").read_text().splitlines():
        key, _, value = row.partition(":")
        if key in ("Rss", "Pss", "Private_Clean", "Private_Dirty", "Private_Hugetlb"):
            stats[key] = int(value.split()[0]) * 1024
    peak = next(int(row.split()[1]) * 1024 for row in (base / "status").read_text().splitlines()
                if row.startswith("VmHWM:"))
    private = stats["Private_Clean"] + stats["Private_Dirty"] + stats.get("Private_Hugetlb", 0)
    return private, stats["Rss"], peak, stats["Pss"]


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class ProcessMemory(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
            (key, ctypes.c_size_t) for key in (
                "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
                "PagefileUsage", "PeakPagefileUsage", "PrivateUsage")]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.K32GetProcessMemoryInfo.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessMemory),
                                                wintypes.DWORD)
    kernel.K32GetProcessMemoryInfo.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL


def _windows(pid):
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        data = ProcessMemory()
        data.cb = ctypes.sizeof(data)
        if not kernel.K32GetProcessMemoryInfo(handle, ctypes.byref(data), data.cb):
            raise ctypes.WinError(ctypes.get_last_error())
        return data.PrivateUsage, data.WorkingSetSize, data.PeakWorkingSetSize, None
    finally:
        kernel.CloseHandle(handle)


def snapshot(pids):
    if sys.platform == "win32":
        return [_windows(pid) for pid in pids]
    if sys.platform.startswith("linux"):
        return [_linux(pid) for pid in pids]
    raise RuntimeError("Process sampling requires a local Windows or Linux host")


def simultaneous_peak(samples, index):
    return max(sum(row[index] for row in sample["processes"]) for sample in samples)


class Monitor:
    def __init__(self, pids, interval_ms):
        self.pids = pids
        self.interval = interval_ms / 1000
        self.samples = []
        self.done = threading.Event()
        self.thread = threading.Thread(target=self.poll, daemon=True)
        self.error = None

    def poll(self):
        try:
            while not self.done.is_set():
                start = time.monotonic()
                rows = snapshot(self.pids)
                self.samples.append({"at_ms": (start - self.start) * 1000, "processes": rows,
                                     "sweep_ms": (time.monotonic() - start) * 1000})
                self.done.wait(max(0, self.interval - (time.monotonic() - start)))
        except Exception as exc:
            self.error = exc

    def __enter__(self):
        self.start = time.monotonic()
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.done.set()
        self.thread.join()
        if self.error is not None:
            raise self.error
        if not self.samples and args[0] is None:
            raise ValueError("No memory samples")
