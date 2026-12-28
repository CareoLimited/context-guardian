# Automatic Task Lifecycle Integration

Read this reference when implementing, installing, testing, or changing automatic
Context Guardian execution for an agent runtime. It defines the runtime-neutral
contract. Application mapping rules remain in the application repository.

## Goal

For every ordinary task in an onboarded application:

1. capture repository state before the agent acts;
2. monitor locally without consuming model tokens;
3. analyze only the task-created delta when the agent tries to finish;
4. allow a clean completion with no meaningful context injection;
5. return a concise actionable report to the same agent when correction is needed.

`SKILL.md` alone cannot guarantee this lifecycle. Automatic execution requires a
hook-capable runtime or an external wrapper that owns the complete agent turn.

## Architecture Boundary

The design has two layers:

- **Shared engine:** portable Python standard-library code that owns baselines, run
  state, changed-file selection, checks, reports, retry counters, and decisions.
- **Runtime connector:** the smallest possible adapter that translates one runtime's
  hook JSON and exit/decision semantics into the shared engine protocol.

Connectors must not contain application names, feature rules, validation selection,
or duplicated policy. A connector may locate the project, pass event metadata, and
translate the shared result into the runtime's supported response shape.

## Lifecycle Commands

The lifecycle engine CLI surface (implemented in `scripts/context_guard.py`):

```text
context-guardian begin  --project <path> [--runtime <id>] [--session <id>] [--turn <id>]
context-guardian status --project <path> --run <id>
context-guardian finish --project <path> --run <id> [--max-retries <int>] [--map <path>]
context-guardian abort  --project <path> --run <id> [--reason <reason>]
```

`begin` returns a unique run ID and persists a baseline. `finish` calculates the task
delta and returns a single bounded JSON decision envelope (`allow`, `retry`, `report`,
`error`). `--project` may be a folder inside the application: `begin` uses the nearest folder
above it that has a profile, the other commands the one that holds the run. Without a profile
`begin` writes nothing and suggests `bootstrap`. `abort` transitions the run to `ABORTED`. Run records are stored in
`.app-context/runs/<run_id>.json`.

## Runtime Lifecycle Connector

`context-guardian hook` (implemented in `scripts/runtime_connector.py`) adapts runtime hook
events directly to the lifecycle engine:

```bash
# Invocation via CLI or piped hook payload
context-guardian hook [--project <path>] --runtime claude-code|gemini-cli|generic --event <event-name>
```

- **Claude Code**: `UserPromptSubmit` -> `begin`, `Stop` -> `finish`. Output uses only the
  documented keys (`decision`, `reason`, `systemMessage`, `hookSpecificOutput`, ...).
  `decision` is either `"block"` or absent; `"allow"` is not a valid Claude Code value.
  The agent sees only `reason`, so retries and reports carry the issue list there;
  `systemMessage` is shown to the user, not the agent.
- **Gemini CLI**: `BeforeAgent` -> `begin`, `AfterAgent` -> `finish`; `decision: "deny"`
  with `reason` requests another pass.
- **Outcomes at completion**: `allow` ends the turn silently, unless the change reaches a
  feature nobody edited or a feature note was edited. Then the agent gets one short note:
  in Claude Code as `hookSpecificOutput.additionalContext`, its non-error feedback at `Stop`
  (the agent gets one more pass, nothing is blocked); in Gemini CLI, where only `deny`
  reaches the agent at the end of a turn, as `systemMessage` for the user and as
  `additionalContext` of the next `BeforeAgent`. After the note the Claude Code run stays
  open for the `Stop` that follows, so edits made in that pass are checked too; that `Stop`
  never produces a second note. A session hears about each pair of affected feature and
  changed file, and about each edited note, once (`notes_session_<id>.json`), so a session that
  keeps changing new files can get the extra pass on most code turns. `retry` (error-level issue)
  blocks with the issues and the references to read. `report` (warnings, or errors after
  the retry cap) blocks exactly once with the instruction to describe the findings to the
  user and ask; the run mapping is cleared first, so the follow-up completion event finds
  no active run and ends the turn. `error` (git could not tell what changed) blocks nothing;
  the user reads it as `systemMessage`, once per session and cause.
