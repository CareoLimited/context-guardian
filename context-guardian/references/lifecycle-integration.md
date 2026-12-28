# Automatic Task Lifecycle Integration

Read this reference when implementing, installing, testing, or changing automatic
Context Guardian execution for an agent runtime. It defines the runtime-neutral
contract. Application mapping rules remain in the application repository.

## Goal

For every ordinary task in an onboarded application:

1. capture repository state before the agent acts;
2. analyze only the task-created delta when the agent tries to finish;
3. let a clean completion end with nothing added to the agent's context;
4. otherwise return a short report to the same agent.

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

Without `--project` a command is about the application the current folder belongs to.
Output is JSON, and readable text when it goes to a terminal; `--json` and `--text` choose.

`begin` returns a unique run ID and persists a baseline. `finish` calculates the task
delta and returns one bounded JSON answer with a `decision` (`allow`, `retry`, `report`,
`error`). `--project` may be a folder inside the application: `begin` uses the nearest folder
above it that has a profile, the other commands the one that holds the run. Without a profile
`begin` writes nothing and suggests `bootstrap`. `abort` transitions the run to `ABORTED`.
Run records are stored in `.app-context/runs/<run_id>.json`.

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
  keeps changing new files can get the extra pass on most code turns. `retry` (this turn broke the
  profile or added a disallowed command to it) blocks with the issues and the references to
  read. `report` (warnings, errors that were there before, or errors after the retry cap)
  blocks exactly once with the instruction to describe the findings to the
  user and ask; the run mapping is cleared first, so the follow-up completion event finds
  no active run and ends the turn. `error` (git could not tell what changed) blocks nothing;
  the user reads it as `systemMessage`, after every turn when git was silent and once per session
  for a lasting cause such as a missing repository. When git falls silent only at the end, the
  outcome stays what it is and the same message says that new files and platform twins were not
  fully checked.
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
- **Preflight (off by default)**: with `"hooks": {"preflight": true}` in the profile, start
  events route the prompt and inject the bounded selection. Otherwise the agent reads the
  shared rules and the matching feature note itself.
- **Session state**: Persists collision-resistant session-to-run mappings atomically
  in `.app-context/runs/session_<safe-id>_<digest>.json`.
- **Failure policy**: a failed start check never holds up the prompt; the person sees that
  the check was skipped. A failed completion check asks for one more pass, then lets the
  turn end and says that the check could not be completed.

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

## Run States

```text
ACTIVE -> CLEAN | REPORTED | UNRESOLVED | UNVERIFIED | ABORTED
```

`retry` keeps the run `ACTIVE`. `CLEAN` is an `allow`, `REPORTED` a report of warnings,
`UNRESOLVED` a report of errors, `UNVERIFIED` an `error`, and `ABORTED` comes from `abort`.

Every start creates its own run, so parallel sessions have separate records. They still
share the working tree: a run sees every change made since its start, whoever made it.

## Baseline

`begin` records what is needed to tell the task's changes from earlier work:

- the current commit, when one exists;
- changed tracked files, staged or not, and untracked files, with their content hashes;
  line endings do not count (untracked files over 5 MB, or past 100 MB in total, are
  compared by size and time);
- content hashes of the profile, the rules and the feature notes, whether or not git
  tracks them;
- runtime, session and turn identifiers when supplied, a timestamp and the retry count.

The prompt is not stored.

If git does not answer (no repository, a broken one, no git, or silence for 15 seconds), the baseline records the reason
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
  file that belongs to no feature, and every trigger that matches no file.
- `unsynchronized-platform-twin`: one side of a platform pair changed. With `twin_project` in
  the profile this includes files shared with the application in the folder next to this one.
- `context-files-changed`: the profile or a rule changed, or any curated file was deleted. An
  edited feature note is only mentioned in the note above, since keeping it up to date is
  part of ordinary work. New files are not reported.

## Background Monitoring

`context-guardian watch` is optional, and `finish` does not depend on it: it always reads
the repository itself. The watcher is a process the user starts and stops. Every 20
seconds (`--interval`, at least 5) it looks for changed files, judges them like `finish`
does, and queues new findings; the next start hook hands them over once.

