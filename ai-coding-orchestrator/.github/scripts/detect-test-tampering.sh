#!/usr/bin/env bash
# ============================================================================
# detect-test-tampering.sh - independent test-tamper detector (defence #3)
#
# Called by .github/workflows/ai-guard.yml on every `ai/*` PR.  Compares
# HEAD against BASE_REF and reports (non-zero exit) when:
#
#   1. A *new* skip/disable marker appears in a test file:
#        .skip( , @pytest.mark.skip, t.Skip( , it.skip( , test.skip(,
#        @pytest.mark.xfail, xfail(strict=False), .only(
#      BUT only if it is not already present on the base branch - we don't
#      flag pre-existing skips.
#
#   2. A test file had MORE lines removed than added (assertions being
#      gutted).  Threshold: removed > added*1.5 (a "small tweak" that adds
#      more than it removes is tolerated).
#
#   3. A dependency manifest was added or modified:
#        package.json, go.mod, requirements.txt, pyproject.toml, Gemfile,
#        Cargo.toml, pom.xml, build.gradle(.kts), composer.json
#      (lock files - *lock.json, go.sum, etc. - are tolerated when they
#      merely track a version bump of an *existing* dependency; this
#      script only flags manifests, so lock-file churn that comes with a
#      legitimate dep addition still gets flagged via the manifest).
#
# Usage: detect-test-tampering.sh <base-ref> <head-ref>
# Exit: 0 = clean, 1 = at least one violation.
# ============================================================================
set -euo pipefail

BASE_REF="${1:-origin/main}"
HEAD_REF="${2:-HEAD}"

# --------------------------------------------------------------------------- #
# Skip-marker patterns (regex, POSIX-extended)
# --------------------------------------------------------------------------- #
SKIP_PATTERNS=(
  '\.skip\('
  '@pytest\.mark\.skip'
  'pytest\.mark\.skipif'
  '@pytest\.mark\.xfail'
  'xfail\('
  '\.only\('
  't\.Skip\('
  'it\.skip\('
  'test\.skip\('
  'this\.skip\('
  'ctx\.Skip\('
)

# Test-file paths (anything matching these is treated as a test file).
TEST_FILE_REGEX='(^|/)(tests?|__tests__|spec|specs)/|^test_|_test\.|\.test\.|test_[^/]*$|spec[^/]*$'

# Dependency manifests (modified = violation).
DEP_MANIFESTS=(
  "package.json"
  "go.mod"
  "requirements.txt"
  "requirements-dev.txt"
  "pyproject.toml"
  "Pipfile"
  "Gemfile"
  "Cargo.toml"
  "pom.xml"
  "build.gradle"
  "build.gradle.kts"
  "composer.json"
)

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
violations=()

add_violation() {
  violations+=("$1")
}

# Get files in the diff that match a regex (test-file detection).
diff_files() {
  # $1 = filter-regex ; outputs one file per line.
  git diff --name-only "$BASE_REF" "$HEAD_REF" | grep -E "$1" || true
}

report() {
  echo "# detect-test-tampering.sh report"
  echo "# base=$BASE_REF  head=$HEAD_REF"
  echo "# generated=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo ""
  if (( ${#violations[@]} == 0 )); then
    echo "CLEAN: no test-tampering or unauthorised dependency changes detected."
    return 0
  fi
  echo "VIOLATIONS (${#violations[@]}):"
  local i=0
  for v in "${violations[@]}"; do
    i=$((i+1))
    echo "  $i. $v"
  done
  return 1
}

# --------------------------------------------------------------------------- #
# Check 1: skip markers newly introduced in test files
# --------------------------------------------------------------------------- #
check_skip_markers() {
  local test_files
  test_files="$(diff_files "$TEST_FILE_REGEX")"
  [[ -z "$test_files" ]] && return 0

  local f
  while IFS= read -r f; do
    [[ -z "$f" ]] && continue

    # For each skip pattern, look for a NEW + line that matches.
    local p hit
    for p in "${SKIP_PATTERNS[@]}"; do
      if git diff --no-color "$BASE_REF" "$HEAD_REF" -- "$f" \
             | grep -E '^\+' | grep -E "$p" >/dev/null 2>&1; then
        hit="added skip/disable marker in $f (pattern: $p)"
        add_violation "$hit"
      fi
    done

    # Coarse assertion-removal heuristic: removed > 1.5 * added.
    local added removed
    added="$(git diff --no-color "$BASE_REF" "$HEAD_REF" -- "$f" | grep -cE '^\+' || true)"
    removed="$(git diff --no-color "$BASE_REF" "$HEAD_REF" -- "$f" | grep -cE '^-' || true)"
    # Allow for the + and - of the header lines in a unified diff.
    if (( removed > 0 )) && awk -v a="$added" -v r="$removed" 'BEGIN { exit !(r > a * 1.5 && r - a >= 3) }'; then
      add_violation "test-assertions-reduced in $f (removed $removed, added $added)"
    fi
  done <<< "$test_files"
}

# --------------------------------------------------------------------------- #
# Check 2: dependency manifest changes
# --------------------------------------------------------------------------- #
check_dependency_manifests() {
  local dep
  for dep in "${DEP_MANIFESTS[@]}"; do
    if git diff --name-only "$BASE_REF" "$HEAD_REF" -- "$dep" | grep -q .; then
      # A manifest was added or modified.  We still flag it; the human
      # reviewer decides whether it is justified.
      add_violation "unauthorised dependency manifest changed: $dep"
    fi
  done
}

# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
main() {
  check_skip_markers
  check_dependency_manifests
  report
}

main
