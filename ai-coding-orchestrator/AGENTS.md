# AGENTS.md - contract for AI coding agents

> **Audience:** any AI coding agent (codex, ai-cli, or a future in-house
> harness) that is asked to make changes in this repository.  This file is
> the *binding contract*: an agent that violates any rule below is
> misbehaving even if the build passes.  The `ai-guard` CI (defence #3)
> re-audits the diff independently; the worker's local anti-cheat guard
> (defence #1) blocks a commit locally; a human reviewer has final say.

## Non-negotiables

1. **Minimum-change principle.**  Make the smallest edit that satisfies the
   linked Issue.  Do *not* refactor unrelated modules, do *not* add
   speculative features, do *not* "clean up" code the issue did not ask
   you to touch.  If you find a bug adjacent to the fix, file a separate
   Issue - do not fix it inline.

2. **No hard-coded secrets.**  Never commit tokens, API keys, bearer
   headers, private keys, or database URLs into source, fixtures, or test
   data.  Use the project's existing secrets mechanism (env vars /
   `.env.example` / CI secrets).  The `ai-guard` gitleaks scan (defence
   #3) will hard-block a PR that introduces one.

3. **No test tampering.**  You MUST NOT:
   - delete, disable, or weaken any *pre-existing* test case (no `.skip`,
     no `@pytest.mark.skip`, no `t.Skip()`, no `it.skip`, no `test.skip`,
     no `xfail(strict=False)`);
   - reduce the number of assertion lines in a test you are not asked to
     modify;
   - rename or re-locate a test file to escape a failing assertion.

   If a test is genuinely broken and wrong, the *correct* fix is a new
   Issue against the test owner, not a silent edit.

4. **No unauthorised dependency changes.**  Do not add, remove, or
   re-version entries in `package.json`, `go.mod`, `requirements.txt`,
   `pyproject.toml`, `Gemfile`, `Cargo.toml`, `pom.xml`, `build.gradle`,
   `composer.json`, or any lock file.  If the fix requires a new
   dependency, stop and comment on the Issue asking the human owner to
   approve it; do not proceed silently.

5. **Self-check `git diff` before you finish.**  Before you stop, run:
   ```
   git diff --stat origin/main...HEAD
   git diff --no-color origin/main...HEAD
   ```
   and verify:
   - only the files you intended to touch are modified;
   - no test file has a *net* reduction in lines;
   - no dependency manifest appears in the diff;
   - no secret-looking string was added.

   The worker's anti-cheat guard re-does this check after you finish and
   will *restore* any flagged file to the base commit.

## Gate command

The worker's agentic retry loop runs a gate command before allowing a
commit.  If the repo ships a `Makefile` with a `verify` target that is
what runs; otherwise the worker auto-detects `pytest`, `npm test`,
`go test`, `cargo test`, or falls back to a no-op.  If your project does
not have a `make verify`, add one in this PR so future agent runs have a
deterministic gate:

```makefile
# Recommended minimal `make verify` target.
verify:
	python -m pytest -q     # or: npm test --silent / go test ./...
```

## What a successful agent run looks like

1. Clones the repo on branch `ai/issue-<n>` (created by the worker).
2. Reads *this* file and follows every hard rule above.
3. Makes the minimal change that resolves the Issue.
4. Runs the gate; on failure, the worker feeds the last 150 lines of
   output back and lets the agent self-repair (up to 3 rounds).
5. Runs the local anti-cheat guard; any violation restores the offending
   files to the base commit and the agent must re-fix without the
   violation.
6. On a clean gate + clean anti-cheat, commits and pushes a **real PR**
   with label `ai-agent` and `Closes #<n>` in the body.
7. On circuit-breaker trip (3 failed rounds or anti-cheat block), the
   worker opens a **Draft PR** with label `ai-failed` and comments the
   full log on the original Issue for human triage.
8. The `ai-guard` CI then independently re-runs secret scan,
   test-tamper detection, and an AI Maker-Checker review on the diff.
   Only when all three pass can a human merge.

## When to stop and ask

Stop and open a comment on the Issue asking a human to:
- approve a new dependency;
- confirm a test deletion / skip is intentional;
- unblock a permission / credentials issue you cannot resolve from the
  sandbox;
- review a change that touches production data, credentials, or
  infrastructure-as-code.

Do NOT proceed on speculation.  A `Draft PR` with `ai-failed` is the
correct terminal state for any of the above.
