# Context Guardian design

This document records what Context Guardian is for, how it is put together, and the
decisions that shape it. Change it in the same commit as any change to shared
architecture, schemas, workflow, or safety rules, and add a dated entry to the decision
log at the end.

## Purpose

Coding agents change code they do not fully understand. They miss a screen that shares a
service, forget the Android twin of an iOS change, or quietly weaken a business rule.
Context Guardian gives an agent, before it edits, only the part of an application that a
task touches, and checks the agent's changes when it finishes.

It is a navigation and review aid. It does not replace tests, type checks, device runs,
or human review, and a clean result is not proof that behaviour is safe.

## Principles

- **Deterministic and local.** The engine is Python standard library only. It runs no
  model, makes no network calls, and costs no model tokens. Only its short reports enter
  an agent's context.
- **Bounded output.** The full map stays on disk; agents get capped query results.
  A healthy, quiet turn adds nothing to the context; a turn that reaches a feature it did
  not edit adds one short note.
- **Agent-neutral.** One command (`context-guardian`) does the work. Agent integrations
  are thin: hooks where a runtime has them, an `AGENTS.md` block where it does not, and
  plain terminal use with no agent at all.
- **Report, do not repair.** Findings are described to the person, who decides. The agent is
  sent back only to correct an error it made in the profile itself, and retries are capped.
- **Generated versus curated.** Code-derived facts (the map) are refreshed mechanically.
  Product rules (invariants, feature notes, intentional platform differences) change only
  on purpose.
- **Fail open.** A missing or broken Context Guardian never blocks the person from
  working; it says the check was skipped. A completion check that fails asks for one more
  pass, then lets the turn end.
- **The repository is untrusted input.** Profiles, settings, and file layouts in a
  repository can be written by anyone with access to it. They never grant permissions
  and never lead writes outside the project.

## Architecture

```
context-guardian/            the skill directory, shipped inside the package
  SKILL.md                   instructions agents read
  references/                detailed contracts, read on demand
  scripts/
    context_guard.py         engine and CLI (map, routing, lifecycle, safety, bootstrap)
    runtime_connector.py     `context-guardian hook`: runtime events -> lifecycle
    installer.py             `install`, `uninstall`, `doctor`
    terminal_text.py         readable output for a person at a terminal
```

The package `context-guardian-cli` installs the `context-guardian` command; the skill
directory travels inside it, so the installed package is also a complete skill.

Per application, Context Guardian keeps:

```
.app-context/
  profile.json               features, triggers, invariants, validation commands
  invariants/, features/     curated notes the profile points to
  generated/                 the code-derived map, ignored by git
  runs/, watcher.json        per-turn state, ignored by git
```

Approvals (`trusted-commands.json`) and the findings of the watcher (`findings/`) are kept per
user in `~/.config/context-guardian`, outside every repository.

## Lifecycle

1. **Start of a turn** (`begin`, from a hook or by hand): record a baseline of the
   working tree. Only a profile with `hooks.preflight` also has the prompt routed to the
   features it concerns.
2. **During the turn**: the agent reads the shared rules and the note of the feature it changes.
3. **End of a turn** (`finish`): compute what this turn changed, refresh the map, and
   return `allow`, `retry` (an error this turn made in the profile, bounded), `report`
   (findings for the person, with the instruction to ask before changing anything), or `error`
   (git could not tell what changed, so nothing was checked).

Hooks exist for Claude Code (`UserPromptSubmit`, `Stop`) and Gemini CLI (`BeforeAgent`,
`AfterAgent`). Every hook line is the same on every machine:
`context-guardian hook --runtime <runtime> --event <event>`. In a project without a
profile the hook writes nothing and prints nothing.

## Installation model

| Layer | Who needs it | What it does |
|---|---|---|
| Command | Everyone | `uv tool install context-guardian-cli` |
| Skill discovery | Agents that read skills | `context-guardian install` links the skill into each detected agent's folder |
| Project integration | Each application | `context-guardian bootstrap` writes the profile, map, hooks, and `AGENTS.md` block |

`install` asks before changing anything, never replaces an entry it did not create, and
never edits an agent's own settings. `uninstall` removes exactly what was installed, and
with `--project` only what belongs to that application.
`doctor` reports what works and what to run for the rest.

## Safety model

**Command tiers.** Every validation command is split into segments the way a POSIX
shell reads it (`;`, `&&`, `||`, `|`, `|&`, `&`, newlines), and the most severe segment
decides:

