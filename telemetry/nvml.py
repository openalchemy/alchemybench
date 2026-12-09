"""NVML sampler (target 200 ms; the ACTUAL interval is recorded, spec p.8).

Peak VRAM is the observed sampled device memory in use, not the exact process
allocator peak. GPU energy is the trapezoidal integral of sampled power / 3600
(GPU only, not whole-system electricity).
"""
from __future__ import annotations

import statistics
import threading
import time
from typing import Callable, Protocol

GIB = 1024 ** 3


class Backend(Protocol):
    def read(self) -> tuple[int, float | None]:
        """Return (memory_used_bytes, power_watts or None)."""


class PynvmlBackend:
    """Real NVML via the `nvidia-ml-py` package (import name pynvml)."""

    def __init__(self, index: int = 0):
        import pynvml  # noqa: WPS433 - optional dependency
        self._nv = pynvml
        pynvml.nvmlInit()
        self._h = pynvml.nvmlDeviceGetHandleByIndex(index)

    def device_info(self) -> dict:
        nv = self._nv
        name = nv.nvmlDeviceGetName(self._h)
        info = {"name": name.decode() if isinstance(name, bytes) else name, "count": nv.nvmlDeviceGetCount()}
        try:
            info["driver"] = nv.nvmlSystemGetDriverVersion()
            if isinstance(info["driver"], bytes):
                info["driver"] = info["driver"].decode()
        except Exception:  # pragma: no cover - driver dependent
            info["driver"] = None
        try:
            info["power_cap_w"] = nv.nvmlDeviceGetEnforcedPowerLimit(self._h) / 1000.0
        except Exception:  # pragma: no cover
            info["power_cap_w"] = None
        return info

    def read(self) -> tuple[int, float | None]:
        mem = self._nv.nvmlDeviceGetMemoryInfo(self._h).used
        try:
            power = self._nv.nvmlDeviceGetPowerUsage(self._h) / 1000.0
        except Exception:  # pragma: no cover
            power = None
        return int(mem), power

    def close(self) -> None:
        try:
            self._nv.nvmlShutdown()
        except Exception:  # pragma: no cover
            pass


def trapezoid_wh(samples: list[tuple[float, float | None]]) -> float | None:
    """Integrate (t_seconds, watts) samples; None if fewer than two usable samples."""
    pts = [(t, w) for t, w in samples if w is not None]
    if len(pts) < 2:
        return None
    joules = 0.0
    for (t0, w0), (t1, w1) in zip(pts, pts[1:]):
        joules += (t1 - t0) * (w0 + w1) / 2.0
    return joules / 3600.0


def summarize_samples(samples: list[dict], target_interval_ms: float, sampler: str) -> dict:
    """samples: [{t: monotonic seconds, mem_bytes, power_w}] -> run-record telemetry block."""
    out = {"sampler": sampler, "target_interval_ms": target_interval_ms, "samples_n": len(samples),
           "actual_interval_ms_median": None, "actual_interval_ms_max": None,
           "peak_vram_gib": None, "gpu_energy_wh": None, "missing": {}}
    if len(samples) >= 2:
        gaps = [(b["t"] - a["t"]) * 1000.0 for a, b in zip(samples, samples[1:])]
        out["actual_interval_ms_median"] = round(statistics.median(gaps), 3)
        out["actual_interval_ms_max"] = round(max(gaps), 3)
    else:
        out["missing"]["actual_interval_ms_median"] = "fewer than two samples"
        out["missing"]["actual_interval_ms_max"] = "fewer than two samples"
    if samples:
        out["peak_vram_gib"] = round(max(s["mem_bytes"] for s in samples) / GIB, 4)
    else:
        out["missing"]["peak_vram_gib"] = "no samples"
    wh = trapezoid_wh([(s["t"], s.get("power_w")) for s in samples])
    if wh is None:
        out["missing"]["gpu_energy_wh"] = "fewer than two power samples"
    else:
        out["gpu_energy_wh"] = round(wh, 6)
    if not out["missing"]:
        del out["missing"]
    return out


class NvmlSampler:
    """Background sampler. Usage: with NvmlSampler() as s: ...; s.summary()."""

    def __init__(self, target_interval_ms: float = 200.0, backend: Backend | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self.target_interval_ms = target_interval_ms
        self.clock = clock
        self.samples: list[dict] = []
        self.unavailable_reason: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.backend = backend
        if self.backend is None:
            try:
                self.backend = PynvmlBackend()
            except Exception as exc:  # no NVML, no GPU, package missing
                self.unavailable_reason = f"NVML unavailable: {type(exc).__name__}: {exc}"

    def device_info(self) -> dict | None:
        fn = getattr(self.backend, "device_info", None)
        return fn() if fn else None

    def sample_once(self) -> None:
        mem, power = self.backend.read()
        self.samples.append({"t": self.clock(), "mem_bytes": mem, "power_w": power})

    def _loop(self) -> None:
        period = self.target_interval_ms / 1000.0
        while not self._stop.is_set():
            started = self.clock()
            try:
                self.sample_once()
            except Exception as exc:  # pragma: no cover - device lost mid-run
                self.unavailable_reason = f"NVML read failed: {exc}"
                return
            self._stop.wait(max(0.0, period - (self.clock() - started)))

    def __enter__(self) -> "NvmlSampler":
        if self.backend is not None and self.unavailable_reason is None:
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
            try:
                self.sample_once()  # closing sample at the boundary
            except Exception:  # pragma: no cover
                pass

    def summary(self) -> dict:
        if self.unavailable_reason and not self.samples:
            return {"sampler": "nvml", "target_interval_ms": self.target_interval_ms, "samples_n": 0,
                    "actual_interval_ms_median": None, "actual_interval_ms_max": None,
                    "peak_vram_gib": None, "gpu_energy_wh": None,
                    "missing": {k: self.unavailable_reason for k in
                                ("actual_interval_ms_median", "actual_interval_ms_max", "peak_vram_gib", "gpu_energy_wh")}}
        return summarize_samples(self.samples, self.target_interval_ms, "nvml")