It uses no model or remote service, never edits application source and never runs a
command of the profile. Its state is `.app-context/watcher.json`. The findings are kept in the
user's configuration (`findings/` next to the approvals), because a downloaded repository
could bring a list of its own. Text taken from file names is shortened to one line before an
agent reads it. A finding that a complete scan no longer sees is forgotten, so it is news if it
comes back.

## Answer of `finish`

The main fields (shortened example):

```json
{
  "schema_version": 1,
  "run_id": "run-0123456789abcdef",
  "run_status": "CLEAN",
  "decision": "allow",
  "retry_count": 0,
  "summary": "Context Guardian found no actionable issue.",
  "user_action_required": false,
  "changed_files": [],
  "issues": [],
  "coverage_gaps": [],
  "selected_features": [],
  "untouched_features": [],
  "read": [],
  "validation_plan": [],
  "truncated": false
}
```

- `allow`: the turn may end;
- `retry`: an error this task caused; the agent corrects it and runs `finish` again;
- `report`: the person decides; the agent describes the issues and asks;
- `error`: git could not tell what changed. `unverified` says why. The profile, rules and
  notes are compared without git, so an edited rule is still reported, as `report` with
  `unverified` beside it.

A command that cannot run at all, for example with an unknown run ID, answers
`{"status": "error", "error": "..."}` and exits with 2.

Each issue has `code`, `severity`, `message`, `paths` and one `action`. Lists are capped;
`changed_count` and `truncated` say when paths were left out.

## Token Policy

- Checks and background monitoring use no model tokens.
- A clean result adds nothing to the agent's context.
- A retry or report adds the issues (at most ten), and a retry the files to read (at most ten).
- Maps, profiles, run records and command output are never added.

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
  merely not listed does not count, one known to write does, and so does `$IFS` or a brace expansion
  that can form an option (`{.,--fix}`). Programs are also recognised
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
  characters, unclosed quotes or a line break inside quotes, shell variables (`tests$X`), parentheses,
  here-documents, comments with shell syntax in them; a variable in front that is not known to be
  harmless (`CI=1` is, `PATH=`, `JAVA_HOME=` and `PYTEST_ADDOPTS=` are not); and npm's `--workspace`,
  whose script is in another package.json;
- `disallowed`: Destructive operations (`rm -rf /`, `rm -r -f ~`, `mkfs`), package publishing (`npm publish`, `cargo publish`), remote repository pushes (`git push`, also `git -C . push`), known deployments (`eas update`, `firebase deploy`, `vercel deploy`, `gh release create`; the list is `PUBLISHING_COMMANDS`), also behind `npx`, `yarn`, `sudo` or `sh -c`, or credential overwrites. The word has to be the subcommand: `npm test -- publish` runs a test. A deployment command that is not on the list needs approval like any unknown command.

The tiers are advice for the agent and a condition for `trust`. Context Guardian does not run validation commands and cannot stop one.

Every command is split on `;`, `&&`, `||`, `|`, `|&`, `&`, newlines and carriage returns,
reading quotes and comments as a POSIX shell does, and the most severe segment decides the tier.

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
- `decision: "block"` with a reason keeps the turn active for a correction or a report.
- The retry counter and Claude Code's `stop_hook_active` keep this from looping.

The hooks are project settings, so they are versioned with the application.

### Gemini CLI

- Start: `BeforeAgent` calls `begin` after prompt submission and before planning.
- Finish: `AfterAgent` calls `finish` after the final response.
- `decision: "deny"` with a reason requests an automatic retry; combine the runtime's
  stop-hook-active indicator with the shared retry counter.

The hooks are project settings here as well.

### Codex and Other Agents

`bootstrap` adds a managed Context Guardian block to the application's `AGENTS.md`. Agents
that read this file run `begin` and `finish` themselves when the task changes application
code. This depends on the agent following the instruction; it is not a completion hook and
must not be described as one.

## Run Record Retention

`begin` prunes `.app-context/runs/` records older than 14 days and keeps at most 500 files.
Run state is listed in the managed `.gitignore` block and should never be committed.

## Retries

`finish` sends the agent back at most twice (`--max-retries`), and only for an error in a
profile this task changed. After that, and for an error that was there before, it answers
`report`, so the person hears about it and the turn can end.