- `safe`: a recognised read-only check (`pytest`, `jest`, `tsc`, `npm test`, ...) with options
  known to only read;
- `requires-approval`: anything else, including a checker with an option that writes
  files, downloads code, or runs another program, and anything the classifier refuses to
  interpret (substitution, redirection, backslashes, control characters, open quotes);
- `disallowed`: known publishing, pushing and deployment commands, destructive deletion,
  credential overwrites, even with options between the tool and the verb (`git -C . push`).

Of a profile's validation commands, agents run only `safe` ones without asking. Other
commands are a matter of the session's own permission rules. The tier is a verdict, not a
barrier: Context Guardian neither runs nor stops commands.

**Trust belongs to the person, not the repository.** `commands.trusted` in a profile is a
request. A person approves a command for a project on their own machine with
`context-guardian trust`; approvals live in the user's configuration directory, never in
a repository. Disallowed commands cannot be approved.

**Writes stay inside the project.** Every file Context Guardian writes or deletes is
resolved first; a path that leaves the project through a symlink or `..` is refused. Notes and
rules a profile names must be inside the project too, because agents are told to read them.

**Known limits.** File paths and messages from the repository reach the agent's context
in reports (shortened to one line in the watcher's findings), so a hostile repository can
still try to steer an agent with text. A package script's body (`npm test`) is defined by the repository. It is read for commands
known to write, delete, deploy or push, but not the programs it starts; `safe` means
"conventionally a check", not "proven harmless".

## Not implemented yet

- Compiler- or LSP-backed call graphs beyond the current Python AST and lexical analyzers.
- Framework-aware analyzers (navigation, storage keys, localization, purchases, ads,
  notifications).
- Behavioral flows, contracts, stored data keys and test links in the map.
- Incremental map refresh (the refresh re-reads the repository).
- A lock for two setups at the same time, and rollback of an interrupted setup.
- Automatic execution of validation commands.
- A native completion hook for Codex (it follows the `AGENTS.md` block instead).
- Schema migration tooling for profiles.
- Published measurements of accuracy and token use on real maintenance tasks.

## Decision log

### 2026-10-18 — First public release preparation

- The engine is distributed as the Python package `context-guardian-cli` and installed
  with `uv tool install`; the command and the skill keep the name `context-guardian`. Minimum Python is 3.11 (3.10 reached end of life on 2026-10-01).
- Hooks call the installed command by name instead of a script by absolute path, so the
  same committed line works on every machine and operating system. `upgrade` replaces
  hooks written in the older absolute-path format.
- A hook in a project without `.app-context/profile.json` does nothing, so user-level and
  plugin hooks are safe in unrelated projects.
- Added `install`, `uninstall`, and `doctor`, covering Claude Code, Gemini CLI, Cursor,
  GitHub Copilot, and the shared Agent Skills folder (Codex and others), plus manual use.
- Closed command-classifier bypasses (`&`, escaped quotes, control characters, writing
  or downloading options, options before `push` or `publish`).
- `commands.trusted` no longer grants trust; approvals moved to the user's machine.
- Writes and deletes are confined to the project; the watcher never signals a PID read
  from the repository on Windows.
- No agent-specific package in the repository: `context-guardian install` makes the skill
  available to every agent, Claude Code included, so a separate Claude Code plugin is not
  shipped. Project hooks come from `bootstrap` and are versioned with each application.

### 2026-12-24 — Lighter per-task instructions

- The `AGENTS.md` block and the skill no longer require `preflight-intent` before every
  edit. Its word matching often returned nothing or unrelated features, so agents read the
  product invariants and the feature note that covers the files they will change instead.
  The command stays available, and start hooks still run it for projects that set
  `hooks.preflight` in their profile.
- `begin` and `finish` stay required for tasks that change application code; text, comment
  and docs-only edits skip them.
- When the command is missing, the agent tells the user and continues instead of
  installing it.

### 2026-12-26 — Say what the check cannot see

- Affected features are selected from the complete impact traversal; limits apply only to
  printed lists. The changed features and the three nearest others are read in full, the
  rest are named, because reading every note of a wide change selects nothing.
- A feature that uses the changed code while nobody edited it is information, not an issue:
  `finish` still answers `allow`, and hooks mention each pair of feature and changed file
  once per session.
  Blocking for it would hold up most turns. Claude Code takes it as `additionalContext` at
  `Stop`; Gemini CLI gets it with the next prompt, because `deny` rejects the answer.
- The effect of a deletion, move or removed function is judged with the map from before the
  change. A local import left without a target is a warning.
- Untracked files are compared by content. Git paths are relative to the application.
- An edited profile or rule, and any deleted curated file, is a warning. An edited feature
  note is only mentioned: updating it with the code is what we ask for.
- Sessions started above the applications are covered by an explicit workspace file and the
  same hook line, written by `bootstrap --workspace`. Hooks in a user's own settings were
  rejected: they would run in every project, so the home folder and the folders above it are
  refused as a workspace. `doctor` reports hooks that never ran.
- Bootstrap proposes features from the folders and languages found and reports coverage.
- A check whose name, script, `pre`/`post` script or nested script changes files, deploys or
  pushes needs approval. A command that is only unknown keeps the verdict of its name;
  otherwise every project check written as `node scripts/...` would need approval. A name
  behind `yarn` or `pnpm` that is no script is judged as the program it starts.
- Run records gained `untracked_hashes`, `context_files` and `impact_carryover`. Records
  without them, profiles and maps of earlier versions stay valid.

### 2026-12-28: Unknown is not clean

- When git does not answer, `finish` returns `error` with the cause instead of `allow`. Hooks tell
  the user and do not block, because the agent cannot repair it: every time when git was silent,
  once per session for a lasting cause such as a missing repository. Comparing the
  whole folder without git was rejected: build output would be reported as changes.
- The next prompt after an interrupted turn goes on with that turn's baseline.
- A change is not attributed to a session. When sessions overlap in a folder, the report says so.
- Options of recognised checkers are on a list of what is known to read; any other needs approval.
  A list of bad options could not keep up with the tools. Inside a package script only options
  known to write count, so an unusual script is not questioned for being unusual.
- `disallowed` covers known deployment commands, found by their subcommand. `npx <tool>` needs
  `--no-install` or a local installation.
- Findings moved from `.app-context/findings.json` to the user's configuration, since a repository
  could ship that file and have its text read as a finding. An old file is ignored.
- Notes that lead outside the project are listed but not handed to an agent. The profile stays
  valid, because an earlier version accepted them and a refused profile checks nothing.
- Git has 15 seconds to answer, and all calls of one hook together have 40, less than the hook
  itself, so that silence is reported too. What was left out after that is a coverage gap,
  and the summary the user reads names it.
- Shells differ in comments, globs and splitting. Text they read differently needs approval; the
  classifier does not guess which shell runs it. Variables are on a list of harmless ones.
- The files are compared with the map once per `finish`; the result is handed on.
- Line endings are not content. Git on Windows checks the same text out with CRLF, so hashes, the
  twin comparison and `doctor` ignore the difference. Binary files are compared byte by byte.

### 2026-12-28: See more of the code, and keep the map local

- The generated map is ignored by git and no longer stale after a commit: only file contents
  and the profile count. A committed map was out of date the moment it was committed. A fresh
  clone builds it at the first `finish` with changes.
- `.gitignore` decides what is not source, not folder names such as `build` or `coverage`.
- One import can link to several files: every platform variant, or a Python package and the
  module taken from it. Aliases are read from tsconfig and Babel files as text; the
  configuration is never executed.
- A new source file without a feature is a warning while it is new. Older ones are only listed
  by `doctor`, because the same list at every edit would be ignored.
- `twin_project` compares two repositories without a list of shared files: a file is shared
  when the twin still has what this project had before the change. It accepts only a folder
  next to the project, reads it and never writes there, and is off until a person sets it.
- Refreshing a map runs the code that builds it.

### 2026-12-28: Setup and output for people

- Every error-level issue is about the profile, which belongs to the person. `finish`
  answers `retry` only when this task changed the profile; an error that was there before is
  a `report`. Agents used to be sent back to edit a file they had not touched.
- `uninstall --project` cleans one application and leaves the agents' skill in place; `--all`
  asks for both. It also deletes the map and the per-turn records, because the ignore rules
  that kept them out of commits are removed with it, and the watcher's findings of that
  application only.
- Bootstrap writes a `TODO` line instead of generic rules, and `doctor` counts the files
  without a rule. Generic sentences looked like protection and protected nothing.
- A terminal gets readable text, everything else JSON. The text is made from the JSON result
  in its own module, so both say the same.
- A changed file outside every feature is reported only when it is source code.
- `bootstrap` and `upgrade` read and merge every file once before they write the first one.
- The `AGENTS.md` block and the skill point to `global_invariants` instead of one file name,
  because a profile can list several shared rule files.
- The references describe what the code does. Goals live in "Not implemented yet" above.
