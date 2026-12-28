# Setting Up and Upgrading an Application

Read this reference when setting up an application, upgrading an older setup, or repairing
one. What `install` does on the machine is in `agent-portability.md`.

## Commands

```text
context-guardian bootstrap --project <application-root> [--dry-run] [--agent <name>] [--no-hooks]
```

It detects supported stacks and feature directories, creates the application profile
and documentation skeletons when absent, merges current Claude Code and Gemini CLI project
hook schemas, installs the Codex `AGENTS.md` lifecycle fallback and a managed `.gitignore`
block, and builds the initial map last so the first task does not start with a stale map.
Re-running it updates only Context Guardian-managed hook handlers and blocks while
preserving unrelated settings. With an existing profile it changes neither the profile nor
the feature docs.

`--dry-run` lists the files it would write and writes none. `--agent` (repeatable) limits the
integration files: `claude-code` and `gemini-cli` get their hooks, any other agent the
`AGENTS.md` block. `--no-hooks` leaves out both.

The rule file and the feature notes it creates hold one `TODO (Context Guardian):` line each.
A person replaces it with the rules that no change may break; until then `bootstrap` and
`doctor` name the file as empty. Ask the user for these rules, do not invent them.

Bootstrap proposes only validation commands that can run: package.json scripts that are
defined (using the lockfile's package manager), pytest only when a test suite exists, ruff
only when configured, `flutter` or `dart` `analyze` and `test` for a `pubspec.yaml`.
Anything it cannot infer (for example an Xcode scheme) is returned in `notes` for a human
to add.

Features are proposed from the folders that hold source code: subfolders of `src`, `lib`,
`app`, `packages`, `internal`, `cmd` and similar containers and of the main folder of an
Xcode application, and any other root folder with source (`components/` in an Expo
project). The Gradle or Maven module with most of the code is split into the folders where
its packages diverge (`com/example/shop/pay`, `.../profile`); other modules are one feature
each. Without such folders one `core` feature covers the languages found. `coverage`
reports how many source files belong to a feature and lists up to ten that do not; tests,
tooling and assets are not counted.

A folder that holds several onboarded applications gets the hooks with:

```text
context-guardian bootstrap --workspace <parent-folder> [--dry-run] [--agent <name>]
```

It searches three levels deep, writes `.claude/settings.json`, `.gemini/settings.json` and
`.context-guardian-workspace.json`, and is repeated after an application is added.
The home folder and the folders above it are refused, here and as an application: `~/.claude/settings.json` applies to every project.
`doctor` checks a workspace too, and reports hooks that never started a task.
`context-guardian uninstall --project <parent-folder>` removes the three files again.

Projects onboarded by an older version are migrated with:

```text
context-guardian upgrade --project <application-root> [--dry-run]
```

`upgrade` refreshes managed hook handlers (only in runtimes already installed), the
`AGENTS.md` block (only if present), the `.gitignore` block, and the generated map. It
never edits curated files; it reports profile commands that call missing scripts, commands
that are not `safe`, referenced docs that do not exist, links to this skill inside the
project that lead nowhere, and a map or run state tracked by Git.
`--dry-run` reports the same plan without writing. A second run is a no-op.

## What It Never Does

- It never edits an existing profile, rule or feature note.
- It never replaces a settings file as a whole: only Context Guardian's own handlers and
  blocks change. A file it cannot read or merge (not UTF-8, not plain JSON, a damaged block)
  stops the command before anything is written, with the file and the reason.
- It never runs the validation commands it proposes.
- It never writes outside the project, also not through a symlink.
- Run records hold paths, content hashes, times and the runtime's session and turn ids.
  Prompts and file contents are not stored.

There is no lock against two setups at the same time and no rollback of a setup that was
interrupted; running the command again completes it.
