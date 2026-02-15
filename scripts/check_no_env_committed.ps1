# Pre-commit / CI: .env file must not be committed.
# Usage: from repo root: pwsh -File backend/scripts/check_no_env_committed.ps1

$staged = git diff --cached --name-only 2>$null
if ($staged -match '\.env$') {
  Write-Error ".env is staged for commit. Remove it with: git reset HEAD -- .env"
  exit 1
}
$tracked = git ls-files .env 2>$null
if ($LASTEXITCODE -eq 0 -and $tracked) {
  Write-Error ".env is tracked. Remove it with: git rm --cached .env"
  exit 1
}
exit 0
