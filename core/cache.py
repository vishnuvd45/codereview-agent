"""Disk caches: model answers and whole reviews, keyed by everything that can change the result.

Both live under CACHE_DIR (default data/cache) as small JSON files keyed by SHA-256. Delete the folder to clear them.
A cached review is marked as cached in the result, so it is never mistaken for a fresh run.

Cache identity (Phase 5 of the reliability program). A stored result may only be reused when NOTHING that produced it
has changed:

- model answer: provider, model name AND the model's digest (a re-pulled tag has new weights), the generation options
  (temperature, output budget, context cap), the full JSON schema of the answer (not only its class name), the prompt
  (which contains the code and the prompt template), and CACHE_VERSION;
- whole review: the code and file name, the mode and the review options, the routed models and their digests, the
  pipeline's own source (every `core/*.py` file and the Semgrep rule file: prompts, rules, verifier, repairs), the
  versions of the analysis tools, the settings that change what a review does (sandbox, fix limits, context sizes),
  and the CONTENTS of the repository given as context (paths, sizes and modification times), not only its path.

Before this change the review key held only the file, mode, model names and the repository *path*: a review cached
before a rule fix, a tool upgrade, a re-pulled model or an edit elsewhere in the repository was replayed unchanged.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
from dataclasses import asdict, is_dataclass
from functools import lru_cache
from pathlib import Path

from app.config import get_settings

ROOT = Path(__file__).resolve().parent.parent
# settings that change what a review produces (anything else, e.g. ports or API keys, does not)
REVIEW_SETTINGS = ("llm_provider", "llm_fallback_provider", "llm_num_ctx", "llm_num_ctx_large", "llm_ctx_start", "review_part_lines",
                   "sandbox_mode", "sandbox_image", "sandbox_timeout", "sandbox_memory", "sandbox_cpus",
                   "fix_max_findings", "fix_max_iterations", "rag_enabled", "rag_top_k", "repo_context_chars",
                   "fallback_enabled")
# pip-installed analysis tools: their version comes from package metadata (no subprocess)
PY_TOOLS = ("ruff", "bandit", "semgrep", "mypy", "radon", "pytest")
# other tools: the binary's path, size and modification time change when it is upgraded
BIN_TOOLS = ("node", "eslint", "tsc", "go", "javac", "java", "ruby", "php", "gcc", "g++", "clang", "cppcheck", "docker", "shellcheck", "hadolint", "actionlint", "yamllint")
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache", ".ruff_cache",
             "dist", "build", "target", ".idea", ".vscode"}
REPO_FILE_LIMIT = 20000


def key(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()


def _path(kind: str, k: str) -> Path:
    p = Path(get_settings().cache_dir) / kind / k[:2] / f"{k}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _get(kind: str, k: str) -> dict | None:
    p = _path(kind, k)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _put(kind: str, k: str, value: dict) -> None:
    try:
        _path(kind, k).write_text(json.dumps(value), encoding="utf-8")
    except OSError:
        pass


# ---------------- identity parts ----------------

@lru_cache
def pipeline_fingerprint() -> str:
    """Hash of the pipeline's own source: every Python file in core/ (prompts, rules, verifier, repairs, routing) and the
    Semgrep rule file. Any code change of the reviewer invalidates every stored review and model answer."""
    h = hashlib.sha256()
    files = sorted((ROOT / "core").rglob("*.py")) + [ROOT / "sandbox" / "semgrep" / "rules.yml"]
    for p in files:
        try:
            h.update(p.name.encode() + b"\0" + p.read_bytes() + b"\0")
        except OSError:
            h.update(p.name.encode() + b"\0missing\0")
    return h.hexdigest()[:16]


def _bin_identity(name: str) -> str:
    exe = shutil.which(name)
    if not exe:
        return "absent"
    try:
        st = os.stat(exe)
        return f"{exe}:{st.st_size}:{st.st_mtime_ns}"
    except OSError:
        return exe


@lru_cache
def tool_versions() -> dict[str, str]:
    """Versions of the analysis tools (package metadata for pip tools, binary identity for the others)."""
    from importlib import metadata
    out: dict[str, str] = {}
    for name in PY_TOOLS:
        try:
            out[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            out[name] = "absent"
    for name in BIN_TOOLS:
        out[name] = _bin_identity(name)
    return out


def repo_fingerprint(repo_dir: str | None) -> str:
    """Hash of the repository's file list with sizes and modification times. An edit anywhere in the repository
    (which changes the retrieved context and the call graph) changes the key; secret files are skipped by the
    retriever but still count here, so their change also invalidates (safe side)."""
    if not repo_dir:
        return ""
    root = Path(repo_dir)
    if not root.is_dir():
        return f"missing:{repo_dir}"
    h = hashlib.sha256(str(root.resolve()).encode())
    n = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            p = Path(dirpath) / name
            try:
                st = p.stat()
            except OSError:
                continue
            h.update(f"{p.relative_to(root).as_posix()}\0{st.st_size}\0{st.st_mtime_ns}\n".encode())
            n += 1
            if n > REPO_FILE_LIMIT:   # an unbounded walk must not cost more than the review: never reuse then
                return f"uncacheable:{time.time_ns()}"
    return h.hexdigest()[:16]


def settings_fingerprint() -> dict:
    s = get_settings()
    return {name: getattr(s, name, None) for name in REVIEW_SETTINGS}


# Ollama model digests change when a tag is pulled again. Looked up at most once a minute per process.
_DIGESTS: dict[str, tuple[float, dict[str, str]]] = {}
_DIGEST_LOCK = threading.Lock()
DIGEST_TTL = 60.0


def _ollama_digests(base_url: str) -> dict[str, str]:
    import httpx
    try:
        r = httpx.get(f"{base_url}/api/tags", timeout=2)
        r.raise_for_status()
        return {m.get("name", ""): m.get("digest", "") for m in r.json().get("models", [])}
    except (httpx.HTTPError, ValueError):
        return {}


def model_digest(model: str, provider: str = "ollama") -> str:
    """The digest of a local model ("" when unknown or hosted). Unknown digests make no cache entry reusable across
    a re-pull, so a cache hit without a digest is only possible when the digest was unknown when it was stored too."""
    if provider != "ollama":
        return ""
    base = get_settings().ollama_base_url
    now = time.monotonic()
    with _DIGEST_LOCK:
        hit = _DIGESTS.get(base)
        if hit and now - hit[0] < DIGEST_TTL:
            return hit[1].get(model, "")
    found = _ollama_digests(base)
    with _DIGEST_LOCK:
        _DIGESTS[base] = (now, found)
    return found.get(model, "")


def _plain(options: object) -> dict:
    if options is None:
        return {}
    if is_dataclass(options):
        return asdict(options)
    return dict(options)


# ---------------- model answers ----------------

def llm_key(provider: str, model: str, schema: type, prompt: str, generation: dict | None = None) -> str:
    from core.llm import CACHE_VERSION
    schema_json = json.dumps(schema.model_json_schema(), sort_keys=True)
    return key(CACHE_VERSION, pipeline_fingerprint(), provider, model, model_digest(model, provider),
               hashlib.sha256(schema_json.encode()).hexdigest(), json.dumps(generation or {}, sort_keys=True), prompt)


def get_llm(k: str) -> dict | None:
    return _get("llm", k)


def put_llm(k: str, value: dict) -> None:
    _put("llm", k, value)


# ---------------- whole reviews ----------------

def review_identity(filename: str, code: str, mode: str, models: dict[str, str], repo_dir: str | None,
                    options: object = None) -> dict:
    """Everything a stored review depends on (see the module docstring). Exposed for tests and for the stored entry."""
    from core.llm import CACHE_VERSION
    provider = get_settings().llm_provider
    return {
        "cache_version": CACHE_VERSION, "pipeline": pipeline_fingerprint(), "filename": filename,
        "code": hashlib.sha256(code.encode()).hexdigest(), "mode": mode, "options": _plain(options),
        "models": dict(sorted(models.items())),
        "digests": {m: model_digest(m, provider) for m in sorted(set(models.values()))},
        "tools": tool_versions(), "settings": settings_fingerprint(), "repo": repo_fingerprint(repo_dir),
    }


def review_key(filename: str, code: str, mode: str, models: dict[str, str], repo_dir: str | None,
               options: object = None) -> str:
    return key(json.dumps(review_identity(filename, code, mode, models, repo_dir, options), sort_keys=True, default=str))


def get_review(k: str) -> dict | None:
    return _get("review", k)


def put_review(k: str, review: dict) -> None:
    _put("review", k, review)
