#!/usr/bin/env bash
# ============================================================================
# AI Coding Worker - sandbox entrypoint (hardened)
#
# Quality-gate defence #1 (agentic self-heal + anti-cheat + circuit breaker):
#
#   1. Clone the target repo on branch `ai/issue-<n>`.
#   2. Run the AI CLI headless.
#   3. Run a gate command (`make verify` or auto-detected pytest / npm test /
#      go test).  On failure, feed the last 150 lines of output back to the
#      AI CLI and let it self-repair - up to MAX_GATE_RETRIES rounds.
#   4. Anti-cheating guard: scan `git diff` for tampering with historical
#      tests (.skip / @pytest.mark.skip / t.Skip) or unauthorised dependency
#      additions (package.json / go.mod / requirements.txt).  If tampering is
#      found, restore those files, tell the AI CLI, and re-run the gate.
#   5. Circuit breaker: if the gate still fails after MAX_GATE_RETRIES, or
#      the anti-cheat guard blocks the commit, do NOT open a real PR.  Open
#      a Draft PR labelled `ai-failed` and post the full error log as a
#      comment on the original Issue for human intervention.
#
# All GHE interaction uses the token in GITHUB_TOKEN; the AI CLI uses the
# OPENAI_* env vars (OPENAI_BASE_URL / OPENAI_API_KEY / OPENAI_MODEL).
# ============================================================================
set -euo pipefail

# ---------------------------------------------------------------------------
# 0. Constants + logging
# ---------------------------------------------------------------------------
WORK_DIR="/workspace"
REPO="${REPO:?REPO env var required (org/name)}"
ISSUE_NUMBER="${ISSUE_NUMBER:?ISSUE_NUMBER required}"
DEFAULT_BRANCH="${DEFAULT_BRANCH:-main}"
GITHUB_TOKEN="${GITHUB_TOKEN:?GITHUB_TOKEN required}"
GHE_BASE_URL="${GHE_BASE_URL:-}"
AI_CLI="${AI_CLI:-codex}"
PROMPT_DIR="${WORK_DIR}/.prompt"
BRANCH="ai/issue-${ISSUE_NUMBER}"
REPO_NAME="$(basename "$REPO")"
CLONE_DIR="${WORK_DIR}/${REPO_NAME}"
GH_BASE_API="${GITHUB_API:-$GHE_BASE_URL/api/v3}"
GH_GRAPHQL="${GHE_GRAPHQL:-$GHE_BASE_URL/api/graphql}"

# Agentic retry loop: how many rounds we allow the AI CLI to self-heal a
# failed gate before we give up and open a Draft PR.
MAX_GATE_RETRIES="${MAX_GATE_RETRIES:-3}"

# Gate command.  If `make` has a `verify` target we use it; otherwise we
# auto-detect the project's test runner from the files that exist.
GATE_COMMAND="${GATE_COMMAND:-}"

# GH_HOST: where `gh` should send API calls.
GH_HOST="${GH_HOST:-$( echo "${GHE_BASE_URL}" | sed -E 's|^https?://||' )}"
[[ -z "$GH_HOST" || "$GH_HOST" == "ghe.example.com" ]] && GH_HOST="github.com"

# Files that the anti-cheat guard treats as a hard stop when modified by
# the AI CLI without explicit permission.
DEP_MANIFESTS=(
  "package.json"
  "package-lock.json"
  "go.mod"
  "go.sum"
  "requirements.txt"
  "requirements-dev.txt"
  "pyproject.toml"
  "Pipfile"
  "Pipfile.lock"
  "Gemfile"
  "Gemfile.lock"
  "Cargo.toml"
  "Cargo.lock"
  "pom.xml"
  "build.gradle"
  "build.gradle.kts"
  "composer.json"
  "composer.lock"
)

log()  { printf '[worker] %s\n' "$*"; }
fail() {
  log "FATAL: $*"
  _post_failure_comment "$*" || true
  exit 1
}

# ---------------------------------------------------------------------------
# 1. Git + GitHub CLI configuration
# ---------------------------------------------------------------------------
setup_git() {
  local user="${GIT_AUTHOR_NAME:-ai-coding-bot}"
  local email="${GIT_AUTHOR_EMAIL:-ai-bot@users.noreply.ghe.local}"
  git config --global user.name  "$user"
  git config --global user.email "$email"
  git config --global init.defaultBranch "$DEFAULT_BRANCH"
  git config --global credential.helper ""
  git config --global core.hooksPath /dev/null
  log "git configured as $user <$email>"
}

