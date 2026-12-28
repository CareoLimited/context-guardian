"""Machine-level setup for Context Guardian: `install`, `uninstall`, `doctor`.

`install` makes the skill discoverable by every agent found on this machine by
linking (or, where links are not allowed, copying) this package's skill
directory into each agent's user-level skills folder. It never edits an agent's
own settings files; per-project hooks stay with `bootstrap`.

`uninstall` removes only what `install` created. With `--project` it removes the
hooks, managed blocks and per-turn records of one application instead, and with
`--project ... --all` both.

`doctor` reports what works and what to run to fix the rest. It also covers
manual use without any agent.

These commands print readable text by default and JSON with `--json`.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any

try:
    from . import context_guard
except ImportError:  # run as a script from a clone, not as the installed package
    import context_guard

SKILL_NAME = "context-guardian"
DIST_NAME = "context-guardian-cli"
COPY_MARKER = ".context-guardian-install.json"

# One row per skills location. Most agents now read the shared Agent Skills
# folder (`~/.agents/skills`); the others keep their own. `detect` lists the
# folders whose presence means the agent is used on this machine.
AGENTS: tuple[dict[str, Any], ...] = (
    {"id": "claude-code", "name": "Claude Code", "detect": (".claude",), "skills": ".claude/skills"},
    {"id": "gemini-cli", "name": "Gemini CLI", "detect": (".gemini",), "skills": ".gemini/skills"},
    {"id": "cursor", "name": "Cursor", "detect": (".cursor",), "skills": ".cursor/skills"},
    {"id": "github-copilot", "name": "GitHub Copilot", "detect": (".copilot",), "skills": ".copilot/skills"},
    {
        "id": "agents",
        "name": "Shared Agent Skills folder (Codex, Cline, OpenCode, Zed, Warp, Amp, ...)",
        "detect": (".agents", ".codex", ".config/opencode"),
        "skills": ".agents/skills",
    },
)
AGENT_IDS = tuple(agent["id"] for agent in AGENTS)


class InstallError(RuntimeError):
    pass


def package_version() -> str:
    try:
        from importlib.metadata import PackageNotFoundError, version
    except ImportError:  # pragma: no cover - Python < 3.8
        return "source"
    try:
        return version(DIST_NAME)
    except PackageNotFoundError:
        return "source"


# ---------------------------------------------------------------------------
# Skill entries in agent folders


def _read_marker(directory: Path) -> dict[str, Any] | None:
    try:
        data = json.loads((directory / COPY_MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("managed_by") == SKILL_NAME else None


def _is_installed_package_dir(path: Path) -> bool:
    """A `context_guardian` directory that an installed `context-guardian-cli` owns."""
    parts = path.parts
    return (
        bool(parts)
        and parts[-1] == "context_guardian"
        and any(part in ("site-packages", "dist-packages") for part in parts)
    )


def _is_skill_source(path: Path) -> bool:
    """This skill in another clone of the repository."""
    return (path / "SKILL.md").is_file() and (path / "scripts" / "context_guard.py").is_file()


def _same_directory(a: Path, b: Path) -> bool:
    try:
        return a == b.resolve() or os.path.samefile(a, b)
    except OSError:
        return False


def inspect_entry(entry: Path, package_root: Path) -> dict[str, Any]:
    """Classify `<agent skills>/context-guardian`.

    states: missing, current (points at this package), stale (a link to another
    or older copy of Context Guardian, or to a folder that no longer exists; it
    can be replaced safely), conflict (something this tool did not create; never
    touched).
    """
    if entry.is_symlink():
        # Resolve the entry itself: on Windows os.readlink returns a `\\?\`
        # path that never compares equal to an ordinary resolved path.
        try:
            resolved = entry.resolve()
        except OSError:
            raw = Path(os.readlink(entry))
            resolved = raw if raw.is_absolute() else (entry.parent / raw)
        if _same_directory(resolved, package_root):
            return {"state": "current", "kind": "link", "target": str(resolved)}
        if _is_installed_package_dir(resolved) or _is_skill_source(resolved) or not entry.exists():
            return {"state": "stale", "kind": "link", "target": str(resolved)}
        return {"state": "conflict", "kind": "link", "target": str(resolved)}
    if entry.is_dir():
        marker = _read_marker(entry)
        if marker is None:
            return {"state": "conflict", "kind": "directory"}
        if marker.get("version") == package_version() and marker.get("source") == str(package_root.resolve()):
            return {"state": "current", "kind": "copy"}
        return {"state": "stale", "kind": "copy"}
    if entry.exists():
        return {"state": "conflict", "kind": "file"}
    return {"state": "missing"}


def _remove_entry(entry: Path, kind: str) -> None:
    if kind == "link":
        entry.unlink()
    elif kind == "copy":
        shutil.rmtree(entry)
    else:  # pragma: no cover - guarded by callers
        raise InstallError(f"refusing to remove unmanaged {entry}")


def _create_entry(entry: Path, package_root: Path) -> str:
    entry.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(package_root.resolve(), entry, target_is_directory=True)
        return "link"
    except (OSError, NotImplementedError):
        # Windows without Developer Mode cannot create symlinks.
        shutil.copytree(
            package_root, entry, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", COPY_MARKER)
        )
        marker = {"managed_by": SKILL_NAME, "version": package_version(), "source": str(package_root.resolve())}
        (entry / COPY_MARKER).write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")
        return "copy"


def agent_status(home: Path, package_root: Path) -> list[dict[str, Any]]:
    rows = []
    for agent in AGENTS:
        entry = home / agent["skills"] / SKILL_NAME
        rows.append({
            "agent": agent["id"],
            "name": agent["name"],
            "detected": any((home / folder).is_dir() for folder in agent["detect"]),
            "entry": str(entry),
            **inspect_entry(entry, package_root),
        })
    return rows


def _select(rows: list[dict[str, Any]], agents: list[str] | None) -> list[dict[str, Any]]:
    if agents:
        unknown = sorted(set(agents) - set(AGENT_IDS))
        if unknown:
            raise InstallError(f"unknown agent(s): {', '.join(unknown)}; choose from {', '.join(AGENT_IDS)}")
        return [row for row in rows if row["agent"] in agents]
    return [row for row in rows if row["detected"]]


def plan_install(home: Path, package_root: Path, agents: list[str] | None = None, force: bool = False) -> list[dict[str, Any]]:
    plan = []
    for row in _select(agent_status(home, package_root), agents):
        state = row["state"]
        if state == "missing":
            action = "create"
        elif state == "current":
            action = "none"
        elif state == "stale":
            action = "replace"
        elif force and row.get("kind") == "link":
            action = "replace"  # an unrelated link: removing it never deletes its target
        else:
            action = "skip"
        plan.append({**row, "action": action})
    return plan


def apply_install(plan: list[dict[str, Any]], package_root: Path) -> list[dict[str, Any]]:
    done = []
    for step in plan:
        entry = Path(step["entry"])
        result = dict(step)
        if step["action"] == "replace":
            _remove_entry(entry, step["kind"])
        if step["action"] in ("create", "replace"):
            result["installed_as"] = _create_entry(entry, package_root)
        done.append(result)
    return done


def plan_uninstall(home: Path, package_root: Path, agents: list[str] | None = None) -> list[dict[str, Any]]:
    rows = agent_status(home, package_root)
    if agents:
        rows = _select(rows, agents)
    plan = []
    for row in rows:
        if row["state"] in ("current", "stale"):
            plan.append({**row, "action": "remove"})
        elif row["state"] == "conflict":
            plan.append({**row, "action": "skip"})
    return plan


def apply_uninstall(plan: list[dict[str, Any]]) -> None:
    for step in plan:
        if step["action"] == "remove":
            _remove_entry(Path(step["entry"]), step["kind"])


# ---------------------------------------------------------------------------
# Project integration removal


def _strip_block(text: str, start: str, end: str, path: Path) -> str | None:
    around = context_guard.split_managed_block(text, start, end, path)
    if around is None:
        return None
    prefix, suffix = around
    joined = prefix.rstrip("\r\n")
    rest = suffix.lstrip("\r\n")
    ending = context_guard.line_ending(text)
    if joined and rest:
        return joined + ending * 2 + rest
    return (joined + ending if joined else "") + rest


RECORD_FILES = ("run-*.json", "session_*.json", "notes_session_*.json", ".*.tmp")


def _record_files(project: Path) -> list[Path]:
    """The generated map and the per-turn records: local, and nothing a person wrote."""
    runs = context_guard.project_write_path(project, context_guard.RUNS_RELATIVE_PATH)
    found = {path for pattern in RECORD_FILES for path in runs.glob(pattern)}
    # Findings were kept in the project up to 0.2.0; now see `findings_path`.
    found.update(project / name for name in (
        Path(".app-context/findings.json"), context_guard.WATCHER_RELATIVE_PATH, context_guard.MAP_RELATIVE_PATH))
    return sorted(path for path in found if path.is_file() and not path.is_symlink())


def plan_project_removal(project: Path) -> list[dict[str, Any]]:
    """What `uninstall --project` would change. The profile and notes are kept."""
    plan = []
    for relative in (Path(".claude/settings.json"), Path(".gemini/settings.json")):
        path = project / relative
        if not path.is_file():
            continue
        settings = context_guard._load_settings_object(path)
        hooks = settings.get("hooks")
        if not isinstance(hooks, dict):
            continue
        new_hooks: dict[str, Any] = {}
        removed = 0
        for event, groups in hooks.items():
            if not isinstance(groups, list):
                new_hooks[event] = groups
                continue
            kept_groups = []
            for group in groups:
                if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                    kept = [h for h in group["hooks"] if not context_guard._is_managed_handler(h)]
                    removed += len(group["hooks"]) - len(kept)
                    if kept:
                        kept_groups.append({**group, "hooks": kept})
                else:
                    kept_groups.append(group)
            if kept_groups:
                new_hooks[event] = kept_groups
        if not removed:
            continue
        new_settings = {k: v for k, v in settings.items() if k != "hooks"}
        if new_hooks:
            new_settings["hooks"] = new_hooks
        plan.append({
            "target": str(relative),
            "action": "delete-file" if not new_settings else "update",
            "removed_handlers": removed,
            "_content": new_settings,
        })
    if (project / context_guard.WORKSPACE_RELATIVE_PATH).is_file():
        plan.append({"target": str(context_guard.WORKSPACE_RELATIVE_PATH), "action": "delete-file"})
    for relative, start, end in (
        (Path("AGENTS.md"), context_guard.AGENTS_START, context_guard.AGENTS_END),
        (Path(".gitignore"), context_guard.GITIGNORE_START, context_guard.GITIGNORE_END),
    ):
        path = project / relative
        stripped = _strip_block(context_guard.read_shared_text(path) or "", start, end, path)
        if stripped is None:
            continue
        plan.append({
            "target": str(relative),
            "action": "delete-file" if not stripped.strip() else "update",
            "_content": stripped,
        })
    # The .gitignore block goes away too, so what it kept out of git would be committed.
    records = _record_files(project)
    if records:
        plan.append({
            "target": ".app-context", "action": "delete-records", "count": len(records), "_files": records,
        })
    findings = context_guard.findings_path(project)
    if findings.is_file():
        plan.append({"target": str(findings), "action": "delete-findings"})
    return plan


def apply_project_removal(project: Path, plan: list[dict[str, Any]]) -> None:
    for step in plan:
        if step["action"] == "delete-records":
            for record in step["_files"]:
                context_guard.project_write_path(project, record).unlink(missing_ok=True)
            for folder in (project / context_guard.RUNS_RELATIVE_PATH, (project / context_guard.MAP_RELATIVE_PATH).parent):
                if folder.is_dir() and not folder.is_symlink() and not any(folder.iterdir()):
                    folder.rmdir()
            continue
        if step["action"] == "delete-findings":  # this project's list, in the user's configuration
            Path(step["target"]).unlink(missing_ok=True)
            continue
        path = context_guard.project_write_path(project, Path(step["target"]))
        if step["action"] == "delete-file":
            path.unlink()
        elif isinstance(step["_content"], dict):
            context_guard._write_json_atomic(path, step["_content"])
        else:
            with path.open("w", encoding="utf-8", newline="") as target:  # line endings as they were read
                target.write(step["_content"])


# ---------------------------------------------------------------------------
# Doctor


def _check(status: str, label: str, detail: str = "", fix: str = "") -> dict[str, str]:
    return {"status": status, "check": label, "detail": detail, "fix": fix}


def _find_project(start: Path) -> Path | None:
    for directory in (start, *start.parents):
        if (directory / context_guard.PROFILE_RELATIVE_PATH).is_file():
            return directory
    return None


HOOK_RUNTIMES = (
    ("claude-code", "Claude Code hooks", ".claude/settings.json"),
    ("gemini-cli", "Gemini CLI hooks", ".gemini/settings.json"),
)


def _find_workspace(start: Path) -> Path | None:
    for directory in (start, *start.parents):
        if context_guard.workspace_projects(directory):
            return directory
    return None


def _runs_opened_by(project: Path, runtime: str) -> bool:
    """Whether the kept run records (two weeks) include one from this runtime's hook."""
    for path in (project / context_guard.RUNS_RELATIVE_PATH).glob("run-*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get("runtime") == runtime:
            return True
    return False


def _installed_check(label: str, runtime: str, projects: list[Path]) -> dict[str, str]:
    if any(_runs_opened_by(project, runtime) for project in projects):
        return _check("ok", label, "installed and running")
    return _check(
        "info", label, "installed, but no task was started by this hook in the last two weeks",
        "Start the agent in this folder: it does not read hooks of folders below the one it was started in. "
        f"To work from a parent folder: {context_guard.CLI_COMMAND} bootstrap --workspace <parent folder>",
    )


def _workspace_checks(workspace: Path) -> list[dict[str, str]]:
    projects = context_guard.workspace_projects(workspace)
    checks = []
    missing = [p for p in projects if not (p / context_guard.PROFILE_RELATIVE_PATH).is_file()]
    names = ", ".join(p.relative_to(workspace.resolve()).as_posix() for p in missing or projects)
    again = f"{context_guard.CLI_COMMAND} bootstrap --workspace {workspace}"
    if missing:
        checks.append(_check("warn", "Workspace", f"no application profile in {names}", again))
    else:
        checks.append(_check("ok", "Workspace", f"covers {names}"))
    for runtime, label, relative in HOOK_RUNTIMES:
        try:
            settings = context_guard._load_settings_object(workspace / relative)
        except context_guard.MapError as exc:
            checks.append(_check("fail", label, str(exc)))
            continue
        if context_guard._settings_has_managed_hooks(settings):
            checks.append(_installed_check(label, runtime, projects))
        else:
            checks.append(_check("warn", label, "not installed in this workspace", again))
    return checks


def _project_checks(project: Path) -> list[dict[str, str]]:
    checks = []
    if not (project / context_guard.PROFILE_RELATIVE_PATH).is_file():
        return [_check("fail", "Profile", f"{project} is not set up for Context Guardian",
                       context_guard.engine_command("bootstrap", project))]
    try:
        profile = context_guard.load_profile(project)
        checks.append(_check("ok", "Profile", str(project / context_guard.PROFILE_RELATIVE_PATH)))
        unwritten = context_guard.unwritten_rule_files(project, profile)
        if unwritten:
            checks.append(_check(
                "warn", "Rules", f"{len(unwritten)} file(s) hold no rule yet: {', '.join(unwritten[:5])}"
                + (f" and {len(unwritten) - 5} more" if len(unwritten) > 5 else ""),
                "Write one or two rules in each that no change may break; the README shows an example",
            ))
        else:
            checks.append(_check("ok", "Rules", "every rule file and feature note has content"))
    except context_guard.ProfileError as exc:
        checks.append(_check("fail", "Profile", str(exc), "Fix .app-context/profile.json"))

    for runtime, label, relative in HOOK_RUNTIMES:
        path = project / relative
        try:
            settings = context_guard._load_settings_object(path) if path.is_file() else {}
        except context_guard.MapError as exc:
            checks.append(_check("fail", label, str(exc)))
            continue
        hooks = settings.get("hooks")
        commands = [
            h.get("command", "")
            for groups in (hooks.values() if isinstance(hooks, dict) else ()) if isinstance(groups, list)
            for g in groups if isinstance(g, dict) and isinstance(g.get("hooks"), list)
            for h in g["hooks"] if context_guard._is_managed_handler(h)
        ]
        if not commands:
            checks.append(_check("info", label, "not installed in this project",
                                 f"{context_guard.CLI_COMMAND} bootstrap --project . (adds them)"))
        elif any(context_guard.LEGACY_CONNECTOR_SCRIPT_NAME in c for c in commands):
            checks.append(_check("warn", label, "older format that runs a script by absolute path",
                                 f"{context_guard.CLI_COMMAND} upgrade --project ."))
        else:
            checks.append(_installed_check(label, runtime, [project]))

    agents_md = project / "AGENTS.md"
    try:
        text = context_guard.read_shared_text(agents_md) or ""
        around = context_guard.split_managed_block(
            text, context_guard.AGENTS_START, context_guard.AGENTS_END, agents_md)
    except context_guard.MapError as exc:
        checks.append(_check("fail", "AGENTS.md instructions", str(exc)))
    else:
        if around is None:
            checks.append(_check("info", "AGENTS.md instructions", "not installed in this project"))
        elif context_guard.codex_instruction_block() not in text.replace("\r\n", "\n"):
            checks.append(_check("warn", "AGENTS.md instructions", "written by another version",
                                 f"{context_guard.CLI_COMMAND} upgrade --project ."))
        else:
            checks.append(_check("ok", "AGENTS.md instructions", "installed"))

    for link in context_guard.broken_skill_links(project):
        checks.append(_check("warn", "Skill link in this project",
                             f"{link.relative_to(project).as_posix()} leads to a folder that no longer exists",
                             "Delete this link"))

    map_file = project / context_guard.MAP_RELATIVE_PATH
    if not map_file.is_file():
        # Normal in a fresh clone, because the map is not in git.
        checks.append(
            _check("info", "Application map", "not built yet; the first finish with changes builds it")
            if context_guard._map_auto_refresh_enabled(project)
            else _check("warn", "Application map", "missing", f"{context_guard.CLI_COMMAND} build-map --project .")
        )
    else:
        try:
            freshness = context_guard.check_map_freshness(
                project, context_guard.load_application_map(project, context_guard.MAP_RELATIVE_PATH)
            )
            checks.append(_check("ok", "Application map",
                                 "up to date" if freshness.get("is_fresh") else "out of date; refreshed at the next finish"))
        except context_guard.MapError as exc:
            checks.append(_check("warn", "Application map", str(exc), f"{context_guard.CLI_COMMAND} build-map --project ."))
    return checks + _profile_reach_checks(project)


def _profile_reach_checks(project: Path) -> list[dict[str, str]]:
    """What the profile does not reach: notes elsewhere, files of no feature, a twin that is not there."""
    checks = []
    try:
        profile = context_guard.load_profile(project)
        outside = context_guard.split_by_location(project, context_guard.referenced_files(profile))[1]
        if outside:
            checks.append(_check(
                "warn", "Rules and notes",
                f"outside the project, so agents are not told to read them: {', '.join(outside)}",
                "Move the files into the project and correct the paths in .app-context/profile.json",
            ))
        files = context_guard.repository_files(project)[0]
    except (context_guard.ProfileError, context_guard.MapError):
        return checks  # reported above
    try:
        map_data = context_guard.load_application_map(project, context_guard.MAP_RELATIVE_PATH)
    except context_guard.MapError:
        map_data = None
    total = len(context_guard.source_files(files))
    found = context_guard.files_without_feature(files, profile, map_data)
    if found:
        checks.append(_check(
            "info", "Features",
            f"{len(found)} of {total} source files belong to no feature: "
            + context_guard.describe_files_without_feature(found),
            "Add them to `triggers` in .app-context/profile.json",
        ))
    elif total:
        checks.append(_check("ok", "Features", f"all {total} source files belong to a feature"))
    unused = context_guard.triggers_without_file(project, files, profile)
    if unused:
        listed = [f"{pattern} ({', '.join(features)})" for pattern, features in unused.items()]
        checks.append(_check(
            "info", "Triggers",
            f"{len(unused)} match no file: {', '.join(listed[:5])}"
            + (f" and {len(listed) - 5} more" if len(listed) > 5 else ""),
            "Correct or delete them in .app-context/profile.json, unless the files are still to come",
        ))
    twin = profile.get("twin_project")
    if twin and not (project.parent / Path(twin).name).is_dir():
        checks.append(_check("warn", "Twin project", f"{twin} is not there; files are not compared",
                             "Correct `twin_project` in .app-context/profile.json"))
    return checks


def run_doctor(home: Path, package_root: Path, project: Path | None) -> dict[str, Any]:
    checks = []
    version = sys.version_info
    if version >= (3, 11):
        checks.append(_check("ok", "Python", f"{version.major}.{version.minor}.{version.micro}"))
    else:
        checks.append(_check("warn", "Python", f"{version.major}.{version.minor}: supported versions are 3.11+",
                             "uv tool install --reinstall context-guardian-cli"))

    found = shutil.which(context_guard.CLI_COMMAND)
    if found:
        checks.append(_check("ok", "Command on PATH", found))
    else:
        checks.append(_check("fail", "Command on PATH",
                             "agents and hooks cannot find `context-guardian`; their checks are skipped",
                             "uv tool install context-guardian-cli, then uv tool update-shell and open a new terminal"))

    detected_any = False
    for row in agent_status(home, package_root):
        if not row["detected"] and row["state"] == "missing":
            continue
        detected_any = True
        label = f"{row['name']} skill"
        state = row["state"]
        if state == "current":
            checks.append(_check("ok", label, row["entry"]))
        elif state == "missing":
            checks.append(_check("warn", label, "not installed",
                                 f"{context_guard.CLI_COMMAND} install --agent {row['agent']}"))
        elif state == "stale":
            target = row.get("target", row["entry"])
            checks.append(_check("warn", label, f"points at another copy of Context Guardian ({target})",
                                 f"{context_guard.CLI_COMMAND} install --agent {row['agent']}"))
        else:
            target = row.get("target", row["entry"])
            checks.append(_check("warn", label, f"{row['entry']} exists but was not created by this tool ({target})",
                                 "Remove it yourself, or for a link run install with --force"))
    try:
        hidden = context_guard.protected_name_parts()
        if hidden:
            checks.append(_check("info", "Hidden files", "files and folders whose name contains "
                                 f"{', '.join(hidden)} are never scanned ({context_guard.PROTECTED_PARTS_VARIABLE})"))
    except context_guard.MapError as exc:
        checks.append(_check("fail", "Hidden files", str(exc)))
    if not detected_any:
        checks.append(_check("info", "Agents", "none detected; manual use needs only the command"))

    if project is not None and context_guard.workspace_projects(project):
        checks.extend(_workspace_checks(project))
    elif project is not None:
        checks.extend(_project_checks(project))

    worst = "fail" if any(c["status"] == "fail" for c in checks) else (
        "warn" if any(c["status"] == "warn" for c in checks) else "ok")
    return {"status": worst, "version": package_version(), "package": str(package_root),
            "project": str(project) if project else None, "checks": checks}


# ---------------------------------------------------------------------------
# CLI


def _public(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in step.items() if not k.startswith("_")} for step in steps]


