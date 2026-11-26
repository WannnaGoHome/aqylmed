"""Sample this process's RSS and NVIDIA process memory (not whole-device usage)."""
import shutil
import subprocess
import threading
import time
from contextlib import AbstractContextManager


class ResourceSampler(AbstractContextManager):
    def __init__(self, interval=0.2):
        self.interval = interval
        self.peak_rss_bytes = None
        self.peak_vram_bytes = None
        self.samples = 0
        self._stop = threading.Event()
        self._thread = None
        self._gpu = shutil.which("nvidia-smi")

    def _sample(self):
        # psutil is benchmark-only; regular API startup does not require it.
        import psutil
        process = psutil.Process()
        pids = {process.pid}
        rss = process.memory_info().rss
        for child in process.children(recursive=True):
            try:
                rss += child.memory_info().rss
                pids.add(child.pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        self.peak_rss_bytes = max(self.peak_rss_bytes or 0, rss)
        self.samples += 1
        if self._gpu:
            try:
                result = subprocess.run(
                    [self._gpu, "--query-compute-apps=pid,used_gpu_memory", "--format=csv,noheader,nounits"],
                    capture_output=True, text=True, timeout=2, check=True)
                rows = [line.split(",") for line in result.stdout.splitlines() if line.strip()]
                memory = sum(int(m.strip()) * 1024 * 1024 for pid, m in rows if int(pid.strip()) in pids)
                self.peak_vram_bytes = max(self.peak_vram_bytes or 0, memory)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass  # unavailable is null, never an invented zero

    def _poll(self):
        while not self._stop.wait(self.interval):
            self._sample()

    def __enter__(self):
        self._sample()
        self._thread = threading.Thread(target=self._poll, daemon=True)
        self._thread.start()
        self.started = time.perf_counter()
        return self

    def __exit__(self, *args):
        self._stop.set()
        self._thread.join(timeout=3)
        self._sample()
        self.elapsed = time.perf_counter() - self.started

    def as_dict(self):
        return dict(peak_rss_bytes=self.peak_rss_bytes, peak_vram_bytes=self.peak_vram_bytes,
                    memory_samples=self.samples, sample_interval_seconds=self.interval)