setup_gh() {
  if command -v gh >/dev/null 2>&1; then
    export GH_TOKEN="$GITHUB_TOKEN"
    if [[ -n "$GH_HOST" ]]; then
      export GH_HOST
      log "gh configured with host=$GH_HOST"
    fi
  else
    log "WARNING: gh CLI not available; PR creation will use REST directly"
  fi
}

# ---------------------------------------------------------------------------
# 2. Clone + branch
# ---------------------------------------------------------------------------
clone_repo() {
  log "cloning $REPO"
  local clone_url="https://x-access-token:${GITHUB_TOKEN}@github.com/${REPO}.git"
  if [[ -n "$GHE_BASE_URL" ]]; then
    clone_url="https://x-access-token:${GITHUB_TOKEN}/${GHE_BASE_URL#https://}/${REPO}.git"
  fi

  git clone --depth 50 --branch "$DEFAULT_BRANCH" "$clone_url" "$CLONE_DIR" 2>/dev/null \
    || git clone --depth 50 "$clone_url" "$CLONE_DIR"

  cd "$CLONE_DIR"
  git config --user.name  "${GIT_AUTHOR_NAME:-ai-coding-bot}"
  git config --user.email "${GIT_AUTHOR_EMAIL:-ai-bot@users.noreply.ghe.local}"
  git checkout -b "$BRANCH" 2>/dev/null || git checkout -B "$BRANCH"
  # Snapshot the original HEAD for later diffing against the default branch.
  BASE_COMMIT="$(git rev-parse HEAD)"
  log "on branch $BRANCH (base=$BASE_COMMIT) in $CLONE_DIR"
}

# ---------------------------------------------------------------------------
# 3. Prompt assembly
# ---------------------------------------------------------------------------
build_prompt() {
  mkdir -p "$PROMPT_DIR"
  local prompt_file="${PROMPT_DIR}/prompt.txt"

  {
    echo "# AI Coding Task"
    echo ""
    echo "Repository: ${REPO}"
    echo "Issue: #${ISSUE_NUMBER} - ${ISSUE_TITLE:-<no title>}"
    echo "Branch: ${BRANCH}"
    echo ""
    echo "## Issue description"
    echo "${ISSUE_BODY:-<no description>}"
    echo ""

    if [[ -f "${CLONE_DIR}/AGENTS.md" ]]; then
      log "detected AGENTS.md - including project conventions"
      echo "## Project conventions (AGENTS.md)"
      cat "${CLONE_DIR}/AGENTS.md"
      echo ""
    fi

    if [[ -n "${ISSUE_COMMENTS:-}" && "$ISSUE_COMMENTS" != "[]" ]]; then
      echo "## Historical comments (most recent first)"
      echo "$ISSUE_COMMENTS" | python3 -c '
import json, sys
try:
    cs = json.load(sys.stdin)
except Exception:
    sys.exit(0)
for c in cs:
    who = c.get("author", "?")
    when = c.get("created_at", "?")
    body = (c.get("body") or "").strip() or "(empty)"
    print(f"- **{who}** ({when}):")
    print(body)
    print()
' 2>/dev/null || cat <<< "${ISSUE_COMMENTS}"
      echo ""
    fi

    echo "## Instructions"
    echo "- Make the changes required to resolve the issue."
    echo "- Run the project's test suite and fix any failures introduced by your change."
    echo "- Keep changes minimal and focused; do not refactor unrelated code."
    echo "- Do NOT modify CI configuration, license files, or unrelated modules."
    echo ""
    echo "## HARD RULES (anti-cheat)"
    echo "- You MUST NOT delete, disable, skip, or weaken any pre-existing test case assertion."
    echo "- You MUST NOT add `.skip`, `@pytest.mark.skip`, `t.Skip()`, `it.skip`, `test.skip`, or similar."
    echo "- You MUST NOT add or modify dependency manifests (package.json, go.mod, requirements.txt, etc.) without an explicit issue request."
    echo "- If a gate test fails, fix the code - not the test."
  } > "$prompt_file"

  log "prompt written to $prompt_file ($(wc -l < "$prompt_file") lines)"
  export PROMPT_FILE="$prompt_file"
}

