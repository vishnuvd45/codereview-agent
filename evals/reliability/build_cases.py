"""Writes cases/test_validity/{dev,holdout}.jsonl from the family definitions.   python -m evals.reliability.build_cases"""
from evals.reliability import families_dev, families_holdout
from evals.reliability.defs import build
from evals.reliability.schema import check_set, dump, path_of


def all_cases() -> dict[str, list]:
    return {"dev": build(families_dev.FAMILIES, "dev"), "holdout": build(families_holdout.FAMILIES, "holdout")}


def main() -> None:
    cases = all_cases()
    check_set(cases["dev"] + cases["holdout"])
    for split, items in cases.items():
        p = path_of("test_validity", split)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(dump(items), encoding="utf-8")
        print(f"{split}: {len(items)} cases, {len({c.family for c in items})} families, "
              f"{sum(len(c.labels) for c in items)} labelled tests -> {p.relative_to(p.parents[4])}")


if __name__ == "__main__":
    main()
