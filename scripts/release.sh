#!/usr/bin/env bash
# Cut a release: bump the version, tag it, push. CI builds the wheel and publishes it
# to GitHub Releases.
#
#   scripts/release.sh 0.2.0
#
# Deliberately does the *local* half only. Pushing the tag is what triggers the release,
# so you get a chance to look at the diff first.
set -euo pipefail

VERSION="${1:-}"
if [[ ! "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "usage: scripts/release.sh X.Y.Z" >&2
  exit 2
fi

cd "$(dirname "$0")/.."
TAG="v$VERSION"

git diff --quiet && git diff --cached --quiet || { echo "working tree is dirty" >&2; exit 1; }
git rev-parse -q --verify "refs/tags/$TAG" >/dev/null && { echo "$TAG already exists" >&2; exit 1; }

if ! grep -q "^## \[$VERSION\]" CHANGELOG.md; then
  echo "CHANGELOG.md has no '## [$VERSION]' section. Write the notes first --" >&2
  echo "the release body is extracted from it." >&2
  exit 1
fi

# The full suite, not the portable subset: this is the machine that can actually run it.
echo "==> running the full suite"
python3 -m pytest -q

echo "==> bumping to $VERSION"
sed -i "s/^__version__ = \".*\"$/__version__ = \"$VERSION\"/" src/o2k/__init__.py
grep -q "^__version__ = \"$VERSION\"$" src/o2k/__init__.py

echo "==> building"
rm -rf dist && python3 -m build >/dev/null
ls -la dist/

git add -A
git commit -m "release $TAG"
git tag -a "$TAG" -m "o2k-videotools $TAG"

cat <<MSG

  Tagged $TAG locally. Nothing is published yet.

  Review, then:      git push origin main --follow-tags

  That fires .github/workflows/release.yml, which re-checks the tag against
  __version__, builds, and attaches the wheel and sdist to the GitHub release.
MSG