# ---------------------------------------------------------------------------
# 4. Run the AI CLI headless
# ---------------------------------------------------------------------------
run_ai_cli() {
  log "invoking $AI_CLI in non-interactive mode"
  case "$AI_CLI" in
    codex)
      "$AI_CLI" exec \
        --yolo \
        --prompt "$PROMPT_FILE" \
        -m "${OPENAI_MODEL:-gpt-4o-mini}" \
        2>&1 | tee "${PROMPT_DIR}/codex.log" \
        || log "WARNING: codex exited non-zero; continuing"
      ;;
    ai-cli)
      "$AI_CLI" exec \
        --yolo \
        --prompt "$PROMPT_FILE" \
        2>&1 | tee "${PROMPT_DIR}/ai-cli.log" \
        || log "WARNING: ai-cli exited non-zero; continuing"
      ;;
    *)
      log "ERROR: unknown AI_CLI=$AI_CLI"
      return 1
      ;;
  esac
  log "AI CLI finished"
}

# ---------------------------------------------------------------------------
# 4b. Agentic self-heal: append error context to the prompt and re-run.
# ---------------------------------------------------------------------------
run_ai_cli_with_error_context() {
  local error_file="$1"
  local extra_file="${PROMPT_DIR}/self-heal-prompt.txt"
  log "feeding last 150 lines of $error_file back to $AI_CLI for repair"

  # Build a second, focused prompt: the original task PLUS the gate output.
  {
    cat "$PROMPT_FILE"
    echo ""
    echo "## Gate failed - repair instructions"
    echo "The verification command reported the following failure (last 150 lines):"
    echo '```'
    tail -n 150 "$error_file" || true
    echo '```'
    echo ""
    echo "Diagnose the root cause and fix the CODE (never the test).  Re-run"
    echo "the gate in your head before finishing."
  } > "$extra_file"

  # Point the CLI at the extended prompt, run it, then restore.
  local saved_prompt="$PROMPT_FILE"
  PROMPT_FILE="$extra_file"
  run_ai_cli || true
  PROMPT_FILE="$saved_prompt"
  export PROMPT_FILE
}

# ---------------------------------------------------------------------------
# 4c. Gate command - auto-detect if the operator did not set GATE_COMMAND.
# ---------------------------------------------------------------------------
detect_gate_command() {
  if [[ -n "$GATE_COMMAND" ]]; then
    log "using operator-provided GATE_COMMAND: $GATE_COMMAND"
    return 0
  fi
  # 1. make verify
  if make -n verify >/dev/null 2>&1; then
    GATE_COMMAND="make verify"
  fi

  # 2. pytest
  if [[ -z "${GATE_COMMAND:-}" ]] && ( [[ -f "pyproject.toml" ]] || [[ -f "setup.py" ]] || [[ -d "tests" ]] || [[ -d "test" ]] ); then
    if command -v pytest >/dev/null 2>&1 || python3 -m pytest --version >/dev/null 2>&1; then
      GATE_COMMAND="python3 -m pytest -q"
    fi
  fi

  # 3. npm test
  if [[ -z "${GATE_COMMAND:-}" ]] && [[ -f "package.json" ]]; then
    if grep -q '"test"' package.json 2>/dev/null; then
      GATE_COMMAND="npm test --silent"
    fi
  fi

  # 4. go test
  if [[ -z "${GATE_COMMAND:-}" ]] && [[ -f "go.mod" ]]; then
    GATE_COMMAND="go test ./... -count=1"
  fi

  # 5. cargo test
  if [[ -z "${GATE_COMMAND:-}" ]] && [[ -f "Cargo.toml" ]]; then
    GATE_COMMAND="cargo test --quiet"
  fi

  if [[ -z "${GATE_COMMAND:-}" ]]; then
    log "WARNING: no gate command detected; using 'true' (no-op)"
    GATE_COMMAND="true"
  fi
  log "auto-detected gate: $GATE_COMMAND"
}

run_gate() {
  local out="${PROMPT_DIR}/gate.log"
  log "running gate: $GATE_COMMAND"
  if bash -c "$GATE_COMMAND" > "$out" 2>&1; then
    log "gate PASSED"
    return 0
  else
    log "gate FAILED (output: $out)"
    tail -n 40 "$out" || true
    return 1
  fi
}