- **Interrupted turns**: a turn stopped by the user never reaches the completion event. The
  next start event of the same session goes on with its run and baseline, unless that run has
  been idle for 12 hours, so the changes made before the interruption are still checked.
- **Several sessions in one folder**: git shows what changed, not who changed it. When another
  session had a run open at the same time, reports and notes say that a change may be from it
  (`other_sessions` in the result of `finish`).
- **Diagnostics**: `--runtime generic` or `CONTEXT_GUARD_HOOK_DEBUG=1` prints the full
  internal result (run ID, issues, run status) instead of the runtime-shaped output.
- **Project resolution**: `--project` is optional. The connector uses `--project`, then
  `CLAUDE_PROJECT_DIR` / `GEMINI_PROJECT_DIR`, then the payload `cwd`, then the working
  directory, and walks up to the nearest `.app-context/profile.json`. A completion event
  also accepts a folder with an open run of the same session, so a turn that deleted the
  profile is still checked.
- **Workspaces**: runtimes read hooks only from the folder a session was started in.
  `context-guardian bootstrap --workspace <folder>` installs the same hooks in a folder
  above onboarded applications and lists them in `.context-guardian-workspace.json`
  (relative paths; entries that lead outside the folder are ignored). A hook started there
  opens one run per listed application and answers once, with each text headed
  `In <application>/:`. An application without changes adds nothing.
- **Automatic preflight**: With `hooks.preflight`, start events route the prompt and inject only the
  bounded feature, file, reference, and validation selection into that turn.
- **Session state**: Persists collision-resistant session-to-run mappings atomically
  in `.app-context/runs/session_<safe-id>_<digest>.json`.
- **Failure policy**: Connector failures block the first attempt. A persistent failure
  during a runtime-marked retry is surfaced as unresolved and allowed to terminate so
  infrastructure errors cannot create an infinite agent loop.

Project bootstrap merges command hooks into `.claude/settings.json` and
`.gemini/settings.json`, preserving unrelated settings and handlers. It does not use
standalone `.claude/hooks.json` or `.gemini/hooks/hooks.json` files because those are
not the runtime settings schemas.

Installed hook commands are portable and fail open. Each one is a single line such as
`context-guardian hook --runtime claude-code --event Stop`:

- it names the installed CLI only: no absolute path, no interpreter, no shell syntax, so
  the committed line works on every machine and in sh, bash, or PowerShell;
- the project comes from `$CLAUDE_PROJECT_DIR` / `$GEMINI_PROJECT_DIR` (or the working
  directory), never a path baked in at bootstrap time;
- on a machine without the CLI the shell exits 127. Claude Code and Gemini CLI both treat
  exit codes other than 0 and 2 as non-blocking: they show a warning and the agent
  continues without the check. Exit code 2 would block every prompt, which is why the
  hook never uses it;
- timeouts are 60 seconds in each runtime's unit (Claude Code: seconds, Gemini CLI:
  milliseconds);
- managed handlers are recognised by name, by `context-guardian hook` in the command, or by
  `runtime_connector.py` (handlers from versions that ran the script by absolute path), so
  re-running bootstrap or `upgrade` replaces older handlers instead of duplicating them.

## Run State Machine

```text
NEW -> ACTIVE -> CHECKING -> CLEAN
                        `-> ISSUES -> ACTIVE (bounded correction retry)
                                   `-> UNRESOLVED
ACTIVE -> ABORTED
ACTIVE -> STALE
```

Only one completion check may mutate a run record at a time. Repeated hook delivery
must be idempotent. Nested agents or parallel tasks require distinct run IDs even
when they share a working tree. The engine must detect overlapping writes and lower
confidence rather than assigning ownership without evidence.

## Baseline Requirements

Before the agent edits, record enough information to distinguish task changes from
pre-existing work:

