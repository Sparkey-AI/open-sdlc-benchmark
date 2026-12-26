"""Tests of the local comparison script: python3 -m unittest

Small git repositories are built in temporary folders; benchmark files come from tests/fixtures/v1 and
GitHub answers from a stub gh program on PATH, so no test uses the network.
"""

import contextlib
import hashlib
import http.server
import importlib.util
import io
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
SKILL = ROOT / "skills" / "sdlc-benchmark"
PLUGIN_SKILL = ROOT / "plugins" / "sdlc-benchmark" / "skills" / "sdlc-benchmark"
SCRIPT = SKILL / "scripts" / "compare_repository.py"
FIXTURES = ROOT / "tests" / "fixtures" / "v1"
NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)


def load_script():
    spec = importlib.util.spec_from_file_location("compare_repository", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.object(sys, "dont_write_bytecode", True):
        spec.loader.exec_module(module)
    return module


compare = load_script()
LIZARD = importlib.util.find_spec("lizard") is not None


class Repository:
    """A git repository in a temporary folder, with commits at chosen ages."""

    def __init__(self, path):
        self.path = pathlib.Path(path)
        self.path.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "main")

    def git(self, *args, when=NOW, author="Ana <ana@example.com>"):
        name, email = author[:-1].split(" <")
        stamp = when.isoformat()
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": name,
               "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email,
               "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
        return subprocess.run(["git", *args], cwd=self.path, env=env, check=True, capture_output=True).stdout.decode()

    def write(self, path, text):
        target = self.path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def commit(self, days_ago, files=None, author="Ana <ana@example.com>"):
        for path, text in (files or {}).items():
            self.write(path, text)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "change", when=NOW - timedelta(days=days_ago), author=author)


def numbered(count, word="value"):
    return "".join(f"{word}_{i} = {i}\n" for i in range(count))


class ScriptTestCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = pathlib.Path(folder.name)
        self.folder = self.folder.resolve()
        self.repository = Repository(self.folder / "project")

    def program(self, folder, name, text):
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_text(text)
        path.chmod(0o755)
        return path

    def run_script(self, *args, repository=None, code=0):
        """(standard output, standard error) of one run."""
        out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        err = io.StringIO()
        paths = [str((repository or self.repository).path)] if repository is not False else []
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = compare.main([*paths, *args], now=NOW)
        self.assertEqual(result, code, err.getvalue())
        out.seek(0)
        return out.read(), err.getvalue()

    def metrics(self, *args, **kwargs):
        out, _ = self.run_script("--offline-benchmark", str(FIXTURES), "--no-pull-requests", "--format", "json",
                                 *args, **kwargs)
        self.report = json.loads(out)["repositories"][0]
        return {m["id"]: m for m in self.report["metrics"]}