def _confirm(args: argparse.Namespace, out: list[str]) -> bool:
    if args.yes:
        return True
    # Both ends must be a terminal: Windows reports the NUL device as a tty.
    if args.json or not (sys.stdin.isatty() and sys.stdout.isatty()):
        out.append("Nothing changed. Re-run with --yes to apply, or --dry-run to only preview.")
        return False
    print("\n".join(out))
    out.clear()
    try:
        answer = input("Proceed? [y/N] ")
    except EOFError:
        answer = ""
    if answer.strip().lower() not in ("y", "yes"):
        out.append("Cancelled. Nothing changed.")
        return False
    return True


INSTALL_WORDS = {
    "create": "install",
    "replace": "replace older installation",
    "none": "already installed",
    "skip": "skip: existing entry was not created by this tool",
}


def _cmd_install(args: argparse.Namespace, home: Path, package_root: Path) -> tuple[int, dict[str, Any], list[str]]:
    plan = plan_install(home, package_root, args.agent, args.force)
    out = ["Context Guardian install", f"  package: {package_root}", ""]
    if not plan:
        out.append("No agents detected. Use --agent to choose one: " + ", ".join(AGENT_IDS))
        out.append("Manual use needs nothing more than the `context-guardian` command.")
        return 0, {"status": "nothing-to-do", "plan": []}, out
    for step in plan:
        out.append(f"  {step['name']}: {INSTALL_WORDS[step['action']]}")
        out.append(f"      {step['entry']}")
    changes = [s for s in plan if s["action"] in ("create", "replace")]
    if not changes:
        out.append("\nNothing to change.")
        return 0, {"status": "ok", "plan": plan}, out
    if args.dry_run:
        out.append("\nDry run: nothing changed.")
        return 0, {"status": "dry-run", "plan": plan}, out
    if not _confirm(args, out):
        return 1, {"status": "not-confirmed", "plan": plan}, out
    done = apply_install(plan, package_root)
    out.append("\nDone. Start a new agent session so it picks up the skill.")
    out.append("Next, in an application: context-guardian bootstrap --project .")
    return 0, {"status": "ok", "result": done}, out


