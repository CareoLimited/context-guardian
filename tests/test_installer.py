from __future__ import annotations

import importlib.util
import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("GIT_AUTHOR_NAME", "Context Guardian Tests")
os.environ.setdefault("GIT_AUTHOR_EMAIL", "tests@example.invalid")
os.environ.setdefault("GIT_COMMITTER_NAME", "Context Guardian Tests")
os.environ.setdefault("GIT_COMMITTER_EMAIL", "tests@example.invalid")
os.environ.setdefault("GIT_CONFIG_GLOBAL", os.devnull)
os.environ["CONTEXT_GUARDIAN_CONFIG_DIR"] = tempfile.mkdtemp(prefix="cg-test-config-")
atexit.register(shutil.rmtree, os.environ["CONTEXT_GUARDIAN_CONFIG_DIR"], True)

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "context-guardian" / "scripts"
ENGINE = SCRIPTS / "context_guard.py"
PACKAGE_ROOT = ROOT / "context-guardian"

sys.path.insert(0, str(SCRIPTS))
SPEC = importlib.util.spec_from_file_location("installer", SCRIPTS / "installer.py")
assert SPEC and SPEC.loader
installer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(installer)
context_guard = installer.context_guard


def _symlinks_supported() -> bool:
    with tempfile.TemporaryDirectory() as directory:
        try:
            os.symlink(directory, Path(directory) / "link", target_is_directory=True)
        except (OSError, NotImplementedError):
            return False
    return True


SYMLINKS = _symlinks_supported()


