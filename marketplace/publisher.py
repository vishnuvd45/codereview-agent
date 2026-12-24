"""For people who make packs: a first folder, a check, and the entry for a list. Publishing itself is a pull request to the list's repository."""
from __future__ import annotations

import json
from pathlib import Path

from core.change_source import ChangeError, git
from marketplace.packs import MANIFEST, NAME, PackError, load, read_folder

RULES = """rules:
  - id: {name}-example
    description: Say in one sentence what is wrong
    pattern: 'do_not_call_this\\('
    severity: medium
    category: quality
    fix: Say what to do instead
"""


def new(name: str, parent: str = ".") -> Path:
    """A pack with one example rule."""
    if not NAME.fullmatch(name):
        raise PackError("a name has 2 to 50 small letters, digits and hyphens")
    folder = Path(parent) / name
    if folder.exists():
        raise PackError(f"{folder} exists already")
    (folder / "rules").mkdir(parents=True)
    (folder / MANIFEST).write_text(f'name: {name}\nversion: 0.1.0\ndescription: What this pack is for\nauthor: Your name\nlicense: MIT\ncompatibility: ">=2.0"\ntags: [example]\n', encoding="utf-8")
    (folder / "rules" / "rules.yml").write_text(RULES.format(name=name), encoding="utf-8")
    return folder


def entry(folder: str) -> str:
    """The checked pack as an entry for a list. It names the commit that is checked out."""
    pack = load(read_folder(folder))
    data = {"name": pack.name, "version": pack.version, "description": pack.description, "tags": pack.tags, "sha256": pack.sha256}
    try:
        if git(folder, "status", "--porcelain").strip():
            raise PackError("commit the changes of the pack first: an entry names a commit")
        address = git(folder, "remote", "get-url", "origin").strip().removesuffix(".git")
        data |= {"repository": address.replace("git@github.com:", "https://github.com/"), "commit": git(folder, "rev-parse", "HEAD").strip()}
    except ChangeError:
        data |= {"repository": "https://github.com/OWNER/" + pack.name, "commit": "THE COMMIT, 40 CHARACTERS"}
    return json.dumps(data, indent=2)
