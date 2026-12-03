#!/usr/bin/env bash
# Export a clean copy of this repository for review: same history, but the build/ directory
# (deployment packages that were committed early on) is removed from every commit.
#
# Usage: scripts/export_clean_repo.sh <dest-dir>
#
# The source repository is only read (git clone --no-local); it is never modified.
# Nothing is pushed and no remote is configured in the copy.
set -euo pipefail

DEST="${1:?usage: $0 <dest-dir>}"
SRC="$(cd "$(dirname "$0")/.." && pwd)"

if [ -e "$DEST" ] && [ -n "$(ls -A "$DEST" 2>/dev/null)" ]; then
  echo "error: $DEST exists and is not empty" >&2
  exit 1
fi
mkdir -p "$DEST"
DEST="$(cd "$DEST" && pwd)"
if [ "$DEST" = "$SRC" ]; then
  echo "error: destination must not be the source repository" >&2
  exit 1
fi

git clone --quiet --no-local "$SRC" "$DEST"
cd "$DEST"

# Remove build/ from all history. Run only inside the copy.
FILTER_BRANCH_SQUELCH_WARNING=1 git filter-branch -f --index-filter \
  'git rm -r -q --cached --ignore-unmatch build' --prune-empty -- --all >/dev/null

# Optional: rewrite test fixtures in every commit with a sed script kept OUTSIDE the repository
# (e.g. to replace real IAM user names that once appeared in test data). Only tests/ is touched.
if [ -n "${SCRUB_SED:-}" ]; then
  SCRUB_SED="$(cd "$(dirname "$SCRUB_SED")" && pwd)/$(basename "$SCRUB_SED")"
  FILTER_BRANCH_SQUELCH_WARNING=1 git filter-branch -f --tree-filter \
    "if [ -d tests ]; then find tests -type f -name '*.py' -exec sed -i.scrub -f '$SCRUB_SED' {} \; -exec rm -f {}.scrub \; ; fi" \
    -- --all >/dev/null
fi

# Drop the backup refs written by filter-branch, the clone's origin and the reflog.
git for-each-ref --format='%(refname)' refs/original/ | xargs -n 1 -I{} git update-ref -d {}
git remote remove origin 2>/dev/null || true
git reflog expire --expire=now --all
git gc --aggressive --prune=now --quiet

echo ".git size:    $(du -sh .git | cut -f1)"
echo "commits:      $(git rev-list --all --count)"
echo "tracked files: $(git ls-files | wc -l | tr -d ' ')"
echo "commits touching build/: $(git log --all --name-only --format= | grep -c '^build/' || true)"
echo "exported to:  $DEST"
