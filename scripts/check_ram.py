"""RAM as the app sees it (psutil "available" = free + reclaimable cache), with the 7B pre-check. Used by check.ps1."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import psutil  # noqa: E402

vm = psutil.virtual_memory()
avail, total = vm.available / 2**30, vm.total / 2**30
from core import resources, routing  # noqa: E402

g = resources.gpu()
need, how = resources.ram_needed_gb(routing.tier_models()["large"], g["vram_free_mb"] if g else None)
print(f"{avail:.1f} GB available of {total:.1f} GB (the 7B model needs {need:g} GB available: {how})")
if avail < need:
    print("WARNING: not enough for the 7B model right now. Reviews will fall back to 3B (logged as a fallback) and a "
          "7B benchmark would not measure 7B. Close Chrome tabs, games and other large programs, then check again.")
else:
    print("OK for the 7B model")
