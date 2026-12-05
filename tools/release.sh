#!/usr/bin/env bash
# Cuts the release named in VERSION, on the commit it is run for, without a
# human at a keyboard and without GitHub Actions. Creating a GitHub release
# through the API creates the tag in the same call, so no tag ref is pushed.
#
#   tools/release.sh [COMMIT]     COMMIT defaults to origin/main
#
# Needs: gh (signed in with a token that can write Contents), git.
# Refuses when: the tag exists, COMMIT is not on main, the README pins an
# older ?ref=, or the working tree's VERSION differs from COMMIT's.
set -euo pipefail

repo=${ARGO_CI_REPO:-river-banks/argo-ci-engine}
git fetch -q origin main
commit=$(git rev-parse "${1:-origin/main}^{commit}")
version=$(git show "$commit:VERSION" | tr -d '[:space:]')
tag="v$version"

[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "VERSION '$version' is not X.Y.Z" >&2; exit 1; }
git merge-base --is-ancestor "$commit" origin/main || { echo "$commit is not on main" >&2; exit 1; }
if git show "$commit:README.md" | grep -E 'ref=v[0-9]' | grep -vq "ref=$tag"; then
  echo "README.md pins a ?ref= other than $tag" >&2; exit 1
fi
if gh api "repos/$repo/git/ref/tags/$tag" >/dev/null 2>&1; then
  echo "$tag already exists"; exit 0
fi
gh api -X POST "repos/$repo/releases" \
  -f tag_name="$tag" -f target_commitish="$commit" -f name="$tag" \
  -f body="Argo CI $tag" >/dev/null
echo "released $tag at $commit"
git ls-remote --tags origin "$tag"
