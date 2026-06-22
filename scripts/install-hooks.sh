#!/usr/bin/env bash
# Activate the repo-tracked git hooks for this clone (run once after cloning).
set -e
cd "$(git rev-parse --show-toplevel)"
git config core.hooksPath scripts/git-hooks
echo "Installed: core.hooksPath = scripts/git-hooks (pre-commit secret/size guard active)."
