---
name: context-guardian
description: Maintain mapped applications using repository-specific architecture, feature-impact, invariant, platform-parity, and validation context. Use when diagnosing, changing, reviewing, or validating an application that contains `.app-context/profile.json`, or when asked to onboard, set up, or upgrade Context Guardian for a repository.
---

# Context Guardian

Context Guardian keeps a per-application map of features, invariants, and validation
commands under `.app-context/`, gives the agent only the slice relevant to the current
task, and checks the task's changes when the agent finishes. Scripts are deterministic
Python (standard library only) and cost no model tokens.

Every command below is the `context-guardian` command. If it is not installed, ask the
user before installing it with `uv tool install context-guardian-cli`. Hooks installed
into applications call it by name, so it must be installed on every machine that works
on an onboarded application. (From a source checkout without the command,
`python3 scripts/context_guard.py <command>` next to this `SKILL.md` is equivalent.)

`context-guardian doctor` shows what is installed and what to run to fix the rest.
`context-guardian install` makes this skill available to the other agents on the
machine; it asks first, so run it only when the user wants that, with `--yes` once
they have agreed (see `references/agent-portability.md`).

## 1. One-time setup per application

Not onboarded yet (no `.app-context/profile.json`):

```bash
context-guardian bootstrap --project <repository-root>
```

This detects stacks and feature directories, writes the profile and skeleton docs,
adds Claude Code and Gemini CLI hooks plus an `AGENTS.md` block for other agents, adds a
`.gitignore` block for the map and run state, and builds the map. It only proposes validation
commands that exist (for example package.json scripts); review the `notes` it returns.
`coverage` says how many source files belong to a feature: propose triggers for the files
it lists as missing. The rule file and the feature notes start empty (a `TODO` line): ask the
user which rules no change may break and write those, never invent them. `--dry-run` shows
the files first; `--agent claude-code` (repeatable) writes only what that agent needs.

Hooks run only when the agent is started in the application's own folder. For sessions in
a parent folder that holds several onboarded applications:
`context-guardian bootstrap --workspace <parent-folder>`.

Onboarded with an older Context Guardian version:

```bash
context-guardian upgrade --project <repository-root> --dry-run
context-guardian upgrade --project <repository-root>
```

`upgrade` changes only managed material (hooks, the `AGENTS.md` block, the `.gitignore`
block, the generated map) and only for integrations that were already installed. Hooks
from older versions that ran a script by absolute path are replaced with
`context-guardian hook`. It never edits the profile, invariants, or feature docs;
problems there are listed under `findings` for the user to decide on.

## 2. Every task

For tasks that change application code (skip for text, comment or docs-only edits).
With hooks installed (Claude Code, Gemini CLI) steps 1 and 4 run automatically.
If the command is missing, tell the user and continue without it.

1. `context-guardian begin --project <path>` and keep the `run_id`. A folder inside the
   application works too; `project` in the answer is the application it found.
2. Before editing, read the files listed under `global_invariants` in
   `.app-context/profile.json` and the feature note that covers the files you will change
   (`triggers` in the same file maps files to notes).
3. While editing: identify the affected feature, shared contracts, platform twins,
   and migrations. Preserve curated invariants; if the request conflicts with one,
   say so instead of weakening it. Editing the profile or a rule, or deleting any curated
   file, is reported to the user at the end. Source files and test results are ground truth;
   the map is a navigation aid.
4. Before the final response: `context-guardian finish --project <path> --run <run_id>`.
   It refreshes the generated map itself.
   - `allow`: no issue, but not yet "nothing affected". If `untouched_features` lists
     features, they use the code you changed: open the files in their `used_by` (and their
     note) if you have not considered them, then finish. With hooks this arrives once as a
     short note; it is information, not an error.
   - `retry`: this task broke `.app-context/profile.json` or added a disallowed command to
     it. Correct that change and run `finish` again.
   - `report` with `user_action_required`: describe the findings to the user in plain
     language and ask before changing anything, the profile included. Never repair a
     reported issue unasked, and never present an unresolved result as clean.
   - `error`: git could not tell what changed, so nothing was checked. Tell the user that,
     and why, in one sentence.
5. Run the profile's quick or full validation commands in proportion to the change risk.
   Of these commands, run only the `safe` ones without asking (see
   `inspect-safety --project`, which also reads package.json scripts); for anything else
   follow the session's own permission rules. Never run `context-guardian trust` yourself:
   approving a command is the user's decision.

Keep reports short. Do not load unrelated feature maps, generated inventories, or
historical notes.

## 3. Optional tools

- `inspect --project <path>`: context for an existing diff.
- `query-map` / `impact-map --depth N`: bounded map neighbourhoods.
- `check-twins --project <path>`: cross-platform twin synchronization.
- `inspect-safety --command "<cmd>"` or `--project <path>`: command risk tier.
- `watch --project <path>`: optional background watcher (a long-running process the
  user starts in their own terminal). Findings are delivered once, at the start of
  the next turn. `scan`, `watch-status`, and `findings --peek` inspect it.
- `uninstall --project <path>`: removes the hooks, managed blocks, map and per-turn state of one
  application, or of a folder set up with `--workspace`; profile, rules and notes stay.
  `uninstall` without `--project` removes the skill from every agent. Only when the user
  asks for it.

References, read only when needed:

- [references/profile-schema.md](references/profile-schema.md): creating or changing `.app-context/profile.json`.
- [references/application-map.md](references/application-map.md): generating, refreshing, or querying the map.
- [references/lifecycle-integration.md](references/lifecycle-integration.md): per-task hooks and their output.
- [references/bootstrap-installation.md](references/bootstrap-installation.md): bootstrap and upgrade behaviour.
- [references/agent-portability.md](references/agent-portability.md): installing for another agent runtime.
