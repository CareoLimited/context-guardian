# Code-Derived Application Map

Read this reference when generating, refreshing, querying, or reviewing an application's
map. It describes what the map holds and what it does not.

## Core Rule

Git answers what changed; the map answers what the code is, how it is connected, and what
else a change can reach. It covers every file of the repository, not only the changed ones:

```text
changed code -> files and symbols that use it -> features, rules and checks
```

## What the Map Holds

- **Files:** path, language, size, content hash (line endings do not count), and a role
  guessed from the path (`source`, `test`, `tooling`, `asset`, `configuration`, `other`).
- **Symbols:** functions, classes, types and similar declarations with their line. Python
  is read with its own parser, other languages with patterns. Tests, tooling, assets and
  files over 2 MB are listed as files but not read for symbols.
- **Links:** `contains` (file to symbol), `imports`, `calls`, and `feature-owns` (a profile
  trigger that matches a file). Imports and calls are followed for TypeScript, JavaScript
  and Python only.
- **Coverage gaps:** what could not be read or resolved, for example
  `unresolved-local-import`, `ambiguous-call-targets` or `non-utf8-source`.

Every node and link names the `analyzer` that found it and a `confidence`: `exact` (read
from the file), `inferred` (a pattern or an unproven link) or `curated` (from the profile).

Product rules, intentional platform differences and lessons from past bugs are not in the
map. They are the curated files next to it, which a refresh never touches.

## Map Freshness & Stale Detection

The application map tracks repository-wide SHA-256 source digests, `git_commit` revisions,
and generator version (`context-guardian@1`). The freshness engine (`check_map_freshness`)
and `check-map` CLI command verify whether the persisted map matches the working tree:

```bash
context-guardian check-map --project <path> [--map <path>]
```

Freshness compares file contents and the profile. `git_commit` only records where the map
was made: a commit by itself does not make it stale. The map is local (`bootstrap` and
`upgrade` add `.app-context/generated/` to `.gitignore`); in a fresh clone the first
`finish` that has changes to check builds it, and reports imports of files the task deleted.

`inspect` reports freshness as `map_status` / `map_freshness`. A stale map is the normal
state of any working tree being edited, so it is recorded as a coverage gap (lower routing
confidence), never as a warning for the user. `finish` refreshes a stale generated map
before evaluating a task, unless the profile sets `"map": {"auto_refresh": false}`; only a
refresh that fails becomes a `map-refresh-failed` warning.

## Map Refresh

`refresh-map` brings the persisted map up to date with the working tree. The current
implementation re-reads every repository file and rebuilds nodes and edges (it is correct
but not yet incremental); reusing unchanged nodes is future work. On very large
repositories, measure it before relying on automatic refresh in `finish`:

```bash
context-guardian refresh-map --project <path> [--map <path>] [--path <file> ...]
```

1. Re-indexes the repository, including changed, added, and deleted source files;
2. Drops obsolete nodes and stale import/call edges;
3. Re-resolves import targets and call graph connections over the updated graph;
4. Refreshes feature ownership mappings and recalculates repository-wide SHA-256 digest;
5. Re-attaches updated summary statistics and Git commit revision.

## Python AST Semantic Analyzer

For Python source files (`.py`), the map generator uses Python's built-in `ast` module
(`analyzer: "python-ast@1"`) to extract:

- `ClassDef`: class name, line numbers, inheritance `bases`, decorators;
- `FunctionDef` and `AsyncFunctionDef`: function name, line numbers, decorators;
- `Import` and `ImportFrom`: exact module specifiers, relative level (`.`), alias `bindings`;
- Gracefully falls back to regex-based extraction if syntax errors occur.

## Query and Impact

The complete map stays outside model context. `query-map` returns what one file or symbol
is directly linked to; `impact-map` follows the links further. Both answer with bounded
lists, full counts and truncation flags.

In `impact-map`, `dependents` (the default) traverses reverse call/import relationships
toward callers/importers and connects symbols to containing files and files to owning
features. `dependencies` traverses toward callees/import targets and from feature/file
containers to their contents. `both` combines the directions. The caller may filter edge
kinds and choose depth 0 to 8.

Traversal is cycle-safe breadth-first search. Returned nodes carry shortest-hop and
bounded reason evidence. Internal visits stop at 5,000 nodes; agent-facing node and
edge lists each stop at 100 while preserving full visited/traversed counts and
truncation flags. An unmatched seed is a coverage gap. These mechanics constrain and
explain existing graph evidence; they cannot compensate for semantic edges the
extractors did not discover.

In `impact-map` the symbols of the queried files themselves come last in the node list and
do not count towards the 5,000-node limit, so a large file cannot hide who uses it.

`inspect` integrates directly with this impact traversal. When an application map is
present, Git-changed files automatically seed dependent impact traversal. The resulting
compact report unifies direct trigger matches with transitive graph-impacted features,
impacted files, impacted symbols, curated references, invariants, and validation
commands in a single bounded payload. Features are selected from the complete traversal;
limits apply only to the printed lists, which are ordered nearest first and carry full
counts and truncation flags. Notes and validation are selected for the changed features and
the three nearest others; the rest are named in `also_affected_features` (and curated
dependencies in `also_depends_on_features`). `used_by` shows which file of an affected
feature uses which changed file. If the map is missing, `inspect` falls back
gracefully to trigger-only routing.

## Storage

The map is one JSON file, `.app-context/generated/application-map-v1.json`, with paths
relative to the project.

Current v1 extraction includes generic repository inventory, regex-derived symbols
for an initial language set, lexical imports, conservative unique local-file import
resolution, named/aliased import bindings for JavaScript/TypeScript and Python, a
limited binding-aware lexical call graph, and profile-trigger feature ownership.

Which files count is git's decision: everything it does not ignore is listed, also a folder
called `build`, `dist`, `coverage` or `vendor`, except `node_modules`, `Pods` and
`DerivedData`. Such a folder at the root of the project is listed but not read for symbols.
Without git those names are skipped.

Import/call edges remain inferred rather than compiler-proven. The engine deliberately
does not guess project-global same-name links. Short import paths (`@/services/pay`) are
followed when `tsconfig.json`, `jsconfig.json` or a plain `alias`/`root` of Babel's
module-resolver declares them; `@/` and `~/` paths declared nowhere are reported as
`unresolved-local-import`. An import of `./Card` links to every platform file it can load
(`Card.ios.tsx`, `Card.android.tsx`), and `from src.pay import core` links to
`src/pay/core.py`. Aliases computed in code, package `exports`/`imports`, re-exports,
wildcard/namespace/default semantics, dynamic imports, overloads, method dispatch,
callbacks, reflection, generated registries, and runtime dependency injection remain
unresolved. The map holds no behavioral flows, contracts, stored data keys, or links from
tests to what they cover, and it knows no framework conventions. A feature the map does
not name can still be affected.
