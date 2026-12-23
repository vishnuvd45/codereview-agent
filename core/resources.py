"""CPU, RAM, GPU and VRAM monitoring, and the memory check before loading the large model.

- CPU and RAM come from psutil.
- GPU utilisation and VRAM come from `nvidia-smi` (installed with the NVIDIA driver on Windows and Linux).
- Loaded models and how much of each sits in VRAM come from Ollama's /api/ps.
Everything is optional: if a source is missing the value is null, never guessed.
"""
import os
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


@lru_cache
def vram_total_mb() -> float | None:
    """Total VRAM of the first GPU, read once (None without an NVIDIA GPU)."""
    g = gpu()
    return g["vram_total_mb"] if g else None


def remote_ollama() -> bool:
    """True when Ollama runs on another machine: the memory and the GPU of this one say nothing about it then."""
    from core.llm import LOCAL_HOSTS
    return not LOCAL_HOSTS.match(os.getenv("OLLAMA_BASE_URL", "").strip() or "http://localhost")


def _auth(url: str) -> dict:
    from core.providers.ollama_provider import ollama_auth
    return ollama_auth(url)


def auto_concurrency() -> int:
    """Model calls at the same time when MAX_CONCURRENT_MODELS is not set: over 10 GB of VRAM 3, over 6 GB 2, else 1.
    On a 4 GB GPU two calls do not fit: each needs its own context, layers move to the CPU and both get slower."""
    if remote_ollama():
        return 1                                   # its GPU is not visible from here: set MAX_CONCURRENT_MODELS
    total = vram_total_mb() or 0
    return 3 if total > 10 * 1024 else 2 if total > 6 * 1024 else 1


# VRAM a loaded model takes with an 8K context (weights + KV cache), rounded up
TIER_VRAM_MB = {"small": 1600, "medium": 2700, "large": 5700, "premium": 10500}


def fit_together(models: set[str]) -> bool:
    """May these models be in VRAM at the same time? Unknown VRAM: no."""
    from core import routing
    total = vram_total_mb()
    if total is None or remote_ollama():
        return False
    usual = set(routing.PROVIDER_DEFAULTS["ollama"].values()) | {routing.PREMIUM_DEFAULT}
    sizes = ollama_model_sizes() if models - usual else {}

    def need(m: str) -> float:
        table = TIER_VRAM_MB[routing.tier_of(m)]
        return table if m in usual else max(table, sizes[m] * 1024 * 1.1 + 1200) if m in sizes else table
    return sum(need(m) for m in models) + VRAM_RESERVE_MB <= total


def ollama_loaded() -> list[dict] | None:
    try:
        r = httpx.get(f"{get_settings().ollama_base_url}/api/ps", timeout=3, **_auth(get_settings().ollama_base_url))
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


# Auto estimate of the system RAM the large model needs (MIN_FREE_RAM_GB_LARGE=auto). Facts behind the numbers
# (docs/HARDWARE_PROFILE.md): qwen2.5-coder:7b Q4_K_M is ~4.7 GB of weights; on a 4 GB GPU the part that does not fit
# in free VRAM is held in system RAM; the runner and the KV cache (8K context, q8_0) need a little more.
LARGE_MODEL_DEFAULT_GB = 4.7      # used when Ollama does not report the model's size
VRAM_RESERVE_MB = 400             # display, CUDA context and the KV cache that stay on the GPU
RUNNER_OVERHEAD_GB = 0.8          # llama runner process, CPU-side KV cache, buffers


def ollama_model_sizes() -> dict[str, float]:
    """Size in GB of every pulled model, from Ollama's /api/tags ({} when Ollama is unreachable)."""
    try:
        r = httpx.get(f"{get_settings().ollama_base_url}/api/tags", timeout=3, **_auth(get_settings().ollama_base_url))
        r.raise_for_status()
        return {m.get("name", ""): (m.get("size") or 0) / 2**30 for m in r.json().get("models", [])}
    except (httpx.HTTPError, ValueError):
        return {}


_INSTALLED: dict[str, tuple[float, frozenset[str]]] = {}


def installed_models() -> frozenset[str]:
    """Names of the models Ollama has, asked at most once a minute (empty when Ollama does not answer)."""
    url = get_settings().ollama_base_url
    when, names = _INSTALLED.get(url, (0.0, frozenset()))
    if not when or time.monotonic() - when > 60:
        names = frozenset(ollama_model_sizes())
        _INSTALLED[url] = (time.monotonic(), names)
    return names


