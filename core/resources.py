"""CPU, RAM, GPU and VRAM monitoring, and the memory check before loading the large model.

- CPU and RAM come from psutil.
- GPU utilisation and VRAM come from `nvidia-smi` (installed with the NVIDIA driver on Windows and Linux).
- Loaded models and how much of each sits in VRAM come from Ollama's /api/ps.
Everything is optional: if a source is missing the value is null, never guessed.
"""
import shutil
import subprocess
import threading
import time
from functools import lru_cache

import httpx

from app.config import get_settings

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None


@lru_cache
def _nvidia_smi() -> str | None:
    return shutil.which("nvidia-smi")


def gpu() -> dict | None:
    exe = _nvidia_smi()
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "--query-gpu=name,utilization.gpu,memory.used,memory.total",
                              "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5).stdout
        name, util, used, total = [x.strip() for x in out.strip().splitlines()[0].split(",")]
        return {"name": name, "util_pct": float(util), "vram_used_mb": float(used), "vram_total_mb": float(total),
                "vram_free_mb": float(total) - float(used)}
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError):
        return None


def ollama_loaded() -> list[dict] | None:
    try:
        r = httpx.get(f"{get_settings().ollama_base_url}/api/ps", timeout=3)
        r.raise_for_status()
        return [{"model": m.get("name"), "size_mb": round(m.get("size", 0) / 2**20),
                 "vram_mb": round(m.get("size_vram", 0) / 2**20)} for m in r.json().get("models", [])]
    except (httpx.HTTPError, ValueError):
        return None


def snapshot(include_ollama: bool = True) -> dict:
    snap = {"time": time.time(), "cpu_pct": None, "ram_used_gb": None, "ram_total_gb": None, "ram_free_gb": None,
            "gpu": gpu()}
    if psutil:
        vm = psutil.virtual_memory()
        snap.update(cpu_pct=psutil.cpu_percent(interval=None), ram_used_gb=round(vm.used / 2**30, 2),
                    ram_total_gb=round(vm.total / 2**30, 2), ram_free_gb=round(vm.available / 2**30, 2))
    if include_ollama:
        snap["ollama_loaded"] = ollama_loaded()
    return snap


def too_tight_for(model: str) -> str | None:
    """Reason to skip the large model right now, or None. Only the large tier is checked."""
    from core import routing
    if routing.tier_of(model) != "large":
        return None
    s = get_settings()
    snap = snapshot(include_ollama=False)
    # Memory held by other Ollama models comes back before the large model loads (UNLOAD_ON_SWITCH, one loaded model),
    # so it counts as free here. Laptop run 2026-12-07: the check saw 2.4 GB free while the 3B model still held ~2 GB,
    # and skipped 7B although it would have fitted after the switch.
    loaded = ollama_loaded() or []
    if any(m["model"] == model for m in loaded):
        return None   # already in memory: the next call needs no new RAM (laptop: 7B swapped for 3B mid-review)
    ram_back_gb, vram_back_mb = 0.0, 0.0
    if s.unload_on_switch:
        for m in loaded:
            if m["model"] != model:
                ram_back_gb += max(0, m["size_mb"] - m["vram_mb"]) / 1024
                vram_back_mb += m["vram_mb"]
    if snap["ram_free_gb"] is not None:
        ram = round(snap["ram_free_gb"] + ram_back_gb, 2)
        if ram < s.min_free_ram_gb_large:
            freed = f", counting {ram_back_gb:.1f} GB from unloading the current model" if ram_back_gb else ""
            return f"only {ram} GB RAM free{freed} (needs {s.min_free_ram_gb_large} GB)"
    g = snap["gpu"]
    if g and g["vram_free_mb"] + vram_back_mb < s.min_free_vram_mb:
        return f"only {int(g['vram_free_mb'] + vram_back_mb)} MB VRAM free (another program is using the GPU)"
    return None


class Monitor:
    """Samples resources every `interval` seconds while a review runs; keeps peaks and averages."""

    def __init__(self, interval: float = 1.0):
        self.interval = interval
        self.samples: list[dict] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self):
        if psutil:
            psutil.cpu_percent(interval=None)  # prime the counter
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return self

    def _loop(self):
        while not self._stop.is_set():
            self.samples.append(snapshot(include_ollama=False))
            self._stop.wait(self.interval)

    def __exit__(self, *exc):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)

    def summary(self) -> dict:
        def peak(fn):
            vals = [v for v in (fn(s) for s in self.samples) if v is not None]
            return max(vals) if vals else None

        def avg(fn):
            vals = [v for v in (fn(s) for s in self.samples) if v is not None]
            return round(sum(vals) / len(vals), 1) if vals else None
        g0 = next((s["gpu"] for s in self.samples if s["gpu"]), None)
        return {
            "samples": len(self.samples),
            "cpu_avg_pct": avg(lambda s: s["cpu_pct"]), "cpu_peak_pct": peak(lambda s: s["cpu_pct"]),
            "ram_peak_gb": peak(lambda s: s["ram_used_gb"]),
            "ram_total_gb": self.samples[0]["ram_total_gb"] if self.samples else None,
            "gpu_name": g0["name"] if g0 else None,
            "gpu_avg_pct": avg(lambda s: s["gpu"] and s["gpu"]["util_pct"]),
            "vram_peak_mb": peak(lambda s: s["gpu"] and s["gpu"]["vram_used_mb"]),
            "vram_total_mb": g0["vram_total_mb"] if g0 else None,
        }
