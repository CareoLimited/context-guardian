"""Readable text for a person at a terminal, made from the engine's results.

Agents and scripts read the JSON; this module only decides how a result looks
when the output is a terminal (or `--text` is given). It adds no findings of its
own, and every list it shortens says how much it left out.
"""

from __future__ import annotations

import json
from typing import Any

LIST_LIMIT = 10
TIER_TEXT = {"safe": "safe", "requires-approval": "ask first", "disallowed": "never run"}
CHANGE_TEXT = {
    "create": "new", "update": "changed", "rebuild": "rebuilt", "unchanged": "already up to date",
    "not-installed": "not installed here, left out", "skipped": "skipped",
}


def _section(title: str, rows: list[str], total: int | None = None) -> list[str]:
    if not rows:
        return []
    total = len(rows) if total is None else total
    shown = [f"  {row}" for row in rows[:LIST_LIMIT]]
    if total > len(shown):
        shown.append(f"  ... and {total - len(shown)} more")
    return ["", title, *shown]


def _features(result: dict[str, Any]) -> list[str]:
    rows = []
    for item in result.get("selected_features", []):
        if "trigger" in item["matched_by"]:
            why = "changed"
        elif item.get("used_by"):
            use = item["used_by"][0]
            why = f"not changed, but {use['file']} uses {use['changed']}"
        elif "impact" in item["matched_by"]:
            why = "not changed, but uses the changed code"
        else:
            why = "a changed feature depends on it"
        rows.append(f"{item['id']}: {why}")
    # Every selected feature is shown: which ones are reached is the point.
    lines = ["", "Features", *(f"  {row}" for row in rows)] if rows else []
    others = result.get("also_affected_features", [])
    if others:
        lines.append(f"  further away: {', '.join(others)}")
    return lines


def _command_row(item: dict[str, Any]) -> str:
    safety = item.get("safety", item)
    text = f"{item['command']}  [{TIER_TEXT.get(safety['tier'], safety['tier'])}]"
    return text if safety["tier"] == "safe" else f"{text} {'; '.join(safety.get('reasons', []))}"


OUTSIDE = "Outside the project, so agents are not told to read it"


def _context(result: dict[str, Any]) -> list[str]:
    """What `inspect` and `finish` have in common."""
    return [
        *_section("Changed files", result.get("changed_files", []), result.get("changed_count")),
        *_features(result),
        *_section("Read", result.get("read", [])),
        *_section(OUTSIDE, result.get("read_outside_project", [])),
        *_section("Checks", [_command_row(item) for item in result.get("validation_plan", [])]),
    ]


