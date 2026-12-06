"""RAG over the repository: find code related to the file under review.

1. Chunk: Python files are split into functions and classes with the ast module;
   other languages into fixed windows of lines.
2. Embed: each chunk is embedded with a local model (nomic-embed-text via Ollama).
   Embeddings are cached by content hash, so a repo is only embedded once.
3. Retrieve (hybrid): cosine similarity of embeddings + keyword overlap on identifiers.
   If no embedding model is available, keyword scoring alone is used.
"""
import ast
import hashlib
import logging
import re
from pathlib import Path

import numpy as np

from core.llm import embed
from core.models import ContextChunk
from core.repo_index import PRIVATE_KEY, should_index

log = logging.getLogger(__name__)
IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
STOP = {"self", "None", "True", "False", "return", "import", "from", "def", "class", "for", "while", "with",
        "const", "let", "var", "function", "this", "null", "true", "false", "async", "await", "print", "str",
        "int", "len", "list", "dict", "else", "elif", "try", "except", "raise", "not", "and", "the", "pass",
        "break", "continue", "lambda", "yield", "assert", "global", "nonlocal", "new", "typeof", "export",
        "default", "require", "module", "exports", "args", "kwargs"}
SKIP_DIRS = {".git", "node_modules", "venv", ".venv", "__pycache__", "dist", "build", ".mypy_cache", ".pytest_cache"}
MAX_FILES = 400
MAX_FILE_BYTES = 200_000
WINDOW = 60

_cache: dict[str, list[float]] = {}


def identifiers(text: str) -> set[str]:
    return {w for w in IDENT.findall(text) if w not in STOP}


def chunk_python(path: str, source: str) -> list[ContextChunk]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return chunk_lines(path, source)
    lines = source.split("\n")
    chunks = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            start = min([d.lineno for d in node.decorator_list] + [node.lineno])
            end = node.end_lineno or node.lineno
            chunks.append(ContextChunk(path=path, start=start, end=end, name=node.name,
                                       text="\n".join(lines[start - 1:end])[:4000]))
    return chunks or chunk_lines(path, source)


def chunk_lines(path: str, source: str) -> list[ContextChunk]:
    lines = source.split("\n")
    return [ContextChunk(path=path, start=i + 1, end=min(i + WINDOW, len(lines)), name=f"lines {i + 1}+",
                         text="\n".join(lines[i:i + WINDOW])[:4000])
            for i in range(0, len(lines), WINDOW) if "\n".join(lines[i:i + WINDOW]).strip()]


def chunk_repo(root: str) -> list[ContextChunk]:
    base = Path(root)
    chunks: list[ContextChunk] = []
    count = 0
    for p in sorted(base.rglob("*")):
        if count >= MAX_FILES:
            break
        if not p.is_file():
            continue
        rel = p.relative_to(base).as_posix()
        if not should_index(rel, p):  # dependency/build folders, large files, secret-file deny-list
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if PRIVATE_KEY.search(text):
            continue
        count += 1
        chunks.extend(chunk_python(rel, text) if rel.endswith(".py") else chunk_lines(rel, text))
    return chunks


def _embed_cached(texts: list[str]) -> np.ndarray | None:
    keys = [hashlib.sha1(t.encode(), usedforsecurity=False).hexdigest() for t in texts]
    todo = [i for i, k in enumerate(keys) if k not in _cache]
    for start in range(0, len(todo), 64):
        batch = todo[start:start + 64]
        vecs = embed([texts[i] for i in batch])
        if vecs is None:
            return None
        for i, v in zip(batch, vecs):
            _cache[keys[i]] = v
    return np.array([_cache[k] for k in keys], dtype=np.float32)


def retrieve(query_code: str, query_path: str, chunks: list[ContextChunk], k: int = 4,
             use_embeddings: bool = True) -> list[ContextChunk]:
    candidates = [c for c in chunks if c.path != query_path]
    if not candidates:
        return []
    q_ids = identifiers(query_code)
    kw = np.array([len(q_ids & identifiers(c.text)) / (1 + len(identifiers(c.text)) ** 0.5) for c in candidates])
    if kw.max() > 0:
        kw = kw / kw.max()
    score = kw
    if use_embeddings:
        mat = _embed_cached([f"{c.path} {c.name}\n{c.text}" for c in candidates])
        q = _embed_cached([query_code[:6000]])
        if mat is not None and q is not None:
            mat = mat / (np.linalg.norm(mat, axis=1, keepdims=True) + 1e-9)
            qv = q[0] / (np.linalg.norm(q[0]) + 1e-9)
            score = 0.6 * (mat @ qv) + 0.4 * kw
    order = np.argsort(-score)[:k]
    out = []
    for i in order:
        if score[i] <= 0:
            continue
        c = candidates[int(i)].model_copy()
        c.score = round(float(score[i]), 3)
        out.append(c)
    return out