class CodeMetricsTest(ScriptTestCase):
    def test_rework_counts_window_lines_that_did_not_survive(self):
        self.repository.commit(70, {"old.py": numbered(50, "old")})
        self.repository.commit(45, {"a.py": numbered(200), "b.py": numbered(100, "b")})
        # 40 of the 300 lines are rewritten later, by a commit outside the window.
        self.repository.commit(10, {"a.py": numbered(40, "new") + "".join(numbered(200).splitlines(True)[40:])})
        metrics = self.metrics()
        self.assertEqual(metrics["rework_rate_30d"]["value"], round(40 / 300, 4))
        self.assertEqual(metrics["line_survival_rate_30d"]["value"], round(260 / 300, 4))
        self.assertIn("300 added lines", metrics["rework_rate_30d"]["sample"])

    def test_rework_follows_renames_and_counts_removed_files(self):
        self.repository.commit(70, {"keep.txt": "x\n"})
        self.repository.commit(50, {"first.py": numbered(150), "gone.py": numbered(50, "gone")})
        self.repository.git("mv", "first.py", "second.py")
        self.repository.git("rm", "-q", "gone.py")
        self.repository.commit(5)
        self.assertEqual(self.metrics()["line_survival_rate_30d"]["value"], 0.75)

    def test_rework_leaves_out_excluded_paths_and_small_windows(self):
        self.repository.commit(70, {"keep.txt": "x\n"})
        self.repository.commit(45, {"node_modules/x.js": numbered(500), "Vendor/y.py": numbered(500),
                                    "package-lock.json": numbered(500), "a.py": numbered(199)})
        metric = self.metrics()["rework_rate_30d"]
        self.assertIsNone(metric["value"])
        self.assertIn("199 lines added", metric["not_computed"])

    def test_window_uses_commit_time_on_both_edges(self):
        self.repository.commit(60, {"at_start.py": numbered(200, "s")})
        self.repository.commit(30, {"at_end.py": numbered(400, "e")})
        self.assertIn("200 added lines", self.metrics()["rework_rate_30d"]["sample"])

    def test_tests_are_matched_to_sources(self):
        files = {f"src/m{i}.py": "a = 1\n\nb = 2\n" for i in range(8)}
        files.update({"src/one/util.py": "a = 1\n", "src/two/util.py": "a = 1\n", "src/__init__.py": "x = 1\n",
                      "tests/test_m0.py": "a = 1\nb = 2\n", "tests/two/test_util.py": "a = 1\n"})
        self.repository.commit(1, files)
        metrics = self.metrics()
        # m0 and src/two/util.py out of ten; __init__.py is neither source nor test.
        self.assertEqual(metrics["static_test_file_share"]["value"], 0.2)
        self.assertEqual(metrics["test_code_line_ratio"]["value"], round(3 / 18, 3))
        self.assertEqual(metrics["static_test_file_share"]["sample"], "10 source files, 2 test files")

    def test_too_few_source_files_are_not_measured(self):
        self.repository.commit(1, {"a.py": "a = 1\n"})
        self.assertIn("minimum is 10", self.metrics()["static_test_file_share"]["not_computed"])

    def test_python_documentation_and_annotations(self):
        source = ('def good(a: int, b) -> int:\n    """Text."""\n\n\ndef bare(a):\n    pass\n\n\ndef _private():\n    pass\n'
                  '\n\nclass Thing:\n    """Text."""\n\n    def method(self, x: int):\n        pass\n')
        self.assertEqual(compare.python_definitions(source), (4, 2, 7, 3))
        self.assertIsNone(compare.python_definitions("def broken(:\n"))

    def test_line_rules_for_documentation(self):
        limits = {"line_rule_max_line_chars": 1000, "block_comment_lookback_lines": 400}
        cases = {
            ".go": ("// Run runs.\nfunc Run() {}\n\n//go:noinline\nfunc Bare() {}\nfunc private() {}\n", (2, 1)),
            ".rs": ("/// Text\n#[inline]\npub fn a() {}\n\npub struct B;\n", (2, 1)),
            ".ts": ("/** Text */\nexport function a() {}\n/* no */\nexport class B {}\n", (2, 1)),
            ".java": ("/**\n * Text\n */\n@Deprecated\npublic class A {\n  public void run() {}\n}\n", (2, 1)),
        }
        for extension, (source, expected) in cases.items():
            with self.subTest(extension):
                docs = compare.LANGUAGE_BY_EXTENSION[extension].docs
                self.assertEqual(compare.documented_declarations(source, docs, limits), expected)

    def test_concentration_leaves_out_bots_and_uses_the_mailmap(self):
        self.repository.commit(80, {".mailmap": "Ana <ana@example.com> <ana@old.example.com>\n"})
        for i in range(14):
            self.repository.commit(20, author="Ana <ana@old.example.com>" if i % 2 else "Ana <ana@example.com>")
        for _ in range(5):
            self.repository.commit(10, author="Ben <ben@example.com>")
        for _ in range(9):
            self.repository.commit(9, author="helper[bot] <1+helper[bot]@users.noreply.example.com>")
        metric = self.metrics()["top_author_commit_share_90d"]
        self.assertEqual((metric["value"], metric["sample"]), (0.75, "20 commits"))

    def test_presence_facts(self):
        self.repository.commit(1, {"readme.md": "x", "docs/a.md": "x", "pkg/CLAUDE.md": "x", "pkg/.cursorrules": "x",
                                   ".github/workflows/ci.yml": "x"})
        metrics = self.metrics()
        self.assertEqual({k: metrics[k]["value"] for k in metrics if k.endswith("_present")},
                         {"readme_present": True, "docs_directory_present": True, "agent_instructions_present": True,
                          "ci_config_present": True, "contributing_present": False})

    def test_presence_ignores_case_as_the_benchmark_does(self):
        # The published edition counts repositories whose only guide is docs/contributing.md, although the
        # published list spells it docs/CONTRIBUTING.md.
        self.repository.commit(1, {"docs/contributing.md": "x"})
        self.assertTrue(self.metrics()["contributing_present"]["value"])

    def test_lines_of_code_are_never_estimated(self):
        self.repository.commit(1, {"a.py": numbered(100)})
        metrics = self.metrics()
        for metric in ("code_lines", "comment_density", "revert_rate", "ai_assisted_share", "agent_authored_share"):
            self.assertIsNone(metrics[metric]["value"])
            self.assertTrue(metrics[metric]["not_computed"])

    def test_complexity_needs_lizard(self):
        self.repository.commit(1, {"a.py": numbered(10)})
        start = compare.Analysis.start

        def start_without(analysis):
            start(analysis)
            analysis.lizard = None

        with mock.patch.object(compare.Analysis, "start", start_without):
            self.assertIn("lizard", self.metrics()["mean_function_complexity"]["not_computed"])

    def test_a_file_that_stalls_or_crashes_the_parser_is_given_up(self):
        worker = ("import json, sys, time\nprint('{\"lizard\": null}', flush=True)\nfor line in sys.stdin:\n"
                  "    path = json.loads(line)['path']\n    if 'slow' in path: time.sleep(600)\n"
                  "    if 'crash' in path: sys.exit(1)\n"
                  "    print(json.dumps({'docs': [30, 15, 30, 30], 'complexity': None}), flush=True)\n")
        start = compare.Analysis.start

        def start_stub(analysis):
            analysis.command = [sys.executable, "-c", worker]
            start(analysis)

        self.repository.commit(1, {name: "x = 1\n" for name in ("a.py", "crash.py", "slow.py", "z.py")})
        with mock.patch.object(compare.Analysis, "start", start_stub), \
                mock.patch.object(compare, "FILE_ANALYSIS_SECONDS", 3):
            started = time.monotonic()
            metrics = self.metrics()
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(metrics["doc_comment_coverage"]["sample"], "60 public definitions")
        self.assertIn("2 files took too long or crashed", " ".join(self.report["notes"]))

    def test_large_files_are_never_parsed(self):
        self.repository.commit(1, {"big.py": "# x\n" * 300_000, "small.py": "x = 1\n"})
        parsed, file = [], compare.Analysis.file

        def record(analysis, path, *args):
            parsed.append(path)
            return file(analysis, path, *args)

        with mock.patch.object(compare.Analysis, "file", record):
            self.metrics()
        self.assertEqual(parsed, ["small.py"])

    @unittest.skipUnless(LIZARD, "lizard is not installed")
    def test_complexity_with_lizard(self):
        plain = "".join(f"def f{i}(a):\n    return a\n\n\n" for i in range(49))
        branching = "def g(a):\n" + "".join(f"    if a == {i}:\n        return {i}\n" for i in range(11))
        self.repository.commit(1, {"a.py": plain + branching, "tests/test_a.py": branching})
        metrics = self.metrics()
        self.assertEqual(metrics["mean_function_complexity"]["value"], round((49 + 12) / 50, 2))
        self.assertEqual(metrics["high_complexity_function_share"]["value"], 0.02)