- canonical repository path and worktree identity;
- current commit when one exists;
- tracked staged and unstaged paths;
- untracked paths;
- content identity for dirty and untracked paths needed to detect subsequent modification
  (untracked files over 5 MB, or past 100 MB in total, are compared by size and time);
- content identity of the profile, the rules and the feature notes, whether or not git
  tracks them;
- profile identity and engine/schema version;
- runtime, session, turn, and parent-run identifiers when supplied;
- timestamp and retry count.

Do not store the complete user prompt by default. A non-reversible prompt digest or
runtime-provided turn identifier is sufficient for correlation unless a later
documented privacy decision authorizes more.

If git does not answer (no repository, a broken one, or no git), the baseline records the reason
in `git_error` and `begin` returns a `warning`. Before the first commit, every staged file
counts as changed.

Git paths are taken relative to the application, which may be a subdirectory of its
repository, and without rename detection, so a moved file counts under both names.

## Removed Code and Edited Rules

`finish` refreshes the map before it evaluates a task. What the refresh drops about the
changed files (deleted or moved files, removed functions, and the links from files that did
not change) is kept for the evaluation and, while the run is open, in its record as
`impact_carryover`.

These warnings follow from this and from the baseline:

- `broken-import`: an import of a project file lost its target, also when it was written as
  `@/services/pay` or `from src.pay import core`. Before it is reported the directory is
  checked, because bundlers resolve more than the map does (scaled images, git-ignored
  output).
- `new-file-without-feature`: a source file added by this task matches no feature trigger. The
  warning names the closest feature. It comes only while the file is new; `doctor` lists every
  file that belongs to no feature.
- `unsynchronized-platform-twin`: one side of a platform pair changed. With `twin_project` in
  the profile this includes files shared with the application in the folder next to this one.
- `context-files-changed`: the profile or a rule changed, or any curated file was deleted. An
  edited feature note is only mentioned in the note above, since keeping it up to date is
  part of ordinary work. New files are not reported.

## Background Monitoring

Background monitoring is optional optimization, not the source of truth. A
task-scoped process may watch filesystem or Git state, debounce changes, and prepare
compact selection caches. `finish` must always re-read authoritative repository
state so missed filesystem events cannot produce a clean result.

The monitor:

- uses no LLM or remote service;
- never edits application source;
- never runs deployment or externally mutating commands;
- keeps its findings in the user's configuration (`findings/` next to the approvals), never in
  the project, where a downloaded repository could bring its own. Text taken from file names is
  shortened to one line before an agent reads it;
- forgets a finding that a complete scan no longer sees, so it is news if it comes back;
- writes state below an operating-system cache location;
- has an inactivity timeout and exits on finish, abort, or stale-run cleanup;
- logs to bounded files and never writes ordinary logs to hook JSON stdout.

A permanent daemon is not required for the first implementation. Prefer one small
task-scoped process because ownership, cleanup, upgrades, and fault isolation are
clearer.

## Completion Decision Envelope

The shared engine should return a bounded object equivalent to:

```json
{
  "schema_version": 1,
  "run_id": "opaque-id",
  "decision": "allow",
  "retry_count": 0,
  "summary": "Context Guardian found no actionable issue.",
  "issues": [],
  "coverage_gaps": [],
  "checks": [],
  "truncated": false
}
```

`decision` values are:

- `allow`: completion may proceed;
- `retry`: actionable problems should be returned to the same agent for correction;
- `report`: do not retry; expose unresolved problems or an incomplete check;
- `error`: the guard could not establish a trustworthy result. `unverified` says why, and the
  run is recorded as `UNVERIFIED`. The profile, rules and notes are compared without git, so
  an edited rule is still reported, as `report` with `unverified` beside it.

Each issue needs a stable code, severity, concise message, evidence paths, applicable
feature/invariant identifiers, and one clear expected action. Include complete
counts when issue or path lists are truncated. Do not inject entire feature maps,
test logs, or diffs into the agent context.

## Token Policy

- Background monitoring and deterministic checks use zero model tokens.
- A clean result should inject nothing when the runtime permits, otherwise only a
  tiny machine status.
