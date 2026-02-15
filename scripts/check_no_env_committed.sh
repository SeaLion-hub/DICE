#!/bin/sh
# Pre-commit / CI: .env file must not be committed.
# Usage: run from repo root or backend: ./backend/scripts/check_no_env_committed.sh

if git rev-parse --is-inside-work-tree 2>/dev/null; then
  if git diff --cached --name-only | grep -q '\.env$'; then
    echo "ERROR: .env is staged for commit. Remove it with: git reset HEAD -- .env"
    exit 1
  fi
  if git ls-files --cached --error-unmatch .env 2>/dev/null; then
    echo "ERROR: .env is tracked. Remove it with: git rm --cached .env"
    exit 1
  fi
fi
exit 0
