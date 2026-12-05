"""Whole-tree purity: no file of this repo, and no path, names a person, an
employer, a private host or node, or a private repo or its owner (the
ANYWHERE words of purity_terms.py, kept as hashes). The Engine's stricter
rule is tests/argo_ci_render/rules/purity.py.

    python3 -m pytest tests/test_purity.py -q
"""
import hashlib
import os
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))
import purity_terms  # noqa: E402

SKIP_DIRS = {".git", "__pycache__", "node_modules", ".pytest_cache", ".hypothesis"}


def tree_files():
    """Every file of the tree: git's list when this is a checkout, else a walk."""
    try:
        out = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "-z"], cwd=REPO,
                             capture_output=True, check=True).stdout.decode()
        files = [REPO / p for p in out.split("\0") if p]
    except (OSError, subprocess.CalledProcessError):
        files = [Path(d) / f for d, dirs, names in os.walk(REPO)
                 for f in names if not dirs.__setitem__(slice(None), [x for x in dirs if x not in SKIP_DIRS])]
    return sorted(p for p in files if p.is_file() and not SKIP_DIRS & set(p.relative_to(REPO).parts))


def scan(files, banned):
    found = []
    for path in files:
        rel = path.relative_to(REPO).as_posix()
        for run in purity_terms.hits(rel, banned):
            found.append(f"{rel}: path names {run}")
        try:
            text = path.read_text()
        except (UnicodeDecodeError, OSError):
            continue
        for n, line in enumerate(text.splitlines(), 1):
            for run in purity_terms.hits(line, banned):
                found.append(f"{rel}:{n} names {run}: {line.strip()[:100]}")
    return found


class MatcherTests(unittest.TestCase):
    BANNED = frozenset({hashlib.sha256(b"some-org").hexdigest(), hashlib.sha256(b"node").hexdigest()})

    def test_a_token_matches_in_any_case_and_with_any_separator(self):
        for line in ["Some-Org/app", "ci-some_org-1", "SOME ORG", "url: some.org/x"]:
            self.assertEqual(purity_terms.hits(line, self.BANNED), ["some-org"], line)

    def test_a_token_inside_a_longer_word_is_not_a_hit(self):
        self.assertEqual(purity_terms.hits("awesome-organ nodes", self.BANNED), [])

    def test_a_word_is_a_hit_on_its_own_and_inside_a_name(self):
        self.assertEqual(purity_terms.hits("wk-1 is a node, so is node-2", self.BANNED), ["node"])

    def test_this_repos_own_name_is_allowed(self):
        repo = purity_terms.THIS_REPO
        owner = hashlib.sha256(repo.split("/")[0].encode()).hexdigest()
        self.assertEqual(purity_terms.hits(f"https://github.com/{repo}//engine", frozenset({owner})), [])
        self.assertEqual(purity_terms.hits(f"{repo.split('/')[0]}/other", frozenset({owner})), [repo.split("/")[0]])

    def test_the_word_lists_are_hashes(self):
        for h in purity_terms.ANYWHERE | purity_terms.PRODUCT:
            self.assertRegex(h, r"^[0-9a-f]{64}$")


class TreeTests(unittest.TestCase):
    def test_no_file_or_path_names_a_banned_word(self):
        files = tree_files()
        self.assertGreater(len(files), 100)
        found = scan(files, purity_terms.ANYWHERE)
        self.assertEqual(found, [], "\n".join(found[:50]))

    def test_the_product_folders_name_no_lab_service(self):
        files = [p for p in tree_files() if p.relative_to(REPO).parts[0] in ("engine", "run-record")]
        found = scan(files, purity_terms.PRODUCT)
        self.assertEqual(found, [], "\n".join(found[:50]))

    def test_there_is_no_github_actions_workflow(self):
        self.assertFalse((REPO / ".github" / "workflows").exists())


if __name__ == "__main__":
    unittest.main()