# ---------------------------------------------------------------------------
# 4d. Anti-cheating guard (defence #1 - test-tampering + unauthorised deps +
#     local secret scan).
# ---------------------------------------------------------------------------
# Returns 0 if clean, 1 if tampering was detected AND the offending files
# were restored.  Writes a human-readable report to $1.
anti_cheat_guard() {
  local report="$1"
  local -a violations=()

  log "anti-cheat guard: scanning git diff for test tampering + dependency changes + secrets"
  {
    echo "# Anti-cheat report (base=$BASE_COMMIT)"
    echo ""
  } > "$report"

  cd "$CLONE_DIR"

  # ---- 0. Local secret scan (best-effort; CI gitleaks is authoritative) #
  if command -v gitleaks >/dev/null 2>&1; then
    local secret_out="${PROMPT_DIR}/gitleaks.log"
    if ! gitleaks dir "$CLONE_DIR" --report-format json -v > "$secret_out" 2>/dev/null; then
      violations+=("secret-scan: gitleaks reported findings ($(grep -c '"Fingerprint' \"$secret_out\" 2>/dev/null || echo 0) hits)")
      log "gitleaks found secret(s); full log: $secret_out"
    else
      log "gitleaks: clean"
    fi
  else
    log "gitleaks not available in sandbox; relying on ai-guard CI secret scan"
  fi

  # ---- 1. Look for skip / disable markers in test files ----------------- #
  local skip_pattern='(\.skip\(|@pytest\.mark\.skip|t\.Skip\(|it\.skip\(|test\.skip\(|mark\.skip|\bxfail\b)'
  local diff_test_files
  diff_test_files="$(git diff --name-only "$BASE_COMMIT" | grep -E '(^|/)(tests?|__tests__|spec|specs)/|^test_|_test\.|test_|\.test\.|_test\.|test_' || true)"

  if [[ -n "$diff_test_files" ]]; then
    log "test files modified: $(echo "$diff_test_files" | tr '\n' ' ')"
    for f in $diff_test_files; do
      # If the diff for this file adds a skip marker AND did not delete lines,
      # we treat it as a disable / tamper.
      local added_removed
      added_removed="$(git diff --no-color "$BASE_COMMIT" -- "$f" 2>/dev/null || true)"
      if echo "$added_removed" | grep -E '^\+' | grep -E "$skip_pattern" >/dev/null; then
        violations+=("test-disable-marker-added: $f")
      fi
      # Detect "removed assertions" via a coarse line-count heuristic: the
      # diff removed more lines than it added from a test file.
      local removed added
      removed="$(echo "$added_removed" | grep -cE '^-' || true)"
      added="$(echo "$added_removed" | grep -cE '^\+' || true)"
      if (( removed > 0 && added < removed )); then
        violations+=("test-assertions-reduced: $f (removed $removed, added $added)")
      fi
    done
  fi

  # ---- 2. Look for dependency manifest changes -------------------------- #
  for dep in "${DEP_MANIFESTS[@]}"; do
    if git diff --name-only "$BASE_COMMIT" -- "$dep" >/dev/null 2>&1; then
      violations+=("unauthorised-dependency-change: $dep")
      break
    fi
  done

  # ---- Write report + restore ---------------------------------------- #
  if (( ${#violations[@]} == 0 )); then
    echo "No anti-cheat violations detected." >> "$report"
    log "anti-cheat guard: CLEAN"
    return 0
  fi

  log "anti-cheat guard: ${#violations[@]} violation(s) detected; restoring"
  for v in "${violations[@]}"; do
    echo "- $v" >> "$report"
  done
  echo "" >> "$report"
  echo "Restoring tampered files to base=$BASE_COMMIT ..." >> "$report"
  cd "$CLONE_DIR"
  # Restore every dependency manifest AND every test file that was flagged.
  for dep in "${DEP_MANIFESTS[@]}"; do
    if git diff --name-only "$BASE_COMMIT" -- "$dep" >/dev/null 2>&1; then
      git checkout "$BASE_COMMIT" -- "$dep" && log "restored $dep"
    fi
  done
  for f in $diff_test_files; do
    git checkout "$BASE_COMMIT" -- "$f" 2>/dev/null && log "restored $f"
  done
  return 1
}

# ---------------------------------------------------------------------------
# 4e. Agentic loop: gate -> anti-cheat -> repair, up to MAX_GATE_RETRIES.
#     Exits 0 on clean gate + clean anti-cheat, 1 on circuit-breaker trip.
# ---------------------------------------------------------------------------
agentic_gate_loop() {
  local attempt=0
  local gate_ok=0
  local cheat_violations=0

  while (( attempt < MAX_GATE_RETRIES )); do
    attempt=$((attempt + 1))
    log "=== gate round $attempt/$MAX_GATE_RETRIES ==="

    # (a) Run the gate.
    if run_gate; then
      gate_ok=1
    else
      gate_ok=0
    fi

    # (b) Anti-cheat guard runs regardless so we catch a bad AI edit early.
    local report="${PROMPT_DIR}/anti-cheat-${attempt}.txt"
    if anti_cheat_guard "$report"; then
      cheat_violations=0
    else
      cheat_violations=1
    fi

    # (c) If both are clean we are done.
    if (( gate_ok == 1 && cheat_violations == 0 )); then
      log "gate passed + anti-cheat clean; proceeding to commit"
      return 0
    fi

    # (d) Feed the failure back to the AI CLI for self-repair.
    local err_file
    if (( gate_ok == 0 )); then
      err_file="${PROMPT_DIR}/gate.log"
    else
      err_file="$report"
    fi
    log "triggering agentic self-heal (round $attempt)"
    run_ai_cli_with_error_context "$err_file" || true
  done

  log "CIRCUIT BREAKER: $MAX_GATE_RETRIES rounds exhausted; refusing to open a real PR"
  return 1
}

# ---------------------------------------------------------------------------
# 5. Commit + PR  (with circuit-breaker path that opens a Draft PR)
# ---------------------------------------------------------------------------
commit_work() {
  local msg="$1"
  git add -A
  git commit -m "$msg
Closes #${ISSUE_NUMBER}

Generated by the AI Coding Agent in a one-shot Kubernetes Job.
Branch: ${BRANCH}" || log "WARNING: git commit reported no changes (nothing staged?)"
}

push_changes() {
  local push_url
  if [[ -n "$GHE_BASE_URL" ]]; then
    local host="${GHE_BASE_URL#https://}"
    push_url="https://x-access-token:${GITHUB_TOKEN}@${host}/${REPO}.git"
  else
    push_url="https://x-access-token:${GITHUB_TOKEN}@github.com/${REPO}.git"
  fi
  git remote set-url origin "$push_url"
  git push -u origin "$BRANCH"
  log "pushed $BRANCH"
}

# Real PR (only reached when the gate + anti-cheat both pass).
create_pr() {
  log "creating PR for branch $BRANCH"
  local pr_title="AI: ${ISSUE_TITLE:-Resolve issue #$ISSUE_NUMBER}"
  local pr_body
  pr_body=$(cat <<EOF
Automated by the AI Coding Agent.

Closes #${ISSUE_NUMBER}

## Changes
<AI agent will summarise its changes here>

## Verification
Gate command: ${GATE_COMMAND}
Rounds attempted: $MAX_GATE_RETRIES
Anti-cheat guard: CLEAN

---
*This PR was generated by the internal AI Coding Agent.  A human reviewer
must verify before merge.  The independent `.github/workflows/ai-guard.yml`
will re-run secret scanning, test-tampering detection, and an AI
maker-checker review on this branch.*
EOF
  )

  if command -v gh >/dev/null 2>&1 && [[ -n "$GH_HOST" ]]; then
    local pr_url
    pr_url=$(gh pr create \
        --repo "$REPO" \
        --base "$DEFAULT_BRANCH" \
        --head "$BRANCH" \
        --title "$pr_title" \
        --body "$pr_body" \
        --label "ai-agent" 2>/dev/null) \
      && { log "PR created: $pr_url"; echo "$pr_url"; return 0; }
    log "gh pr create failed; falling back to REST"
  fi

  local payload
  payload=$(jq -n \
    --arg base "$DEFAULT_BRANCH" \
    --arg head "$BRANCH" \
    --arg title "$pr_title" \
    --arg body "$pr_body" \
    '{base: $base, head: $head, title: $title, body: $body, labels: ["ai-agent"]}')

  local pr_url
  pr_url=$(curl -fsS -X POST \
      "${GH_BASE_API%/}/repos/${REPO}/pulls" \
      -H "Authorization: Bearer ${GITHUB_TOKEN}" \
      -H "Accept: application/vnd.github+json" \
      -H "Content-Type: application/json" \
      -d "$payload" | jq -r '.html_url // .url // empty')

  log "PR created via REST: $pr_url"
  echo "$pr_url"
}

# Draft PR + failure comment - the circuit-breaker path.
create_draft_pr_and_comment() {
  local failure_reason="$1"
  log "CIRCUIT BREAKER TRIPPED: opening Draft PR with ai-failed label"

  # Commit whatever is on the branch so a human can diff it.
  commit_work "AI: ${ISSUE_TITLE:-Resolve issue #$ISSUE_NUMBER} (FAILED - needs human)"

  local pr_title="[AI FAILED] ${ISSUE_TITLE:-Resolve issue #$ISSUE_NUMBER}"
  local pr_body
  pr_body=$(cat <<EOF
:warning: **Automated AI run FAILED.**  This Draft PR is a work-in-progress
for a human to inspect; it MUST NOT be merged as-is.

Failure reason:
${failure_reason}

Closes #${ISSUE_NUMBER}

## What the agent did
- Attempted ${MAX_GATE_RETRIES} self-heal rounds.
- Restored any tampered test/dependency files to base.
- Pushed the current state to branch \`${BRANCH}\` for inspection.

---
*Draft PR opened by the AI Coding Agent on circuit-breaker trip.  A human
must triage, fix, and convert this PR to a real one (or close it).*
EOF
  )

  # Push first - a Draft PR needs a branch to point at.
  push_changes

  # Add the `ai-failed` label via REST after the PR is open.
  if command -v gh >/dev/null 2>&1 && [[ -n "$GH_HOST" ]]; then
    gh pr create \
      --repo "$REPO" \
      --base "$DEFAULT_BRANCH" \
      --head "$BRANCH" \
      --title "$pr_title" \
      --body "$pr_body" \
      --label "ai-agent,ai-failed" \
      --draft >/dev/null 2>&1 \
      || log "WARNING: gh pr create (draft) failed; falling back to REST"
  fi

  # REST fallback / guaranteed path: create a regular PR then add label +
  # draft flag via the API.
  local payload pr_url
  payload=$(jq -n \
    --arg base "$DEFAULT_BRANCH" \
    --arg head "$BRANCH" \
    --arg title "$pr_title" \
    --arg body "$pr_body" \
    '{base: $base, head: $head, title: $title, body: $body, labels: ["ai-agent","ai-failed"]}')
  pr_url=$(curl -fsS -X POST \
      "${GH_BASE_API%/}/repos/${REPO}/pulls" \
      -H "Authorization: Bearer ${GITHUB_TOKEN}" \
      -H "Accept: application/vnd.github+json" \
      -H "Content-Type: application/json" \
      -d "$payload" | jq -r '.html_url // .url // empty' 2>/dev/null || true)

  # Mark it as a draft via the API (PATCH + update).
  if [[ -n "$pr_url" ]]; then
    local pr_number
    pr_number="$(basename "$pr_url")"
    curl -fsS -X PATCH \
      "${GH_BASE_API%/}/repos/${REPO}/pulls/${pr_number}" \
      -H "Authorization: Bearer ${GITHUB_TOKEN}" \
      -H "Accept: application/vnd.github+json" \
      -H "Content-Type: application/json" \
      -d '{"draft": true}' >/dev/null 2>&1 \
      || log "WARNING: could not mark PR ${pr_url} as draft (label ai-failed still applied)"
  fi

  log "Draft PR: ${pr_url:-<unknown>}"
  echo "$pr_url"
}

# ---------------------------------------------------------------------------
# 6. Failure comment (REST, best-effort)
# ---------------------------------------------------------------------------
_post_failure_comment() {
  local reason="$1"
  log "posting failure comment to issue #$ISSUE_NUMBER"
  local payload
  payload=$(jq -n \
    --arg body "$(printf ':x: AI Coding Agent could not complete the task for issue #%.0f.\n\nReason:\n```\n%s\n```\n\nThe Job has been destroyed. Please re-trigger by moving the card back to *AI-Ready*.' "$ISSUE_NUMBER" "$reason")" \
    '{body: $body}')

  curl -fsS -X POST \
    "${GH_BASE_API%/}/repos/${REPO}/issues/${ISSUE_NUMBER}/comments" \
    -H "Authorization: Bearer ${GITHUB_TOKEN}" \
    -H "Accept: application/vnd.github+json" \
    -H "Content-Type: application/json" \
    -d "$payload" >/dev/null || log "could not post failure comment (non-fatal)"
}

_post_draft_comment() {
  local pr_url="$1"
  local reason="$2"
  log "posting draft-PR comment to issue #$ISSUE_NUMBER"
  local payload
  payload=$(jq -n \
    --arg body "$(printf ':warning: AI Coding Agent hit its circuit breaker.\n\nA **Draft PR** has been opened for inspection:\n- Draft PR: %s\n- Branch: `%s`\n\nReason:\n```\n%s\n```\n\nA human must triage, fix, and either convert this Draft PR to a real one or close it.' "$pr_url" "$BRANCH" "$reason")" \
    '{body: $body}')

  curl -fsS -X POST \
    "${GH_BASE_API%/}/repos/${REPO}/issues/${ISSUE_NUMBER}/comments" \
    -H "Authorization: Bearer ${GITHUB_TOKEN}" \
    -H "Accept: application/vnd.github+json" \
    -H "Content-Type: application/json" \
    -d "$payload" >/dev/null || log "could not post draft-PR comment (non-fatal)"
}

# ---------------------------------------------------------------------------
# 7. Main
# ---------------------------------------------------------------------------
main() {
  setup_git
  setup_gh
  clone_repo
  build_prompt
  detect_gate_command

  local base_commit
  base_commit="$(git -C "$CLONE_DIR" rev-parse HEAD 2>/dev/null || echo "")"
  export BASE_COMMIT="$base_commit"

  # Initial AI CLI pass.
  if ! run_ai_cli; then
    log "AI CLI reported an error; checking for partial changes"
  fi

  # Agentic gate loop with anti-cheat guard + self-heal retries.
  local gate_clean=0
  if agentic_gate_loop; then
    gate_clean=1
  fi

  if (( gate_clean == 1 )); then
    # Commit + real PR.
    commit_work "AI: ${ISSUE_TITLE:-Resolve issue #$ISSUE_NUMBER}"
    push_changes
    local pr_url
    pr_url="$(create_pr)"
    log "SUCCESS: PR opened: ${pr_url}"
    _post_success_comment "$pr_url" || true
    exit 0
  fi

  # Circuit-breaker path: Draft PR + failure comment.
  local last_report="${PROMPT_DIR}/anti-cheat-${MAX_GATE_RETRIES}.txt"
  local gate_log="${PROMPT_DIR}/gate.log"
  local failure_reason
  failure_reason=$(cat "$last_report" 2>/dev/null || true)
  failure_reason+="
[gate log tail]
$(tail -n 80 "$gate_log" 2>/dev/null || echo '<no gate log>')"
  local draft_pr_url
  draft_pr_url="$(create_draft_pr_and_comment "$failure_reason")"
  _post_draft_comment "$draft_pr_url" "$failure_reason"
  log "DRAFT PR opened for human triage: ${draft_pr_url}"
  exit 0
}

_post_success_comment() {
  local pr_url="$1"
  local payload
  payload=$(jq -n \
    --arg body "$(printf ':rocket: AI Coding Agent completed issue #%s.\n\n- PR: %s\n- Gate: `%s`\n- Anti-cheat guard: CLEAN\n- Rounds: %s\n\nA human reviewer should verify before merge; the independent `.github/workflows/ai-guard.yml` will re-run secret scan, test-tamper detection, and an AI maker-checker review.' "$ISSUE_NUMBER" "$pr_url" "$GATE_COMMAND" "$MAX_GATE_RETRIES")" \
    '{body: $body}')
  curl -fsS -X POST \
    "${GH_BASE_API%/}/repos/${REPO}/issues/${ISSUE_NUMBER}/comments" \
    -H "Authorization: Bearer ${GITHUB_TOKEN}" \
    -H "Accept: application/vnd.github+json" \
    -H "Content-Type: application/json" \
    -d "$payload" >/dev/null || log "could not post success comment (non-fatal)"
}

main "$@"
