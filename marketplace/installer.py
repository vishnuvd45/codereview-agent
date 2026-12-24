"""Installing, listing and removing packs, and using the installed ones. They are in ~/.codereview/marketplace/ (CODEREVIEW_HOME moves it).

An installed pack does nothing until a project names it: `packs: [django-rules]` in .codereview.yml. What was shown before the installation is what
is used: when a file of a pack is changed later, the pack is not used any more until it is installed again."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from collections.abc import Callable, Iterable
from pathlib import Path

from core.change_source import ChangeError, fetch_commits
from core.review_store import home
from core.rules_engine import Rule
from marketplace.packs import NAME, Pack, PackError, load, read_folder
from marketplace.registry import Entry, find


def folder() -> Path:
    return home() / "marketplace"


def _record() -> dict[str, dict]:
    try:
        data = json.loads((folder() / "installed.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(record: dict[str, dict]) -> None:
    folder().mkdir(parents=True, exist_ok=True)
    tmp = folder() / f"installed.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(record, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(folder() / "installed.json")


def get(entry: Entry) -> Pack:
    """The content of a pack, checked. Nothing is installed."""
    if entry.folder:
        pack = load(read_folder(entry.folder))
    else:
        with tempfile.TemporaryDirectory(prefix="cra-pack-", ignore_cleanup_errors=True) as tmp:
            try:
                fetch_commits(entry.repository, [entry.commit], "", tmp)
            except ChangeError as e:
                raise PackError(f"{entry.name} could not be fetched: {e}") from e
            pack = load(read_folder(tmp))
    if pack.name != entry.name or pack.version != entry.version:
        raise PackError(f"the list says {entry.name} {entry.version}, but the pack is {pack.name} {pack.version}")
    if entry.sha256 and pack.sha256 != entry.sha256:
        raise PackError(f"the content of {entry.name} is not what the list promises")
    return pack


def contents(pack: Pack) -> str:
    """Everything a pack does, to read before it is installed."""
    out = [f"{pack.name} {pack.version}" + (f" by {pack.author}" if pack.author else "") + (f", {pack.license}" if pack.license else ""), pack.description]
    fixed, words = [r for r in pack.rules if r.kind != "words"], [r for r in pack.rules if r.kind == "words"]
    if fixed:
        out += ["", "Rules (a hit is a fact and can block a merge from its severity on):", *(f"  {r.severity:<8} {r.id}: {r.description}\n           {r.pattern or r.check}" for r in fixed)]
    if words:
        out += ["", "Checks by a model (shown as not proven, never block):", *(f"  {r.severity:<8} {r.id}: {r.check}" for r in words)]
    if pack.templates:
        out += ["", f"Report templates: {', '.join(pack.templates)}"]
    return "\n".join(out)


def install(name: str, confirm: Callable[[Pack], bool]) -> Pack | None:
    """Fetches, checks and shows a pack, and installs it after a yes. None: not wanted."""
    pack = get(entry := find(name))
    if not confirm(pack):
        return None
    folder().mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".new-", dir=folder()))
    try:
        for path, text in pack.files.items():
            p = tmp / path
            p.parent.mkdir(exist_ok=True)
            p.write_text(text, encoding="utf-8", newline="\n")
        target = folder() / name
        if target.exists():
            shutil.rmtree(target)
        tmp.replace(target)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    record = _record()
    record[name] = {"version": pack.version, "sha256": pack.sha256, "origin": entry.origin, "commit": entry.commit, "installed": time.time()}
    _save(record)
    return pack


def installed() -> list[tuple[str, dict, str]]:
    """(name, what is known, what is wrong with it or "")."""
    out = []
    for name, known in sorted(_record().items()):
        try:
            _load(name, known)
            out.append((name, known, ""))
        except PackError as e:
            out.append((name, known, str(e)))
    return out


def remove(name: str) -> bool:
    record = _record()
    if not NAME.fullmatch(name) or name not in record:
        return False
    shutil.rmtree(folder() / name, ignore_errors=True)
    record.pop(name)
    _save(record)
    return True


def _load(name: str, known: dict) -> Pack:
    pack = load(read_folder(folder() / name))
    if pack.sha256 != known.get("sha256"):
        raise PackError(f"the pack {name} was changed after it was installed: install it again")
    return pack


def use(names: Iterable[str], own: Iterable[Rule] = ()) -> tuple[tuple[Rule, ...], list[str]]:
    """The rules of installed packs, and what could not be used. A rule of the project wins over one of a pack with the same id."""
    record, have, notes = _record(), {r.id.lower() for r in own}, []
    out: list[Rule] = []
    for name in dict.fromkeys(names):
        if name not in record:
            notes.append(f"the pack {name} is not installed here: python cli.py marketplace install {name}")
            continue
        try:
            pack = _load(name, record[name])
        except PackError as e:
            notes.append(str(e))
            continue
        for r in pack.rules:
            if r.id.lower() not in have:
                have.add(r.id.lower())
                out.append(r)
    return tuple(out), notes


def template(name: str) -> tuple[Pack, str]:
    """`pack` or `pack/file`: a report template of an installed pack."""
    pack_name, _, file = name.partition("/")
    record = _record()
    if pack_name not in record:
        raise PackError(f"the pack {pack_name} is not installed here")
    pack = _load(pack_name, record[pack_name])
    file = file or next(iter(pack.templates), "")
    if file not in pack.templates:
        raise PackError(f"{pack_name} has no template" + (f" called {file}: {', '.join(pack.templates)}" if pack.templates else ""))
    return pack, file
