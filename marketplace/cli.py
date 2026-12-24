"""`python cli.py marketplace ...`"""
from __future__ import annotations

import argparse
import sys

from marketplace import installer, publisher, registry
from marketplace.packs import Pack, PackError


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python cli.py marketplace", description="Packs of review rules, agents and report templates. Nothing in a pack is ever executed.")
    sub = ap.add_subparsers(dest="do", required=True)
    s = sub.add_parser("search", help="find packs by words")
    s.add_argument("words", nargs="*")
    s = sub.add_parser("show", help="everything a pack does")
    s.add_argument("name")
    s = sub.add_parser("install", help="show a pack and install it after a yes")
    s.add_argument("name")
    s.add_argument("--yes", action="store_true", help="do not ask")
    sub.add_parser("list", help="installed packs")
    s = sub.add_parser("remove", help="remove an installed pack")
    s.add_argument("name")
    s = sub.add_parser("new", help="a folder for a pack of your own")
    s.add_argument("name")
    s = sub.add_parser("check", help="check a pack of your own and print its entry for a list")
    s.add_argument("folder")
    return ap


def main(argv: list[str]) -> int:
    args = _parser().parse_args(argv)
    try:
        return _run(args)
    except PackError as e:
        print(str(e), file=sys.stderr)
        return 2


def _run(args: argparse.Namespace) -> int:
    if args.do == "search":
        found, notes = registry.search(" ".join(args.words))
        for e in found:
            print(f"{e.name:<22} {e.version:<8} {e.description}\n{'':<31} {e.origin}")
        for n in notes:
            print(f"Note: {n}", file=sys.stderr)
        if not found:
            print("No pack fits.")
    elif args.do == "show":
        print(installer.contents(installer.get(registry.find(args.name))))
    elif args.do == "install":
        def confirm(pack: Pack) -> bool:
            print(installer.contents(pack))
            if args.yes:
                return True
            if not sys.stdin.isatty():
                raise PackError("read what the pack does, then install it with --yes")
            return input("\nInstall it? [y/N] ").strip().lower() in ("y", "yes")
        pack = installer.install(args.name, confirm)
        if pack is None:
            print("Not installed.")
        else:
            print(f"\n{pack.name} is installed." + (f" Use it in a project with this line in .codereview.yml:\n  packs: [{pack.name}]" if pack.rules else "") + (f"\nReport: python cli.py FILE --report-template {pack.name}" if pack.templates else ""))
    elif args.do == "list":
        rows = installer.installed()
        for name, known, problem in rows:
            print(f"{name:<22} {known.get('version', ''):<8} {problem or known.get('origin', '')}")
        if not rows:
            print("No pack is installed. python cli.py marketplace search")
    elif args.do == "remove":
        if not installer.remove(args.name):
            raise PackError(f"{args.name} is not installed")
        print(f"{args.name} is removed.")
    elif args.do == "new":
        print(f"{publisher.new(args.name)} is made. Change it, then: python cli.py marketplace check {args.name}")
    elif args.do == "check":
        print(publisher.entry(args.folder))
    return 0