def _issues(issues: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for issue in issues:
        paths = issue.get("paths", [])
        where = f" ({', '.join(paths[:3])}{', ...' if len(paths) > 3 else ''})" if paths else ""
        lines += [f"[{issue.get('severity', 'warning')}] {issue.get('message', '')}{where}",
                  f"    {issue.get('action', '')}"]
    return lines


def _inspect(result: dict[str, Any]) -> list[str]:
    if not result["changed_count"] and not result.get("context_files"):
        return ["No uncommitted changes."]
    lines = _context(result)
    if result.get("coverage_gap"):
        lines += ["", "The changed code belongs to no feature. Add a trigger for it in .app-context/profile.json."]
    lines += _section("Counterpart not changed", [twin["message"] for twin in result.get("unsynchronized_twins", [])])
    lines += _section(
        "Rules and notes edited", [f"{item['path']} ({item['change']})" for item in result.get("context_files", [])]
    )
    if result.get("map_status") in ("not-found", "error"):
        lines += ["", "There is no usable map, so features that use the changed code are missing here. "
                      "Run: context-guardian build-map"]
    return lines


def _finish(result: dict[str, Any]) -> list[str]:
    lines = [result["summary"]]
    if result["issues"]:
        lines += ["", *_issues(result["issues"])]
    return lines + _context(result)


def _begin(result: dict[str, Any]) -> list[str]:
    return [f"Task started: {result['run_id']}",
            f"When the change is done, run: context-guardian finish --run {result['run_id']}",
            *(["", result["warning"]] if result.get("warning") else [])]


def _status(result: dict[str, Any]) -> list[str]:
    return [f"{result['run_id']}: {result['run_status']}",
            *(_section("Changed files", result["delta_files"], result["delta_files_count"])
              or ["No file changed since it started."]),
            *_section("Rules and notes edited",
                      [f"{item['path']} ({item['change']})" for item in result.get("context_files", [])])]


def _actions(result: dict[str, Any]) -> list[str]:
    return [
        f"  {item['target']}: {CHANGE_TEXT.get(item['change'], item['change'])}" for item in result["actions"]
    ]


def _bootstrap(result: dict[str, Any]) -> list[str]:
    dry_run = result.get("dry_run")
    title = "Dry run, nothing was written. This would be the result" if dry_run else "Done"
    lines = [f"{title} in {result.get('workspace') or result['project']}:", *_actions(result)]
    if "projects" in result:
        return lines + _section("Covers", result["projects"])
    for note in result["notes"]:
        lines += ["", note]
    if not dry_run:
        lines += ["", "Next: read .app-context/profile.json, write your rules, commit the files, "
                      "then run: context-guardian doctor"]
    return lines


def _upgrade(result: dict[str, Any]) -> list[str]:
    if result["status"] == "not-onboarded":
        return [result["error"]]
    title = "Dry run, nothing was written. This would be the result" if result["dry_run"] else "Done"
    lines = [f"{title} in {result['project']}:", *_actions(result)]
    rows = []
    for item in result["findings"]:
        detail = item.get("message") or item.get("command") or item.get("path") or ""
        more = item.get("action") or item.get("reason") or "; ".join(item.get("reasons", []))
        rows.append(f"{item['code']}: {detail}" + (f" ({more})" if more else ""))
    return lines + (["", "For you to decide", *(f"  {row}" for row in rows)] if rows else [])


def _twins(result: dict[str, Any]) -> list[str]:
    if not result["total_twins_count"]:
        return ["No iOS / Android counterparts found in this project."]
    if not result["unsynchronized_count"]:
        return ["No counterpart was forgotten in the current changes."]
    return ["Counterpart not changed", *(f"  {twin['message']}" for twin in result["unsynchronized_twins"])]


def _safety(result: dict[str, Any]) -> list[str]:
    if "commands" not in result:
        return [_command_row(result)]
    return list(dict.fromkeys(_command_row(item) for item in result["commands"])) or ["The profile lists no commands."]


def _trust(result: dict[str, Any]) -> list[str]:
    if "command" in result:
        return [f"{'Approved' if result['trusted'] else 'Not approved any more'} on this machine: {result['command']}"]
    lines = ["Approved on this machine", *(f"  {item}" for item in result["approved"] or ["(none)"])]
    return lines + _section("Asked for by the profile, not approved", result["requested_not_approved"])


def _findings(result: dict[str, Any]) -> list[str]:
    return _issues(result["findings"]) or ["Nothing waiting."]


def _preflight(result: dict[str, Any]) -> list[str]:
    matched = result.get("matched_features", [])
    if not matched:
        return [result.get("note") or "No feature matches these words."]
    return ["Features", *(f"  {item['id']}" for item in matched),
            *_section("Read", result.get("read", [])),
            *_section(OUTSIDE, result.get("read_outside_project", [])),
            *_section("Checks", [_command_row(item) for item in result.get("validation_plan", [])])]


RENDERERS = {
    "inspect": _inspect, "finish": _finish, "begin": _begin, "status": _status, "bootstrap": _bootstrap,
    "upgrade": _upgrade, "check-twins": _twins, "inspect-safety": _safety, "trust": _trust,
    "findings": _findings, "preflight-intent": _preflight,
}


def render(command: str, result: dict[str, Any]) -> str:
    renderer = RENDERERS.get(command)
    if renderer is None:  # a short record or a graph: the same data, laid out
        return json.dumps(result, ensure_ascii=False, indent=2)
    return "\n".join(renderer(result)).strip("\n")
