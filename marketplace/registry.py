"""Where packs are found. The packs that come with this tool need no network. MARKETPLACE_REGISTRY adds a list of others: a JSON file on this
machine or at an https address. It is only asked when somebody searches or installs.

    {"packs": [{"name": "django-rules", "version": "1.0.0", "description": "...", "tags": ["django"],
                "repository": "https://github.com/owner/django-rules", "commit": "<40 characters>", "sha256": "<of the content>"}]}

A pack is named by a commit, not by a branch, and `sha256` says what has to be in it, so what was listed is what is installed."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from marketplace.packs import NAME, VERSION, PackError, load, read_folder

BUNDLED = Path(__file__).resolve().parent / "packs"
MAX_LIST = 5_000_000


@dataclass
class Entry:
    name: str
    version: str
    description: str
    tags: list[str] = field(default_factory=list)
    folder: str = ""                                   # a folder on this machine
    repository: str = ""
    commit: str = ""
    sha256: str = ""

    @property
    def origin(self) -> str:
        return "comes with this tool" if self.folder.startswith(str(BUNDLED)) else self.repository or self.folder


def bundled() -> list[Entry]:
    out = []
    for p in sorted(BUNDLED.iterdir()):
        if p.is_dir():
            k = load(read_folder(p))
            out.append(Entry(k.name, k.version, k.description, k.tags, str(p), sha256=k.sha256))
    return out


def _fetch(where: str) -> str:
    if re.match(r"https://", where):
        try:
            r = httpx.get(where, timeout=20, follow_redirects=True)
        except httpx.HTTPError as e:
            raise PackError(f"the list of packs cannot be reached: {type(e).__name__}") from e
        if r.status_code != 200:
            raise PackError(f"the list of packs answered HTTP {r.status_code}: {where}")
        return r.text[:MAX_LIST]
    if "://" in where:
        raise PackError("MARKETPLACE_REGISTRY is an https address or a file")
    try:
        return Path(where).expanduser().read_text(encoding="utf-8")
    except OSError as e:
        raise PackError(f"the list of packs cannot be read: {where}") from e


def _entry(data: object, base: Path | None) -> Entry | None:
    """An entry of a list; None when it is not usable. One bad entry does not cost the others."""
    if not isinstance(data, dict):
        return None
    e = Entry(str(data.get("name", "")), str(data.get("version", "")), " ".join(str(data.get("description", "")).split())[:300], [str(t)[:30] for t in data.get("tags") or [] if isinstance(t, str)][:20],
              repository=str(data.get("repository", "")), commit=str(data.get("commit", "")), sha256=str(data.get("sha256", "")))
    if not NAME.fullmatch(e.name) or not VERSION.fullmatch(e.version):
        return None
    if base is not None and data.get("folder"):        # only a list on this machine may name folders on this machine
        e.folder = str((base / str(data["folder"])).resolve())
        return e
    return e if re.fullmatch(r"https://[\w.-]+/[\w./-]+", e.repository) and re.fullmatch(r"[0-9a-f]{40}", e.commit) else None


def entries() -> tuple[list[Entry], list[str]]:
    """(all packs, notes). A name that comes with this tool cannot be taken over by a list."""
    out, notes = bundled(), []
    if where := os.getenv("MARKETPLACE_REGISTRY", "").strip():
        try:
            data = json.loads(_fetch(where))
            rows = data.get("packs") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                raise PackError("the list of packs has no packs")
        except (PackError, ValueError) as e:
            return out, [str(e) if isinstance(e, PackError) else "the list of packs is not JSON"]
        have, base = {e.name for e in out}, None if where.startswith("https://") else Path(where).expanduser().resolve().parent
        for row in rows[:5000]:
            e = _entry(row, base)
            if e is None:
                notes.append(f"an entry of the list is not usable: {str(row.get('name') if isinstance(row, dict) else row)[:60]}")
            elif e.name in have:
                notes.append(f"{e.name} of the list is ignored: a pack with this name exists already")
            else:
                have.add(e.name)
                out.append(e)
    return out, notes


def search(words: str) -> tuple[list[Entry], list[str]]:
    """The packs that fit all words, by name, tag or description."""
    found, notes = entries()
    want = words.lower().split()
    scored = []
    for e in found:
        text = f"{e.name} {' '.join(e.tags)} {e.description}".lower()
        if all(w in text for w in want):
            scored.append((-sum(3 * (w in e.name) + 2 * (w in e.tags) for w in want), e.name, e))
    return [e for _, _, e in sorted(scored, key=lambda x: x[:2])], notes


def find(name: str) -> Entry:
    found, notes = entries()
    if (e := next((e for e in found if e.name == name), None)) is None:
        near = [x.name for x in found if name.split("-")[0] in x.name][:3]
        raise PackError(f"there is no pack called {name}" + (f"; did you mean {', '.join(near)}?" if near else "") + (f" ({notes[0]})" if notes else ""))
    return e