class ClonesTest(ScriptTestCase):
    def test_shallow_clone_that_misses_the_window(self):
        self.repository.commit(70, {"a.py": numbered(10)})
        self.repository.commit(45, {"b.py": numbered(300)})
        self.repository.commit(1, {"c.py": numbered(10)})
        shallow = Repository(self.folder / "shallow")
        shallow.git("fetch", "-q", "--depth=1", self.repository.path.as_uri(), "main")
        shallow.git("reset", "-q", "--hard", "FETCH_HEAD")
        metrics = self.metrics(repository=shallow)
        for metric in ("rework_rate_30d", "line_survival_rate_30d", "top_author_commit_share_90d"):
            self.assertIn("shallow", metrics[metric]["not_computed"])

    def test_shallow_history_cut_inside_the_window_on_a_merged_branch(self):
        self.repository.commit(100, {"a.py": numbered(10)})
        self.repository.git("checkout", "-q", "-b", "side")
        self.repository.commit(50, {"b.py": numbered(300)})
        self.repository.git("checkout", "-q", "main")
        self.repository.commit(95, {"c.py": numbered(10)})
        self.repository.git("merge", "-q", "--no-ff", "-m", "merge", "side", when=NOW - timedelta(days=20))
        self.assertIn("300 added lines", self.metrics()["rework_rate_30d"]["sample"])
        # The first-parent chain ends at a cut before the window; the merged branch is cut inside it.
        cuts = self.repository.git("rev-parse", "side", "main^1")
        (self.repository.path / ".git" / "shallow").write_text(cuts)
        self.assertIn("shallow", self.metrics()["rework_rate_30d"]["not_computed"])

    def test_missing_default_branch_is_noted(self):
        self.repository.commit(1, {"README.md": "x"})
        self.repository.git("checkout", "-q", "-b", "topic")
        self.metrics()
        self.assertRegex(" ".join(self.report["notes"]), r"origin/HEAD\), so topic, the checked-out commit, was measured")
        self.metrics("--ref", "main")
        self.assertNotIn("origin/HEAD", " ".join(self.report["notes"]))

    def test_attributes_in_the_git_folder_withhold_rework(self):
        self.repository.commit(45, {"a.py": numbered(300)})
        info = self.repository.path / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text("# nothing\n\n")
        self.assertIsNotNone(self.metrics()["rework_rate_30d"]["value"])
        (info / "attributes").write_text("*.py -diff\n")
        for metric in ("rework_rate_30d", "line_survival_rate_30d"):
            self.assertIn("info/attributes", self.metrics()[metric]["not_computed"])

    def test_missing_object_does_not_stop_the_run(self):
        self.repository.commit(1, {f"m{i}.py": f"x = {i}\n" for i in range(12)})
        blob = self.repository.git("rev-parse", "HEAD:m3.py").strip()
        (self.repository.path / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
        metrics = self.metrics()
        self.assertIn("missing from the clone", metrics["static_test_file_share"]["not_computed"])
        self.assertFalse(metrics["readme_present"]["value"])

    def test_renamed_file_starting_with_a_control_character(self):
        self.repository.commit(70, {"keep.txt": "x\n"})
        self.repository.commit(50, {"\x01first.py": numbered(200), "\nsecond.py": numbered(200, "s")})
        self.repository.git("mv", "\x01first.py", "\x01moved.py")
        self.repository.git("mv", "\nsecond.py", "\nmoved.py")
        self.repository.commit(40)
        self.repository.git("mv", "\x01moved.py", "\x01again.py")
        self.repository.commit(5)
        self.assertEqual(self.metrics()["line_survival_rate_30d"]["value"], 1.0)

    def test_an_unexpected_error_stops_only_its_repository(self):
        self.repository.commit(1, {"README.md": "x"})
        other = Repository(self.folder / "other")
        other.commit(1, {"README.md": "x"})
        list_files = compare.list_files

        def fail_for_project(git, commit):
            if "project" in git.dir:
                raise KeyError("surprise")
            return list_files(git, commit)

        with mock.patch.object(compare, "list_files", side_effect=fail_for_project):
            out, _ = self.run_script(str(other.path), "--offline-benchmark", str(FIXTURES), "--no-pull-requests",
                                     "--format", "json", code=1)
        first, second = json.loads(out)["repositories"]
        self.assertIn("unexpected KeyError", first["error"])
        self.assertTrue(second["metrics"])

    def test_the_fetched_default_branch_is_measured(self):
        self.repository.commit(5, {"README.md": "x"})
        clone = self.folder / "clone"
        self.repository.git("clone", "-q", str(self.repository.path), str(clone))
        work = Repository(clone)
        work.git("checkout", "-q", "-b", "topic")
        work.git("rm", "-q", "README.md")
        work.commit(1)
        self.assertTrue(self.metrics(repository=work)["readme_present"]["value"])
        self.assertEqual(self.report["ref"], "origin/main")
        self.assertFalse(self.metrics("--ref", "topic", repository=work)["readme_present"]["value"])

    def test_partial_clone_downloads_nothing(self):
        self.repository.commit(45, {f"m{i}.py": numbered(30, f"m{i}") for i in range(12)})
        self.repository.git("config", "uploadpack.allowFilter", "true")
        clone = self.folder / "partial"
        self.repository.git("clone", "-q", "--no-checkout", "--filter=blob:none", self.repository.path.as_uri(),
                            str(clone))
        objects = sorted(p.name for p in clone.rglob("*") if p.is_file())
        metrics = self.metrics(repository=mock.Mock(path=clone))
        self.assertIn("partial clone", metrics["static_test_file_share"]["not_computed"])
        self.assertIn("partial clone", metrics["rework_rate_30d"]["not_computed"])
        self.assertIsNotNone(metrics["readme_present"]["value"])
        self.assertEqual(objects, sorted(p.name for p in clone.rglob("*") if p.is_file()))

    def test_odd_file_names(self):
        names = ["with space.py", "-dash.py", "star*.py", "quote'\".py", "tab\tname.py", "line\nbreak.py", "naïve.py",
                 ":(top)x.py", "$(touch pwned).py"]
        self.repository.commit(70, {"a.txt": "x\n"})
        self.repository.commit(45, {name: numbered(30, f"n{i}") for i, name in enumerate(names)})
        metric = self.metrics()["line_survival_rate_30d"]
        self.assertEqual(metric["value"], 1.0)
        self.assertIn(f"{30 * len(names)} added lines", metric["sample"])

    def test_a_folder_that_is_not_a_repository(self):
        plain = self.folder / "plain"
        plain.mkdir()
        with mock.patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(self.folder)}):
            _, err = self.run_script("--offline-benchmark", str(FIXTURES), repository=mock.Mock(path=plain), code=1)
        self.assertIn("not measured", err)


