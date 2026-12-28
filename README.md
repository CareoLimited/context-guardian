# Context Guardian

[![tests](https://github.com/CareoLimited/context-guardian/actions/workflows/test.yml/badge.svg)](https://github.com/CareoLimited/context-guardian/actions/workflows/test.yml)
[![PyPI](https://img.shields.io/pypi/v/context-guardian-cli)](https://pypi.org/project/context-guardian-cli/)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](https://pypi.org/project/context-guardian-cli/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](https://github.com/CareoLimited/context-guardian/blob/main/LICENSE)

An open-source tool from [Careo Limited](https://careolimited.com), London ·
[Project page](https://careolimited.com/projects/context-guardian.html) ·
PyPI: [`context-guardian-cli`](https://pypi.org/project/context-guardian-cli/)

Keeps coding agents inside your application's map.

<p align="center">
  <img src="https://raw.githubusercontent.com/CareoLimited/context-guardian/main/docs/images/overview.svg" width="880" alt="An agent edits src/checkout/pay.ts; Context Guardian finds that src/profile/settings.ts imports it and tells the agent which notes to read and which commands are safe to run.">
</p>

Before an agent edits, Context Guardian tells it which features, invariants, and checks a
task touches. When the agent finishes, it compares what changed against that map and
reports what the agent missed: a feature that uses the code it changed, an import left
without its file, a platform twin it did not update, a business rule that was edited or
deleted along the way.

It works with Claude Code, Gemini CLI, Codex, Cursor, GitHub Copilot, and other agents
that read skills or `AGENTS.md`, and from a plain terminal with no agent at all. The
engine is local, deterministic Python: no model calls, no network, no model tokens. Only
its short reports reach the agent.

Context Guardian does not manage, compress or summarise an agent's context window. It
maps an application's features, invariants and validation commands, and checks every
change against that map.

> **Status: alpha.** Built for and used on React Native / Expo mobile applications.
> Imports (also `@/` paths declared in `tsconfig.json` or Babel) and calls are resolved for
> TypeScript, JavaScript, and Python; Swift, Kotlin,
> Dart, Go, and other languages get lighter, pattern-based symbol extraction. Expect
> rough edges, and keep your tests: Context Guardian selects context and checks, it does
> not prove behaviour.

## Quick start

You need [uv](https://docs.astral.sh/uv/) and git. uv fetches a suitable Python (3.11+)
if you do not have one.

```bash
# 1. The command (once per machine)
uv tool install context-guardian-cli
#    or straight from GitHub:
#    uv tool install git+https://github.com/CareoLimited/context-guardian

# 2. Let your agents find the skill (optional; shows a plan and asks first)
context-guardian install

# 3. Onboard an application (once per repository)
cd path/to/your-app
context-guardian bootstrap --project .

# 4. Check everything
context-guardian doctor
```

`bootstrap` detects your stack and feature folders, writes `.app-context/`, builds the
map, and adds the integration files listed below. It ends with how much of your source
belongs to a feature ("87 of 124 source files"). Review `.app-context/profile.json`, add
triggers for what is missing, and commit the new files; git ignores the map. To see them first, add
`--dry-run`; to write only what one agent needs, add `--agent claude-code` (or `gemini-cli`,
`codex`, ...).

**Then write your rules.** `bootstrap` cannot know what must never break in your
application, so `.app-context/invariants/product.md` and the notes in
`.app-context/features/` start empty. One or two sentences in each are enough. A good rule
can be broken by a change and checked by a reader:

```markdown
# Checkout

- A purchase is charged once, even when the payment screen is opened twice.
- Prices come from the store, never from a constant in the code.
```

"Keep the code clean" is not one. `context-guardian doctor` lists the files that are still
empty.

If the iOS and Android applications are two repositories that share files, set
`"twin_project": "../android"` in one profile and `"../ios"` in the other: a shared file that
is changed on one side only is then reported.

**Start the agent in the application's folder.** Agents read hooks only from the folder
they are started in, not from folders below it. If you work from a folder that holds
several applications, such as the iOS and Android repositories of one product, onboard
each of them and then add the hooks there:

```bash
context-guardian bootstrap --workspace path/to/parent-folder
```

Your home folder is refused: hooks there would run in every project.

`context-guardian doctor` tells you when hooks are installed but have never started a task.

## What each agent gets

| Agent | Start and finish checks | How |
|---|---|---|
| Claude Code | Automatic | Hooks in `.claude/settings.json` |
| Gemini CLI | Automatic | Hooks in `.gemini/settings.json` |
| Codex, Cursor, GitHub Copilot, others | Agent runs them | Instructions in `AGENTS.md`, plus the skill |
| No agent | You run them | `context-guardian begin` / `finish`, `inspect`, `doctor` |

Every hook is one line that is identical on every machine, for example
`context-guardian hook --runtime claude-code --event Stop`. Each teammate installs the
command once; on a machine without it the hook prints a warning and the agent carries on
unchecked. It never blocks anyone.

## What a check looks like

An agent changes `src/checkout/pay.ts`. `src/profile/settings.ts` imports it, so at the
end of the turn Claude Code gets a short note, without being blocked:

```text
Context Guardian: features you did not edit use the code you changed.
- profile: src/profile/settings.ts uses src/checkout/pay.ts (note: .app-context/features/profile.md)
This is information, not an error. If you have not considered them yet, check that they ...
```

Each pair of affected feature and changed file is mentioned once per session. Claude Code
answers the note with one short extra pass, so expect that pass on many turns that change
code other features use.

Gemini CLI has no such channel at the end of a turn: it shows you the note and gives it to
the agent with your next prompt. Agents that run `finish` themselves find the same in its
answer:

```json
{
  "decision": "allow",
  "changed_files": ["src/checkout/pay.ts"],
  "selected_features": [
    { "id": "checkout", "matched_by": ["trigger", "impact"], "impact_hop": 1 },
    { "id": "profile",  "matched_by": ["impact"],            "impact_hop": 2,
      "used_by": [{ "file": "src/profile/settings.ts", "changed": "src/checkout/pay.ts" }] }
  ],
  "untouched_features": ["profile"],
  "read": [".app-context/features/checkout.md", ".app-context/features/profile.md",
           ".app-context/invariants/product.md"],
  "validation_plan": [{ "command": "npm run typecheck", "safety": { "tier": "safe" } }]
}
```

(Shortened.) The changed features and the three nearest affected ones are selected; any
others are listed by name. If the task itself broke the profile or added a disallowed command to
it, the agent is sent back to correct that, at most twice. Everything else is handed to you:
the agent explains it and asks before changing anything. Changed source code that belongs to
no feature is such a warning; a README or a settings file is not.

In a terminal the same commands print short text instead:

```text
$ context-guardian inspect
Changed files
  src/checkout/pay.ts

Features
  checkout: changed
  profile: not changed, but src/profile/settings.ts uses src/checkout/pay.ts

Read
  .app-context/features/checkout.md
  .app-context/features/profile.md
  .app-context/invariants/product.md

Checks
  npm run typecheck  [safe]
```

## Your application's `.app-context/`

```text
.app-context/
  profile.json         features, path triggers, invariants, validation commands   (commit)
  features/*.md        what each feature is and must keep doing                   (commit)
  invariants/*.md      rules that apply to every change                           (commit)
  generated/           the code-derived map, built and refreshed automatically    (ignored)
  runs/ watcher.json   per-turn state                                             (ignored)
```

Curated files are yours; Context Guardian never rewrites them, and tells you when an agent
edits the profile or a rule, or deletes any of them. The map is regenerated from the code.

## Safety

- **Commands.** Validation commands are classified as `safe`, `requires-approval`, or
  `disallowed`, segment by segment, the way a shell would run them. Of the profile's
  validation commands, agents run only the `safe` ones unasked; for any other command their
  own permission rules apply. Known publishing and pushing commands are always `disallowed`
  and cannot be approved. This is a verdict for the agent: Context Guardian does not run or
  stop commands itself. A test or lint tool is `safe` only with options known to read, and
  `npx` only with `--no-install` or for a tool the project has installed. A package script
  with a check's name, such as `npm run lint`, is read together with the scripts it calls:
  a name like `lint:fix` or `test-and-deploy`, or a known command in it that writes,
  deletes, deploys or pushes, needs approval. Programs it starts (`node scripts/x.js`, a
  Makefile) are not read, so `safe` means "looks like a check", not "proven harmless".
  `context-guardian inspect-safety --command "<cmd>"` shows the verdict.
- **Trust stays with you.** A repository can *ask* to trust a project-specific check in
  `commands.trusted`; it takes effect only after you approve it on your machine with
  `context-guardian trust --project . --command "<cmd>"`. Approvals are stored in your
  user configuration, never in a repository.
- **Files stay in the project.** Every file Context Guardian writes or deletes in it is
  checked first; nothing follows a symlink out of the repository. Notes and rules that lead
  outside the project are never handed to an agent. Approvals and the findings of `watch` are
  kept in your user configuration.
- **No network, no telemetry.** The engine reads your repository and runs `git`.

## Commands

| Command | What it does |
|---|---|
| `bootstrap` / `upgrade` | Onboard an application; bring an older setup up to date |
| `bootstrap --workspace` | Hooks for a folder that holds several onboarded applications |
| `begin` / `finish` / `abort` | Start and check a task (hooks do this for you) |
| `preflight-intent --intent "<task>"` | Which features and notes a task description points to |
| `inspect` | Context for the current diff |
| `query-map` / `impact-map` | Bounded neighbourhoods of the code map |
| `check-twins` | iOS / Android counterparts changed together, or intentionally not; with `twin_project` in the profile also across two repositories |
| `inspect-safety`, `trust` | Command risk tiers; your own approvals |
| `install` / `uninstall` / `doctor` | Agent setup on this machine; health check |

Run `context-guardian --help` for all commands, `context-guardian <command> --help` for the
options of one and `context-guardian --version` for the version. Without `--project` a
command is about the application the current folder belongs to. Output is readable text in a
terminal and compact JSON otherwise; `--text` and `--json` choose. `install`, `uninstall`,
and `doctor` always print text unless `--json` is given.

## Uninstall

```bash
context-guardian uninstall --project path/to/your-app        # one application: hooks, blocks, map, per-turn state
context-guardian uninstall --project path/to/parent-folder   # the hooks `bootstrap --workspace` added
context-guardian uninstall                                   # the skill, from every agent on this machine
uv tool uninstall context-guardian-cli                       # the command
```

With `--project` the agents keep the skill for your other applications (`--all` removes it
too), and the profile, rules and notes in `.app-context/` stay. Every `uninstall` shows
its plan and asks first; `--dry-run` only shows it.

## Development

```bash
git clone https://github.com/CareoLimited/context-guardian
cd context-guardian
python3 -m unittest discover -s tests
```

The design and its decision log are in
[docs/DESIGN.md](https://github.com/CareoLimited/context-guardian/blob/main/docs/DESIGN.md).
Read it before changing shared architecture, schemas, workflow or safety rules, and add a
dated entry there in the same change. Run the tests after changing scripts or the profile
contract. The engine uses only the Python standard library; please keep it that way.

## License

[MIT](https://github.com/CareoLimited/context-guardian/blob/main/LICENSE) © 2026 [Careo Limited](https://careolimited.com)
