"""Configuration and routing as the app sees it (same data as GET /api/health). Used by check.ps1."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.api.system import health  # noqa: E402

h = health()
print(json.dumps({k: h.get(k) for k in ("ready", "tiers", "llm_max_concurrency", "sandbox", "static_tools", "ollama")},
                 indent=2))
missing = [t for t, ok in h["static_tools"].items() if not ok]
if missing:
    print("Static tools not found (reported as unavailable in reviews):", ", ".join(missing))
print("standard mode, risky code:")
print(json.dumps(h["routing"]["standard"], indent=2))
