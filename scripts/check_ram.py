"""RAM as the app sees it (psutil "available" = free + reclaimable cache), with the 7B pre-check. Used by check.ps1."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import psutil  # noqa: E402

from app.config import get_settings  # noqa: E402

vm = psutil.virtual_memory()
avail, total = vm.available / 2**30, vm.total / 2**30
need = get_settings().min_free_ram_gb_large
print(f"{avail:.1f} GB available of {total:.1f} GB (the 7B model needs {need:g} GB available: MIN_FREE_RAM_GB_LARGE)")
if avail < need:
    print("WARNING: not enough for the 7B model right now. Reviews will fall back to 3B (logged as a fallback) and a "
          "7B benchmark would not measure 7B. Close Chrome tabs, games and other large programs, then check again.")
else:
    print("OK for the 7B model")
