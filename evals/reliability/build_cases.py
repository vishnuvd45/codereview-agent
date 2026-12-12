"""Writes cases/{test_validity,repair}/{dev,holdout}.jsonl from the case definitions.   python -m evals.reliability.build_cases"""
from evals.reliability import (
    families_dev,
    families_holdout,
    families_holdout2,
    repair_defs,
    repair_dev,
    repair_dev2,
    repair_holdout,
)
from evals.reliability.defs import build
from evals.reliability.schema import check_set, dump, path_of


def all_cases() -> dict[str, list]:
    # families_holdout was scored repeatedly in sessions 1-2 and retired into dev on 2026-12-12;
    # families_holdout2 is the fresh holdout written by a separate agent that did not see the validator
    return {"dev": build(families_dev.FAMILIES + families_holdout.FAMILIES, "dev"),
            "holdout": build(families_holdout2.FAMILIES, "holdout")}


def repair_cases() -> dict[str, list]:
    return {"dev": repair_defs.build(repair_dev.REPAIRS + repair_dev2.REPAIRS, "dev"), "holdout": repair_defs.build(repair_holdout.REPAIRS, "holdout")}


def main() -> None:
    for suite, cases in (("test_validity", all_cases()), ("repair", repair_cases())):
        check_set(cases["dev"] + cases["holdout"])
        for split, items in cases.items():
            p = path_of(suite, split)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(dump(items), encoding="utf-8")
            print(f"{suite} {split}: {len(items)} cases -> {p.relative_to(p.parents[4])}")


if __name__ == "__main__":
    main()
