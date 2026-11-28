"""
The document's figures, checked against the committed run.

    python reproduce/figures.py compare    # outputs/doc_numbers.json vs reproduce/expected_figures.json
    python reproduce/figures.py snapshot   # maintainers: store the current figures as the expected ones

src/doc_numbers.py writes outputs/doc_numbers.json (every figure with the file and key it comes
from). The database and desk-review sections are left out of the comparison: they hold what
offices and reviewers did, which a fresh run does not repeat.

Standard library only.
"""
import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ACTUAL = REPO / "outputs" / "doc_numbers.json"
EXPECTED = REPO / "reproduce" / "expected_figures.json"
NOT_COMPARED = ("Closure loop", "Desk review")      # section name prefixes


def comparable(rows):
    return [r for r in rows if not r["section"].startswith(NOT_COMPARED)]


def compare(expected, actual):
    """(number matching, [(section, figure, expected value, actual value)] that differ)."""
    got = {(r["section"], r["figure"]): r["value"] for r in actual}
    diffs = []
    for r in comparable(expected):
        v = got.get((r["section"], r["figure"]), "missing")
        if v != r["value"]:
            diffs.append((r["section"], r["figure"], r["value"], v))
    return len(comparable(expected)) - len(diffs), diffs


def report(expected_path=EXPECTED, actual_path=ACTUAL, out=print):
    """Print the comparison; True when every figure matches."""
    if not Path(actual_path).exists():
        out(f"no {actual_path}: run python src/doc_numbers.py first")
        return False
    expected = json.loads(Path(expected_path).read_text())["figures"]
    ok, diffs = compare(expected, json.loads(Path(actual_path).read_text()))
    out(f"{ok} of {ok + len(diffs)} figures match the committed run")
    for section, figure, e, a in diffs:
        out(f"  differs  [{section}] {figure}: expected {e}, got {a}")
    return not diffs


def snapshot(actual_path=ACTUAL, expected_path=EXPECTED):
    rows = comparable(json.loads(Path(actual_path).read_text()))
    Path(expected_path).write_text(json.dumps(
        {"about": "Figures of the committed run (outputs/doc_numbers.json without the database and "
                  "desk-review sections). Compared by reproduce/figures.py.",
         "figures": rows}, indent=1, ensure_ascii=False) + "\n")
    return len(rows)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["compare", "snapshot"])
    a = ap.parse_args(argv)
    if a.cmd == "snapshot":
        print(f"{snapshot()} figures -> {EXPECTED.relative_to(REPO)}")
        return
    sys.exit(0 if report() else 1)


if __name__ == "__main__":
    main()