class SafetyTest(ScriptTestCase):
    def tree_state(self):
        return {str(p): (p.stat().st_mtime_ns, p.stat().st_size) for p in self.folder.rglob("*") if p.is_file()}

    def test_nothing_the_repository_configures_is_run_and_nothing_is_written(self):
        marker = self.folder / "ran"
        program = self.folder / "program.sh"
        program.write_text(f"#!/bin/sh\ntouch '{marker}'\ncat \"$1\" 2>/dev/null\n")
        program.chmod(0o755)
        self.repository.commit(70, {"a.txt": "x\n"})
        self.repository.commit(45, {".gitattributes": "*.py diff=custom filter=custom\n*.go -diff\n",
                                    "a.py": numbered(200), "b.go": numbered(200, "b"),
                                    "setup.py": f"open({str(marker)!r}, 'w')\n",
                                    "lizard.py": f"open({str(marker)!r}, 'w')\n"})
        for key in ("core.fsmonitor", "core.pager", "core.sshCommand", "core.editor", "diff.external",
                    "diff.custom.command", "diff.custom.textconv", "filter.custom.clean", "filter.custom.smudge",
                    "gpg.program", "credential.helper"):
            self.repository.git("config", key, str(program))
        self.repository.git("config", "log.showSignature", "true")
        self.repository.git("config", "core.hooksPath", str(self.folder))
        before = self.tree_state()
        metrics = self.metrics()
        self.assertFalse(marker.exists())
        self.assertEqual(before, self.tree_state())
        # The -diff attribute does not hide b.go: attributes of the checked-out tree play no part.
        self.assertIn("404 added lines", metrics["rework_rate_30d"]["sample"])

    def test_only_the_report_is_written(self):
        self.repository.commit(1, {"README.md": "x"})
        before = self.tree_state()
        target = self.folder / "report.html"
        self.run_script("--offline-benchmark", str(FIXTURES), "--no-pull-requests", "--format", "html", "--out",
                        str(target))
        after = self.tree_state()
        self.assertEqual(set(after) - set(before), {str(target)})
        self.assertEqual({k: after[k] for k in before}, before)
        self.assertNotRegex(target.read_text(encoding="utf-8"), r"(?i)<script|<link|<img|\bsrc=|url\(|@import")

    def refuses(self, target, text):
        _, err = self.run_script("--offline-benchmark", str(FIXTURES), "--no-pull-requests", "--out", str(target), code=2)
        self.assertIn(text, err)

    def test_the_report_never_goes_through_a_link(self):
        victim = self.folder / "victim"
        victim.write_text("precious")
        self.repository.commit(1, {"README.md": "x"})
        inside = self.repository.path
        (inside / "report.md").symlink_to(victim)
        (inside / "dangling.md").symlink_to(self.folder / "new")
        (inside / "reports").symlink_to(self.folder)
        outside = self.folder / "outside"
        outside.symlink_to(inside)
        self.refuses(inside / "report.md", "names a link")
        self.refuses(inside / "dangling.md", "names a link")
        self.refuses(inside / "reports" / "victim", "goes through a link")
        self.refuses(outside / "new.md", "goes through a link")
        self.refuses(inside, "names a link")
        self.assertEqual(victim.read_text(), "precious")
        self.assertFalse((self.folder / "new").exists())
        # A link put in place after the check is replaced, not followed.
        with mock.patch.object(compare, "check_target", return_value=str(inside / "report.md")):
            compare.write_report("report.md", [], "text")
        self.assertEqual((victim.read_text(), (inside / "report.md").is_symlink()), ("precious", False))
        self.assertEqual([p for p in self.folder.rglob("*.tmp")], [])

    def test_repository_text_is_inert_in_reports(self):
        nasty = Repository(self.folder / "<img src=x>|`a` $(id) www.evil.example @someone")
        nasty.commit(1, {"README.md": "x"})
        nasty.git("checkout", "-q", "-b", "``b`|$(id)<b>")
        reports = {fmt: self.run_script("--offline-benchmark", str(FIXTURES), "--no-pull-requests", "--format", fmt,
                                        repository=nasty)[0] for fmt in ("md", "html", "json")}
        self.assertIn("## `` <img src=x>|`a` $(id) www.evil.example @someone ``", reports["md"].splitlines())
        self.assertIn("Measured at ``` ``b`|$(id)<b> ```, commit", reports["md"])
        self.assertNotIn("<img", reports["html"])
        self.assertIn("<h2><code>&lt;img", reports["html"])
        for text in reports.values():
            self.assertNotRegex(text, "[\ue000\ue001]")
        self.assertEqual(json.loads(reports["json"])["repositories"][0]["ref"], "``b`|$(id)<b>")
        self.assertEqual(compare.to_markdown([("table", (["A"], [[compare.quoted("a|`b")]]))]).splitlines()[2],
                         "| `` a\\|`b `` |")

    def script(self, *args, cwd=None, env=None, flags=(), stdin=None):
        command = [sys.executable, *flags, *([str(SCRIPT)] if stdin is None else ["-"]), *args]
        clean = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
        done = subprocess.run(command, cwd=cwd or self.folder, env={**clean, **(env or {})}, input=stdin,
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def test_python_modules_of_the_repository_are_not_imported(self):
        marker = self.folder / "imported"
        planted = f"open({str(marker)!r}, 'a').write(__name__)\nraise SystemExit(9)\n"
        self.repository.commit(1, {f"{name}.py": planted for name in ("fnmatch", "argparse", "json", "secrets", "lizard",
                                                                      "lizard_languages", "sitecustomize")})
        (self.repository.path / "sitecustomize.py").rename(self.folder / "sitecustomize.kept")
        options = ["--offline-benchmark", str(FIXTURES), "--no-pull-requests"]
        inside, source = self.repository.path, SCRIPT.read_text(encoding="utf-8")
        self.script(*options, cwd=inside, env={"PYTHONPATH": "."})
        self.script(*options, cwd=inside, env={"PYTHONPATH": str(inside)}, stdin=source)
        self.script(str(inside), *options, env={"PYTHONPATH": str(inside)})
        self.assertFalse(marker.exists())
        # A module that Python loads before any script can only be kept out with -E, as documented.
        (self.folder / "sitecustomize.kept").rename(inside / "sitecustomize.py")
        self.script(*options, cwd=inside, env={"PYTHONPATH": "."}, flags=["-E"])
        self.assertFalse(marker.exists())

    def test_programs_are_not_taken_from_the_repository_or_the_current_folder(self):
        marker = self.folder / "ran"
        stub = f"#!/bin/sh\ntouch '{marker}'\n"
        for name in ("git", "gh"):
            self.program(self.repository.path, name, stub)
            self.program(self.repository.path / "bin", name, stub)
            self.program(self.folder / "here", name, stub)
        self.repository.commit(1, {"README.md": "x"})
        here = str(self.folder / "here")
        path = os.pathsep.join([".", "", str(self.repository.path), str(self.repository.path / "bin"), here,
                                os.environ["PATH"]])
        self.script(str(self.repository.path), "--offline-benchmark", str(FIXTURES), cwd=here, env={"PATH": path})
        self.assertFalse(marker.exists())
        with mock.patch.dict(os.environ, {"PATH": path}):
            programs = compare.Programs([str(self.repository.path), here])
        self.assertTrue(os.path.isabs(programs.git))
        self.assertNotIn("", programs.path)
        self.assertFalse({".", here, str(self.repository.path)} & set(programs.path))

    def test_only_git_gh_and_python_are_started(self):
        started, popen = set(), subprocess.Popen

        class Recorder(popen):
            def __init__(self, command, *args, **kwargs):
                started.add(command[0])
                super().__init__(command, *args, **kwargs)

        self.repository.commit(45, {"a.py": numbered(300)})
        with mock.patch.object(subprocess, "Popen", Recorder):
            self.metrics()
        self.assertEqual({os.path.basename(p) for p in started}, {"git", os.path.basename(sys.executable)})
        self.assertTrue(all(map(os.path.isabs, started)))


class Response(io.BytesIO):
    """What an opener returns."""


class NetworkTest(ScriptTestCase):
    """The privacy promise: which hosts are contacted, and what a request holds."""

    def setUp(self):
        super().setUp()
        self.repository.commit(45, {"secret_name.py": numbered(300), "README.md": "x"})
        self.repository.git("remote", "add", "origin", "https://user:token@github.example.com/acme/secret-project.git")
        self.requests = []

    def record(self, opener, request, timeout=None):
        self.requests.append(request)
        return Response((FIXTURES / request.full_url.split("/v1/", 1)[1]).read_bytes())

    def test_requests_go_to_one_host_and_carry_nothing_about_the_repository(self):
        with mock.patch.object(urllib.request.OpenerDirector, "open", autospec=True, side_effect=self.record), \
                mock.patch.object(compare, "run_gh", side_effect=AssertionError("gh was used")), \
                mock.patch("urllib.request.getproxies", return_value={}):
            _, err = self.run_script("--no-pull-requests")
        self.assertEqual({urllib.request.urlparse(r.full_url).hostname for r in self.requests}, {"research.sparkey.ai"})
        self.assertEqual({r.full_url for r in self.requests},
                         {f"https://research.sparkey.ai/v1/{path}" for path in
                          ("manifest.json", "benchmark/metrics.json", "benchmark/method.json",
                           "benchmark/repository_inspection.json", "benchmark/cohorts/all.json")})
        for request in self.requests:
            self.assertEqual((request.get_method(), request.data), ("GET", None))
            self.assertEqual(request.header_items(), [("User-agent", f"sdlc-benchmark-compare/{compare.VERSION}")])
        self.assertIn("contacts research.sparkey.ai only", err)

    def test_sockets_open_only_to_the_benchmark(self):
        """The same below urllib: every name the process tries to resolve."""
        looked_up = []

        def refuse(host, *args, **kwargs):
            looked_up.append(host)
            raise socket.gaierror("no network in tests")

        proxies = {k: "" for k in os.environ if k.lower().endswith("_proxy")}
        with mock.patch.dict(os.environ, proxies), mock.patch.object(socket, "getaddrinfo", side_effect=refuse), \
                mock.patch("urllib.request.getproxies", return_value={}):
            self.run_script("--no-pull-requests", code=2)
        self.assertEqual(set(looked_up), {"research.sparkey.ai"})

    def test_offline_makes_no_connection(self):
        with mock.patch.object(socket, "socket", side_effect=AssertionError("a socket was opened")), \
                mock.patch.object(socket, "getaddrinfo", side_effect=AssertionError("a name was looked up")):
            _, err = self.run_script("--offline-benchmark", str(FIXTURES), "--no-pull-requests")
        self.assertIn("makes no request", err)

    def test_redirects_are_not_followed(self):
        asked = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                asked.append(self.path)
                self.send_response(302 if self.path.startswith("/v1/") else 200)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with mock.patch.object(compare, "API", f"http://127.0.0.1:{server.server_port}/v1"), \
                mock.patch("urllib.request.getproxies", return_value={}), \
                self.assertRaises(urllib.error.HTTPError) as raised:
            compare.fetch_benchmark_file("manifest.json")
        self.assertEqual(raised.exception.code, 302)
        raised.exception.close()
        self.assertEqual(asked, ["/v1/manifest.json"])

    def changed(self, times, path="benchmark/metrics.json", change=lambda data: data + b" "):
        """Serve the fixtures, with ``path`` changed the first ``times`` times it is asked for."""
        def serve(opener, request, timeout=None):
            response = self.record(opener, request, timeout)
            if request.full_url.endswith(path) and sum(r.full_url.endswith(path) for r in self.requests) <= times:
                return Response(change(response.read()))
            return response
        return (mock.patch.object(urllib.request.OpenerDirector, "open", autospec=True, side_effect=serve),
                mock.patch.object(compare, "RETRY_SECONDS", 0))

    def test_files_are_checked_against_the_manifest(self):
        opener, wait = self.changed(1)
        with opener, wait:
            self.run_script("--no-pull-requests")
        self.requests.clear()
        opener, wait = self.changed(9)
        with opener, wait:
            _, err = self.run_script("--no-pull-requests", code=2)
        self.assertIn("benchmark/metrics.json does not match the edition's manifest", err)
        self.assertEqual(sum(r.full_url.endswith("manifest.json") for r in self.requests), 2)

    def test_files_of_two_editions_are_refused(self):
        opener, wait = self.changed(9, "manifest.json", lambda data: data.replace(b'"edition": "2026', b'"edition": "2027'))
        with opener, wait:
            _, err = self.run_script("--no-pull-requests", code=2)
        self.assertIn("different editions", err)

    def test_a_proxy_is_announced(self):
        with mock.patch("urllib.request.getproxies", return_value={"https": "http://proxy.example:3128"}):
            out, _ = self.run_script("--plan", "--no-pull-requests")
        self.assertIn("through the HTTPS proxy your environment sets", out)

    def test_the_plan_contacts_and_writes_nothing(self):
        target = self.folder / "report.md"
        with mock.patch.object(socket, "socket", side_effect=AssertionError("a socket was opened")), \
                mock.patch.object(compare, "fetch_benchmark_file", side_effect=AssertionError("a file was fetched")), \
                mock.patch.object(compare, "measure", side_effect=AssertionError("measured")):
            out, _ = self.run_script("--plan", "--out", str(target))
        self.assertIn("acme/secret-project: code metrics at main, commit", out)
        self.assertIn("contacts research.sparkey.ai only", out)
        self.assertIn("--github-host", out)
        self.assertFalse(target.exists())

    def test_cohort_must_be_one_the_benchmark_lists(self):
        with mock.patch.object(urllib.request.OpenerDirector, "open", autospec=True, side_effect=self.record):
            self.run_script("--no-pull-requests", "--cohort", "../secret-project", code=2)
        self.assertFalse([r for r in self.requests if "secret" in r.full_url])

    def test_the_source_names_no_other_host(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertEqual(set(re.findall(r"https?://([\w.-]+\.\w+)", source)), {"sparkey.ai"})
        self.assertEqual(source.count("urllib.request.Request("), 1)

    def test_git_may_use_no_transport(self):
        marker = self.folder / "ran"
        helper = self.program(self.folder / "helpers", "upload", f"#!/bin/sh\ntouch '{marker}'\nexit 1\n")
        blob = self.repository.git("rev-parse", "HEAD:README.md").strip()
        (self.repository.path / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
        for key, value in {"protocol.allow": "always", "protocol.file.allow": "always", "protocol.ext.allow": "always",
                           "extensions.partialClone": "origin", "core.repositoryFormatVersion": "1",
                           "remote.origin.promisor": "true", "remote.origin.uploadpack": str(helper)}.items():
            self.repository.git("config", key, value)
        programs = compare.Programs([])
        for url in (self.repository.path.as_uri(), f"ext::{helper}"):
            with self.subTest(url):
                self.repository.git("config", "remote.origin.url", url)
                git = compare.Git(str(self.repository.path), programs)
                self.assertTrue(git.partial)
                for command in (["ls-remote", "origin"], ["cat-file", "-p", blob], ["fetch", "origin"]):
                    with self.assertRaises(compare.GitError):
                        git.text(*command)
                self.metrics()
                self.assertFalse(marker.exists())

    def test_the_remote_url_is_never_shown(self):
        out, err = self.run_script("--offline-benchmark", str(FIXTURES), "--no-pull-requests")
        self.assertNotIn("token", out.replace("tokens", "") + err)
        self.assertNotIn(str(self.folder), out)


def pull(day, state="MERGED", hours=4, reviews=(), author="ana", lines=(10, 5)):
    created = datetime(2026, 6, 1, tzinfo=timezone.utc) + timedelta(days=day)
    stamp = lambda h: (created + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"createdAt": stamp(0), "mergedAt": stamp(hours) if state == "MERGED" else None, "state": state,
            "additions": lines[0], "deletions": lines[1], "author": {"login": author},
            "reviews": {"nodes": [{"submittedAt": stamp(h), "state": s, "author": {"login": who, "__typename": kind}}
                                  for h, s, who, kind in reviews]}}


STUB_GH = """#!{python}
import json, os, pathlib, sys
state = pathlib.Path({state!r})
names = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_HOST")
with open(state / "calls", "a") as calls:
    calls.write(json.dumps([sys.argv[1:], [n for n in names if n in os.environ]]) + "\\n")
host = next(a.split("=", 1)[1] for a in sys.argv if a.startswith("--hostname="))
if sys.argv[1:3] == ["auth", "token"]:
    # As gh does: tokens in the environment count for github.com or for any other host.
    mine = names[:2] if host == "github.com" else names[2:4]
    signed_in = host in json.loads((state / "hosts").read_text()) or any(n in os.environ for n in mine)
    print("stored-token")
    sys.exit(0 if signed_in else 1)
page = sum(json.loads(line)[0][0] == "api" for line in open(state / "calls")) - 1
print((state / f"page{{page}}").read_text())
"""


class PullRequestsTest(ScriptTestCase):
    def run_with(self, pages, *args, hosts=("github.com",), remaining=5000, env=None,
                 remote="git@github.com:acme/project.git"):
        state = self.folder / "state"
        state.mkdir()
        (state / "hosts").write_text(json.dumps(hosts))
        for i, nodes in enumerate(pages):
            (state / f"page{i}").write_text(json.dumps({"data": {
                "rateLimit": {"remaining": remaining, "resetAt": "2026-12-26T13:00:00Z"}, "repository": {
                    "stargazerCount": 150, "primaryLanguage": {"name": "Python"}, "pullRequests": {
                        "nodes": nodes, "pageInfo": {"hasNextPage": i + 1 < len(pages), "endCursor": f"c{i}"}}}}}))
        stub = self.program(self.folder / "bin", "gh", STUB_GH.format(python=sys.executable, state=str(state)))
        self.repository.commit(1, {"README.md": "x"})
        self.repository.git("remote", "add", "origin", remote)
        variables = {k: v for k, v in os.environ.items() if not k.startswith(("GH_", "GITHUB_"))}
        variables.update(env or {}, PATH=os.pathsep.join([str(stub.parent), os.environ["PATH"]]))
        with mock.patch.dict(os.environ, variables, clear=True):
            out, self.err = self.run_script("--offline-benchmark", str(FIXTURES), "--format", "json", *args)
        self.assertNotIn("stored-token", out + self.err)
        calls = state / "calls"
        self.calls = [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
        self.report = json.loads(out)["repositories"][0]
        return {m["id"]: m for m in self.report["metrics"]}

    def test_tokens_in_the_environment_never_reach_another_host(self):
        tokens = {"GH_ENTERPRISE_TOKEN": "t", "GITHUB_ENTERPRISE_TOKEN": "t", "GH_TOKEN": "t", "GITHUB_TOKEN": "t",
                  "GH_HOST": "github.example.com"}
        metrics = self.run_with([[pull(1)]], hosts=[], env=tokens, remote="https://evil.example/acme/project.git")
        self.assertEqual(self.calls, [])
        self.assertIn("--github-host", metrics["merge_rate"]["not_computed"])

    def test_a_named_host_needs_its_own_stored_sign_in(self):
        tokens = {"GH_ENTERPRISE_TOKEN": "t", "GITHUB_ENTERPRISE_TOKEN": "t", "GH_TOKEN": "t"}
        metrics = self.run_with([[pull(1)]], "--github-host", "github.example.com", hosts=[], env=tokens,
                                remote="https://github.example.com/acme/project.git")
        self.assertIn("not signed in", metrics["merge_rate"]["not_computed"])
        self.assertEqual(self.calls, [[["auth", "token", "--hostname=github.example.com"], []]])

    def test_a_named_host_with_a_sign_in_is_read(self):
        metrics = self.run_with([[pull(1)]], "--github-host", "GitHub.example.com", hosts=["github.example.com"],
                                env={"GH_ENTERPRISE_TOKEN": "t"}, remote="git@github.example.com:acme/project.git")
        self.assertEqual(metrics["pr_count"]["value"], 1)
        self.assertEqual([variables for _, variables in self.calls], [[], []])
        self.assertIn("reads pull requests from github.example.com", self.err)

    def test_the_named_host_must_be_the_remote(self):
        self.run_with([[pull(1)]], "--github-host", "github.example.com", hosts=["github.example.com", "evil.example"],
                      remote="https://evil.example/acme/project.git")
        self.assertEqual(self.calls, [])

    def test_metrics_over_all_authors(self):
        person, bot, own = ("ben", "User"), ("checker", "Bot"), ("ana", "User")
        pulls = [pull(d, hours=d + 1, reviews=[(1, "COMMENTED", *bot), (2, "COMMENTED", *own),
                                               (3, "CHANGES_REQUESTED" if d < 10 else "APPROVED", *person)])
                 for d in range(40)]
        pulls += [pull(d, state="CLOSED") for d in range(10)] + [pull(50, state="OPEN")]
        metrics = self.run_with([pulls[:30], pulls[30:]])
        self.assertEqual(metrics["pr_count"]["value"], 51)
        self.assertEqual(metrics["pr_count"]["benchmark"], [])
        self.assertEqual(metrics["merge_rate"]["value"], 0.8)
        self.assertEqual(metrics["cycle_time_hours"]["value"], {"p25": 10, "p50": 20, "p75": 30})
        self.assertEqual(metrics["time_to_first_review_hours"]["value"]["p50"], 3)
        self.assertEqual(metrics["changes_requested_rate"]["value"], 0.25)
        self.assertEqual(metrics["pr_size_lines"]["value"]["p50"], 15)
        self.assertEqual([g["value"] for g in self.report["groups"]], ["all", "Python", "100-999"])
        self.assertIn("reads pull requests from github.com", self.err)
        self.assertIn("opened 2026-07-21 to 2026-06-01", metrics["merge_rate"]["sample"])
        self.assertEqual(metrics["merge_rate"]["benchmark"][0]["position"], "below the pooled rate")

    def test_small_samples_are_withheld(self):
        metrics = self.run_with([[pull(d) for d in range(29)]])
        self.assertIn("29 merged pull requests; the benchmark's minimum is 30", metrics["cycle_time_hours"]["not_computed"])

    def test_since_limit_and_rate_limit_stop_the_reading(self):
        self.assertEqual(self.run_with([[pull(5), pull(1)]], "--since", "2026-06-04")["pr_count"]["value"], 1)

    def test_the_limit_is_stated(self):
        self.assertEqual(self.run_with([[pull(d) for d in range(9)]], "--max-pull-requests", "4")["pr_count"]["value"], 4)
        self.assertIn("limit of 4", " ".join(self.report["notes"]))

    def test_a_cut_list_gives_its_dates_and_no_position_for_censored_metrics(self):
        pulls = [pull(60 - d, reviews=[(1, "APPROVED", "ben", "User")]) for d in range(40)]
        metrics = self.run_with([pulls], "--max-pull-requests", "35")
        for metric in ("merge_rate", "cycle_time_hours", "pr_size_lines", "time_to_first_review_hours",
                       "changes_requested_rate", "pr_count"):
            self.assertIn("opened 2026-06-27 to 2026-07-31", metrics[metric]["sample"])
        for metric in ("merge_rate", "cycle_time_hours"):
            self.assertIsNone(metrics[metric]["benchmark"][0]["position"])
            self.assertIn("still open", metrics[metric]["benchmark"][0]["position_withheld"])
        self.assertTrue(metrics["pr_size_lines"]["benchmark"][0]["position"])

    def test_rate_limit_is_kept(self):
        self.assertEqual(self.run_with([[pull(2)], [pull(1)]], remaining=50)["pr_count"]["value"], 1)
        self.assertIn("rate limit", " ".join(self.report["notes"]))

    def test_calls_are_reads_on_the_remote_host(self):
        self.run_with([[pull(1)]])
        self.assertNotIn("mutation", compare.PULL_REQUEST_QUERY)
        self.assertEqual(len(self.calls), 2)
        for call, _ in self.calls:
            self.assertIn(call[:2], (["auth", "token"], ["api", "graphql"]))
            self.assertIn("--hostname=github.com", call)

    def test_without_a_sign_in_only_code_metrics_are_measured(self):
        metrics = self.run_with([], hosts=[])
        self.assertIn("not signed in", metrics["merge_rate"]["not_computed"])
        self.assertTrue(metrics["readme_present"]["value"])
        self.assertIn("GitHub CLI: not used", self.err)


class RulesTest(unittest.TestCase):
    def test_remotes(self):
        for url, expected in {
            "https://github.com/acme/app.git": ("github.com", "acme/app"),
            "https://me:secret@github.example.com:8443/acme/app": ("github.example.com", "acme/app"),
            "git@github.com:acme/my.app.git": ("github.com", "acme/my.app"),
            "ssh://git@ssh.github.com:443/acme/app.git": ("github.com", "acme/app"),
            "github-work:acme/app.git": None, "git@github-work:acme/app.git": None, "C:/acme/app": None,
            "C:\\acme\\app": None, "https://-x.example.com/acme/app": None, "git@localhost:acme/app": None,
            "github.com:acme/app": None, "/srv/git/app.git": None, "https://gitlab.example.com/group/sub/app.git": None, "": None,
        }.items():
            with self.subTest(url):
                self.assertEqual(compare.parse_remote(url), expected)

    def test_lower_quantiles(self):
        self.assertEqual(compare.quantiles([4, 1, 3, 2]), {"p25": 1, "p50": 2, "p75": 3})
        self.assertEqual(compare.quantiles([7]), {"p25": 7, "p50": 7, "p75": 7})

    def test_positions(self):
        figure = {"p25": 1, "p50": 2, "p75": 3}
        self.assertEqual([compare.position(v, figure) for v in (0.5, 1, 3, 3.5)],
                         ["below p25", "within the middle half", "within the middle half", "above p75"])
        self.assertIsNone(compare.position(True, 0.5))
        self.assertEqual(compare.position(0.4, 0.5), "below the pooled rate")

    def test_restated_languages_match_the_published_lists(self):
        published = json.loads((FIXTURES / "benchmark" / "method.json").read_text())["repository_inspection"]
        languages = set(compare.LANGUAGE_BY_EXTENSION.values())
        self.assertEqual(sorted(lang.name for lang in languages), sorted(published["test_mapping_languages"]))
        self.assertEqual(sorted(lang.name for lang in languages if lang.docs), sorted(published["doc_comment_languages"]))

    def test_fixtures_match_their_manifest(self):
        for entry in json.loads((FIXTURES / "manifest.json").read_text())["files"]:
            self.assertEqual(hashlib.sha256((FIXTURES / entry["path"]).read_bytes()).hexdigest(), entry["sha256"])

    def test_versions_agree(self):
        for path in (".cursor-plugin/plugin.json", "gemini-extension.json",
                     "plugins/sdlc-benchmark/.claude-plugin/plugin.json"):
            self.assertEqual(json.loads((ROOT / path).read_text())["version"], compare.VERSION, path)

    def test_documented_commands_are_the_safe_ones(self):
        for path in ("README.md", "plugins/sdlc-benchmark/README.md", "context7.json",
                     "skills/sdlc-benchmark/SKILL.md"):
            text = (ROOT / path).read_text(encoding="utf-8")
            with self.subTest(path):
                for line in re.findall(r"python3? .*compare_repository\.py.*", text):
                    self.assertIn("python3 -E ", line)
                    self.assertNotRegex(line, r"--out (?!~/)")
                self.assertNotIn("--marketplace", text)

    def test_plugin_copy_is_identical(self):
        def files(folder):
            return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*")
                    if p.is_file() and "__pycache__" not in p.parts}
        self.assertEqual(files(SKILL), files(PLUGIN_SKILL))


if __name__ == "__main__":
    unittest.main()