- A retry injects the bounded issue summary plus only the references needed to fix
  those issues.
- The connector must never append the entire run log, map, profile, or validation
  output to the prompt.
- Token and byte caps belong in shared configuration and must be regression-tested.

## Validation Safety & Risk Classification

Profiles are repository-controlled input and commands are executable code. Context Guardian
inspects every validation command before reporting or execution via `inspect_command_safety`
and the CLI command `inspect-safety`:

```bash
context-guardian inspect-safety --command "<cmd>"
context-guardian inspect-safety --project <path>
```

Commands are classified into three deterministic safety tiers:
- `safe`: a recognised verification invocation: a test/lint/typecheck tool (`pytest`,
  `jest`, `tsc`, `eslint`, `ruff`, `cargo test`, `go test`, `swift test`, ...) or a
  package-manager script whose *name* is a verification name (`npm test`, `yarn lint`,
  `pnpm run typecheck`). A verification word elsewhere in a command (`node deploy-test.js`)
  is not enough. The tool may only have options that are known to read (`CHECKER_OPTIONS`):
  `pytest -q` is safe, `pytest --basetemp=src` and an option nobody has listed are not. `npx`
  is safe with `--no-install`, or when the project has the tool in `node_modules/.bin`. A name that also says it changes something (`lint:fix`, `test-and-deploy`,
  `verify:publish`, Gradle `lintFix` or `checkAndRelease`) needs approval, and so does `--fix`,
  `--fix=true`, `-u` or `--basetemp` passed to a script. When the project is known, package.json is read
  too: the script, its `pre` and `post` scripts and the scripts it calls must not contain a
  command known to write files, delete, deploy, publish or push. In a script an option that is
  merely not listed does not count, one known to write does. Programs are also recognised
  behind `yarn`, `pnpm exec`, `npx`, `sh -c`, `( )`, `{ }`, `if` and wrappers such as
  `cross-env` or `timeout`. Not seen: what a started program or file does
  (`node scripts/x.js`, `bash x.sh`, `node -e "..."`, a Makefile target), tasks of `turbo`, `nx` and
  similar runners, scripts of another package.json, `case` branches, and tools that are not on the lists.
  A command that is merely unknown does not count against the script, so `safe` still means
  "conventionally a check", not "proven harmless". `*:audit` scripts are not safe by name (some
  write reports); a person can approve a verified read-only one on their machine with
  `context-guardian trust` (see `profile-schema.md`, `commands.trusted`);
- `requires-approval`: Network-accessing (`curl`, `git pull`), database migration (`prisma migrate`), or infrastructure tools (`kubectl apply`, `terraform apply`);
  a recognised checker with an option that rewrites files (`eslint --fix`, `ruff format`,
  `prettier --write`, `eslint -o`), downloads code (`npx tsc`, `npx --yes`) or runs another program
  (`go test -exec`, `gradle --init-script`); and anything the classifier will not interpret:
  command and process substitution (`$(...)`, `<(...)`), redirection, backslash escapes, control
  characters, unclosed quotes, and variables that change what a tool runs (`PATH=`, `PYTEST_ADDOPTS=`);
- `disallowed`: Destructive operations (`rm -rf /`, `rm -r -f ~`, `mkfs`), package publishing (`npm publish`, `cargo publish`), remote repository pushes (`git push`, also `git -C . push`), known deployments (`eas update`, `firebase deploy`, `vercel deploy`, `gh release create`; the list is `PUBLISHING_COMMANDS`), also behind `npx`, `yarn`, `sudo` or `sh -c`, or credential overwrites. The word has to be the subcommand: `npm test -- publish` runs a test. A deployment command that is not on the list needs approval like any unknown command.

The tiers are advice for the agent and a condition for `trust`. Context Guardian does not run validation commands and cannot stop one.

Every command is split on `;`, `&&`, `||`, `|`, `|&`, `&`, newlines and carriage returns,
reading quotes as a POSIX shell does, and the most severe segment decides the tier.