def ram_needed_gb(model: str, vram_free_mb: float | None) -> tuple[float, str]:
    """(GB of free system RAM the model needs, how it was worked out). A fixed MIN_FREE_RAM_GB_LARGE wins.

    Before this estimate the check asked for a fixed 4 GB. On the 16 GB laptop with Docker Desktop that was almost never
    free (0.8-3.0 GB in every reported run), so every 7B call fell back to 3B, although only the part of the weights
    that does not fit in VRAM needs system RAM."""
    s = get_settings()
    if s.min_free_ram_gb_large is not None:
        return s.min_free_ram_gb_large, "MIN_FREE_RAM_GB_LARGE"
    from core import routing
    default = 9.0 if routing.tier_of(model) == "premium" else LARGE_MODEL_DEFAULT_GB
    size = ollama_model_sizes().get(model) or default
    usable_vram = max(0.0, ((vram_free_mb or 0.0) - VRAM_RESERVE_MB) / 1024) if vram_free_mb is not None else 0.0
    spill = max(0.0, size - usable_vram)
    need = round(spill + RUNNER_OVERHEAD_GB + s.min_free_ram_margin_gb, 2)
    return need, (f"{size:.1f} GB model - {usable_vram:.1f} GB usable VRAM + {RUNNER_OVERHEAD_GB} GB runner "
                  f"+ {s.min_free_ram_margin_gb} GB margin")


def too_tight_for(model: str) -> str | None:
    """Reason to skip the large (or premium) model right now, or None. The smaller tiers are not checked."""
    from core import routing
    if routing.tier_of(model) not in ("large", "premium") or remote_ollama():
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
    g = snap["gpu"]
    vram_avail = g["vram_free_mb"] + vram_back_mb if g else None
    if snap["ram_free_gb"] is not None:
        ram = round(snap["ram_free_gb"] + ram_back_gb, 2)
        need, how = ram_needed_gb(model, vram_avail)
        if ram < need:
            freed = f", counting {ram_back_gb:.1f} GB from unloading the current model" if ram_back_gb else ""
            return f"only {ram} GB RAM free{freed} (needs {need:g} GB: {how})"
    if g and vram_avail < s.min_free_vram_mb:
        return f"only {int(vram_avail)} MB VRAM free (another program is using the GPU)"
    return None


def unload(model: str) -> None:
    """Asks Ollama to drop a model from memory now."""
    try:
        httpx.post(f"{get_settings().ollama_base_url}/api/generate", json={"model": model, "keep_alive": 0}, timeout=30, **_auth(get_settings().ollama_base_url))
    except httpx.HTTPError:
        pass


def _sleep(seconds: float) -> None:   # replaced in tests
    time.sleep(seconds)


def wait_unloaded(models: set[str], limit: float = 5.0) -> None:
    """Ollama answers an unload request before the memory is back; wait until the models are gone from /api/ps."""
    end = time.monotonic() + limit
    while time.monotonic() < end:
        loaded = ollama_loaded()
        if loaded is None or not models & {m["model"] for m in loaded}:
            return
        _sleep(0.25)


STALL_S = 5.0                # nothing freed for this long: waiting longer will not help
RETRY_AFTER_S = 300.0        # after a wait that did not help, do not wait again for this long
_last_failed_wait: float | None = None


def make_room(model: str, max_wait: float, keep: set[str] = frozenset()) -> tuple[str | None, list[str], float]:  # type: ignore[assignment]
    """For a call that should get the large model: unload every other model (`keep` = in use right now), then wait for
    the memory. Returns (reason it still does not fit or None, models unloaded, seconds spent).

    RAM held by other programs (browser, Docker Desktop) does not come back by waiting, so the wait ends early when
    nothing more is freed, and one failed wait is not repeated for RETRY_AFTER_S."""
    global _last_failed_wait
    start = time.monotonic()
    if too_tight_for(model) is None:
        return None, [], 0.0
    others = [m["model"] for m in ollama_loaded() or [] if m["model"] != model and m["model"] not in keep]
    for m in others:
        unload(m)
    if others:
        wait_unloaded(set(others))
    waited_recently = _last_failed_wait is not None and start - _last_failed_wait < RETRY_AFTER_S
    end = start + (0 if waited_recently else max_wait)
    reason = too_tight_for(model)
    best, since = snapshot(include_ollama=False).get("ram_free_gb") or 0.0, time.monotonic()
    while reason and time.monotonic() < end and time.monotonic() - since < STALL_S:
        _sleep(0.5)
        reason = too_tight_for(model)
        free = snapshot(include_ollama=False).get("ram_free_gb") or 0.0
        if free > best + 0.1:
            best, since = free, time.monotonic()
    if reason and not waited_recently:
        _last_failed_wait = time.monotonic()
    elif reason is None:
        _last_failed_wait = None
    return reason, others, round(time.monotonic() - start, 1)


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