def _cmd_uninstall(args: argparse.Namespace, home: Path, package_root: Path) -> tuple[int, dict[str, Any], list[str]]:
    out = ["Context Guardian uninstall", ""]
    # One application is not a reason to take the skill away from all the others.
    with_agents = args.project is None or args.all or (bool(args.agent) and not args.project_only)
    agent_plan = plan_uninstall(home, package_root, args.agent) if with_agents else []
    project_plan: list[dict[str, Any]] = []
    project = args.project.expanduser().resolve() if args.project else None
    if project is not None:
        if not project.is_dir():
            raise InstallError(f"there is no folder {project}; check the path given with --project")
        project_plan = plan_project_removal(project)
    for step in agent_plan:
        word = "remove" if step["action"] == "remove" else "skip: not created by this tool"
        out.append(f"  {step['name']}: {word}")
        out.append(f"      {step['entry']}")
    for step in project_plan:
        word = {
            "delete-file": "delete (only Context Guardian content)",
            "delete-records": f"delete the generated map and per-turn records ({step.get('count')} file(s))",
            "delete-findings": "delete (what the background scan found in this application)",
        }.get(step["action"], "remove Context Guardian entries")
        out.append(f"  {project / step['target']}: {word}")
    if project is not None and (project / ".app-context").is_dir():
        out.append(f"  {project / '.app-context'}: profile and notes are kept; delete the folder yourself if unwanted")
    changes = [s for s in agent_plan if s["action"] == "remove"] + project_plan
    payload = {"agents": agent_plan, "project": _public(project_plan)}
    if not changes:
        out.append("\nNothing to remove.")
        return 0, {"status": "nothing-to-do", **payload}, out
    if args.dry_run:
        out.append("\nDry run: nothing changed.")
        return 0, {"status": "dry-run", **payload}, out
    if not _confirm(args, out):
        return 1, {"status": "not-confirmed", **payload}, out
    apply_uninstall(agent_plan)
    if project is not None:
        apply_project_removal(project, project_plan)
    if not with_agents:
        out.append("\nDone. The agents keep the skill for other applications; with --all it is removed too.")
    else:
        out.append("\nDone. The command itself stays installed: uv tool uninstall context-guardian-cli")
    return 0, {"status": "ok", **payload}, out


