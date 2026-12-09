"""Disk caches: model answers (same model + same prompt) and whole reviews (same file content + same settings).

Both live under CACHE_DIR (default data/cache) as small JSON files keyed by SHA-256. Delete the folder to clear them.
A cached review is marked as cached in the result, so it is never mistaken for a fresh run.
"""
import hashlib
import json
from pathlib import Path

from app.config import get_settings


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


def get_llm(k: str) -> dict | None:
    return _get("llm", k)


def put_llm(k: str, value: dict) -> None:
    _put("llm", k, value)


def review_key(filename: str, code: str, mode: str, models: dict[str, str], repo_dir: str | None) -> str:
    from core.llm import CACHE_VERSION  # new prompts or a cache fix invalidate old reviews too
    return key(CACHE_VERSION, filename, code, mode, json.dumps(models, sort_keys=True), repo_dir or "")


def get_review(k: str) -> dict | None:
    return _get("review", k)


def put_review(k: str, review: dict) -> None:
    _put("review", k, review)