When a profile declares disallowed commands, `finish` flags a `disallowed-validation-command` issue.

## Task-Intent Pre-Flight Routing Engine

Before source files are modified, agents can evaluate natural language prompts using
`preflight-intent`:

```bash
context-guardian preflight-intent \
  --project <path> --intent "Fix push notification delivery and badge counter"
```

The router compares the words of the task with feature identifiers, triggers, note names and map
symbols, and transitively pulls in dependent features and safety-inspected validation plans.
Grammar, words such as "fix" or "app", and words that every feature shares (a common root folder)
do not count. At most three features are selected, those that fit best; when none does, `note`
says so. Matching is lexical, without translation: use the language of the feature names.

## Runtime Event Mapping

### Claude Code

- Start: `UserPromptSubmit` calls `begin` before Claude processes the turn.
- Finish: `Stop` calls `finish` when Claude finishes responding.
- An issue response uses the runtime's documented stop decision/feedback mechanism
  to keep the turn active for correction.
- Guard against recursive stop-hook execution using runtime hook state and the
  shared retry counter.

Claude Code also supports project settings and plugin hook bundles. Installation
scope must be chosen explicitly; a project hook is portable with that application,
while a plugin can enable the same connector across projects.

### Gemini CLI

- Start: `BeforeAgent` calls `begin` after prompt submission and before planning.
- Finish: `AfterAgent` calls `finish` after the final response.
- `decision: "deny"` with a reason requests an automatic retry; combine the runtime's
  stop-hook-active indicator with the shared retry counter.

Gemini CLI supports extension `hooks/hooks.json` and project settings. Connector
tests must target the installed CLI version because lifecycle bugs or behavior
changes are possible even when an event exists in the documented schema.

### Codex

The local Codex plugin format demonstrably supports hook bundles and tool lifecycle
events such as `PostToolUse`. Before declaring automatic protection complete, test
the exact Codex desktop and CLI versions in scope for:

- a reliable once-per-user-turn start event;
- a reliable completion event;
- structured feedback to the same running agent;
- the ability to reject completion and retry safely;
- behavior in subagents, worktrees, interruptions, and resumed tasks.

If a Codex surface lacks one of these capabilities, use a Codex-owned turn wrapper or
an explicit mandatory preflight/postflight instruction as the documented fallback.
Do not claim that a post-tool hook is equivalent to a completion hook.

The current bootstrap uses that fallback: it merges a managed Context Guardian block
into the application's `AGENTS.md`. Codex therefore discovers the lifecycle instructions
in each new task and, when the task changes application code, runs the zero-token local
`begin` and `finish` commands itself. This is instruction-enforced rather than a native
completion hook and must continue to be described that way.

## Run Record Retention

`begin` prunes `.app-context/runs/` records older than 14 days and keeps at most 500 files.
Run state is listed in the managed `.gitignore` block and should never be committed.

## Retry and Failure Policy

The retry cap must be finite and configurable, with a conservative default selected
after pilot measurement. On reaching the cap, return `report`, allow the agent to
finish, and require the final response to name unresolved issues and unchecked paths.
Infrastructure failure must not masquerade as clean. Use `error` or `report`
according to whether safe continuation is possible.

## Minimum Test Matrix

Test the shared engine independently from every connector:

- clean task with no changes;
- mapped safe change;
- invariant conflict;
- unmapped file and stale map;
- failed, timed-out, and disallowed validation;
- pre-existing dirty file left untouched;
- pre-existing dirty file also modified during the task;
- staged, unstaged, untracked, rename, and unborn-branch states;
- cancelled and crashed task;
- duplicate hook delivery and stale-run recovery;
- nested agent and parallel-task overlap;
- retry succeeds, retry reaches cap, and connector recursion prevention;
- output truncation, token cap, and paths containing spaces.

Each of Codex, Claude Code, and Gemini CLI then needs an integration fixture proving
that start runs once, finish runs once per attempt, issues reach the same agent, a
clean result does not bloat context, and a retry cannot loop indefinitely.