def _cmd_doctor(args: argparse.Namespace, home: Path, package_root: Path) -> tuple[int, dict[str, Any], list[str]]:
    here = Path.cwd().resolve()
    project = args.project.expanduser().resolve() if args.project else _find_project(here) or _find_workspace(here)
    report = run_doctor(home, package_root, project)
    out = [f"Context Guardian doctor (version {report['version']})", ""]
    for check in report["checks"]:
        line = f"  [{check['status']}] {check['check']}"
        if check["detail"]:
            line += f": {check['detail']}"
        out.append(line)
        if check["fix"] and check["status"] != "ok":
            out.append(f"         fix: {check['fix']}")
    if project is None:
        out.append("\n  (No onboarded project here. Pass --project to check one.)")
    return (1 if report["status"] == "fail" else 0), report, out


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=context_guard.CLI_COMMAND, description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    install = sub.add_parser("install", help="make the skill available to the agents on this machine")
    install.add_argument("--agent", action="append", type=context_guard.agent_id, choices=AGENT_IDS,
                         help="install for this agent only (repeatable); default: every detected agent; "
                              "codex, cline, opencode, zed, warp and amp mean agents")
    install.add_argument("--force", action="store_true", help="replace an unrelated link (never a real directory)")

    uninstall = sub.add_parser("uninstall", help="remove the skill from the agents, or the hooks from one application")
    uninstall.add_argument("--agent", action="append", type=context_guard.agent_id, choices=AGENT_IDS,
                           help="only this agent (repeatable)")
    uninstall.add_argument("--project", type=Path,
                           help="clean this application (or workspace folder) and leave the agents' skill alone")
    extent = uninstall.add_mutually_exclusive_group()
    extent.add_argument("--all", action="store_true", help="with --project: remove the agents' skill as well")
    # What --project alone does now; still accepted because scripts may use it.
    extent.add_argument("--project-only", action="store_true", help=argparse.SUPPRESS)

    doctor = sub.add_parser("doctor", help="check the installation and the current application")
    doctor.add_argument("--project", type=Path, help="application to check (default: the one containing this directory)")

    for command in (install, uninstall):
        command.add_argument("--yes", "-y", action="store_true", help="apply without asking")
        command.add_argument("--dry-run", action="store_true", help="show the plan only")
    for command in (install, uninstall, doctor):
        command.add_argument("--json", action="store_true", help="machine-readable output")
    return parser


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    home = Path.home()
    package_root = context_guard.PACKAGE_ROOT
    handlers = {"install": _cmd_install, "uninstall": _cmd_uninstall, "doctor": _cmd_doctor}
    if args.command == "uninstall" and (args.project_only or args.all) and not args.project:
        print(f"--{'all' if args.all else 'project-only'} needs --project", file=sys.stderr)
        return 2
    try:
        code, payload, out = handlers[args.command](args, home, package_root)
    except (InstallError, context_guard.MapError, OSError) as exc:
        if args.json:
            print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    elif out:
        print("\n".join(out))
    return code