def run_cli(home: Path, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
    return subprocess.run(
        [sys.executable, str(ENGINE), *args],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=env, cwd=str(cwd or home),
    )


class InstallTests(unittest.TestCase):
    def _home(self, directory: str, *agents: str) -> Path:
        home = Path(directory) / "home"
        for folder in agents:
            (home / folder).mkdir(parents=True)
        home.mkdir(exist_ok=True)
        return home

    def test_installs_only_for_detected_agents(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = self._home(directory, ".claude", ".codex")
            plan = installer.plan_install(home, PACKAGE_ROOT)
            self.assertEqual([s["agent"] for s in plan], ["claude-code", "agents"])
            installer.apply_install(plan, PACKAGE_ROOT)
            for entry in (home / ".claude/skills/context-guardian", home / ".agents/skills/context-guardian"):
                self.assertTrue((entry / "SKILL.md").is_file(), entry)
            self.assertFalse((home / ".cursor").exists())
            again = installer.plan_install(home, PACKAGE_ROOT)
            self.assertEqual({s["action"] for s in again}, {"none"})

    def test_explicit_agent_installs_even_when_not_detected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = self._home(directory)
            plan = installer.plan_install(home, PACKAGE_ROOT, ["cursor"])
            self.assertEqual([(s["agent"], s["action"]) for s in plan], [("cursor", "create")])

    @unittest.skipUnless(SYMLINKS, "symlinks are not available to this user")
    def test_existing_entries_not_created_by_us_are_never_replaced(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = self._home(directory, ".claude", ".gemini")
            own_dir = home / ".claude/skills/context-guardian"
            own_dir.mkdir(parents=True)
            (own_dir / "SKILL.md").write_text("mine", encoding="utf-8")
            elsewhere = Path(directory) / "dev-checkout" / "context-guardian"
            elsewhere.mkdir(parents=True)
            (home / ".gemini/skills").mkdir(parents=True)
            os.symlink(elsewhere, home / ".gemini/skills/context-guardian")

            plan = {s["agent"]: s["action"] for s in installer.plan_install(home, PACKAGE_ROOT)}
            self.assertEqual(plan, {"claude-code": "skip", "gemini-cli": "skip"})
            forced = {s["agent"]: s["action"] for s in installer.plan_install(home, PACKAGE_ROOT, force=True)}
            # --force may swap a link (its target survives) but never a real directory.
            self.assertEqual(forced, {"claude-code": "skip", "gemini-cli": "replace"})
            installer.apply_install(installer.plan_install(home, PACKAGE_ROOT, force=True), PACKAGE_ROOT)
            self.assertEqual((own_dir / "SKILL.md").read_text(encoding="utf-8"), "mine")
            self.assertTrue(elsewhere.is_dir())

            uninstall = {s["agent"]: s["action"] for s in installer.plan_uninstall(home, PACKAGE_ROOT)}
            self.assertEqual(uninstall["claude-code"], "skip")
            self.assertEqual(uninstall["gemini-cli"], "remove")

    @unittest.skipUnless(SYMLINKS, "symlinks are not available to this user")
    def test_older_installed_package_link_is_replaced(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = self._home(directory, ".claude")
            old = Path(directory) / "tools/lib/python3.11/site-packages/context_guardian"
            old.mkdir(parents=True)
            (home / ".claude/skills").mkdir(parents=True)
            os.symlink(old, home / ".claude/skills/context-guardian")
            plan = installer.plan_install(home, PACKAGE_ROOT)
            self.assertEqual(plan[0]["state"], "stale")
            self.assertEqual(plan[0]["action"], "replace")

    def test_copy_fallback_is_marked_and_removable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = self._home(directory, ".claude")
            real_symlink = os.symlink

            def refuse(*args, **kwargs):  # what Windows without Developer Mode does
                raise OSError("symlinks not permitted")

            os.symlink = refuse
            try:
                done = installer.apply_install(installer.plan_install(home, PACKAGE_ROOT), PACKAGE_ROOT)
            finally:
                os.symlink = real_symlink
            entry = home / ".claude/skills/context-guardian"
            self.assertEqual(done[0]["installed_as"], "copy")
            self.assertFalse(entry.is_symlink())
            self.assertTrue((entry / "SKILL.md").is_file())
            self.assertTrue((entry / installer.COPY_MARKER).is_file())
            self.assertFalse(list(entry.rglob("__pycache__")))
            self.assertEqual(installer.inspect_entry(entry, PACKAGE_ROOT)["state"], "current")
            installer.apply_uninstall(installer.plan_uninstall(home, PACKAGE_ROOT))
            self.assertFalse(entry.exists())


    @unittest.skipUnless(SYMLINKS, "symlinks are not available to this user")
    def test_link_to_a_moved_or_other_clone_is_ours(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = self._home(directory, ".claude", ".gemini")
            clone = Path(directory) / "clone" / "context-guardian"
            (clone / "scripts").mkdir(parents=True)
            (clone / "SKILL.md").write_text("x", encoding="utf-8")
            (clone / "scripts" / "context_guard.py").write_text("", encoding="utf-8")
            for agent, target in ((".claude", clone), (".gemini", Path(directory) / "moved" / "context-guardian")):
                (home / agent / "skills").mkdir()
                os.symlink(target, home / agent / "skills" / "context-guardian")
            self.assertEqual({s["action"] for s in installer.plan_install(home, PACKAGE_ROOT)}, {"replace"})
            self.assertEqual([s["action"] for s in installer.plan_uninstall(home, PACKAGE_ROOT)], ["remove", "remove"])
            installer.apply_install(installer.plan_install(home, PACKAGE_ROOT), PACKAGE_ROOT)
            self.assertTrue((home / ".gemini/skills/context-guardian/SKILL.md").samefile(PACKAGE_ROOT / "SKILL.md"))
            self.assertTrue((clone / "SKILL.md").is_file())

    def test_agent_names_are_the_same_everywhere(self) -> None:
        self.assertEqual(installer.AGENT_IDS, context_guard.AGENT_IDS)
        self.assertLessEqual(set(context_guard.AGENT_ALIASES.values()), set(installer.AGENT_IDS))


class CliTests(unittest.TestCase):
    def test_codex_is_accepted_by_its_name(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            done = run_cli(home, "install", "--agent", "codex", "--yes")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertTrue((home / ".agents/skills/context-guardian/SKILL.md").is_file())

    def test_uninstall_names_a_folder_that_does_not_exist(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            done = run_cli(Path(directory), "uninstall", "--project", "nowhere", "--yes")
            self.assertEqual(done.returncode, 2)
            self.assertIn("there is no folder", done.stderr)

    def test_install_asks_before_changing_anything(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / ".claude").mkdir()
            entry = home / ".claude/skills/context-guardian"

            dry = run_cli(home, "install", "--dry-run")
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertIn("Claude Code: install", dry.stdout)
            self.assertFalse(entry.exists())

            unconfirmed = run_cli(home, "install")  # no terminal to answer, no --yes
            self.assertEqual(unconfirmed.returncode, 1)
            self.assertIn("--yes", unconfirmed.stdout)
            self.assertFalse(entry.exists())

            done = run_cli(home, "install", "--yes", "--json")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(json.loads(done.stdout)["status"], "ok")
            self.assertTrue((entry / "SKILL.md").is_file())

            removed = run_cli(home, "uninstall", "--yes")
            self.assertEqual(removed.returncode, 0, removed.stderr)
            self.assertFalse(entry.exists())

    def test_bootstrap_refuses_the_home_folder_however_it_is_named(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve() / "home"
            home.mkdir()
            for arguments, folder in ((["--project", "."], home), ([], home), (["--project", str(home)], Path(directory)),
                                      (["--project", str(home.parent), "--dry-run"], Path(directory))):
                proc = run_cli(home, "bootstrap", *arguments, cwd=folder)
                self.assertNotEqual(proc.returncode, 0, arguments)
                self.assertIn("home folder", proc.stdout + proc.stderr)
                self.assertEqual(os.listdir(home), [])

    def test_doctor_names_notes_outside_the_project(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve() / "app"
            (project / "src/auth").mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(project)], check=True)
            (project / "src/auth/login.ts").write_text("export const a = 1;\n", encoding="utf-8")
            context_guard.bootstrap_project(project)

            def notes() -> list:
                checks = installer.run_doctor(Path(directory), context_guard.PACKAGE_ROOT, project)["checks"]
                return [c["detail"] for c in checks if c["status"] == "warn" and "outside the project" in c["detail"]]

            self.assertEqual(notes(), [])
            path = project / context_guard.PROFILE_RELATIVE_PATH
            profile = json.loads(path.read_text(encoding="utf-8"))
            profile["global_invariants"].append("../shared/rules.md")
            path.write_text(json.dumps(profile), encoding="utf-8")
            self.assertEqual(len(notes()), 1)
            self.assertIn("../shared/rules.md", notes()[0])

    def test_line_endings_of_shared_files_stay_as_they_are(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve()
            subprocess.run(["git", "init", "-q", str(project)], check=True)
            before = {"AGENTS.md": b"# Rules\r\n\r\nBe kind.\r\n", ".gitignore": b"node_modules/\r\n*.log\r\n"}
            for name, content in before.items():
                (project / name).write_bytes(content)
            context_guard.bootstrap_project(project)
            for name, content in before.items():
                merged = (project / name).read_bytes()
                self.assertTrue(merged.startswith(content), name)
                self.assertEqual(merged.count(b"\n"), merged.count(b"\r\n"), name)
            again = context_guard.upgrade_project(project)["actions"]
            self.assertEqual({a["change"] for a in again if a["target"] in before}, {"unchanged"})
            doctor = installer.run_doctor(project, context_guard.PACKAGE_ROOT, project)["checks"]
            self.assertEqual([c["status"] for c in doctor if c["check"] == "AGENTS.md instructions"], ["ok"])
            installer.apply_project_removal(project, installer.plan_project_removal(project))
            for name, content in before.items():
                self.assertEqual((project / name).read_bytes(), content, name)

    def test_files_git_checked_out_with_crlf_are_up_to_date(self) -> None:
        names = ("AGENTS.md", ".gitignore", ".claude/settings.json", ".gemini/settings.json")
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve()
            subprocess.run(["git", "init", "-q", str(project)], check=True)
            context_guard.bootstrap_project(project)
            for name in names:
                text = (project / name).read_bytes().replace(b"\r\n", b"\n")
                (project / name).write_bytes(text.replace(b"\n", b"\r\n"))
            actions = {a["target"].replace("\\", "/"): a["change"] for a in context_guard.upgrade_project(project)["actions"]}
            self.assertEqual({actions[name] for name in names}, {"unchanged"})
            doctor = installer.run_doctor(project, context_guard.PACKAGE_ROOT, project)["checks"]
            self.assertEqual([c["status"] for c in doctor if c["check"] == "AGENTS.md instructions"], ["ok"])
            installer.apply_project_removal(project, installer.plan_project_removal(project))
            self.assertEqual([name for name in names if (project / name).exists()], [])

    def test_doctor_reports_agents_and_project_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "home"
            (home / ".claude").mkdir(parents=True)
            project = Path(directory) / "app"
            (project / "src" / "auth").mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(project)], check=True)
            (project / "src" / "auth" / "login.ts").write_text("export const a = 1;\n", encoding="utf-8")
            context_guard.bootstrap_project(project)

            proc = run_cli(home, "doctor", "--json", cwd=project / "src")
            report = json.loads(proc.stdout)
            checks = {c["check"]: c["status"] for c in report["checks"]}
            self.assertEqual(report["project"], str(project.resolve()))
            self.assertEqual(checks["Claude Code skill"], "warn")  # detected, not installed yet
            self.assertEqual(checks["Profile"], "ok")
            # Installed is not the same as running: no hook has opened a task yet.
            self.assertEqual(checks["Claude Code hooks"], "info")
            context_guard.begin_run(project, runtime="generic")
            hooks = [c for c in installer.run_doctor(home, context_guard.PACKAGE_ROOT, project)["checks"]
                     if c["check"] == "Claude Code hooks"][0]
            self.assertIn("no task was started by this hook", hooks["detail"])
            self.assertIn("bootstrap --workspace", hooks["fix"])
            context_guard.begin_run(project, runtime="claude-code")
            checks = {c["check"]: c["status"]
                      for c in installer.run_doctor(home, context_guard.PACKAGE_ROOT, project)["checks"]}
            self.assertEqual(checks["Claude Code hooks"], "ok")
            self.assertEqual(checks["AGENTS.md instructions"], "ok")
            self.assertNotIn("Cursor skill", checks)  # not used on this machine
            (project / context_guard.MAP_RELATIVE_PATH).unlink()  # as in a fresh clone
            checks = {c["check"]: c["status"]
                      for c in installer.run_doctor(home, context_guard.PACKAGE_ROOT, project)["checks"]}
            self.assertEqual(checks["Application map"], "info")

            text = run_cli(home, "doctor", "--project", str(project)).stdout
            self.assertIn("fix: context-guardian install --agent claude-code", text)

    def test_doctor_flags_legacy_hooks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "app"
            (project / ".app-context").mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(project)], check=True)
            profile = {"schema_version": 1, "app_id": "app", "display_name": "App", "commands": {}, "features": []}
            (project / ".app-context" / "profile.json").write_text(json.dumps(profile), encoding="utf-8")
            (project / ".claude").mkdir()
            legacy = "python3 /opt/x/scripts/runtime_connector.py --runtime claude-code --event Stop"
            (project / ".claude" / "settings.json").write_text(
                json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": legacy}]}]}}),
                encoding="utf-8",
            )
            report = installer.run_doctor(Path(directory), PACKAGE_ROOT, project)
            hooks = next(c for c in report["checks"] if c["check"] == "Claude Code hooks")
            self.assertEqual(hooks["status"], "warn")
            self.assertIn("upgrade", hooks["fix"])

    def test_doctor_names_files_that_belong_to_no_feature(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "app"
            for name in ("src/auth/a.ts", "src/auth/b.tsx", "lone.ts"):
                (project / name).parent.mkdir(parents=True, exist_ok=True)
                (project / name).write_text("export {};\n", encoding="utf-8")
            (project / ".app-context").mkdir()
            profile = {
                "schema_version": 1, "app_id": "app", "display_name": "App", "twin_project": "../gone",
                "features": [{"id": "auth", "triggers": ["src/auth/a.ts"], "references": ["a.md"]}],
            }
            (project / ".app-context" / "profile.json").write_text(json.dumps(profile), encoding="utf-8")
            checks = {c["check"]: c for c in installer.run_doctor(Path(directory), PACKAGE_ROOT, project)["checks"]}
            self.assertEqual(
                checks["Features"]["detail"],
                "2 of 3 source files belong to no feature: lone.ts, src/auth/b.tsx (closest feature: auth)",
            )
            self.assertEqual(checks["Twin project"]["status"], "warn")
            self.assertNotIn("Triggers", checks)

    def test_doctor_names_triggers_that_match_no_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "app"
            for name in ("src/auth/a.ts", ".claude/settings.json", "local.env.ts"):
                (project / name).parent.mkdir(parents=True, exist_ok=True)
                (project / name).write_text("{}\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q", str(project)], check=True)
            (project / ".gitignore").write_text(".claude/\nlocal.env.ts\n", encoding="utf-8")
            (project / ".app-context").mkdir()
            there = ["src/auth/**", ".claude/**", "local.env.ts"]  # the last two are only ignored by git
            profile = {
                "schema_version": 1, "app_id": "app", "display_name": "App",
                "features": [
                    {"id": "auth", "triggers": [*there, ".flow-*.yml", "src/gone/**"], "references": ["a.md"]},
                    {"id": "tools", "triggers": [".flow-*.yml", "src/auth/old.ts"], "references": ["b.md"]},
                ],
            }
            (project / ".app-context" / "profile.json").write_text(json.dumps(profile), encoding="utf-8")
            check = self._check(directory, project, "Triggers")
            self.assertEqual(
                (check["status"], check["detail"]),
                ("info", "3 match no file: .flow-*.yml (auth, tools), src/gone/** (auth), src/auth/old.ts (tools)"),
            )


    def _bootstrapped(self, directory: str) -> Path:
        project = Path(directory).resolve() / "app"
        (project / "src" / "auth").mkdir(parents=True)
        (project / "src" / "auth" / "login.ts").write_text("export const a = 1;\n", encoding="utf-8")
        context_guard.bootstrap_project(project)
        return project

    def _check(self, directory: str, project: Path, name: str) -> dict:
        return next(c for c in installer.run_doctor(Path(directory), PACKAGE_ROOT, project)["checks"] if c["check"] == name)

    def test_doctor_counts_files_without_a_rule(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = self._bootstrapped(directory)
            check = self._check(directory, project, "Rules")
            self.assertEqual(check["status"], "warn")
            self.assertIn("2 file(s) hold no rule yet", check["detail"])
            for note in ("invariants/product.md", "features/auth.md"):
                (project / ".app-context" / note).write_text("- Never store a password.\n", encoding="utf-8")
            self.assertEqual(self._check(directory, project, "Rules")["status"], "ok")

    def test_doctor_reports_damaged_files_instead_of_failing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = self._bootstrapped(directory)
            (project / "AGENTS.md").write_text(
                f"{context_guard.AGENTS_END}\n{context_guard.AGENTS_START}\n", encoding="utf-8")
            (project / ".claude" / "settings.json").write_text("// ours\n{}\n", encoding="utf-8")
            (project / ".gemini" / "settings.json").write_text('{"hooks": []}', encoding="utf-8")
            self.assertIn("damaged", self._check(directory, project, "AGENTS.md instructions")["detail"])
            self.assertIn("not plain JSON", self._check(directory, project, "Claude Code hooks")["detail"])
            self.assertEqual(self._check(directory, project, "Gemini CLI hooks")["status"], "info")
            (project / "AGENTS.md").write_bytes(b"\xff\xfe")
            self.assertIn("not saved as UTF-8", self._check(directory, project, "AGENTS.md instructions")["detail"])

    @unittest.skipUnless(SYMLINKS, "symlinks are not available to this user")
    def test_broken_skill_link_inside_a_project_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = self._bootstrapped(directory)
            (project / ".claude" / "skills").mkdir()
            os.symlink(project / "gone", project / ".claude" / "skills" / "context-guardian")
            check = self._check(directory, project, "Skill link in this project")
            self.assertIn(".claude/skills/context-guardian", check["detail"])
            findings = context_guard.upgrade_project(project, dry_run=True)["findings"]
            self.assertIn("broken-skill-link", [f["code"] for f in findings])

    def test_doctor_shows_what_the_environment_hides(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            for value, status in (('["private"]', "info"), ("private", "fail")):
                with mock.patch.dict(os.environ, {context_guard.PROTECTED_PARTS_VARIABLE: value}):
                    report = installer.run_doctor(Path(directory), PACKAGE_ROOT, None)
                check = next(c for c in report["checks"] if c["check"] == "Hidden files")
                self.assertEqual(check["status"], status)
                self.assertIn("private", check["detail"])


class ProjectRemovalTests(unittest.TestCase):
    def test_cleaning_one_application_keeps_the_skill_for_the_others(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve() / "home"
            (home / ".claude").mkdir(parents=True)
            project = Path(directory).resolve() / "app"
            (project / "src" / "auth").mkdir(parents=True)
            (project / "src" / "auth" / "login.ts").write_text("export const a = 1;\n", encoding="utf-8")
            entry = home / ".claude/skills/context-guardian"
            self.assertEqual(run_cli(home, "install", "--yes").returncode, 0)
            context_guard.bootstrap_project(project)
            runs = project / ".app-context" / "runs"
            context_guard.begin_run(project, session_id="s")
            (runs / "session_s_0.json").write_text("{}", encoding="utf-8")
            (runs / "notes_session_s_0.json").write_text("{}", encoding="utf-8")
            (project / ".app-context" / "findings.json").write_text("{}", encoding="utf-8")

            with mock.patch.dict(os.environ, {"CONTEXT_GUARDIAN_CONFIG_DIR": str(home / "config")}):
                issue = [{"code": "x", "paths": ["a"]}]
                for application in (project, project.parent / "other"):
                    context_guard.queue_findings(application, issue)
                ours, others = (context_guard.findings_path(p) for p in (project, project.parent / "other"))
                self.assertTrue(ours.is_file())
                done = run_cli(home, "uninstall", "--project", str(project), "--yes")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertFalse(ours.exists())
            self.assertTrue(others.is_file())
            self.assertTrue(entry.exists())
            self.assertFalse((project / "AGENTS.md").exists())
            # Without the .gitignore block these would end up in a commit.
            self.assertEqual(sorted(p.name for p in (project / ".app-context").iterdir()),
                             ["features", "invariants", "profile.json"])

            both = run_cli(home, "uninstall", "--project", str(project), "--all", "--yes")
            self.assertEqual(both.returncode, 0, both.stderr)
            self.assertFalse(os.path.lexists(entry))

    def test_only_records_are_deleted_from_the_runs_folder(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve()
            runs = project / ".app-context" / "runs"
            runs.mkdir(parents=True)
            for name in ("run-1.json", "mine.txt"):
                (runs / name).write_text("{}", encoding="utf-8")
            installer.apply_project_removal(project, installer.plan_project_removal(project))
            self.assertEqual([p.name for p in runs.iterdir()], ["mine.txt"])

    def test_uninstall_project_removes_only_context_guardian_material(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "home"
            home.mkdir()
            project = Path(directory) / "app"
            (project / "src" / "auth").mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(project)], check=True)
            (project / "src" / "auth" / "login.ts").write_text("export const a = 1;\n", encoding="utf-8")
            (project / ".claude").mkdir()
            (project / ".claude" / "settings.json").write_text(json.dumps({
                "permissions": {"allow": ["Read"]},
                "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo mine"}]}]},
            }), encoding="utf-8")
            (project / "AGENTS.md").write_text("# Team rules\n", encoding="utf-8")
            (project / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
            context_guard.bootstrap_project(project)

            preview = run_cli(home, "uninstall", "--project", str(project), "--project-only", "--dry-run")
            self.assertEqual(preview.returncode, 0, preview.stderr)
            self.assertTrue((project / ".gemini" / "settings.json").exists())

            done = run_cli(home, "uninstall", "--project", str(project), "--project-only", "--yes")
            self.assertEqual(done.returncode, 0, done.stderr)
            claude = json.loads((project / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(claude, {
                "permissions": {"allow": ["Read"]},
                "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo mine"}]}]},
            })
            # Bootstrap created this file for Context Guardian alone.
            self.assertFalse((project / ".gemini" / "settings.json").exists())
            self.assertEqual((project / "AGENTS.md").read_text(encoding="utf-8"), "# Team rules\n")
            self.assertEqual((project / ".gitignore").read_text(encoding="utf-8"), "node_modules/\n")
            self.assertTrue((project / ".app-context" / "profile.json").is_file())


class WorkspaceSetupTests(unittest.TestCase):
    def test_doctor_and_uninstall_cover_a_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve() / "home"
            home.mkdir()
            workspace = Path(directory).resolve() / "product"
            app = workspace / "ios"
            (app / "src" / "auth").mkdir(parents=True)
            (app / "src" / "auth" / "login.ts").write_text("export const a = 1;\n", encoding="utf-8")
            context_guard.bootstrap_project(app, setup_hooks=False)
            context_guard.bootstrap_workspace(workspace)
            context_guard.begin_run(app, runtime="claude-code")
            checks = {c["check"]: c for c in installer.run_doctor(home, context_guard.PACKAGE_ROOT, workspace)["checks"]}
            self.assertEqual(checks["Workspace"]["detail"], "covers ios")
            self.assertEqual(checks["Claude Code hooks"]["status"], "ok")
            self.assertEqual(checks["Gemini CLI hooks"]["status"], "info")

            installer.apply_project_removal(workspace, installer.plan_project_removal(workspace))
            self.assertEqual([p.name for p in workspace.rglob("*") if p.is_file() and app not in p.parents], [])


if __name__ == "__main__":
    unittest.main()
