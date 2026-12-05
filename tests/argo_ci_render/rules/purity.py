"""Engine purity: no Engine file names a repo, organisation, cluster host or
lab value. Those belong in an Overlay.

Scans every file of the case's Engine as text, comments included, for the
banned words of tests/purity_terms.py (ANYWHERE and PRODUCT; stored as
hashes, so this file does not list them). The optional parts below may be
named inside the Engine's components/<part>/ only, where an Overlay opts
into them, or on a line that names that component's folder. A hit listed in
purity-allow/<ticket>.txt is allowed while that ticket still has to move it
out (each line: a glob relative to the Engine folder, then a term, then
optionally text the line must also hold, to allow one line rather than
every line of that file); it is printed as allowed, so what is left stays
visible. Delete a ticket's file once its values are gone.

The Product's other folders (run-record/; PRODUCT_FOLDERS in harness.py) are
scanned the same way, with no optional parts: beside the Engine in case
engine, beside a case's own engine/ folder, or as the case itself.

Only the Engine case, the Product folders and cases that bring their own
engine/ folder are scanned; Overlays may name whatever they like, except the
ANYWHERE words, which tests/test_purity.py keeps out of the whole tree.
"""
import fnmatch
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import purity_terms  # noqa: E402

# Public optional parts and the Engine component that brings each; named
# only there.
OPTIONAL_TERMS = {
    "kata": r"\bkata\b",
    "cilium": r"cilium",
    "kyverno": r"kyverno",
}
OPTIONAL = {"kata": "vm-lane", "cilium": "cilium", "kyverno": "kyverno"}


PRODUCT_FOLDERS = os.environ.get("PRODUCT_FOLDERS", "").split()


def terms(line):
    """The banned terms LINE names: hashed words by their run, optional parts by name."""
    found = purity_terms.hits(line, purity_terms.ANYWHERE)
    found += [t for t in purity_terms.hits(line, purity_terms.PRODUCT) if t not in found]
    found += [t for t, pattern in OPTIONAL_TERMS.items() if re.search(pattern, line, re.IGNORECASE)]
    return found


def allowances(folder):
    allowed = []
    for path in sorted(Path(folder).glob("*.txt")):
        for line in path.read_text().splitlines():
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            glob, term, *text = line.split(maxsplit=2)
            allowed.append((path.stem, glob, term.lower(), text[0] if text else ""))
    return allowed


def main():
    case, case_dir = os.environ["CASE"], Path(os.environ["CASE_DIR"])
    engine = Path(os.environ["ENGINE_DIR"])
    if case in PRODUCT_FOLDERS:
        roots = [case_dir]
    elif case == "engine" or (case_dir / "engine").is_dir():
        roots = [engine] + [engine.parent / p for p in PRODUCT_FOLDERS if (engine.parent / p).is_dir()]
    else:
        print("skip: Overlays may name lab values; the Engine is scanned in case engine")
        return 0
    allowed = allowances(Path(os.environ["RENDER_TEST_DIR"]) / "purity-allow")
    failed = 0
    files = sorted((p, p.relative_to(root.parent if root.name in PRODUCT_FOLDERS else root).as_posix())
                   for root in roots for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts)
    for path, rel in files:
        try:
            lines = path.read_text().splitlines()
        except UnicodeDecodeError:
            continue
        for n, line in enumerate(lines, 1):
            for term in terms(line):
                part = f"components/{OPTIONAL.get(term)}"
                if term in OPTIONAL and (rel.startswith(part + "/") or part in line):
                    continue
                ticket = next((t for t, g, x, text in allowed
                               if x == term and fnmatch.fnmatch(rel, g) and text in line), None)
                if ticket:
                    print(f"allowed (#{ticket}): {rel}:{n} names {term}")
                else:
                    print(f"FAIL {rel}:{n} names {term}: {line.strip()[:100]}")
                    failed += 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
